"""Optional, read-only postprocessor for a completed review_lite report."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import sys
import time

from review_lite import launch, save, load_config, digest, sha, cached, cost, code_signature
from severity_review import make_payload, PROMPT, VERSION


def run_batch(report, delivery_root, config, out, workers=32):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    results = {}; started = time.time()
    signature = digest(code_signature())
    def run(d):
        doc_id = d['document']['id']
        if Path(doc_id).name != doc_id or doc_id in {'.','..'}: raise ValueError('unsafe document ID')
        root = Path(delivery_root)/doc_id
        delivery = json.loads((root/'delivery.json').read_text())
        payload = make_payload(d, delivery)
        spec = {'stage':'severity','config':config,'delivery':str(root/'delivery.json'), 'materials':str(root/'materials.json'), 'severity_payload':payload, 'code_signature':signature}
        folder = out/'documents'/doc_id/digest(spec)[:16]
        return cached(folder) or launch(spec,folder,config.get('execution',{}).get('process_timeout',3600))
    with ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(run,d):d['document']['id'] for d in report['documents']}
        for f in as_completed(futures):
            doc_id=futures[f]
            try: results[doc_id]=f.result()
            except Exception as exc: results[doc_id]={'status':'failed','error':str(exc),'summary':{'policies':{p:'hold' for p in ['training_default','strict_any_error','severe_only']}}}
            save(out/'progress.json',results)
    policy_counts = {p:{v:sum(r['summary']['policies'][p]==v for r in results.values()) for v in ['pass','exclude','hold']} for p in ['training_default','strict_any_error','severe_only']}
    usage=cost(out);cached_tokens=0
    for p in out.glob('**/calls/*.json'):
        u=json.loads(p.read_text()).get('response',{}).get('usage',{})
        cached_tokens += u.get('prompt_cache_hit_tokens', u.get('prompt_tokens_details',{}).get('cached_tokens',0))
    usage['cached_tokens']=cached_tokens
    usage['official_offpeak_cny_estimate']=(usage['prompt_tokens']-cached_tokens+cached_tokens*.02+usage['completion_tokens']*4)/1e6
    obj={'version':VERSION,'source_report_sha256':digest(report),'prompt_sha256':digest(PROMPT),'code_signature':signature,'workers':workers,'elapsed_seconds':time.time()-started,'documents':results,'policy_counts':policy_counts,'usage':usage,'limitations':'固定已扫描疑点与已有证据；无新搜索；页角色与影响仍为模型判断；非真实幻觉率；不检查训练轨迹本身。费用沿用官方价格情景，未知usage另列。'}
    save(out/'report.json',obj)
    lines=['# 内容训练准入：严重程度评估','',obj['limitations'],'','|策略|可纳入|剔除|待核|','|---|---:|---:|---:|']
    for p,c in policy_counts.items():lines.append(f"|{p}|{c['pass']}|{c['exclude']}|{c['hold']}|")
    lines+=['','默认剔除实质和严重错误；严格策略剔除任意已支持错误；宽松策略只剔除严重错误。相应等级的证据不确定项或核验未完成进入待核。','', '|文稿|默认|轻微/实质/严重|实质影响页|不确定项|','|---|---|---|---|---:|']
    for key,r in results.items():
        s=r['summary'];c=s.get('supported_group_counts',{})
        lines.append(f"|{key}|{s['policies']['training_default']}|{c.get('minor','?')}/{c.get('material','?')}/{c.get('severe','?')}|{len(s.get('affected_content_pages',[]))}/{s.get('content_pages','?')}|{s.get('uncertain_groups','?')}|")
    for key,r in results.items():
        lines+=['',f'## {key}','']
        for a in r.get('assessments',[]):lines.append(f"- {a['id']} ({', '.join(a['issue_ids'])})：{a['evidence_state']} / {a['severity']}；{a['counterfactual']}；锚点 {', '.join(a['impact_anchors'])}")
        impact=r.get('document_impact')
        if impact:lines.append(f"- 文档联合影响：{impact['decision']}；{impact['reason']}；问题组 {', '.join(impact['group_ids']) or '无'}")
        if r.get('error'):lines.append(r['error'])
    (out/'report.md').write_text('\n'.join(lines)+'\n')
    return obj


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--report',required=True);p.add_argument('--delivery-root',required=True);p.add_argument('--config',required=True);p.add_argument('--out',required=True);p.add_argument('--workers',type=int,default=32,choices=range(1,513))
    a=p.parse_args(); cfg=load_config(a.config)
    result=run_batch(json.loads(Path(a.report).read_text()),a.delivery_root,cfg,a.out,a.workers)
    print(json.dumps({'policy_counts':result['policy_counts'],'usage':result['usage']},ensure_ascii=False))
