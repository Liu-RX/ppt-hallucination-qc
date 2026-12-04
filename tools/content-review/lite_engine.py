"""Bounded, original-span content audit; no old scorer and no model self-review."""
import copy
import hashlib
import json
from pathlib import Path
import re
import time
import xml.etree.ElementTree as ET
import zipfile

from deepseek_adapter import complete
from runtime import save
from lite_numbers import parameter_mismatches
from lite_interventions import (gate_independent, supplementation_targets,
                                render_verify_prompt, verification_output_protocol)

NS = {'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
      'p': 'http://schemas.openxmlformats.org/presentationml/2006/main'}


def extract(ppt):
    """Read final OOXML, including notes; no body truncation or semantic rewrite."""
    slides, blocks = [], []
    with zipfile.ZipFile(ppt) as z:
        names = sorted((n for n in z.namelist() if re.fullmatch(r'ppt/slides/slide\d+\.xml', n)),
                       key=lambda n: int(re.search(r'slide(\d+)', n).group(1)))
        for page, name in enumerate(names, 1):
            root = ET.fromstring(z.read(name))
            chunks = []
            for shape in root.findall('.//p:spTree/*', NS):
                # Groups are kept together so relation and order survive.
                table = shape.find('.//a:tbl', NS)
                if table is not None:
                    lines = [' | '.join(''.join(t.text or '' for t in cell.findall('.//a:t', NS))
                                        for cell in row.findall('a:tc', NS))
                             for row in table.findall('a:tr', NS)]
                else:
                    lines = [''.join(t.text or '' for t in p.findall('.//a:t', NS))
                             for p in shape.findall('.//a:p', NS)]
                text = '\n'.join(s for s in lines if s.strip())
                if text:
                    chunks.append(('body', text))
            relname = 'ppt/slides/_rels/' + name.rsplit('/', 1)[1] + '.rels'
            notes = None
            if relname in z.namelist():
                import posixpath
                for rel in ET.fromstring(z.read(relname)):
                    if rel.attrib.get('Type', '').endswith('/notesSlide'):
                        notes = posixpath.normpath(posixpath.join('ppt/slides', rel.attrib['Target'])).lstrip('/')
            if notes and notes in z.namelist():
                for shape in ET.fromstring(z.read(notes)).findall('.//p:sp', NS):
                    ph = shape.find('.//p:ph', NS)
                    if ph is not None and ph.get('type') in {'sldNum', 'dt', 'hdr', 'ftr', 'sldImg'}:
                        continue
                    lines = [''.join(t.text or '' for t in p.findall('.//a:t', NS))
                             for p in shape.findall('.//a:p', NS)]
                    text = '\n'.join(s for s in lines if s.strip())
                    if text:
                        chunks.append(('notes', text))
            # Preserve native chart labels and values as XML texts; body does not contain these.
            if relname in z.namelist():
                for rel in ET.fromstring(z.read(relname)):
                    if rel.attrib.get('Type', '').endswith('/chart'):
                        import posixpath
                        chart = posixpath.normpath(posixpath.join('ppt/slides', rel.attrib['Target'])).lstrip('/')
                        if chart in z.namelist():
                            cr = ET.fromstring(z.read(chart))
                            series = []
                            cns = {'c': 'http://schemas.openxmlformats.org/drawingml/2006/chart'}
                            for s in cr.findall('.//c:ser', cns):
                                series.append({tag: [v.text for v in s.findall(f'c:{tag}//c:v', cns)]
                                               for tag in ['tx','cat','val','xVal','yVal']})
                            if series:
                                chunks.append(('chart', json.dumps(series, ensure_ascii=False)))
            page_blocks = [{'block_id': f'D{page}.{i}', 'page': page, 'kind': kind, 'text': txt}
                           for i, (kind, txt) in enumerate(chunks, 1)]
            blocks.extend(page_blocks)
            slides.append({'page': page, 'blocks': page_blocks,
                           'image_count': len(root.findall('.//p:pic', NS))})
    return {'slides': slides, 'blocks': blocks,
            'limitations': ['Raster/image text is not extracted; native chart XML is preserved.']}


