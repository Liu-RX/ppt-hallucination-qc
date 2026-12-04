import csv
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))
import run_archive_qc as runner
import export_archive_qc as exporter
from trace_input import WORKSPACE


def record(task):
    source=WORKSPACE+'/slides.json';target=WORKSPACE+'/result.pptx'
    body=json.dumps({'slides':[{'objects':[{'kind':'text','text':'same final claim'}]}]})
    messages=[{'role':'user','content':'Please create a PPT presentation.'},
      {'role':'assistant','content':'','tool_calls':[{'id':'w','function':{'name':'write','arguments':{'path':source,'content':body}}}]},
      {'role':'tool','tool_call_id':'w','content':'Successfully wrote file'},
      {'role':'assistant','content':'','tool_calls':[{'id':'b','function':{'name':'exec','arguments':{'command':f'node /tools/render_ppt.js {source} {target}'}}}]},
      {'role':'tool','tool_call_id':'b','content':'slides=1'},
      {'role':'assistant','content':'MEDIA:'+target}]
    return {'messages':messages,'meta_info':{'unique_info':{'path':task}}}


def config(path):
    obj={'judge':{'base_url':'http://127.0.0.1:1/v1','api_key_env':'TEST_QC_KEY','model':'deepseek-v4-flash-vision-exp','max_tokens':100,'scan_max_tokens':100,'timeout':5,'no_proxy':True},
         'web':{'search':{'url':'http://127.0.0.1:1/search','api_key_env':'TEST_QC_KEY'},'reader':{'url':'http://127.0.0.1:1/read','api_key_env':'TEST_QC_KEY'}},
         'execution':{'workers':2,'process_timeout':10},'lite_budget':{'max_web_calls':0,'max_tool_calls':0},
         'lite_interventions':{'independent_decisions':True,'semantic_review':False,'deduplicate_errors':False}}
    path.write_text(json.dumps(obj));return path


