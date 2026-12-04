import concurrent.futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import zipfile
from unittest.mock import patch

HERE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))
import review_lite
from review_lite import launch, load_config, cost, save, write_progress
from service_tools import WebServices


class Handler(BaseHTTPRequestHandler):
    fail=True
    events=[]
    def log_message(self,*args): pass
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        type(self).events.append((self.path,body))
        if self.path=='/serper/search': out={'organic':[{'title':'Primary','link':'https://example.org/a','snippet':'discovery'}]}
        elif self.path=='/jina_reader/read/':
            if body.get('url','').endswith('/error'): time.sleep(.1)
            out={'data':{'content':'a'*25000+'TAIL','title':'Document title','url':'https://example.org/a','httpStatus':403 if body.get('url','').endswith('/error') else 200}}
        else:
            users=[m['content'] for m in body['messages'] if m['role']=='user']
            data=json.loads(users[0])
            if 'slides' in data:
                if 'SLOW_SCAN' in json.dumps(data):
                    time.sleep(1.5);type(self).events.append(('slow_scan_done',{}))
                obj={'pages_read':[1],'candidates':[{'id':cid,'kind':'internal','anchors':['D1.1'],'question':cid,'keywords':[]} for cid in ['C1','C2']],'omitted_risks':'none'}
            else:
                cid=data['candidates'][0]['id']
                if cid=='C2' and type(self).fail:
                    self.send_response(200);self.end_headers();self.wfile.write(b'broken');return
                obj={'items':[{'id':cid,'issues':[{'id':cid+'.1','anchors':['D1.1'],'kind':'internal','status':'cleared','claim_relation':'2+2=4','source_relation':'2+2=4','reason':'consistent','calculation':'2+2=4','evidence_ids':[]}]}]}
            out={'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':json.dumps(obj),'reasoning_content':''}}],'usage':{'prompt_tokens':10,'completion_tokens':10,'total_tokens':20}}
        raw=json.dumps(out).encode();self.send_response(200);self.end_headers()
        try:self.wfile.write(raw)
        except BrokenPipeError:pass


class IsolatedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True);cls.thread.start()
    @classmethod
    def tearDownClass(cls):cls.server.shutdown();cls.server.server_close()
    def config(self):
        base='http://127.0.0.1:'+str(self.server.server_port)
        return {'judge':{'base_url':base,'api_key_env':'TEST_QC_KEY','model':'test','max_tokens':100,'scan_max_tokens':200,'timeout':5},
                'web':{k:{'url':base+u,'api_key_env':'TEST_QC_KEY'} for k,u in [('search','/serper/search'),('reader','/jina_reader/read/')]},
                'execution':{'workers':2,'process_timeout':10},'lite_budget':{'max_web_calls':2,'max_tool_calls':3},'lite_interventions':{'independent_decisions':True}}
    def test_real_process_isolation_resume_and_accounting(self):
        Handler.fail=True;Handler.events=[]
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);ppt=root/'input (draft).pptx'
            with zipfile.ZipFile(ppt,'w') as z:
                z.writestr('ppt/slides/slide1.xml','<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>2+2=4</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
            save(root/'config.json',self.config())
            command=[sys.executable,str(HERE/'review_lite.py'),'--config',str(root/'config.json'),'--ppt',str(ppt),'--out',str(root/'out')]
            env=dict(os.environ,TEST_QC_KEY='fake')
            a=subprocess.run(command,env=env,capture_output=True,text=True);self.assertEqual(a.returncode,0,a.stderr)
            report=json.loads((root/'out/report.json').read_text());doc=report['documents'][0]
            self.assertEqual(doc['status'],'incomplete');self.assertEqual(doc['failed_or_pending'][0]['id'],'C2')
            self.assertEqual(json.loads((root/'out/progress.json').read_text())['phase'],'complete')
            evaluations=doc['candidate_processes'];self.assertNotEqual(evaluations['C1']['process_id'],evaluations['C2']['process_id'])
            old=evaluations['C1']['attempt']; count=len(Handler.events)
            Handler.fail=False
            b=subprocess.run(command+['--resume'],env=env,capture_output=True,text=True);self.assertEqual(b.returncode,0,b.stderr)
            report=json.loads((root/'out/report.json').read_text());doc=report['documents'][0]
            self.assertEqual(doc['status'],'complete');self.assertEqual(doc['candidate_processes']['C1']['attempt'],old)
            self.assertEqual(len(Handler.events),count+1)
            self.assertEqual(report['usage_all_attempts']['requests'],4)
            self.assertEqual(report['usage_all_attempts']['unknown_usage_requests'],1)
            self.assertEqual(report['usage_all_attempts']['total_tokens'],60)
            # Changing inputs invalidates resume before any request.
            save(root/'config.json',dict(self.config(),execution={'workers':1,'process_timeout':10}))
            c=subprocess.run(command+['--resume'],env=env,capture_output=True,text=True);self.assertNotEqual(c.returncode,0)
            self.assertEqual(len(Handler.events),count+1)
    def test_slow_scan_does_not_block_other_document_candidates(self):
        Handler.fail=False;Handler.events=[]
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);paths=[]
            for name in ['FAST','SLOW_SCAN']:
                ppt=root/(name+'.pptx');paths.append(ppt)
                with zipfile.ZipFile(ppt,'w') as z:
                    z.writestr('ppt/slides/slide1.xml','<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>'+name+'</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
            save(root/'config.json',self.config())
            command=[sys.executable,str(HERE/'review_lite.py'),'--config',str(root/'config.json'),'--out',str(root/'out')]
            for ppt in paths: command+=['--ppt',str(ppt)]
            result=subprocess.run(command,env=dict(os.environ,TEST_QC_KEY='fake'),capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            marker=next(i for i,(path,body) in enumerate(Handler.events) if path=='slow_scan_done')
            self.assertTrue(any(path.endswith('completions') and 'candidates' in json.loads(next(m['content'] for m in body['messages'] if m['role']=='user')) for path,body in Handler.events[:marker]))
    def test_missing_document_does_not_abort_valid_document(self):
        Handler.fail=False;Handler.events=[]
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);ppt=root/'valid.pptx'
            with zipfile.ZipFile(ppt,'w') as z:
                z.writestr('ppt/slides/slide1.xml','<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>2+2=4</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
            save(root/'config.json',self.config())
            command=[sys.executable,str(HERE/'review_lite.py'),'--config',str(root/'config.json'),'--out',str(root/'out'),'--ppt',str(ppt),'--ppt',str(root/'missing.pptx')]
            preflight=subprocess.run(command+['--preflight'],env=dict(os.environ,TEST_QC_KEY='fake'),capture_output=True,text=True)
            self.assertEqual(len(json.loads(preflight.stdout)['input_errors']),1);self.assertEqual(Handler.events,[])
            result=subprocess.run(command,env=dict(os.environ,TEST_QC_KEY='fake'),capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            report=json.loads((root/'out/report.json').read_text())
            self.assertEqual([r['status'] for r in report['documents']],['complete','incomplete'])
            self.assertIn('No such file',report['documents'][1]['scan']['error'])
    def test_crash_and_timeout_are_local(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);save(root/'delivery.json',{'slides':[],'blocks':[],'limitations':[]});save(root/'materials.json',[])
            spec={'stage':'verify','config':self.config(),'delivery':str(root/'delivery.json'),'materials':str(root/'materials.json')}
            # Missing candidate causes an actual worker exit, and a very short timeout kills only its process group.
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                a=pool.submit(launch,spec,root/'crash',10);b=pool.submit(launch,spec,root/'timeout',0.001)
                ra,rb=a.result(),b.result()
            self.assertEqual(ra['status'],'failed');self.assertEqual(rb['status'],'failed')
            self.assertEqual(rb['error'],'evaluation process timeout')
            self.assertNotEqual(ra['process_id'],rb['process_id'])
    def test_real_web_protocol_keeps_full_page(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            web=WebServices(self.config()['web'],d)
            search=json.loads(web.invoke('web_search',{'query':'primary'}));self.assertTrue(search['discovery_only'])
            text=web.invoke('web_open',{'url':'https://example.org/a'});self.assertIn('Source title: Document title',text);self.assertTrue(text.endswith('TAIL'))
            self.assertEqual(len(next(Path(d).glob('*.txt')).read_text()),25004)
            self.assertEqual(len(list(Path(d).glob('*.response.json'))),2)
            with self.assertRaises(ValueError):web.invoke('web_open',{'url':'https://example.org/error'})
    def test_shared_page_cache_coalesces_concurrent_reader_requests(self):
        Handler.events=[]
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            root=Path(d);cache=root/'cache';url='https://example.org/a'
            services=[WebServices(self.config()['web'],root/('log-'+str(i)),cache) for i in range(16)]
            with concurrent.futures.ThreadPoolExecutor(16) as pool:
                pages=list(pool.map(lambda web:web.invoke('web_open',{'url':url}),services))
            self.assertTrue(all(page==pages[0] for page in pages))
            self.assertEqual(sum(path=='/jina_reader/read/' for path,_ in Handler.events),1)
            events=[json.loads(next((root/('log-'+str(i))).glob('*.event.json')).read_text()) for i in range(16)]
            self.assertEqual(sum(event['provider_request'] for event in events),1)
            self.assertEqual(sum(event.get('cache_hit',False) for event in events),15)
            self.assertEqual(len(list(cache.glob('*.json'))),1)
            self.assertEqual(list(cache.glob('*.lock')),[])
    def test_failed_page_is_not_cached(self):
        Handler.events=[]
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            root=Path(d);cache=root/'cache'
            web_config=self.config()['web'];web_config['reader']['timeout']=.05
            services=[WebServices(web_config,root/('log-'+str(i)),cache) for i in range(8)]
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                failures=list(pool.map(lambda web:self.assertRaises(ValueError,web.invoke,'web_open',{'url':'https://example.org/error'}),services))
            self.assertEqual(len(failures),8)
            self.assertEqual(sum(path=='/jina_reader/read/' for path,_ in Handler.events),1)
            # A fresh request is not negatively cached and may retry the provider.
            with self.assertRaises(ValueError):
                services[0].invoke('web_open',{'url':'https://example.org/error'})
            self.assertEqual(sum(path=='/jina_reader/read/' for path,_ in Handler.events),2)
            self.assertEqual(list(cache.glob('*.json')),[])
    def test_progress_snapshot_does_not_scan_usage_logs(self):
        with tempfile.TemporaryDirectory() as d,patch('review_lite.cost',side_effect=AssertionError('full cost scan')):
            docs=[{'id':'D1'}]
            states={'D1':{'scan':{'status':'complete','candidates':[{'id':'C1'}]},
                          'evaluations':{'C1':{'status':'complete'}}}}
            write_progress(d,docs,states,'content_review',0)
            progress=json.loads((Path(d)/'progress.json').read_text())
            self.assertEqual(progress['candidates'],{'discovered':1,'complete':1,'failed':0,'pending':0})
    def test_full_report_is_not_rebuilt_after_each_candidate(self):
        Handler.fail=False
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
            root=Path(d);ppt=root/'input.pptx'
            with zipfile.ZipFile(ppt,'w') as z:
                z.writestr('ppt/slides/slide1.xml','<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>2+2=4</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
            save(root/'config.json',self.config())
            def fake_launch(spec,destination,timeout):
                if spec['stage']=='scan':
                    return {'status':'complete','candidates':[{'id':'C1','kind':'internal','anchors':['D1.1'],'question':'one','keywords':[]},
                                                               {'id':'C2','kind':'internal','anchors':['D1.1'],'question':'two','keywords':[]}]}
                candidate=spec['candidate']
                return {'status':'complete','items':[{'id':candidate['id'],'status':'cleared'}]}
            args=SimpleNamespace(config=str(root/'config.json'),out=str(root/'out'),ppt=[str(ppt)],input_dir=None,
                                 manifest=None,resume=False,preflight=False)
            with patch('review_lite.launch',side_effect=fake_launch),patch('review_lite.render_report',wraps=review_lite.render_report) as render:
                review_lite.execute(args)
            self.assertEqual(render.call_count,1)
    def test_config_rejects_embedded_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'config.json';cfg=self.config();cfg['judge']['api_key']='secret';save(p,cfg)
            with self.assertRaises(ValueError):load_config(p,False)
    def test_config_allows_five_hundred_twelve_workers_but_not_more(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'config.json';cfg=self.config();cfg['execution']['workers']=512;save(p,cfg)
            self.assertEqual(load_config(p,False)['execution']['workers'],512)
            cfg['execution']['workers']=513;save(p,cfg)
            with self.assertRaises(ValueError):load_config(p,False)
    def test_atomic_save_supports_concurrent_writers(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'shared.json'
            with concurrent.futures.ThreadPoolExecutor(32) as pool:
                list(pool.map(lambda i:save(path,{'writer':i,'text':'x'*100000}),range(64)))
            self.assertIn(json.loads(path.read_text())['writer'],range(64))
            self.assertEqual(list(Path(d).glob('*.tmp')),[])
    def test_partial_log_not_mistaken_for_free_request(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'calls';p.mkdir();(p/'1.json').write_text('{')
            self.assertEqual(cost(d)['unknown_usage_requests'],1)

if __name__=='__main__':unittest.main()
