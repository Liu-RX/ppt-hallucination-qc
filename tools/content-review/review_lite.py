"""General PPT content audit with candidate-isolated subprocesses and resumable artifacts."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import uuid

HERE = Path(__file__).resolve().parent
from lite_engine import extract
from lite_numbers import parameter_mismatches


def save(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        tmp.replace(path)
    finally:
        if tmp.exists(): tmp.unlink()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def load_config(path, check_secrets=True):
    cfg = json.loads(Path(path).read_text())
    # Secrets must remain in the environment, never in persisted specs/manifests.
    def check(value):
        if isinstance(value, dict):
            for key, v in value.items():
                if key.lower() in {'api_key', 'key', 'token', 'authorization', 'password'}:
                    raise ValueError('use api_key_env rather than literal credentials')
                check(v)
        elif isinstance(value, list):
            for v in value: check(v)
    check(cfg)
    from urllib.parse import urlsplit
    services = [dict(cfg['judge'], url=cfg['judge']['base_url']), cfg['web']['search'], cfg['web']['reader']]
    for s in services:
        u = urlsplit(s['url'])
        if u.scheme not in {'https', 'http'} or not u.hostname or u.username or u.password or u.query:
            raise ValueError('service URLs must be http(s), without credentials or query parameters')
        if check_secrets and (not s.get('api_key_env') or not os.environ.get(s['api_key_env'])):
            raise ValueError('missing credential environment variable: ' + s.get('api_key_env', '(unset)'))
    if not cfg['judge'].get('model'): raise ValueError('model is required')
    for key in ['max_tokens', 'scan_max_tokens', 'timeout']:
        if not isinstance(cfg['judge'].get(key), int) or cfg['judge'][key] <= 0: raise ValueError('positive judge.'+key+' required')
    execution = cfg.setdefault('execution', {})
    execution.setdefault('workers', 4); execution.setdefault('process_timeout', 3600)
    if not 1 <= execution['workers'] <= 512 or execution['process_timeout'] <= 0: raise ValueError('invalid execution budget')
    budget = cfg.setdefault('lite_budget', {'max_web_calls': 4, 'max_tool_calls': 6})
    if not 0 <= budget['max_web_calls'] <= budget['max_tool_calls'] <= 14: raise ValueError('invalid tool budget')
    policy = cfg.setdefault('lite_interventions', {})
    policy.setdefault('independent_decisions', True); policy.setdefault('verify_effort', 'high')
    policy.setdefault('retry_verify_length', False)
    policy.setdefault('semantic_review', False)
    if policy.get('semantic_review') and not policy['independent_decisions']:
        raise ValueError('semantic review requires independent decisions')
    if not isinstance(policy.get('semantic_review_max_tokens', 8192), int) or policy.get('semantic_review_max_tokens', 8192) <= 0:
        raise ValueError('positive semantic_review_max_tokens required')
    if policy.get('semantic_review_context', 'neighbors') not in {'neighbors', 'page'}:
        raise ValueError('invalid semantic_review_context')
    if not isinstance(policy.get('semantic_review_length_retry_tokens', 0), int) or not 0 <= policy.get('semantic_review_length_retry_tokens', 0) <= 32768:
        raise ValueError('invalid semantic_review_length_retry_tokens')
    if policy.get('evidence_scheduler') or policy.get('field_repair'):
        raise ValueError('unvalidated interventions are not enabled in this release')
    return cfg


def code_signature():
    paths = sorted(HERE.glob('*.py'))
    paths += sorted((HERE/'prompts').glob('*.txt'))
    paths += [HERE.parents[1]/'lib'/'judge.py', HERE.parents[1]/'lib'/'trace_memory.py']
    return {str(p.relative_to(HERE.parents[1])): sha(p) for p in paths}


def documents(args):
    docs = []
    def auto_id(ppt):
        stem = re.sub(r'[^\w.-]+', '_', ppt.stem).strip('._')[:80] or 'deck'
        return stem + '-' + digest(str(ppt))[:8]
    if args.manifest:
        path = Path(args.manifest).resolve()
        for row in json.loads(path.read_text())['documents']:
            inputs = [key for key in ['ppt', 'delivery'] if row.get(key)]
            if len(inputs) != 1: raise ValueError('each manifest document requires exactly one of ppt or delivery')
            kind = inputs[0]
            source = (path.parent / row[kind]).resolve()
            material = (path.parent / row['materials']).resolve() if row.get('materials') else None
            docs.append({'id': row['id'], kind: str(source), 'materials': str(material) if material else None})
    for value in args.ppt or []:
        ppt = Path(value).resolve()
        docs.append({'id': auto_id(ppt), 'ppt': str(ppt), 'materials': None})
    for value in args.input_dir or []:
        for ppt in sorted(Path(value).resolve().rglob('*.pptx')):
            docs.append({'id': auto_id(ppt), 'ppt': str(ppt), 'materials': None})
    if not docs: raise ValueError('supply --ppt, --input-dir, or --manifest')
    for doc in docs:
        if not re.fullmatch(r'[\w.-]+', doc['id']) or doc['id'] in {'.','..'}: raise ValueError('unsafe document ID')
        kind = 'delivery' if 'delivery' in doc else 'ppt'
        try:
            doc[kind+'_sha256'] = sha(doc[kind])
            if kind == 'delivery':
                from trace_input import validate_delivery
                validate_delivery(json.loads(Path(doc['delivery']).read_text(encoding='utf-8-sig')))
            doc['materials_sha256'] = sha(doc['materials']) if doc['materials'] else None
        except (OSError, ValueError) as exc:
            doc['input_error'] = str(exc)
            doc.setdefault(kind+'_sha256', None)
            doc.setdefault('materials_sha256', None)
    if len({d['id'] for d in docs}) != len(docs): raise ValueError('duplicate document IDs')
    return docs


def launch(spec, root, timeout):
    """Never reuse a process. A killed/crashed worker cannot poison other evaluations."""
    root = Path(root); root.mkdir(parents=True, exist_ok=True)
    attempt = root / ('attempt-' + uuid.uuid4().hex)
    attempt.mkdir()
    spec = dict(spec, out=str(attempt))
    inputs = attempt/'inputs'/'evaluation'; inputs.mkdir(parents=True)
    shutil.copyfile(spec['delivery'], inputs/'delivery.json')
    shutil.copyfile(spec['materials'], inputs/'materials.json')
    for name in ['lite_scan.txt', 'lite_verify.txt']: shutil.copyfile(HERE/'prompts'/name, attempt/name)
    save(attempt/'spec.json', spec)
    started = time.time()
    with (attempt/'worker.log').open('w') as log:
        process = subprocess.Popen([sys.executable, str(HERE/'review_worker.py'), str(attempt/'spec.json')],
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
            result = json.loads((attempt/'result.json').read_text()) if code == 0 and (attempt/'result.json').exists() else {'status': 'failed', 'error': 'worker exited without a valid result', 'exit_code': code}
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL); process.wait()
            result = {'status': 'failed', 'error': 'evaluation process timeout'}
        except BaseException:
            if process.poll() is None: os.killpg(process.pid, signal.SIGKILL); process.wait()
            raise
    result.update(attempt=str(attempt), process_id=process.pid, process_elapsed=time.time()-started)
    save(attempt/'result.json', result)
    save(root/'latest.json', {'attempt': str(attempt), 'result_sha256': sha(attempt/'result.json')})
    return result


def cached(root):
    pointer = Path(root)/'latest.json'
    if not pointer.exists(): return None
    ref = json.loads(pointer.read_text()); result = Path(ref['attempt'])/'result.json'
    if not result.exists() or sha(result) != ref['result_sha256']: raise ValueError('cached result hash mismatch')
    obj = json.loads(result.read_text())
    return obj if obj['status'] == 'complete' else None


def cost(root):
    result = {'requests': 0, 'unknown_usage_requests': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
    for path in Path(root).glob('**/calls/*.json'):
        result['requests'] += 1
        try: obj = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            result['unknown_usage_requests'] += 1
            continue
        usage = obj.get('response', {}).get('usage') or {}
        if not usage: result['unknown_usage_requests'] += 1
        for k in ['prompt_tokens','completion_tokens','total_tokens']: result[k] += usage.get(k, 0)
    return result


def write_progress(out, docs, states, phase, pending_jobs):
    """Persist a cheap resumable status snapshot without rebuilding the full report."""
    scans = [states[d['id']].get('scan') or {} for d in docs]
    evaluations = [e for d in docs for e in states[d['id']].get('evaluations', {}).values()]
    discovered = sum(len(scan.get('candidates', [])) for scan in scans)
    deduplications = [states[d['id']].get('deduplication') or {} for d in docs]
    save(Path(out) / 'progress.json', {
        'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'phase': phase,
        'pending_jobs': pending_jobs,
        'documents': len(docs),
        'scans': {
            'complete': sum(scan.get('status') == 'complete' for scan in scans),
            'failed': sum(scan.get('status') == 'failed' for scan in scans),
            'pending': sum(not scan.get('status') for scan in scans),
        },
        'candidates': {
            'discovered': discovered,
            'complete': sum(e.get('status') == 'complete' for e in evaluations),
            'failed': sum(e.get('status') == 'failed' for e in evaluations),
            'pending': max(0, discovered - len(evaluations)),
        },
        'deduplications': {
            'complete': sum(d.get('status') == 'complete' for d in deduplications),
            'failed': sum(d.get('status') == 'failed' for d in deduplications),
        },
    })


def render_report(out, docs, states, cfg):
    rows = []
    for doc in docs:
        state = states[doc['id']]
        candidates = state.get('scan', {}).get('candidates', [])
        evaluations = state.get('evaluations', {})
        items = list(state.get('rules', []))
        failed = []
        for c in candidates:
            ev = evaluations.get(c['id'])
            if not ev or ev['status'] != 'complete':
                failed.append({'id': c['id'], 'question': c['question'], 'status': 'failed' if ev else 'pending', 'error': (ev or {}).get('error')})
            else: items += ev.get('items', [])
        flat = [child for item in items for child in item.get('issues', [item])]
        status = 'complete' if state.get('scan', {}).get('status') == 'complete' and not failed else 'incomplete'
        rows.append({'document': doc, 'status': status, 'scan': state.get('scan'), 'items': items,
                     'failed_or_pending': failed, 'counts': {s: sum(i.get('status') == s for i in flat) for s in ['error','unresolved','cleared']},
                     'candidate_count': len(candidates), 'candidate_processes': evaluations,
                     'limitations': state.get('limitations', []), 'usage_all_attempts': cost(Path(out)/'documents'/doc['id'])})
    for row in rows:
        groups = {}
        for parent in row['items']:
            for item in parent.get('issues', [parent]):
                if item.get('status') != 'error': continue
                canonical = item.get('semantic_review', {}).get('canonical_error')
                key = re.sub(r'\s+', '', canonical or json.dumps([item.get('claim_relation'), item.get('source_relation'), item.get('reason') if not item.get('claim_relation') else None], ensure_ascii=False))
                group = groups.setdefault(key, {'canonical_error': canonical or item.get('claim_relation') or item.get('reason'), 'issue_ids': [], 'anchors': []})
                group['issue_ids'].append(item.get('id'))
                group['anchors'] = sorted(set(group['anchors'] + item.get('anchors', [])))
        row['error_groups'] = list(groups.values())
        dedup = states[row['document']['id']].get('deduplication') or {}
        row['deduplication'] = dedup
        if dedup.get('status') == 'complete':
            row['error_groups'] = dedup['error_groups']
        row['deduplicated_error_count'] = len(row['error_groups'])
        total = sum(row['counts'].values())
        row['unresolved_ratio'] = row['counts']['unresolved']/total if total else None
        row['semantic_review_failures'] = sum(e.get('semantic_review', {}).get('status') == 'failed' for e in row['candidate_processes'].values())
    total_issues = sum(sum(r['counts'].values()) for r in rows)
    total_candidates = sum(r['candidate_count'] for r in rows)
    metrics = {
        'deduplicated_error_count': sum(r['deduplicated_error_count'] for r in rows),
        'documents_with_detected_errors': sum(r['deduplicated_error_count'] > 0 for r in rows),
        'documents_total': len(rows),
        'detected_error_document_ratio': sum(r['deduplicated_error_count'] > 0 for r in rows)/len(rows) if rows else None,
        'document_completion_ratio': sum(r['status'] == 'complete' for r in rows)/len(rows) if rows else None,
        'candidate_completion_ratio': sum(e['status'] == 'complete' for r in rows for e in r['candidate_processes'].values())/total_candidates if total_candidates else None,
        'unresolved_issue_ratio': sum(r['counts']['unresolved'] for r in rows)/total_issues if total_issues else None,
        'semantic_review_failures': sum(r['semantic_review_failures'] for r in rows),
        'denominator_policy': '含错PPT比例分母是全部输入PPT；完成率分别按文稿/候选；待核比例分母仅为已产生裁决子问题，未扫描/执行失败另列，不计作正确；语义复核失败降为待核。',
        'deduplication_policy': '文稿内按同一对象/时间/错误事实分组，保留全部原问题ID和锚点，不改变裁决；仅同页或同来源不合并。分组未运行/失败时回退规范化主张完全一致的保守合并，同义措辞可能重复；跨文稿不合并。',
        'deduplication_failures': sum(r['deduplication'].get('status') == 'failed' for r in rows),
        'interpretation': '模型检出的内容错误筛查指标，未经人工确认，不是真实幻觉率；无告警不表示全文正确。'}
    report = {'method': 'lite-isolated-v1', 'documents': rows, 'usage_all_attempts': cost(out),
              'screening_metrics': metrics,
              'policy': '辅助人工复核；无告警不代表全文正确。失败/待核不能计为通过。',
              'budget_per_candidate': cfg['lite_budget'], 'independent_decisions': cfg['lite_interventions']['independent_decisions']}
    save(Path(out)/'report.json', report)
    verdict_labels = {'error': '模型认为有错', 'unresolved': '暂无法判断', 'cleared': '已排除该疑点'}
    run_labels = {'complete': '已全部运行完成', 'incomplete': '尚未全部运行完成',
                  'failed': '核验失败', 'pending': '尚未完成'}
    def percent(x): return f'{x:.1%}' if x is not None else '无可计算分母'
    lines = ['# 内容错误筛查报告', '', report['policy'], '', '图片内文字未覆盖；初筛疑点不等于逐句核验。用量包含所有失败及续跑尝试。', '',
             f"去重错误数（模型检出）：{metrics['deduplicated_error_count']}；含错PPT比例（模型检出）：{metrics['documents_with_detected_errors']}/{metrics['documents_total']}（{percent(metrics['detected_error_document_ratio'])}）。",
             f"文稿运行完成率：{percent(metrics['document_completion_ratio'])}；候选运行完成率：{percent(metrics['candidate_completion_ratio'])}；待核子问题比例：{percent(metrics['unresolved_issue_ratio'])}；语义复核失败候选：{metrics['semantic_review_failures']}。", '',
             metrics['denominator_policy'], '', metrics['deduplication_policy'], '', metrics['interpretation'], '',
             '初筛疑点：扫描时圈出的待检查内容；一个疑点可拆成多个核验问题。', '',
             '模型认为有错：模型给出了具体错误判断，仍需人工复核。暂无法判断：本次未能得出结论，具体原因见各项说明。已排除该疑点：本次怀疑的问题不成立，不代表整段或整份内容全部正确。', '',
             '核验失败或未完成：程序未完成这些疑点的核验，与已经运行但暂无法判断的问题分开统计。', '',
             '| 文稿 | 运行状态 | 初筛疑点数 | 模型认为有错（问题数） | 去重错误数 | 暂无法判断（问题数） | 待核比例 | 已排除疑点（问题数） | 核验失败或未完成（疑点数） |', '|---|---|---:|---:|---:|---:|---:|---:|---:|']
    for row in rows:
        c=row['counts'];lines.append(f"| {row['document']['id']} | {run_labels.get(row['status'], row['status'])} | {row['candidate_count']} | {c['error']} | {row['deduplicated_error_count']} | {c['unresolved']} | {percent(row['unresolved_ratio'])} | {c['cleared']} | {len(row['failed_or_pending'])} |")
    def quote(text): return '\n'.join('> '+line for line in str(text).splitlines())
    for row in rows:
        doc = row['document']
        source = ('轨迹恢复的制作文案：'+doc['delivery']) if 'delivery' in doc else doc['ppt']
        lines += ['', '## '+doc['id'], '', '输入：'+source, '', '扫描未覆盖风险：'+str((row.get('scan') or {}).get('omitted_risks','扫描失败或尚未完成'))]
        if (row.get('scan') or {}).get('error'): lines += ['', '扫描失败：'+str(row['scan']['error'])]
        if row['error_groups']:
            lines += ['', '合并后的错误分组（模型判定，保留全部原问题）：']
            for group in row['error_groups']:
                lines += ['', '- '+str(group['canonical_error'])+'；原问题：'+', '.join(group['issue_ids'])+'；原文位置：'+', '.join(group['anchors'])]
        if row['deduplication'].get('status') == 'failed': lines += ['', '错误分组未完成，已回退保守合并：'+str(row['deduplication'].get('error'))]
        for parent in row['items']:
            for item in parent.get('issues', [parent]):
                lines += ['', f"### {item.get('id', 'rule')} — {verdict_labels.get(item.get('status'), item.get('status'))}", '', quote(item.get('reason', item.get('message','')))]
                for b in item.get('original_blocks', []): lines += ['', f"原文，第 {b.get('page','?')} 页，{b.get('block_id','')}：", quote(b.get('text',''))]
                if item.get('calculation'): lines += ['', '比较／计算：', quote(item['calculation'])]
                for e in item.get('evidence', []): lines += ['', '来源：'+str(e.get('origin',''))+'；片段 '+e.get('excerpt_id',''), quote(e.get('text',''))]
                if item.get('validation_errors'): lines += ['', '校验未通过：'+ '; '.join(item['validation_errors'])]
                if item.get('semantic_review'): lines += ['', '语义复核：'+json.dumps(item['semantic_review'], ensure_ascii=False)]
                if item.get('original_judgment'): lines += ['', '复核前裁决：'+json.dumps(item['original_judgment'], ensure_ascii=False)]
        for failure in row['failed_or_pending']: lines += ['', f"初筛疑点 {failure['id']}：{run_labels.get(failure['status'], failure['status'])}，{failure.get('error') or failure['question']}"]
    lines += ['', '## 用量', '', json.dumps(report['usage_all_attempts'], ensure_ascii=False), '']
    path=Path(out)/'report.md'; tmp=path.with_suffix('.md.tmp'); tmp.write_text('\n'.join(lines)); tmp.replace(path)
    return report


def execute(args):
    cfg=load_config(args.config, check_secrets=not args.preflight); docs=documents(args); out=Path(args.out).resolve()
    signature={'documents': docs, 'config': cfg, 'code': code_signature()}
    identity=digest(signature)
    if args.preflight:
        print(json.dumps({'documents': len(docs), 'fingerprint': identity, 'network_calls': 0, 'credential_check': 'deferred', 'input_errors': {d['id']:d['input_error'] for d in docs if d.get('input_error')}}, ensure_ascii=False)); return
    out.mkdir(parents=True, exist_ok=True)
    lock=out/'.lock'
    fd=os.open(lock, os.O_CREAT|os.O_EXCL|os.O_WRONLY); os.write(fd,str(os.getpid()).encode());os.close(fd)
    try:
        manifest=out/'manifest.json'
        if manifest.exists():
            if not args.resume: raise ValueError('output exists; use --resume for matching inputs/config/code')
            if json.loads(manifest.read_text())['fingerprint'] != identity: raise ValueError('resume input/config/code mismatch; use a new output directory')
        else: save(manifest,dict(signature,fingerprint=identity))
        states={}; scan_jobs=[]
        for doc in docs:
            root=out/'documents'/doc['id'];root.mkdir(parents=True,exist_ok=True)
            states[doc['id']]={'evaluations':{}}
            try:
                if doc.get('input_error'): raise ValueError(doc['input_error'])
                if 'delivery' in doc:
                    from trace_input import validate_delivery
                    if sha(doc['delivery']) != doc['delivery_sha256']: raise ValueError('prepared input changed after fingerprinting')
                    delivery=validate_delivery(json.loads(Path(doc['delivery']).read_text(encoding='utf-8-sig')))
                else:
                    delivery=extract(doc['ppt'])
                save(root/'delivery.json',delivery)
                materials=json.loads(Path(doc['materials']).read_text()) if doc['materials'] else []
                if not isinstance(materials,list) or any(not isinstance(m,dict) or not isinstance(m.get('text'),str) for m in materials): raise ValueError('materials must be a list of source records with text')
                save(root/'materials.json',materials)
                states[doc['id']].update(rules=parameter_mismatches(delivery),limitations=delivery['limitations'])
                spec={'stage':'scan','config':cfg,'delivery':str(root/'delivery.json'),'materials':str(root/'materials.json'),
                      'web_cache':str(out/'web-cache')}
                scan_jobs.append((doc['id'],spec,root/'scan'))
            except Exception as exc: states[doc['id']]['scan']={'status':'failed','error':str(exc)}
        timeout=cfg['execution']['process_timeout']
        def job(spec, root): return cached(root) or launch(spec,root,timeout)
        last_progress = 0.0
        def checkpoint(phase, pending_jobs, force=False):
            nonlocal last_progress
            now = time.monotonic()
            if force or now - last_progress >= 5:
                write_progress(out, docs, states, phase, pending_jobs)
                last_progress = now
        with ThreadPoolExecutor(max_workers=cfg['execution']['workers']) as pool:
            futures={pool.submit(job,s,r):('scan',tid,s,r) for tid,s,r in scan_jobs}
            checkpoint('content_review', len(futures), True)
            while futures:
                # Schedule candidates immediately when their own scan finishes.
                # A slow or failed scan of another document is not a stage barrier.
                future=next(as_completed(futures))
                stage,tid,spec,root=futures.pop(future)
                try: result=future.result()
                except Exception as exc: result={'status':'failed','error':type(exc).__name__}
                if stage=='scan':
                    states[tid]['scan']=result
                    if result.get('status')=='complete':
                        for candidate in result['candidates']:
                            worker=dict(spec,stage='verify',candidate=candidate)
                            # Candidate IDs come from a model: never use them as unchecked paths.
                            dest=root.parent/'evaluations'/digest(candidate['id'])[:16]
                            futures[pool.submit(job,worker,dest)]=('verify',tid,worker,dest)
                else:
                    states[tid]['evaluations'][spec['candidate']['id']]=result
                checkpoint('content_review', len(futures))
        checkpoint('building_report', 0, True)
        report=render_report(out,docs,states,cfg)
        if cfg['lite_interventions'].get('deduplicate_errors', False):
            with ThreadPoolExecutor(max_workers=cfg['execution']['workers']) as pool:
                grouping = {}
                for row in report['documents']:
                    errors = [i for parent in row['items'] for i in parent.get('issues',[parent]) if i.get('status')=='error']
                    if len(errors)<2: continue
                    root=out/'documents'/row['document']['id']
                    spec={'stage':'deduplicate','config':cfg,'delivery':str(root/'delivery.json'),'materials':str(root/'materials.json'),
                          'errors':errors,'web_cache':str(out/'web-cache')}
                    grouping[pool.submit(job,spec,root/'deduplication')]=row['document']['id']
                checkpoint('deduplicating', len(grouping), True)
                for future in as_completed(grouping):
                    try:states[grouping[future]]['deduplication']=future.result()
                    except Exception as exc:states[grouping[future]]['deduplication']={'status':'failed','error':str(exc)}
                    checkpoint('deduplicating', len(grouping)-sum(bool(states[d['id']].get('deduplication')) for d in docs))
            report=render_report(out,docs,states,cfg)
        checkpoint('complete', 0, True)
        print(json.dumps({'report':str(out/'report.md'),'documents':len(docs),'complete':sum(r['status']=='complete' for r in report['documents']),'usage':report['usage_all_attempts']},ensure_ascii=False))
    finally: lock.unlink()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True);parser.add_argument('--out',required=True)
    parser.add_argument('--ppt',action='append');parser.add_argument('--input-dir',action='append');parser.add_argument('--manifest')
    parser.add_argument('--resume',action='store_true');parser.add_argument('--preflight',action='store_true')
    execute(parser.parse_args())