def tokenize(text):
    result = re.findall(r'[a-z0-9]+(?:[._-][a-z0-9]+)*', text.lower())
    for word in re.findall(r'[\u4e00-\u9fff]+', text):
        result.extend(word[i:i+2] for i in range(max(1, len(word)-1)))
    return set(result)


import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'lib'))


class Sources:
    def __init__(self):
        self.docs, self.excerpts = {}, {}

    def add(self, text, kind, origin, source_id=None):
        sid = source_id or 'S' + hashlib.sha256((kind + origin + text).encode()).hexdigest()[:12]
        self.docs[sid] = {'source_id': sid, 'kind': kind, 'origin': origin, 'text': text}
        return sid

    def excerpt(self, sid, start, length=1600):
        doc = self.docs[sid]
        start = max(0, start)
        text = doc['text'][start:start+length]
        eid = f'{sid}:{start}:{start+len(text)}'
        obj = {'excerpt_id': eid, 'source_id': sid, 'kind': doc['kind'], 'origin': doc['origin'],
               'start': start, 'end': start+len(text), 'total_characters': len(doc['text']), 'text': text}
        if doc.get('partial'):
            obj['source_partial'] = True
        self.excerpts[eid] = obj
        return obj

    def retrieve(self, text, limit=7):
        terms = tokenize(text)
        scored = []
        for sid, doc in self.docs.items():
            for start in range(0, len(doc['text']), 1200):
                chunk = doc['text'][start:start+1600]
                overlap = terms & tokenize(chunk)
                score = sum(1.5 if re.search(r'\d', t) else 1 for t in overlap)
                if score:
                    scored.append((score, sid, start))
        return [self.excerpt(sid, start) for _, sid, start in sorted(scored, reverse=True)[:limit]]

    def load_archived(self, materials):
        for material in materials:
            if material.get('kind') == 'task_memory':
                # Memory has no synthetic web header: preserve its first line too.
                sid = self.add(material['text'], 'task_memory', material['id'])
                self.docs[sid]['partial'] = material.get('partial', False)
                continue
            if 'serper' in material.get('kind', ''):
                self.add(material['text'], 'discovery', material.get('id', 'archive'))
                continue
            for part in re.split(r'(?=^## web response )', material.get('text', ''), flags=re.M):
                if not part.strip():
                    continue
                header, _, body = part.partition('\n')
                # Recover stored text instead of sending escaped JSON scaffolding to the model.
                kind, origin = 'archive_page', header
                try:
                    obj = json.loads(body)
                    if isinstance(obj, dict):
                        if obj.get('status') == 'error' or obj.get('error'):
                            continue
                        body = obj.get('text', body)
                        origin = obj.get('finalUrl', obj.get('url', header))
                        if 'search' in header.lower() or obj.get('results') or obj.get('organic'):
                            kind = 'discovery'
                except ValueError:
                    pass
                if re.search(r'web_search|WebSearch|free_search|paid_search', header):
                    kind = 'discovery'
                if not isinstance(body, str):
                    body = json.dumps(body, ensure_ascii=False)
                self.add(body, kind, origin)


def validate_scan(obj, delivery):
    if sorted(obj.get('pages_read', [])) != [s['page'] for s in delivery['slides']]:
        raise ValueError('screen did not cover every page')
    rows = obj.get('candidates')
    if not isinstance(rows, list) or len(rows) > 16:
        raise ValueError('invalid candidate list')
    blocks = {b['block_id']: b for b in delivery['blocks']}
    ids = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str):
            raise ValueError('invalid candidate ID')
        ids.append(row['id'])
        if row.get('kind') not in {'external', 'internal', 'derivation'}:
            raise ValueError('invalid candidate kind')
        if not row.get('anchors') or any(a not in blocks for a in row['anchors']):
            raise ValueError('invalid or empty original anchors')
        if not isinstance(row.get('question'), str) or not row['question'].strip():
            raise ValueError('missing candidate question')
        if not isinstance(row.get('keywords'), list) or not all(isinstance(t, str) for t in row['keywords']):
            raise ValueError('invalid search keywords')
        row['original_blocks'] = [blocks[a] for a in dict.fromkeys(row['anchors'])]
    if len(set(ids)) != len(ids):
        raise ValueError('duplicate candidates')
    return rows


