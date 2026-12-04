"""Real HTTP + subprocess coverage for malformed final JSON reaching bounded repair."""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile

HERE=Path(__file__).resolve().parents[1]

class Handler(BaseHTTPRequestHandler):
    requests=[]
    fail_repair=False
    malformed='{"items":["unescaped "quote"]}'
    repair_anchor='D1.1'
    def log_message(self,*args):pass
    def do_POST(self):
        payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])));type(self).requests.append(payload)
        users=[m['content'] for m in payload['messages'] if m['role']=='user'];data=json.loads(users[0])
        if 'slides' in data:
            content=json.dumps({'pages_read':[1],'candidates':[{'id':'C1','anchors':['D1.1'],'kind':'internal','question':'2+2=4是否一致','keywords':[]}],'omitted_risks':'none'})
        elif len(users)<3 or type(self).fail_repair:content=type(self).malformed
        else:
            # Follow the repair's explicit contract. Without one, reproduce the
            # observed fallback to the legacy flat response rather than guessing.
            protocol=json.loads(users[-1]).get('output_protocol','')
            item={'id':'C1','status':'cleared','claim_relation':'2+2=4','source_relation':'2+2=4','reason':'2+2=4','calculation':'2+2=4','evidence_ids':[]}
            if '"issues"' in protocol:
                item={'id':'C1','issues':[dict(item,id='C1.1',anchors=[type(self).repair_anchor],kind='internal')]}
            content=json.dumps({'items':[item]})
        out={'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':content,'reasoning_content':''}}], 'usage':{'prompt_tokens':10,'completion_tokens':10,'total_tokens':20}}
        self.send_response(200);self.end_headers();self.wfile.write(json.dumps(out).encode())

class JsonRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=cls.server.serve_forever,daemon=True).start()
    @classmethod
    def tearDownClass(cls):cls.server.shutdown();cls.server.server_close()
    def setUp(self):
        Handler.requests=[];Handler.fail_repair=False;Handler.repair_anchor='D1.1'
        Handler.malformed='{"items":["unescaped "quote"]}'
    def run_review(self,folder,independent=True):
        base='http://127.0.0.1:'+str(self.server.server_port);p=Path(folder)
        cfg={'judge':{'base_url':base,'api_key_env':'TEST_QC_KEY','model':'fake','max_tokens':100,'scan_max_tokens':200,'timeout':5,'no_proxy':True},
             'web':{'search':{'url':base+'/search','api_key_env':'TEST_QC_KEY'},'reader':{'url':base+'/read','api_key_env':'TEST_QC_KEY'}},
             'execution':{'workers':2,'process_timeout':10},'lite_budget':{'max_web_calls':0,'max_tool_calls':2},'lite_interventions':{'independent_decisions':independent}}
        (p/'config.json').write_text(json.dumps(cfg));ppt=p/'test.pptx'
        with zipfile.ZipFile(ppt,'w') as z:z.writestr('ppt/slides/slide1.xml','<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>2+2=4</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
        r=subprocess.run([sys.executable,str(HERE/'review_lite.py'),'--config',str(p/'config.json'),'--ppt',str(ppt),'--out',str(p/'out')],env=dict(os.environ,TEST_QC_KEY='fake'),capture_output=True,text=True)
        self.assertEqual(r.returncode,0,r.stderr);return json.loads((p/'out/report.json').read_text())
    def test_invalid_final_reaches_one_repair_with_original_history(self):
        for bad in ['{"items":["unescaped "quote"]}','[]']:
            Handler.requests=[];Handler.fail_repair=False;Handler.malformed=bad
            with tempfile.TemporaryDirectory() as folder:
                report=self.run_review(folder);self.assertEqual(report['documents'][0]['status'],'complete');self.assertEqual(len(Handler.requests),3)
                self.assertEqual(report['usage_all_attempts']['total_tokens'],60)
                repair=Handler.requests[-1];self.assertEqual(repair['messages'][:-2],Handler.requests[-2]['messages'])
                self.assertEqual(repair['messages'][-2]['content'],bad);self.assertNotIn('tools',repair)
                system=next(m['content'] for m in repair['messages'] if m['role']=='system')
                self.assertNotIn('输出一个扁平JSON',system)
                self.assertEqual(system.count('输出JSON：'),1)
                contract=json.loads(repair['messages'][-1]['content'])
                self.assertIn('"issues"',contract['output_protocol'])
                self.assertEqual(contract['candidate_constraints'],[{'id':'C1','issue_id_prefix':'C1.','allowed_anchors':['D1.1']}])
                logs=list((Path(folder)/'out').glob('**/calls/*.json'))
                self.assertEqual(sum('output_validation_error' in json.loads(p.read_text()) for p in logs),1)
    def test_second_invalid_response_fails_without_retry_loop(self):
        Handler.requests=[];Handler.fail_repair=True;Handler.malformed='{"broken"'
        with tempfile.TemporaryDirectory() as folder:
            report=self.run_review(folder);self.assertEqual(report['documents'][0]['status'],'incomplete');self.assertEqual(len(Handler.requests),3)
            self.assertEqual(report['usage_all_attempts']['requests'],3);self.assertEqual(report['usage_all_attempts']['total_tokens'],60)
        Handler.fail_repair=False

    def test_valid_flat_response_is_repaired_under_independent_contract(self):
        Handler.malformed=json.dumps({'items':[{'id':'C1','status':'cleared','claim_relation':'2+2=4',
            'source_relation':'2+2=4','reason':'consistent','calculation':'2+2=4','evidence_ids':[]}]})
        with tempfile.TemporaryDirectory() as folder:
            report=self.run_review(folder)
            self.assertEqual(report['documents'][0]['status'],'complete')
            self.assertEqual(report['documents'][0]['counts']['cleared'],1)
            self.assertEqual(len(Handler.requests),3)
            repair=json.loads(Handler.requests[-1]['messages'][-1]['content'])
            self.assertEqual(repair['error'],'invalid independent issue list')
            self.assertEqual(repair['required_candidate_ids'],['C1'])

    def test_flat_mode_keeps_its_single_flat_protocol(self):
        with tempfile.TemporaryDirectory() as folder:
            report=self.run_review(folder,independent=False)
            self.assertEqual(report['documents'][0]['status'],'complete')
            self.assertEqual(report['documents'][0]['counts']['cleared'],1)
            self.assertEqual(len(Handler.requests),3)
            repair=Handler.requests[-1]
            system=next(m['content'] for m in repair['messages'] if m['role']=='system')
            contract=json.loads(repair['messages'][-1]['content'])
            self.assertIn('输出一个扁平JSON',system)
            self.assertNotIn('"issues"',system)
            self.assertNotIn('"issues"',contract['output_protocol'])
            self.assertNotIn('candidate_constraints',contract)

    def test_repair_still_rejects_invented_anchors_without_another_retry(self):
        Handler.repair_anchor='invented'
        with tempfile.TemporaryDirectory() as folder:
            report=self.run_review(folder)
            self.assertEqual(report['documents'][0]['status'],'incomplete')
            self.assertEqual(report['documents'][0]['failed_or_pending'][0]['error'],
                             'invalid independent issue identity or anchors')
            self.assertEqual(len(Handler.requests),3)

if __name__=='__main__':unittest.main()
