#!/usr/bin/env python3
"""Run trace-only hallucination QC while preserving batch and source-file layout."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import csv
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid

HERE = Path(__file__).resolve().parent
from deepseek_adapter import complete
from review_lite import code_signature, digest, load_config, save
from service_tools import WebServices
from trace_input import REVIEWABLE, VERSION as TRACE_VERSION, merge_results, prepare_manifest

SKIP_PARTS = {'_runs', '_work', 'results', 'reports', 'indexes', 'passed', 'failed', '__pycache__'}
GEN = re.compile(r'(?:^|[-_])gen(?:eration)?(?:[-_]|$)', re.I)
EDIT = re.compile(r'(?:^|[-_])edit(?:[-_]|$)', re.I)
SPECIAL = (
    (re.compile(r'(?:^|[/_\-])mkt[23](?:[/_\-]|$)', re.I), 'edit'),
    (re.compile(r'8k_self_glm_256k_1162_rerun', re.I), 'gen'),
    (re.compile(r'2610230938-1022_1157_full_data3_1105', re.I), 'gen'),
    (re.compile(r'(?:^|/)full_(?:2351|1852)_', re.I), 'gen'),
    (re.compile(r'openclaw_trajs_ppt_202610241420', re.I), 'gen'),
    (re.compile(r'pub-direct-', re.I), 'gen'),
    (re.compile(r'pub-edit-|tech_edit_', re.I), 'edit'),
)
PRICE = {'deepseek-v4-flash-vision-exp': (0.4, 1.6), 'deepseek-v4.1-flash-1017': (0.4, 1.6)}


def atomic_jsonl(path, rows):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('w', encoding='utf-8') as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        temporary.replace(path)
    finally:
        if temporary.exists(): temporary.unlink()


def read_jsonl(path):
    with Path(path).open(encoding='utf-8-sig') as stream:
        for line in stream:
            if line.strip(): yield json.loads(line)


def classify(path, batch):
    relative = path.relative_to(batch)
    lowered = '/'.join(relative.parts).lower()
    if any(part.lower() in SKIP_PARTS or part.startswith('.') for part in relative.parts): return 'ignored'
    if path.name.endswith('_converted_fold_final.jsonl') or re.search(r'(?:^|[-_])fold(?:[-_]|$)', path.stem, re.I): return 'fold'
    is_gen = any(part.lower() == 'ppt-gen' for part in relative.parts) or bool(GEN.search(lowered))
    is_edit = any(part.lower() == 'ppt-edit' for part in relative.parts) or bool(EDIT.search(lowered))
    if is_gen and not is_edit: return 'gen'
    if is_edit and not is_gen: return 'edit'
    if not is_gen and not is_edit:
        for pattern,category in SPECIAL:
            if pattern.search(lowered):return category
    return 'ambiguous'


def discover(batches, output=None):
    rows=[]; seen_names=set(); output = Path(output).resolve() if output else None
    for value in batches:
        batch=Path(value).resolve()
        if not batch.is_dir(): raise ValueError('batch directory does not exist: '+str(batch))
        name=batch.name
        if name in seen_names: raise ValueError('duplicate batch basename: '+name)
        seen_names.add(name)
        for path in sorted(batch.rglob('*.jsonl')):
            if not path.is_file(): continue
            resolved=path.resolve()
            if output and (resolved == output or output in resolved.parents): continue
            stat=path.stat();rows.append({'batch':name,'batch_root':str(batch),'source':str(resolved),
                'relative':str(path.relative_to(batch)),'classification':classify(path,batch),
                'bytes':stat.st_size,'mtime_ns':stat.st_mtime_ns})
    return rows


def discover_csv(source_csv, source_root=None):
    source_csv=Path(source_csv).resolve()
    if not source_csv.is_file():raise ValueError('source CSV does not exist: '+str(source_csv))
    with source_csv.open(encoding='utf-8-sig',newline='') as stream:
        records=list(csv.DictReader(stream))
    required={'轨迹路径','任务类型（生成/编辑）','轨迹数量','归档日期'}
    missing=required-set(records[0] if records else [])
    if missing:raise ValueError('source CSV is missing columns: '+', '.join(sorted(missing)))
    selected=[row for row in records if row['任务类型（生成/编辑）'].strip()=='生成']
    if not selected:raise ValueError('source CSV contains no generation records')
    paths=[Path(row['轨迹路径']).resolve() for row in selected]
    if len(paths)!=len(set(paths)):raise ValueError('source CSV contains duplicate generation paths')
    if source_root:
        root=Path(source_root).resolve()
    else:
        root=Path(os.path.commonpath([str(path.parent) for path in paths])).resolve()
    if not root.is_dir():raise ValueError('source root does not exist: '+str(root))
    rows=[]
    for record,path in zip(selected,paths):
        if not path.is_file():raise ValueError('source file does not exist: '+str(path))
        if path.suffix.lower()!='.jsonl':raise ValueError('source file is not JSONL: '+str(path))
        try:source_relative=path.relative_to(root)
        except ValueError:raise ValueError(f'source file is outside source root {root}: {path}')
        if len(source_relative.parts)>1:
            batch=source_relative.parts[0];relative=Path(*source_relative.parts[1:])
        else:
            batch='sources';relative=source_relative
        try:declared_records=int(record['轨迹数量'])
        except ValueError:raise ValueError('invalid trajectory count for '+str(path))
        stat=path.stat();rows.append({'batch':batch,'batch_root':str(root),'source':str(path),
            'source_relative':str(source_relative),'relative':str(relative),'classification':'gen',
            'representation':'fold_final' if path.name.endswith('_converted_fold_final.jsonl') else 'final',
            'declared_records':declared_records,'archive_date':record['归档日期'].strip(),
            'bytes':stat.st_size,'mtime_ns':stat.st_mtime_ns})
    return rows,root


def line_count(path):
    count=0;last=b''
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):
            count+=block.count(b'\n');last=block[-1:]
    return count+int(bool(last and last!=b'\n'))


def make_plan(batches=None, output=None, source_csv=None, source_root=None):
    if bool(batches)==bool(source_csv):raise ValueError('provide exactly one of batches or source CSV')
    if source_csv:
        rows,root=discover_csv(source_csv,source_root)
        input_spec={'mode':'source_csv','source_csv':str(Path(source_csv).resolve()),'source_root':str(root)}
        batch_values=[]
    else:
        rows=discover(batches,output);input_spec={'mode':'batches'}
        batch_values=[str(Path(b).resolve()) for b in batches]
        for row in rows:row.setdefault('source_relative',str(Path(row['batch'])/row['relative']))
    targets=[r for r in rows if r['classification'] in {'gen','fold','ambiguous'}]
    with ThreadPoolExecutor(max_workers=min(8,max(1,len(targets)))) as pool:
        counts=list(pool.map(lambda r:line_count(r['source']),targets))
    for row,count in zip(targets,counts):row['records']=count
    summary={}
    for kind in ['gen','edit','fold','ambiguous','ignored']:
        matches=[r for r in rows if r['classification']==kind]
        summary[kind]={'files':len(matches),'records':sum(r['records'] for r in matches) if matches and all('records' in r for r in matches) else None}
    representations={}
    for row in rows:
        kind=row.get('representation')
        if kind:representations[kind]=representations.get(kind,0)+1
    reconciliation={}
    if source_csv:
        declared=sum(row['declared_records'] for row in rows);actual=sum(row['records'] for row in rows)
        mismatches=[row for row in rows if row['declared_records']!=row['records']]
        reconciliation={'declared_records':declared,'actual_records':actual,'difference':actual-declared,
                        'mismatched_files':len(mismatches)}
    return {'version':2,'created_at':time.strftime('%Y-%m-%dT%H:%M:%S%z'),'input':input_spec,
            'batches':batch_values,'summary':summary,'representations':representations,
            'inventory_reconciliation':reconciliation,'files':rows}


def file_identity(row):
    return digest([row['source'],row['bytes'],row['mtime_ns'],TRACE_VERSION,digest(code_signature())])


def order_for_preparation(rows):
    return sorted(rows,key=lambda row:(row.get('records',float('inf')),row['source']))


def prepare_file(row, batch_root):
    key=digest(row['relative'])[:16];root=Path(batch_root)/'_work'/'files'/key
    prepared=root/'prepared';identity=file_identity(row)
    state=root/'state.json'
    if prepared.exists():
        metadata=prepared/'archive-source.json'
        current=json.loads(state.read_text()) if state.exists() else json.loads(metadata.read_text()) if metadata.exists() else {}
        if current.get('identity')!=identity: raise ValueError('prepared source changed: '+row['source'])
        if not state.exists():save(state,current)
        return prepared,json.loads((prepared/'preparation_report.json').read_text())
    if root.exists() and any(root.iterdir()): raise ValueError('incomplete preparation requires a new output root: '+str(root))
    root.mkdir(parents=True,exist_ok=True);temporary=root/('prepared.tmp.'+uuid.uuid4().hex)
    report=prepare_manifest([row['source']],temporary)
    metadata={'status':'complete','identity':identity,'source':row['source'],'relative':row['relative']}
    save(temporary/'archive-source.json',metadata)
    temporary.replace(prepared)
    save(state,metadata)
    return prepared,report


class Decisions:
    def __init__(self,path):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(str(self.path))
        self.db.execute('create table if not exists decisions (key text primary key, canonical text not null, decision text)')
        self.db.commit()
    def register(self,key,canonical):
        row=self.db.execute('select canonical,decision from decisions where key=?',(key,)).fetchone()
        if row:return row[0],json.loads(row[1]) if row[1] else None,False
        self.db.execute('insert into decisions(key,canonical,decision) values(?,?,null)',(key,json.dumps(canonical,ensure_ascii=False)))
        self.db.commit();return json.dumps(canonical,ensure_ascii=False),None,True
    def put(self,key,decision):
        self.db.execute('update decisions set decision=? where key=?',(json.dumps(decision,ensure_ascii=False),key));self.db.commit()
    def get(self,key):
        row=self.db.execute('select canonical,decision from decisions where key=?',(key,)).fetchone()
        return (json.loads(row[0]),json.loads(row[1]) if row and row[1] else None) if row else (None,None)
    def close(self):self.db.close()


def prepared_documents(prepared,report,batch,row,index):
    manifest=json.loads((prepared/'manifest.json').read_text())
    specs={d['id']:d for d in manifest['documents']};unique=[];mapping={}
    for item in report['documents']:
        if item.get('status') not in REVIEWABLE or item['id'] not in specs:continue
        spec=specs[item['id']];delivery=(prepared/spec['delivery']).resolve();materials=(prepared/spec['materials']).resolve()
        delivery_data=json.loads(delivery.read_text());material_data=json.loads(materials.read_text())
        key=digest({'slides':delivery_data['slides'],'materials':material_data,'limitations':delivery_data.get('limitations',[]),
                    'preparation_status':item.get('status'),'source_grade':item.get('source_grade')})
        canonical={'batch':batch,'source':row.get('source_relative',row['relative']),'line':item.get('line'),'id':item['id']}
        stored,decision,created=index.register(key,canonical);stored=json.loads(stored)
        mapping[item['id']]={'key':key,'canonical':stored,'duplicate':stored!=canonical}
        retryable=decision and decision.get('execution_status') in {'failed','incomplete'}
        if created or (stored==canonical and (decision is None or retryable)):
            unique.append({'id':item['id'],'delivery':str(delivery),'materials':str(materials),'prepared_row':item,'dedup_key':key})
    return unique,mapping


def clear_stale_lock(folder):
    lock=Path(folder)/'.lock'
    if not lock.exists():return
    try:pid=int(lock.read_text());os.kill(pid,0)
    except (ValueError,ProcessLookupError):lock.unlink()
    except PermissionError:raise ValueError('active or inaccessible run lock: '+str(lock))
    else:raise ValueError('run is already active: '+str(lock))


def command(args,log):
    Path(log).parent.mkdir(parents=True,exist_ok=True)
    with Path(log).open('a',encoding='utf-8') as stream:
        completed=subprocess.run(args,stdout=stream,stderr=subprocess.STDOUT,text=True)
    if completed.returncode:raise RuntimeError('stage failed; see '+str(log))


def run_document(document,document_dir,config_path):
    """Run one PPT end to end. Concurrency is owned only by the archive runner."""
    document_dir=Path(document_dir);document_dir.mkdir(parents=True,exist_ok=True)
    manifest=document_dir/'manifest.json'
    if not manifest.exists():save(manifest,{'documents':[{k:document[k] for k in ['id','delivery','materials']}]})
    review=document_dir/'content-review';clear_stale_lock(review)
    if not (review/'report.json').exists():
        args=[sys.executable,str(HERE/'review_lite.py'),'--config',str(config_path),'--manifest',str(manifest),'--out',str(review)]
        if review.exists():args.append('--resume')
        command(args,document_dir/'content.log')
    content=json.loads((review/'report.json').read_text())
    # Partial upstream completion is still useful: severity checks every error
    # that was actually verified, and merge_results reports execution coverage.
    severity=document_dir/'severity'
    if not (severity/'report.json').exists():
        command([sys.executable,str(HERE/'review_severity.py'),'--config',str(config_path),'--report',str(review/'report.json'),
                 '--delivery-root',str(review/'documents'),'--out',str(severity),'--workers','1'],document_dir/'severity.log')
    severe=json.loads((severity/'report.json').read_text())
    prepared={'adapter_version':TRACE_VERSION,'documents':[document['prepared_row']]}
    merged=merge_results(prepared,content,severe)
    decision=merged['documents'][0]
    events=[]
    for path in review.glob('documents/**/web/*.event.json'):
        try:events.append(json.loads(path.read_text()))
        except (OSError,json.JSONDecodeError):pass
    errors=sum(bool(e.get('error')) for e in events)
    if len(events)>=10 and errors/len(events)>.2:
        decision['review_flags']=list(dict.fromkeys(decision.get('review_flags',[])+['high_web_error_rate']))
        decision['web_call_summary']={'calls':len(events),'errors':errors,'error_ratio':errors/len(events)}
    save(document_dir/'decisions.json',{'adapter_version':TRACE_VERSION,'documents':[decision]})
    return document['dedup_key'],decision


def pipeline_failure(document,error):
    prepared={'adapter_version':TRACE_VERSION,'documents':[document['prepared_row']]}
    decision=merge_results(prepared,{}, {})['documents'][0]
    decision.update(execution_status='failed',final_disposition='unresolved',reason='pipeline_failed',pipeline_error=str(error))
    decision['review_flags']=list(dict.fromkeys(decision.get('review_flags',[])+['pipeline_failed']))
    return decision


def outcome(row,mapping,index,batch,relative):
    result=dict(row,batch=batch,source_relative=relative)
    if row.get('status') in REVIEWABLE and row['id'] in mapping:
        meta=mapping[row['id']];canonical,decision=index.get(meta['key'])
        if not decision:raise RuntimeError('missing canonical decision for '+row['id'])
        for key in ['review_status','severity_status','execution_status','model_policies','policies','hold_reason',
                    'final_disposition','content_coverage','review_flags','reason','pipeline_error','web_call_summary']:
            if key in decision:result[key]=decision[key]
        if meta['duplicate']:result['duplicate_of']=canonical
    else:
        standardized=merge_results({'adapter_version':TRACE_VERSION,'documents':[row]}, {}, {})['documents'][0]
        for key in ['execution_status','model_policies','policies','final_disposition','content_coverage','review_flags']:
            if key in standardized:result[key]=standardized[key]
    return result


def effective_config(source,workers):
    cfg=load_config(source);cfg=copy.deepcopy(cfg);cfg['execution']['workers']=workers
    return cfg


def service_preflight(cfg,out):
    folder=Path(out)/'preflight';folder.mkdir(parents=True,exist_ok=True)
    response=complete(cfg,[{'role':'system','content':'Return valid JSON.'},{'role':'user','content':'Output JSON {"ok":true}.'}],
                      folder/'model.json',thinking='disabled',reasoning_effort='low')
    model_ok=bool(response.get('choices'))
    if not model_ok:raise RuntimeError('model service preflight returned no choices')
    # A public health-check page is not evidence about every input document.
    # Web failures stay visible here and remain unresolved in per-claim gates;
    # they must not stop checks supported by the supplied task materials.
    web_cfg=copy.deepcopy(cfg['web'])
    web_cfg['reader']['timeout']=min(web_cfg['reader'].get('timeout',90),20)
    web=WebServices(web_cfg,folder/'web',folder/'cache')
    result={'model':True,'search':False,'reader':False,'search_results':0,
            'reader_characters':0,'reader_attempts':[],'web_preflight_advisory':True}
    urls=[]
    try:
        search=json.loads(web.invoke('web_search',{'query':'site:gov.cn 国务院'}))
        urls=list(dict.fromkeys(r.get('url') for r in search.get('results',[])
                               if str(r.get('url','')).startswith(('http://','https://'))))
        result.update(search=True,search_results=len(urls))
    except Exception as exc:
        result['search_error']=type(exc).__name__
    def read_health_page(url):
        try:
            page=web.invoke('web_open',{'url':url})
            if not page.strip():raise ValueError('reader returned empty text')
            return {'url':url,'ok':True,'characters':len(page)}
        except Exception as exc:
            return {'url':url,'ok':False,'error':type(exc).__name__}
    if urls:
        with ThreadPoolExecutor(max_workers=min(3,len(urls))) as pool:
            result['reader_attempts']=list(pool.map(read_health_page,urls[:3]))
        successes=[a for a in result['reader_attempts'] if a['ok']]
        if successes:
            result.update(reader=True,reader_characters=max(a['characters'] for a in successes))
    result['status']='ready' if result['search'] and result['reader'] else 'degraded'
    result['completed_at']=time.strftime('%Y-%m-%dT%H:%M:%S%z')
    save(folder/'result.json',result);return result


def summarize_run(out,cfg):
    out=Path(out);policy_counts={};disposition_counts={};flag_counts={};usage={'prompt_tokens':0,'completion_tokens':0,'total_tokens':0,'requests':0}
    coverage_counts={key:0 for key in ['complete','partial','none','unknown','not_applicable']};recovered_pages=0;page_slots=0
    batch_counts={};buckets={key:[] for key in ['pass','exclude','hold','retain','unresolved','not_applicable','no_content_extracted','pipeline_failed','partial_content_coverage','evidence_insufficient','unknown']}
    for path in out.glob('*/results/**/*.hallucination.jsonl'):
        for row in read_jsonl(path):
            policy=row.get('model_policies',row.get('policies',{})).get('severe_only','no_policy')
            disposition=row.get('final_disposition','unknown')
            policy_counts[policy]=policy_counts.get(policy,0)+1;disposition_counts[disposition]=disposition_counts.get(disposition,0)+1
            batch=row.get('batch',path.parts[-4]);per_batch=batch_counts.setdefault(batch,{})
            per_batch[disposition]=per_batch.get(disposition,0)+1
            item={k:row.get(k) for k in ['batch','source','source_relative','line','id','duplicate_of','reason','final_disposition','content_coverage','review_flags']}
            buckets[policy if policy in buckets else 'unknown'].append(item)
            buckets[disposition if disposition in buckets else 'unknown'].append(item)
            for flag in row.get('review_flags',[]):
                flag_counts[flag]=flag_counts.get(flag,0)+1
                if flag in buckets:buckets[flag].append(item)
            cov=row.get('content_coverage',{});status=cov.get('status','unknown')
            coverage_counts[status if status in coverage_counts else 'unknown']+=1
            if isinstance(cov.get('recovered_pages'),int) and isinstance(cov.get('page_slots'),int):
                recovered_pages+=cov['recovered_pages'];page_slots+=cov['page_slots']
    reports=list(out.glob('*/_work/files/*/documents/*/content-review/report.json'))+list(out.glob('*/_work/files/*/chunks/*/content-review/report.json'))
    for path in reports:
        u=json.loads(path.read_text()).get('usage_all_attempts',{})
        for k in usage:usage[k]+=int(u.get(k,0) or 0)
    reports=list(out.glob('*/_work/files/*/documents/*/severity/report.json'))+list(out.glob('*/_work/files/*/chunks/*/severity/report.json'))
    for path in reports:
        u=json.loads(path.read_text()).get('usage',{})
        for k in usage:usage[k]+=int(u.get(k,0) or 0)
    model=cfg['judge']['model'];prices=PRICE.get(model);cost={}
    if prices:
        base=usage['prompt_tokens']*prices[0]/1e6+usage['completion_tokens']*prices[1]/1e6
        cost={'model':model,'offpeak_cny':base,'peak_cny':base*2}
    result={'counts':policy_counts,'policy_counts':policy_counts,'disposition_counts':disposition_counts,'review_flag_counts':flag_counts,
            'content_coverage':{'documents':coverage_counts,'recovered_pages':recovered_pages,'page_slots':page_slots,
                                'page_weighted_ratio':recovered_pages/page_slots if page_slots else None},
            'usage':usage,'cost_estimate':cost,'updated_at':time.strftime('%Y-%m-%dT%H:%M:%S%z')}
    preflight=out/'preflight/result.json'
    if preflight.exists():result['service_preflight']=json.loads(preflight.read_text())
    for key,rows in buckets.items():atomic_jsonl(out/'indexes'/(key+'.jsonl'),rows)
    for batch,values in batch_counts.items():save(out/batch/'summary.json',{'counts':values,'updated_at':result['updated_at']})
    save(out/'summary.json',result);return result


def execute(args):
    out=Path(args.out).resolve();out.mkdir(parents=True,exist_ok=True)
    if args.workers<1 or args.workers>512:raise ValueError('workers must be between 1 and 512')
    plan=make_plan(getattr(args,'batch',None),out,getattr(args,'source_csv',None),getattr(args,'source_root',None))
    targets=[r for r in plan['files'] if r['classification']=='gen']
    # One global queue of PPT pipelines. Each pipeline has one internal worker,
    # so --workers is also the hard ceiling for simultaneous model requests.
    cfg=effective_config(args.config,1);config_path=out/'effective-config.json'
    stable_plan={k:plan[k] for k in ['input','batches','summary','representations','inventory_reconciliation','files']}
    scheduling={'ppt_workers':args.workers,'per_ppt_workers':1,'source_file_workers':min(8,max(1,len(targets))),
                'source_file_order':'smallest_first'}
    signature=digest({'plan':stable_plan,'code':code_signature(),'config':cfg})
    manifest=out/'run-manifest.json'
    if manifest.exists():
        manifest_data=json.loads(manifest.read_text())
        if manifest_data.get('signature')!=signature:raise ValueError('run inputs or code changed; use a new output directory')
    else:manifest_data={'signature':signature,'plan':plan,'run_attempts':[]}
    manifest_data.update({'workers':args.workers,**scheduling})
    if not config_path.exists():save(config_path,cfg)
    lock=out/'.lock'
    if lock.exists():
        try:pid=int(lock.read_text());os.kill(pid,0)
        except (ValueError,ProcessLookupError):lock.unlink()
        except PermissionError:raise ValueError('archive QC lock is inaccessible: '+str(lock))
        else:raise ValueError('archive QC run is already active: '+str(lock))
    try:fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY);os.write(fd,str(os.getpid()).encode());os.close(fd)
    except FileExistsError:raise ValueError('archive QC run is already active: '+str(lock))
    manifest_data.setdefault('run_attempts',[]).append({'started_at':time.strftime('%Y-%m-%dT%H:%M:%S%z'),'ppt_workers':args.workers})
    save(manifest,manifest_data)
    index=None
    try:
        if not (out/'preflight/result.json').exists():service_preflight(cfg,out)
        ambiguous=[r for r in plan['files'] if r['classification']=='ambiguous']
        atomic_jsonl(out/'indexes'/'ambiguous_files.jsonl',ambiguous)
        index=Decisions(out/'dedup.sqlite');done=0;failed=0;work=[]
        save(out/'progress.json',{'phase':'preparing_and_running','source_files_complete':0,
            'source_files_total':len(targets),'documents_complete':0,'documents_discovered':0,
            'documents_failed':0,**scheduling})
        with ThreadPoolExecutor(max_workers=scheduling['source_file_workers']) as preparation_pool, \
             ThreadPoolExecutor(max_workers=args.workers) as model_pool:
            preparation_order=order_for_preparation(targets)
            preparation_futures={preparation_pool.submit(prepare_file,row,out/row['batch']):row for row in preparation_order}
            futures={};source_files_complete=0
            for preparation_future in as_completed(preparation_futures):
                row=preparation_futures[preparation_future];batch_root=out/row['batch']
                prepared,report=preparation_future.result()
                unique,mapping=prepared_documents(prepared,report,row['batch'],row,index)
                documents_root=batch_root/'_work'/'files'/digest(row['relative'])[:16]/'documents'
                work.append({'row':row,'batch_root':batch_root,'report':report,'mapping':mapping})
                for doc in unique:
                    folder=documents_root/doc['dedup_key'];futures[model_pool.submit(run_document,doc,folder,config_path)]=(doc,folder)
                source_files_complete+=1
                save(out/'progress.json',{'phase':'preparing_and_running','source_files_complete':source_files_complete,
                    'source_files_total':len(targets),'documents_complete':done,'documents_discovered':len(futures),
                    'documents_failed':failed,**scheduling,'current_source':row.get('source_relative',row['relative'])})
            save(out/'progress.json',{'phase':'running','source_files_complete':source_files_complete,
                'source_files_total':len(targets),'documents_complete':0,'documents_total':len(futures),
                'documents_failed':0,**scheduling})
            for future in as_completed(futures):
                doc,folder=futures[future]
                try:key,decision=future.result()
                except Exception as exc:
                    key=doc['dedup_key'];decision=pipeline_failure(doc,exc);failed+=1
                    save(Path(folder)/'decisions.json',{'adapter_version':TRACE_VERSION,'documents':[decision]})
                index.put(key,decision)
                done+=1
                save(out/'progress.json',{'phase':'running','source_files_complete':source_files_complete,
                    'source_files_total':len(targets),'documents_complete':done,'documents_total':len(futures),
                    'documents_failed':failed,**scheduling,'current':doc['prepared_row'].get('id')})
        for item in work:
            row=item['row'];report=item['report'];mapping=item['mapping'];batch_root=item['batch_root']
            results=[outcome(document,mapping,index,row['batch'],row.get('source_relative',row['relative'])) for document in report['documents']]
            target=batch_root/'results'/Path(row['relative']).parent/(Path(row['relative']).stem+'.hallucination.jsonl')
            atomic_jsonl(target,results)
        summary=summarize_run(out,cfg);save(out/'progress.json',{'phase':'complete',
            'source_files_complete':source_files_complete,'source_files_total':len(targets),
            'documents_complete':done,'documents_total':len(futures),'documents_failed':failed,
            **scheduling,'summary':summary})
    finally:
        if index:index.close()
        if lock.exists():lock.unlink()
    print(json.dumps(summary,ensure_ascii=False))


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    for name in ['plan','run']:
        p=sub.add_parser(name);inputs=p.add_mutually_exclusive_group(required=True)
        inputs.add_argument('--batch',action='append');inputs.add_argument('--source-csv')
        p.add_argument('--source-root');p.add_argument('--out',required=True)
        if name=='run':
            p.add_argument('--config',required=True);p.add_argument('--workers',type=int,default=512,choices=range(1,513));p.add_argument('--shard-size',type=int,default=100)
    status=sub.add_parser('status');status.add_argument('--out',required=True)
    args=parser.parse_args()
    if args.command=='plan':
        result=make_plan(args.batch,args.out,args.source_csv,args.source_root);plan_out=Path(args.out);plan_out.mkdir(parents=True,exist_ok=True)
        save(plan_out/'plan.json',result)
        if args.source_csv:
            atomic_jsonl(plan_out/'source_manifest.jsonl',result['files'])
            save(plan_out/'inventory_summary.json',{'summary':result['summary'],'representations':result['representations'],
                'inventory_reconciliation':result['inventory_reconciliation'],'created_at':result['created_at']})
            save(plan_out/'version.json',{'trace_adapter_version':TRACE_VERSION,'code_signature':code_signature(),
                'created_at':result['created_at']})
        print(json.dumps(result['summary'],ensure_ascii=False))
    elif args.command=='status':
        out=Path(args.out);path=out/'progress.json';print(path.read_text() if path.exists() else json.dumps({'phase':'not_started'}))
    else:execute(args)


if __name__=='__main__':main()