class ArchiveRunnerTests(unittest.TestCase):
    def test_discovery_preserves_batch_layout_and_filters_scope(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'batch';
            for relative in ['PPT-Gen/a.jsonl','PPT-Gen/passed/a.jsonl','PPT-Edit/b.jsonl','x-gen/x_converted_fold_final.jsonl','misc/c.jsonl','mkt2/job.jsonl']:
                path=root/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('{}\n')
            rows=runner.discover([root]);found={r['relative']:r['classification'] for r in rows}
            self.assertEqual(found,{'PPT-Edit/b.jsonl':'edit','PPT-Gen/a.jsonl':'gen','PPT-Gen/passed/a.jsonl':'ignored','misc/c.jsonl':'ambiguous','mkt2/job.jsonl':'edit','x-gen/x_converted_fold_final.jsonl':'fold'})
            plan=runner.make_plan([root])
            self.assertEqual(plan['summary']['gen'],{'files':1,'records':1})
            self.assertEqual(plan['summary']['edit'],{'files':2,'records':None})
            self.assertEqual(plan['summary']['fold'],{'files':1,'records':1})
            self.assertEqual(plan['summary']['ambiguous'],{'files':1,'records':1})

    def test_discovery_ignores_directory_named_jsonl(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'batch';root.mkdir()
            (root/'not-a-file.jsonl').mkdir()
            self.assertEqual(runner.discover([root]),[])

    def test_source_preparation_prioritizes_small_files(self):
        rows=[{'source':'large','records':100},{'source':'tiny-b','records':2},{'source':'tiny-a','records':2},
              {'source':'unknown'}]
        self.assertEqual([row['source'] for row in runner.order_for_preparation(rows)],
                         ['tiny-a','tiny-b','large','unknown'])

    def test_csv_inventory_is_exact_and_includes_fold_and_runs_paths(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);source_root=root/'data';fold=source_root/'converted'/'_runs'/'job_converted_fold_final.jsonl'
            ordinary=source_root/'ppt'/'PPT-Gen'/'ordinary.jsonl';edit=source_root/'ppt'/'PPT-Edit'/'edit.jsonl'
            for path in [fold,ordinary,edit]:path.parent.mkdir(parents=True,exist_ok=True);path.write_text('{}\n')
            inventory=root/'inventory.csv'
            with inventory.open('w',encoding='utf-8-sig',newline='') as stream:
                writer=csv.DictWriter(stream,fieldnames=['轨迹路径','任务类型（生成/编辑）','轨迹数量','归档日期']);writer.writeheader()
                writer.writerow({'轨迹路径':fold,'任务类型（生成/编辑）':'生成','轨迹数量':'1','归档日期':'2026-10-30'})
                writer.writerow({'轨迹路径':ordinary,'任务类型（生成/编辑）':'生成','轨迹数量':'1','归档日期':''})
                writer.writerow({'轨迹路径':edit,'任务类型（生成/编辑）':'编辑','轨迹数量':'1','归档日期':''})
            plan=runner.make_plan(source_csv=inventory,source_root=source_root)
            self.assertEqual(plan['input']['mode'],'source_csv');self.assertEqual(plan['summary']['gen'],{'files':2,'records':2})
            self.assertEqual(plan['representations'],{'fold_final':1,'final':1})
            self.assertEqual(plan['inventory_reconciliation'],{'declared_records':2,'actual_records':2,'difference':0,'mismatched_files':0})
            rows={Path(row['source']).name:row for row in plan['files']}
            self.assertEqual(set(rows),{fold.name,ordinary.name})
            self.assertEqual(rows[fold.name]['classification'],'gen')
            self.assertEqual(Path(rows[fold.name]['source_relative']),Path('converted/_runs')/fold.name)

    def test_end_to_end_orchestration_deduplicates_but_restores_rows(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            root=Path(d);batch=root/'batch';source=batch/'PPT-Gen'/'set.jsonl';source.parent.mkdir(parents=True)
            source.write_text('\n'.join(json.dumps(record(task)) for task in ['task-one','task-two'])+'\n')
            cfg=config(root/'config.json');out=root/'out';calls=[]
            def fake_document(doc,document_dir,config_path):
                calls.append(doc['id'])
                decision={**doc['prepared_row'],'review_status':'complete','severity_status':'complete','execution_status':'complete',
                    'model_policies':{'training_default':'pass','strict_any_error':'pass','severe_only':'pass'},
                    'policies':{'training_default':'pass','strict_any_error':'pass','severe_only':'pass'},
                    'final_disposition':'retain','content_coverage':{'status':'complete','ratio':1.0},'review_flags':[]}
                return doc['dedup_key'],decision
            args=SimpleNamespace(batch=[str(batch)],out=str(out),config=str(cfg),workers=256,shard_size=100)
            with patch.object(runner,'service_preflight',return_value={'ok':True}),patch.object(runner,'run_document',side_effect=fake_document):
                runner.execute(args)
                runner.execute(args)
            result=list(runner.read_jsonl(out/'batch'/'results'/'PPT-Gen'/'set.hallucination.jsonl'))
            self.assertEqual(len(calls),1)
            self.assertEqual(len(result),2);self.assertEqual(sum('duplicate_of' in row for row in result),1)
            self.assertTrue(all(row['policies']['severe_only']=='pass' for row in result))
            summary=json.loads((out/'summary.json').read_text());self.assertEqual(summary['counts'],{'pass':2})
            self.assertEqual(summary['disposition_counts'],{'retain':2})
            self.assertEqual(json.loads((out/'batch'/'summary.json').read_text())['counts'],{'retain':2})
            self.assertEqual(len(list(runner.read_jsonl(out/'indexes'/'pass.jsonl'))),2)
            self.assertEqual(len(list(runner.read_jsonl(out/'indexes'/'retain.jsonl'))),2)
            self.assertEqual(json.loads((out/'progress.json').read_text())['phase'],'complete')

    def test_ppts_run_concurrently_with_one_internal_worker(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            root=Path(d);batch=root/'batch';folder=batch/'PPT-Gen';folder.mkdir(parents=True)
            records=[]
            for number in [1,2]:
                item=record('task-'+str(number));item['messages'][1]['tool_calls'][0]['function']['arguments']['content']=json.dumps(
                    {'slides':[{'objects':[{'kind':'text','text':'unique claim '+str(number)}]}]})
                records.append(json.dumps(item))
            (folder/'set.jsonl').write_text('\n'.join(records)+'\n')
            cfg=config(root/'config.json');out=root/'out';barrier=threading.Barrier(2);calls=[]
            def fake_document(doc,document_dir,config_path):
                effective=json.loads(Path(config_path).read_text());calls.append(effective['execution']['workers']);barrier.wait(timeout=2)
                decision={**doc['prepared_row'],'review_status':'complete','severity_status':'complete','execution_status':'complete',
                    'model_policies':{'training_default':'pass','strict_any_error':'pass','severe_only':'pass'},
                    'policies':{'training_default':'pass','strict_any_error':'pass','severe_only':'pass'},
                    'final_disposition':'retain','content_coverage':{'status':'complete','ratio':1.0},'review_flags':[]}
                return doc['dedup_key'],decision
            args=SimpleNamespace(batch=[str(batch)],out=str(out),config=str(cfg),workers=8,shard_size=100)
            with patch.object(runner,'service_preflight',return_value={'ok':True}),patch.object(runner,'run_document',side_effect=fake_document):
                runner.execute(args)
            self.assertEqual(calls,[1,1])
            manifest=json.loads((out/'run-manifest.json').read_text())
            self.assertEqual((manifest['ppt_workers'],manifest['per_ppt_workers']),(8,1))

            args.workers=2
            with patch.object(runner,'service_preflight',return_value={'ok':True}),patch.object(runner,'run_document',side_effect=fake_document):
                runner.execute(args)
            manifest=json.loads((out/'run-manifest.json').read_text())
            self.assertEqual(manifest['ppt_workers'],2);self.assertEqual(len(manifest['run_attempts']),2)

    def test_model_pipeline_starts_while_other_source_files_prepare(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            root=Path(d);batch=root/'batch';folder=batch/'PPT-Gen';folder.mkdir(parents=True)
            for name in ['1-fast','2-slow']:
                item=record('task-'+name);item['messages'][1]['tool_calls'][0]['function']['arguments']['content']=json.dumps(
                    {'slides':[{'objects':[{'kind':'text','text':'claim '+name}]}]})
                (folder/f'{name}.jsonl').write_text(json.dumps(item)+'\n')
            cfg=config(root/'config.json');out=root/'out';model_started=threading.Event();original_prepare=runner.prepare_file
            def gated_prepare(row,batch_root):
                if row['source'].endswith('2-slow.jsonl') and not model_started.wait(timeout=2):
                    raise RuntimeError('model did not start while source preparation was active')
                return original_prepare(row,batch_root)
            def fake_document(doc,document_dir,config_path):
                model_started.set();time.sleep(.05)
                decision={**doc['prepared_row'],'execution_status':'complete','model_policies':{'severe_only':'pass'},
                    'policies':{'severe_only':'pass'},'final_disposition':'retain','review_flags':[],
                    'content_coverage':{'status':'complete','ratio':1.0}}
                return doc['dedup_key'],decision
            args=SimpleNamespace(batch=[str(batch)],out=str(out),config=str(cfg),workers=2,shard_size=100)
            with patch.object(runner,'service_preflight',return_value={'ok':True}), \
                 patch.object(runner,'prepare_file',side_effect=gated_prepare), \
                 patch.object(runner,'run_document',side_effect=fake_document):runner.execute(args)
            self.assertTrue(model_started.is_set())
            progress=json.loads((out/'progress.json').read_text())
            self.assertEqual(progress['source_files_complete'],2)

    def test_incomplete_content_still_runs_severity(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)/'document';review=folder/'content-review';review.mkdir(parents=True)
            content={'documents':[{'document':{'id':'a','delivery_sha256':'x'},'status':'incomplete'}]}
            (review/'report.json').write_text(json.dumps(content))
            doc={'id':'a','delivery':'delivery.json','materials':'materials.json','dedup_key':'key',
                 'prepared_row':{'id':'a','status':'full_review','delivery_sha256':'x'}}
            def fake_command(args,log):
                severity=folder/'severity';severity.mkdir()
                severity.joinpath('report.json').write_text(json.dumps({'source_report_sha256':runner.digest(content),'documents':{
                    'a':{'status':'complete','summary':{'policies':{'training_default':'pass','strict_any_error':'pass','severe_only':'pass'}}}}}))
            with patch.object(runner,'command',side_effect=fake_command) as command:
                _,decision=runner.run_document(doc,folder,Path(d)/'config.json')
            command.assert_called_once();self.assertEqual(decision['execution_status'],'incomplete')
            self.assertEqual(decision['final_disposition'],'unresolved')
            self.assertIn('pipeline_incomplete',decision['review_flags'])

    def test_one_ppt_failure_does_not_abort_other_ppts(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            root=Path(d);batch=root/'batch';folder=batch/'PPT-Gen';folder.mkdir(parents=True)
            for number in [1,2]:
                item=record('task-'+str(number));item['messages'][1]['tool_calls'][0]['function']['arguments']['content']=json.dumps(
                    {'slides':[{'objects':[{'kind':'text','text':'claim '+str(number)}]}]})
                (folder/f'{number}.jsonl').write_text(json.dumps(item)+'\n')
            cfg=config(root/'config.json');out=root/'out';calls=0
            def fake_document(doc,document_dir,config_path):
                nonlocal calls;calls+=1
                if calls==1:raise RuntimeError('gateway timeout')
                decision={**doc['prepared_row'],'execution_status':'complete','model_policies':{'severe_only':'pass'},
                          'policies':{'severe_only':'pass'},'final_disposition':'retain','review_flags':[],'content_coverage':{'status':'complete','ratio':1.0}}
                return doc['dedup_key'],decision
            args=SimpleNamespace(batch=[str(batch)],out=str(out),config=str(cfg),workers=2,shard_size=100)
            with patch.object(runner,'service_preflight',return_value={'ok':True}),patch.object(runner,'run_document',side_effect=fake_document):runner.execute(args)
            summary=json.loads((out/'summary.json').read_text())
            self.assertEqual(summary['disposition_counts'],{'unresolved':1,'retain':1})
            self.assertEqual(summary['review_flag_counts']['pipeline_failed'],1)

    def test_export_partitions_raw_lines_and_preserves_source_layout(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);source=root/'data'/'ppt'/'set.jsonl';source.parent.mkdir(parents=True)
            raw=[b'{"id": 1}\n',b'{"id":2}\n',b'{"id": 3}\n',b'{"id":4}']
            source.write_bytes(b''.join(raw));stat=source.stat();run=root/'run'
            result=run/'ppt'/'results'/'set.hallucination.jsonl';result.parent.mkdir(parents=True)
            dispositions=['retain','exclude','unresolved','not_applicable']
            result.write_text('\n'.join(json.dumps({'source':str(source.resolve()),'source_relative':'ppt/set.jsonl',
                'line':line,'final_disposition':category}) for line,category in enumerate(dispositions,1))+'\n')
            manifest={'plan':{'files':[{'source':str(source.resolve()),'source_relative':'ppt/set.jsonl','classification':'gen',
                'bytes':stat.st_size,'mtime_ns':stat.st_mtime_ns}]}}
            (run/'run-manifest.json').write_text(json.dumps(manifest))
            output=root/'filtered';summary=exporter.export_run(run,output)
            self.assertEqual(summary['counts'],dict(zip(dispositions,[1]*4)))
            for category,expected in zip(dispositions,raw):
                self.assertEqual((output/category/'ppt'/'set.jsonl').read_bytes(),expected)
            self.assertTrue((root/'reports'/'per_source_file.csv').is_file())
            self.assertEqual(json.loads((root/'reports'/'final_summary.json').read_text())['records'],4)


if __name__=='__main__':unittest.main()
