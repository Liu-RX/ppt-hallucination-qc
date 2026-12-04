"""Opt-in, domain-independent interventions. No evaluation data or case identities."""
import copy
import re
from urllib.parse import urlsplit


OUTPUT_PROTOCOL_MARKER = '{{OUTPUT_PROTOCOL}}'

FLAT_INSTRUCTION = '''输出一个扁平JSON：{"items":[{"id":"C1","status":"error|unresolved|cleared","claim_relation":"原句的完整关系或断言，保留关键条件","source_relation":"证据或可复核计算实际表明什么","reason":"具体差异、反证或剩余缺口；简短","evidence_ids":["E1"],"calculation":"内部推导/反例的可复核步骤；无则空字符串"}]}。'''

INDEPENDENT_INSTRUCTION = '''本轮使用独立问题输出协议，以下是唯一的输出格式。
同一候选若包含可以分别真假的主张，分别裁决；每个问题保留完整实体、条件和比较关系，不能把关系拆成孤立数字。原始片段保持不变。
内部矛盾只用相关原文判断，不受同候选外部信息缺证据影响。可同时返回一个error和另一个unresolved。没有证据时不判错，能够同时成立的描述不算矛盾。不要为了填满数组制造问题。
输出JSON：{"items":[{"id":"原候选ID","issues":[{"id":"原候选ID.1","anchors":["原block_id"],"kind":"external|internal|derivation","status":"error|unresolved|cleared","claim_relation":"一个完整关系","source_relation":"来源或计算实际关系","reason":"只说明本问题","evidence_ids":["实际片段ID"],"calculation":"内部比较/计算；没有则空"}]}]}。
每个候选返回1–4个独立问题。必须保留所有原候选ID和顺序，子问题ID唯一；只能引用本批已提供且属于同一document_id的原始块（未给document_id时视为同一份文稿），不能引用未见片段或另一文稿。本轮无法覆盖的其余风险记录在该候选omitted_risks字段。不要重复长篇解释，不得在一个子问题中捆绑互不依赖的裁决。'''


def verification_output_protocol(independent):
    return INDEPENDENT_INSTRUCTION if independent else FLAT_INSTRUCTION


def render_verify_prompt(template, independent):
    if template.count(OUTPUT_PROTOCOL_MARKER) != 1:
        raise ValueError('verification prompt must contain exactly one output protocol marker')
    return template.replace(OUTPUT_PROTOCOL_MARKER, verification_output_protocol(independent))


def gate_independent(obj, candidates, excerpts, visible_ids, base_gate):
    rows = obj.get('items') if isinstance(obj, dict) else None
    if (not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)
            or [r.get('id') for r in rows] != [c['id'] for c in candidates]):
        raise ValueError('independent verifier changed candidate IDs')
    output, audits = [], []
    for row, candidate in zip(rows, candidates):
        issues = row.get('issues')
        if not isinstance(issues, list) or not 1 <= len(issues) <= 4:
            raise ValueError('invalid independent issue list')
        blocks = {b['block_id']: b for c in candidates
                  if c.get('document_id') == candidate.get('document_id')
                  for b in c['original_blocks']}
        children, plans, ids = [], [], set()
        for child in issues:
            if not isinstance(child, dict):
                raise ValueError('invalid independent issue')
            ident = child.get('id')
            anchors = child.get('anchors')
            if (not isinstance(ident, str) or not ident.startswith(candidate['id'] + '.')
                    or ident in ids or child.get('kind') not in {'external', 'internal', 'derivation'}
                    or not isinstance(anchors, list) or not anchors
                    or any(not isinstance(a, str) or a not in blocks for a in anchors)):
                raise ValueError('invalid independent issue identity or anchors')
            ids.add(ident)
            children.append(copy.deepcopy(child))
            plans.append({'id': ident, 'kind': child['kind'],
                          'original_blocks': [blocks[a] for a in dict.fromkeys(anchors)]})
        accepted, audit = base_gate({'items': children}, plans, excerpts, visible_ids)
        statuses = {c['status'] for c in accepted}
        status = 'error' if 'error' in statuses else 'unresolved' if 'unresolved' in statuses else 'cleared'
        output.append({'id': candidate['id'], 'status': status, 'issues': accepted,
                       'original_blocks': candidate['original_blocks'],
                       'omitted_risks': row.get('omitted_risks', '')})
        audits.extend(audit)
    return output, audits


def supplementation_targets(obj, candidates, excerpts, seen, attempted, tokenize, limit=2):
    """Only URLs visible to this verifier; no gold-aware retrieval or domain allowlist."""
    rows = obj.get('items', []) if isinstance(obj, dict) else []
    by_id = {r.get('id'): r for r in rows if isinstance(r, dict)}
    targets, used = [], set(attempted)
    for candidate in sorted(candidates, key=lambda c: c.get('priority') != 'high'):
        if len(targets) >= limit:
            break
        row = by_id.get(candidate['id'], {})
        if candidate['kind'] != 'external' or row.get('status') not in {'error', 'unresolved'}:
            continue
        raw_ids = row.get('evidence_ids', [])
        raw_ids = raw_ids if isinstance(raw_ids, list) else []
        cited = [excerpts[e] for e in seen if e in raw_ids or excerpts[e]['source_id'] in raw_ids]
        if any(e['kind'] != 'discovery' for e in cited):
            continue
        terms = tokenize(candidate['question'] + ' ' + ' '.join(candidate.get('keywords', [])))
        pools = [e['text'] for e in cited if e['kind'] == 'discovery']
        # An empty citation list can still have visible, relevant discovery clues.
        if not pools:
            pools = [excerpts[e]['text'] for e in sorted(seen) if excerpts[e]['kind'] == 'discovery']
        pools += [b['text'] for b in candidate['original_blocks']]
        ranked = []
        for text in pools:
            # A JSON-escaped closing quote must not become part of the URL.
            for match in re.finditer(r'https?://[^\s<>"\]\)\}\\]+', text):
                url = match.group().rstrip('.,;，。；')
                if url in used or not urlsplit(url).hostname:
                    continue
                context = text[max(0, match.start()-240):match.end()+240]
                score = len(terms & tokenize(context))
                if score:
                    ranked.append((score, url))
        if ranked:
            _, url = sorted(ranked, key=lambda x: (-x[0], x[1]))[0]
            targets.append({'candidate_id': candidate['id'], 'url': url})
            used.add(url)
    return targets