def gate(obj, candidates, excerpts, visible_ids):
    rows = obj.get('items') if isinstance(obj, dict) else None
    if (not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)
            or [r.get('id') for r in rows] != [c['id'] for c in candidates]):
        raise ValueError('verifier changed candidate IDs')
    out, audit = [], []
    for row, candidate in zip(rows, candidates):
        row = copy.deepcopy(row)
        errors = []
        if row.get('status') not in {'error', 'unresolved', 'cleared'}:
            errors.append('invalid status')
        if any(not isinstance(row.get(k), str) or not row[k].strip()
               for k in ['claim_relation', 'source_relation', 'reason']):
            errors.append('missing relation or reason')
        eids = row.get('evidence_ids', [])
        aliases = []
        if isinstance(eids,list) and all(isinstance(e,str) for e in eids):
            resolved=[]
            for eid in eids:
                if eid in visible_ids:
                    resolved.append(eid)
                else:
                    matches=sorted(e for e in visible_ids if excerpts[e]['source_id']==eid)
                    if matches:
                        resolved.extend(matches)
                        aliases.append({'source_id':eid,'visible_excerpt_ids':matches})
                    else:
                        resolved.append(eid)
            eids=list(dict.fromkeys(resolved))
        if not isinstance(eids, list) or any(not isinstance(e,str) or e not in visible_ids for e in eids):
            errors.append('unseen or malformed evidence IDs')
            eids = []
        if row.get('status') in {'error', 'cleared'}:
            if candidate['kind'] == 'external':
                if not any(excerpts[e]['kind'] != 'discovery' for e in eids):
                    errors.append('external verdict lacks opened-source evidence')
            elif (not str(row.get('calculation', '')).strip()
                  and not any(excerpts[e]['kind'] != 'discovery' for e in eids)):
                errors.append('internal/derivation verdict needs reproducible comparison or calculation')
        if errors:
            row['status'] = 'unresolved'
            row['validation_errors'] = errors
        row['original_blocks'] = candidate['original_blocks']
        row['evidence_ids'] = eids
        row['evidence'] = [excerpts[e] for e in eids]
        out.append(row)
        audit.append({'id': row['id'], 'errors': errors, 'source_id_aliases':aliases})
    return out, audit


TOOLS = [{'type': 'function', 'function': {'name': name, 'description': desc,
    'parameters': {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}}}
    for name, props, desc in [
        ('web_search', {'query': {'type': 'string'}}, 'Search public primary sources. Discovery only; cannot cite as proof.'),
        ('web_open', {'url': {'type': 'string'}}, 'Open public original source; keep full returned text, show relevant excerpts.'),
        ('read_source', {'source_id': {'type': 'string'}, 'start': {'type': 'integer'}}, 'Read another 2400 characters of a cached source, including beyond prior excerpts.')]]


