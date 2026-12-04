import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
import unittest
HERE=Path(__file__).resolve().parents[1];sys.path[:0]=[str(HERE)]
from semantic_review import group_errors
class ErrorGroupingTests(unittest.TestCase):
 def test_groups_preserve_complete_partition_and_all_anchors(self):
  t=SimpleNamespace(cfg={'judge':{}},folder=Path('/unused'))
  errors=[{'id':'C1.1','anchors':['D1.1']},{'id':'C2.1','anchors':['D2.1']},{'id':'C2.2','anchors':['D2.1']}]
  good={'groups':[{'issue_ids':['C1.1','C2.1'],'canonical_error':'same fact'},{'issue_ids':['C2.2'],'canonical_error':'independent fact'}]}
  with patch('semantic_review.complete',return_value={'choices':[{'message':{'content':json.dumps(good)}}]}):r=group_errors(t,errors)
  self.assertEqual(r['status'],'complete');self.assertEqual(r['error_groups'][0]['anchors'],['D1.1','D2.1']);self.assertEqual(len(errors),3)
  for bad in [{'groups':[{'issue_ids':['C1.1'],'canonical_error':'missing'}]}, {'groups':[{'issue_ids':['C1.1','C1.1','C2.1','C2.2'],'canonical_error':'duplicate'}]}]:
   with patch('semantic_review.complete',return_value={'choices':[{'message':{'content':json.dumps(bad)}}]}):r=group_errors(t,errors)
   self.assertEqual(r['status'],'failed')

class GroupingEntryIntegrationTests(unittest.TestCase):
 def test_entry_runs_independent_grouping_process_and_preserves_verdicts(self):
  from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
  import threading,tempfile,zipfile,subprocess,os
  class Handler(BaseHTTPRequestHandler):
   def log_message(self,*args):pass
   def do_POST(self):
    p=json.loads(self.rfile.read(int(self.headers['Content-Length'])));data=json.loads(next(m['content'] for m in p['messages'] if m['role']=='user'))
    if isinstance(data,list):obj={'groups':[{'issue_ids':['C1.1','C2.1'],'canonical_error':'重复加法错误'}]}
    elif 'slides' in data:obj={'pages_read':[1],'candidates':[{'id':c,'anchors':['D1.1'],'kind':'internal','question':'加法是否错误','keywords':[]} for c in ['C1','C2']],'omitted_risks':'none'}
    else:
     cid=data['candidates'][0]['id'];obj={'items':[{'id':cid,'issues':[{'id':cid+'.1','anchors':['D1.1'],'kind':'internal','status':'error','claim_relation':'2+2=5','source_relation':'2+2=4','reason':'加法错误','calculation':'2+2=4不等于5','evidence_ids':[]}]}]}
    self.send_response(200);self.end_headers();self.wfile.write(json.dumps({'choices':[{'finish_reason':'stop','message':{'content':json.dumps(obj),'reasoning_content':''}}],'usage':{'prompt_tokens':10,'completion_tokens':10,'total_tokens':20}}).encode())
  server=ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
  try:
   with tempfile.TemporaryDirectory() as folder:
    root=Path(folder);url='http://127.0.0.1:'+str(server.server_port)
    cfg={'judge':{'base_url':url,'api_key_env':'TEST_QC_KEY','model':'fake','max_tokens':100,'scan_max_tokens':100,'timeout':5},'web':{k:{'url':url,'api_key_env':'TEST_QC_KEY'} for k in ['search','reader']},'execution':{'workers':2,'process_timeout':10},'lite_budget':{'max_web_calls':0,'max_tool_calls':0},'lite_interventions':{'independent_decisions':True,'deduplicate_errors':True}}
    (root/'cfg.json').write_text(json.dumps(cfg))
    with zipfile.ZipFile(root/'deck.pptx','w') as z:z.writestr('ppt/slides/slide1.xml','<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>2+2=5</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
    r=subprocess.run([sys.executable,str(HERE/'review_lite.py'),'--config',str(root/'cfg.json'),'--ppt',str(root/'deck.pptx'),'--out',str(root/'out')],env=dict(os.environ,TEST_QC_KEY='fake'),capture_output=True,text=True)
    self.assertEqual(r.returncode,0,r.stderr);report=json.loads((root/'out/report.json').read_text());d=report['documents'][0]
    self.assertEqual(d['counts']['error'],2);self.assertEqual(d['deduplicated_error_count'],1);self.assertEqual(report['usage_all_attempts']['requests'],4)
    self.assertNotIn(d['deduplication']['process_id'],{e['process_id'] for e in d['candidate_processes'].values()})
  finally:server.shutdown();server.server_close()

if __name__=='__main__':unittest.main()