class LiteTrial:
    def __init__(self, out, tid, cfg):
        self.out, self.tid, self.cfg = Path(out), tid, cfg
        self.folder = self.out / 'tasks' / tid
        self.folder.mkdir(parents=True, exist_ok=False)
        self.delivery = json.loads((self.out / 'inputs' / tid / 'delivery.json').read_text())
        self.sources = Sources()
        self.sources.load_archived(json.loads((self.out / 'inputs' / tid / 'materials.json').read_text()))
        self.calls = self.tool_count = self.web_count = 0
        self.max_web = cfg.get("lite_budget", {}).get("max_web_calls", 8)
        self.max_tools = cfg.get("lite_budget", {}).get("max_tool_calls", 14)
        self.open_cache = {}
        self.interventions = cfg.get('lite_interventions', {})
        self.supplement_count = 0
        self.open_attempted = set()
        self.length_retried_stages = set()

    def judge_gate(self, obj, batch, seen):
        if self.interventions.get('independent_decisions'):
            return gate_independent(obj, batch, self.sources.excerpts, set(seen), gate)
        return gate(obj, batch, self.sources.excerpts, set(seen))

    def call(self, stage, messages, tools=False, force=False):
        if any(d.get('kind') == 'task_memory' for d in getattr(getattr(self, 'sources', None), 'docs', {}).values()):
            from trace_memory import MEMORY_POLICY
            messages = copy.deepcopy(messages)
            for m in messages:
                if m.get('role') == 'system':
                    m['content'] += '\n' + MEMORY_POLICY
                    break
        self.calls += 1
        cfg = copy.deepcopy(self.cfg)
        if stage == 'scan':
            cfg['judge']['max_tokens'] = cfg['judge'].get('scan_max_tokens', cfg['judge']['max_tokens'])
        thinking=cfg['judge'].get('scan_thinking','enabled') if stage=='scan' else 'enabled'
        policy = getattr(self, 'interventions', {})
        effort = policy.get('verify_effort', 'high') if stage.startswith('verify-') else 'high'
        allow_invalid_json = stage.startswith('verify-') and not stage.endswith('-repair')
        try:
            return complete(cfg, messages, self.folder / 'calls' / f'{self.calls:03}-{stage}.json',
                            thinking=thinking, tools=TOOLS if tools else None,
                            tool_choice='none' if force else 'auto' if tools else None,
                            reasoning_effort=effort, allow_invalid_json=allow_invalid_json)
        except ValueError as exc:
            if (policy.get('retry_verify_length') and stage.startswith('verify-')
                    and not stage.endswith('-repair') and 'finish_reason=length' in str(exc)
                    and stage not in self.length_retried_stages):
                # One same-message retry per batch; an explicit policy may change effort.
                # Do not append incomplete reasoning or relax any evidence/identity gate.
                self.length_retried_stages.add(stage)
                self.calls += 1
                retry_effort = policy.get('length_retry_effort', effort)
                save(self.folder / f'{stage}-length-retry.json', {
                    'reason': str(exc), 'action': 'retry same messages once',
                    'original_effort': effort, 'retry_effort': retry_effort,
                    'max_retries_per_batch': 1, 'prior_results_preserved': True})
                return complete(cfg, messages, self.folder / 'calls' / f'{self.calls:03}-{stage}-length-retry.json',
                                thinking=thinking, tools=TOOLS if tools else None,
                                tool_choice='none' if force else 'auto' if tools else None,
                                reasoning_effort=retry_effort, allow_invalid_json=allow_invalid_json)
            if stage!='scan' or thinking!='enabled' or 'finish_reason=length' not in str(exc):raise
            # One declared, logged scan fallback; no truth verdict or candidate identity exists yet.
            self.calls+=1
            save(self.folder/'scan_fallback.json',{'reason':str(exc),'action':'same input, thinking disabled',
                                                   'max_fallback_calls':1})
            return complete(cfg,messages,self.folder/'calls'/f'{self.calls:03}-scan-fallback.json',thinking='disabled')

    def broker(self, name, args):
        """The isolated worker binds the configured search/reader services."""
        raise NotImplementedError('web service binding required; use review_lite.py')

    def tool(self, name, args, query, *, scheduled=False):
        self.tool_count += 1
        try:
            if name == 'read_source':
                sid, start = args['source_id'], args['start']
                if type(start) is not int or start < 0 or sid not in self.sources.docs:
                    raise ValueError('invalid source or offset')
                return {'excerpts': [self.sources.excerpt(sid, start, 2400)]}
            if name not in {'web_search', 'web_open'}:
                raise ValueError('unknown tool')
            if name == 'web_search' and (not isinstance(args.get('query'), str) or len(args['query']) > 500):
                raise ValueError('invalid query')
            if name == 'web_open' and not str(args.get('url', '')).startswith(('https://', 'http://')):
                raise ValueError('invalid public URL')
            if name == 'web_open' and args['url'] in self.open_cache:
                sid = self.open_cache[args['url']]
            else:
                reserve = max(0, 2-self.supplement_count) if self.interventions.get('evidence_scheduler') and not scheduled else 0
                if self.web_count >= self.max_web-reserve:
                    raise ValueError('case web budget exhausted')
                self.web_count += 1
                if name == 'web_open':
                    self.open_attempted.add(args['url'])
                text = self.broker(name, args)
                sid = self.sources.add(text, 'discovery' if name == 'web_search' else 'web_page',
                                       args.get('url', args.get('query')))
                if name == 'web_open':
                    self.open_cache[args['url']] = sid
            if name == 'web_search':
                return {'excerpts': [self.sources.excerpt(sid, 0, 6500)], 'discovery_only': True}
            # Rank the opened source only, not an accidental selection from other docs.
            temporary = Sources()
            temporary.docs = {sid: self.sources.docs[sid]}
            chunks = temporary.retrieve(query, 4) or [temporary.excerpt(sid, 0)]
            self.sources.excerpts.update(temporary.excerpts)
            return {'source_id': sid, 'origin': args['url'], 'excerpts': chunks}
        except Exception as exc:
            return {'error': str(exc)}

    def run(self):
        started = time.time()
        result = {'task_id': self.tid, 'method': 'lite-v1', 'status': 'failed',
                  'items': parameter_mismatches(self.delivery)}
        try:
            msgs = [{'role': 'system', 'content': (self.out / 'lite_scan.txt').read_text()},
                    {'role': 'user', 'content': json.dumps({'slides': self.delivery['slides']}, ensure_ascii=False)}]
            response = self.call('scan', msgs)
            scan = json.loads(response['choices'][0]['message']['content'])
            save(self.folder / 'scan_raw.json', scan)
            candidates = validate_scan(scan, self.delivery)
            save(self.folder / 'candidates.json', candidates)
            result.update(candidate_count=len(candidates), omitted_risks=scan.get('omitted_risks'))
            for group_index in range(0, len(candidates), 5):
                batch = candidates[group_index:group_index+5]
                query = '\n'.join(c['question'] + ' ' + ' '.join(c['keywords']) for c in batch)
                seen = {}
                for c in batch:
                    q = c['question'] + ' ' + ' '.join(c['keywords'])
                    for e in self.sources.retrieve(q, 3):
                        seen[e['excerpt_id']] = e
                independent = self.interventions.get('independent_decisions', False)
                output_protocol = verification_output_protocol(independent)
                verify_prompt = render_verify_prompt((self.out / 'lite_verify.txt').read_text(), independent)
                messages = [{'role': 'system', 'content': verify_prompt},
                    {'role': 'user', 'content': json.dumps({'candidates': batch, 'evidence': list(seen.values()),
                        'source_index': [{k: v for k, v in d.items() if k != 'text'} | {'characters': len(d['text'])}
                                         for d in self.sources.docs.values()],
                        'web_calls_remaining_for_deck': self.max_web-self.web_count}, ensure_ascii=False)}]
                supplemented = False
                for turn in range(5):
                    reserve = max(0, 2-self.supplement_count) if self.interventions.get('evidence_scheduler') else 0
                    force = turn == (3 if reserve else 4) or turn == 4 or self.tool_count >= self.max_tools-reserve or supplemented
                    messages.append({'role': 'user', 'content': json.dumps({'tool_rounds_left': 0 if force else 4-turn,
                        'tools_left_for_deck': 0 if force else max(0,self.max_tools-reserve-self.tool_count),
                        'web_calls_left_for_deck': 0 if force else max(0,self.max_web-reserve-self.web_count),
                        'required_candidate_ids':[c['id'] for c in batch],
                        'instruction': '现在输出所有候选最终JSON，未解决填unresolved。' if force else '按需查证或输出最终JSON。'}, ensure_ascii=False)})
                    response = self.call(f'verify-{group_index//5+1}', messages, tools=not force, force=force)
                    msg = response['choices'][0]['message']
                    if msg.get('tool_calls'):
                        if force:
                            raise ValueError('tool call after forced final')
                        messages.append(msg)
                        for call in msg['tool_calls']:
                            f = call['function']
                            if len(msg['tool_calls']) > 2 or self.tool_count >= self.max_tools-reserve:
                                output = {'error': 'tool budget exceeded; maximum two per turn; evaluation tool budget exhausted'}
                            else:
                                output = self.tool(f['name'], json.loads(f['arguments']), query)
                            for e in output.get('excerpts', []):
                                seen[e['excerpt_id']] = e
                            messages.append({'role': 'tool', 'tool_call_id': call['id'],
                                             'content': json.dumps(output, ensure_ascii=False)})
                        save(self.folder / 'sources.json', list(self.sources.docs.values()))
                        continue
                    parse_error = None
                    try:
                        obj = json.loads(msg['content'])
                    except json.JSONDecodeError as exc:
                        obj = None
                        parse_error = str(exc)
                        save(self.folder / f'batch-{group_index//5+1}-invalid-json.json',
                             {'content': msg['content'], 'error': parse_error})
                    if parse_error is None and reserve and turn < 4 and not supplemented:
                        targets = supplementation_targets(obj, batch, self.sources.excerpts, set(seen),
                            self.open_attempted, tokenize, min(reserve, self.max_web-self.web_count, self.max_tools-self.tool_count))
                        if targets:
                            evidence = []
                            for target in targets:
                                self.supplement_count += 1
                                extra = self.tool('web_open', {'url': target['url']}, query, scheduled=True)
                                evidence.append(dict(target, result=extra))
                                for e in extra.get('excerpts', []):
                                    seen[e['excerpt_id']] = e
                            save(self.folder / f'batch-{group_index//5+1}-supplement.json',
                                 {'draft': obj, 'actions': evidence})
                            messages.extend([msg, {'role': 'user', 'content': json.dumps({
                                'instruction': '程序在原预算内补齐了以下来源。仅据新增证据更新结论，仍缺证据保留unresolved；现在返回全部候选最终JSON。',
                                'supplement': evidence}, ensure_ascii=False)}])
                            supplemented = True
                            continue
                    save(self.folder / f'batch-{group_index//5+1}-raw.json', obj)
                    try:
                        if parse_error is not None:
                            raise ValueError('invalid final JSON: ' + parse_error)
                        items, audit = self.judge_gate(obj, batch, seen)
                    except ValueError as exc:
                        repair_contract = {
                            'instruction':'上次输出结构错误。所有工具已关闭；严格按output_protocol修复结果结构，保留原候选及其ID，不新增事实或证据；未核实填unresolved，不得返回空清单。',
                            'error':str(exc), 'required_candidate_ids':[c['id'] for c in batch],
                            'output_protocol':output_protocol}
                        if independent:
                            repair_contract['candidate_constraints'] = [
                                {'id': c['id'], 'issue_id_prefix': c['id'] + '.',
                                 'allowed_anchors': list(dict.fromkeys(
                                     b['block_id'] for other in batch
                                     if other.get('document_id') == c.get('document_id')
                                     for b in other['original_blocks']))}
                                for c in batch]
                        repair_messages=messages+[msg,{'role':'user','content':json.dumps(repair_contract,ensure_ascii=False)}]
                        repaired=self.call(f'verify-{group_index//5+1}-repair',repair_messages)
                        obj=json.loads(repaired['choices'][0]['message']['content'])
                        save(self.folder/f'batch-{group_index//5+1}-raw.repair.json',obj)
                        items,audit=self.judge_gate(obj,batch,seen)
                    save(self.folder / f'batch-{group_index//5+1}-gate.json', audit)
                    result['items'].extend(items)
                    save(self.folder / 'partial.json', result)
                    break
                else:
                    raise ValueError('verifier did not finish batch')
            result['status'] = 'complete'
        except Exception as exc:
            result['error'] = str(exc)
        usage = {}
        for p in (self.folder / 'calls').glob('*.json'):
            for k, value in json.loads(p.read_text()).get('response', {}).get('usage', {}).items():
                if isinstance(value, (int, float)):
                    usage[k] = usage.get(k, 0) + value
        result.update(model_calls=self.calls, tool_calls=self.tool_count, web_calls=self.web_count,
                      interventions=self.interventions, scheduled_opens=self.supplement_count,
                      usage=usage, elapsed=time.time()-started,
                      limits=self.delivery['limitations'])
        save(self.folder / 'sources.json', list(self.sources.docs.values()))
        save(self.folder / 'excerpts.json', self.sources.excerpts)
        save(self.folder / 'result.json', result)
        print(json.dumps({k: v for k,v in result.items() if k != 'items'}, ensure_ascii=False), flush=True)
        return result
