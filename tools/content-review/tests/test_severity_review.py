import copy
import sys
from pathlib import Path
import unittest
sys.path[:0]=[str(Path(__file__).resolve().parents[1])]
from severity_review import PROMPT,validate,summarize,make_payload

class SeverityTest(unittest.TestCase):
    def setUp(self):
        self.payload={'slides':[{'page':1,'blocks':[{'block_id':'D1.1'}]}],'groups':[{'id':'E1','upstream_status':'error','issue_ids':['C1.1']}],'upstream_complete':True}
        self.obj={'page_roles':[{'page':1,'role':'content'}],'assessments':[{'id':'E1','evidence_state':'supported','support_basis':'upstream_evidence','severity':'minor','correction_scope':'metadata_only','counterfactual':'只改书目，不改变结论','impact_anchors':['D1.1']}], 'document_impact':{'decision':'not_severe','group_ids':[],'reason':'只有单个轻微问题','impact_anchors':[]}}
    def summary(self):return summarize(validate(self.obj,self.payload),self.payload)
    def test_minor_training_pass_strict_exclude(self):
        self.assertEqual(self.summary()['policies'],{'training_default':'pass','strict_any_error':'exclude','severe_only':'pass'})
    def test_prompt_distinguishes_targets_and_compliance_systemic_impact(self):
        self.assertIn('不包括预测值、绩效目标、情景假设或参数上限',PROMPT)
        self.assertIn('不能因“仍然建议合规/整改”这一抽象方向不变',PROMPT)
        self.assertIn('一般产业、价格、补贴或市场机制政策解读不适用',PROMPT)
        self.assertIn('局部成本/收益口径却直接声称整体利润、回本或净收益',PROMPT)
    def test_material_training_exclude(self):
        self.obj['assessments'][0]['severity']='material'
        s=self.summary();self.assertEqual(s['policies']['training_default'],'exclude');self.assertEqual(s['detected_material_page_ratio'],1)
    def test_uncertainty_hold(self):
        self.obj['assessments'][0].update(evidence_state='uncertain',support_basis='none',severity='severe')
        self.assertEqual(self.summary()['policies']['training_default'],'hold')
    def test_failure_not_pass(self):
        self.payload['upstream_complete']=False
        self.assertEqual(self.summary()['policies']['training_default'],'hold')
    def test_unresolved_requires_original_text_support(self):
        self.payload['groups'][0]['upstream_status']='unresolved'
        self.obj['assessments'][0]['support_basis']='upstream_evidence'
        result=self.summary()
        self.assertEqual(result['policies']['severe_only'],'pass')
        self.assertEqual(result['uncertain_groups'],1)
        self.obj['assessments'][0].update(evidence_state='supported',support_basis='original_text')
        self.assertEqual(self.summary()['policies']['severe_only'],'pass')
    def test_core_scope_does_not_force_model_severity(self):
        self.obj['assessments'][0].update(severity='material',correction_scope='core_conclusion')
        self.assertEqual(self.summary()['supported_group_counts']['severe'],0)
    def test_cumulative_material_can_be_severe(self):
        self.obj['assessments'][0].update(severity='material',correction_scope='local_fact')
        self.payload['groups'].append({'id':'E2','upstream_status':'error','issue_ids':['C1.2']})
        self.obj['assessments'].append({'id':'E2','evidence_state':'supported','support_basis':'upstream_evidence','severity':'material','correction_scope':'local_fact','counterfactual':'改正另一关键步骤','impact_anchors':['D1.1']})
        self.obj['document_impact']={'decision':'severe','group_ids':['E1','E2'],'reason':'共同破坏主要操作流程','impact_anchors':['D1.1']}
        self.assertEqual(self.summary()['policies']['severe_only'],'exclude')
    def test_cumulative_severe_keeps_model_decision_with_uncertain_groups(self):
        self.obj['assessments'][0].update(evidence_state='uncertain',support_basis='none',severity='material')
        self.payload['groups'].append({'id':'E2','upstream_status':'error','issue_ids':['C1.2']})
        self.obj['assessments'].append({'id':'E2','evidence_state':'supported','support_basis':'upstream_evidence','severity':'material','correction_scope':'local_fact','counterfactual':'改正另一事实','impact_anchors':['D1.1']})
        self.obj['document_impact']={'decision':'severe','group_ids':['E1','E2'], 'reason':'证据状态不满足累计条件', 'impact_anchors':['D1.1']}
        result=self.summary()
        self.assertEqual(result['policies']['severe_only'],'exclude')
        self.assertEqual(result['document_impact']['decision'],'severe')
    def test_non_supported_basis_is_normalized_without_document_failure(self):
        self.obj['assessments'][0].update(evidence_state='uncertain',support_basis='upstream_evidence',severity='material')
        result=self.summary()
        self.assertEqual(result['policies']['severe_only'],'pass')
        self.assertEqual(self.obj['assessments'][0]['support_basis'],'none')
    def test_none_mismatch_is_normalized_without_document_failure(self):
        self.obj['assessments'][0].update(evidence_state='uncertain',support_basis='none',severity='none',correction_scope='none')
        result=self.summary()
        self.assertEqual(result['policies']['training_default'],'hold')
        self.assertEqual(self.obj['assessments'][0]['severity'],'material')
        self.assertEqual(self.obj['assessments'][0]['correction_scope'],'local_fact')
        self.obj['assessments'][0].update(evidence_state='refuted',severity='severe',correction_scope='core_conclusion')
        result=self.summary()
        self.assertEqual(self.obj['assessments'][0]['severity'],'none')
        self.assertEqual(self.obj['assessments'][0]['correction_scope'],'none')
    def test_invalid_anchor(self):
        self.obj['assessments'][0]['impact_anchors']=['D999.1']
        with self.assertRaises(ValueError):self.summary()
    def test_missing_id(self):
        self.obj['assessments']=[]
        with self.assertRaises(ValueError):self.summary()
    def test_no_dilution(self):
        self.obj['assessments'][0]['severity']='severe'
        for n in range(2,101):
            self.payload['slides'].append({'page':n,'blocks':[]});self.obj['page_roles'].append({'page':n,'role':'content'})
        self.assertEqual(self.summary()['policies']['training_default'],'exclude')
    def test_unreadable_hold(self):
        self.obj['page_roles'][0]['role']='unreadable'
        self.assertEqual(self.summary()['policies']['training_default'],'hold')
    def test_duplicate_upstream_partition(self):
        d={'status':'complete','items':[{'id':'C1','status':'error'}],'error_groups':[{'issue_ids':['C1']},{'issue_ids':['C1']}]}
        with self.assertRaises(ValueError):make_payload(d,{'slides':[]})


class SeverityIntegrationTest(unittest.TestCase):
    def test_fresh_process_failure_isolation_no_tools_and_cache(self):
        import json,os,tempfile,threading
        from unittest.mock import patch
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        from review_severity import run_batch
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                p=json.loads(self.rfile.read(int(self.headers['Content-Length'])));calls.append(p)
                data=json.loads(p['messages'][1]['content'])
                bad=data['slides'][0]['blocks'][0]['text']=='invalid'
                obj={'page_roles':[{'page':1,'role':'content'}],'assessments':[{'id':'unknown' if bad else 'E1','evidence_state':'supported','support_basis':'upstream_evidence','severity':'minor','correction_scope':'local_fact','counterfactual':'改正局部数值','impact_anchors':['D1.1']}], 'document_impact':{'decision':'not_severe','group_ids':[],'reason':'单个局部问题','impact_anchors':[]}}
                self.send_response(200);self.end_headers();self.wfile.write(json.dumps({'choices':[{'finish_reason':'stop','message':{'content':json.dumps(obj)}}],'usage':{'prompt_tokens':10,'completion_tokens':10,'total_tokens':20}}).encode())
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{'TEST_QC_KEY':'fake'}):
                root=Path(tmp);url='http://127.0.0.1:'+str(server.server_port)
                cfg={'judge':{'base_url':url,'api_key_env':'TEST_QC_KEY','model':'fake','max_tokens':100,'timeout':5},'web':{k:{'url':url,'api_key_env':'TEST_QC_KEY'} for k in ['search','reader']},'execution':{'process_timeout':15}}
                docs=[]
                for key in ['valid','invalid']:
                    folder=root/'input'/key;folder.mkdir(parents=True)
                    (folder/'delivery.json').write_text(json.dumps({'slides':[{'page':1,'blocks':[{'block_id':'D1.1','text':key}]}]}));(folder/'materials.json').write_text('[]')
                    docs.append({'document':{'id':key},'status':'complete','items':[{'id':'C1.1','status':'error'}],'error_groups':[{'issue_ids':['C1.1']}]})
                r=run_batch({'documents':docs},root/'input',cfg,root/'out',2)
                self.assertEqual(r['documents']['valid']['summary']['policies']['training_default'],'exclude')
                self.assertEqual(r['documents']['invalid']['summary']['policies']['training_default'],'hold')
                self.assertNotEqual(r['documents']['valid']['process_id'],r['documents']['invalid']['process_id'])
                self.assertTrue(all('tools' not in p for p in calls))
                run_batch({'documents':[docs[0]]},root/'input',cfg,root/'out',2)
                self.assertEqual(len(calls),3)
        finally:server.shutdown();server.server_close()

class RetryTest(unittest.TestCase):
    def test_only_length_retries_same_messages_once(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from severity_review import assess
        trial=SimpleNamespace(cfg={'judge':{}},folder=Path('/unused'))
        payload={'slides':[],'groups':[],'upstream_complete':True}
        response={'choices':[{'message':{'content':json.dumps({'page_roles':[],'assessments':[],'document_impact':{'decision':'not_severe','group_ids':[],'reason':'无问题','impact_anchors':[]}})}}]}
        recorded=[]
        def fake(cfg,messages,path,**kwargs):
            recorded.append((cfg['judge']['max_tokens'],copy.deepcopy(messages),kwargs))
            if len(recorded)==1:raise ValueError('service finish_reason=length')
            return response
        with patch('severity_review.complete',side_effect=fake):result=assess(trial,payload)
        self.assertEqual(result['status'],'complete');self.assertEqual([x[0] for x in recorded],[16384,32768]);self.assertEqual(recorded[0][1],recorded[1][1])
        self.assertTrue(all(x[2]['reasoning_effort']=='high' for x in recorded))
        with patch('severity_review.complete',side_effect=ValueError('timeout')) as call:
            self.assertEqual(assess(trial,payload)['status'],'failed');self.assertEqual(call.call_count,1)
    def test_structure_failure_gets_one_bounded_repair(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from severity_review import assess
        trial=SimpleNamespace(cfg={'judge':{}},folder=Path('/unused'))
        payload={'slides':[],'groups':[],'upstream_complete':True}
        invalid={'choices':[{'message':{'content':json.dumps({'page_roles':[],'assessments':[{'id':'unknown'}]})}}]}
        valid={'choices':[{'message':{'content':json.dumps({'page_roles':[],'assessments':[],'document_impact':{'decision':'not_severe','group_ids':[],'reason':'无问题','impact_anchors':[]}})}}]}
        calls=[]
        def fake(cfg,messages,path,**kwargs):
            calls.append((messages,path,kwargs))
            return invalid if len(calls)==1 else valid
        with patch('severity_review.complete',side_effect=fake):result=assess(trial,payload)
        self.assertEqual(result['status'],'complete')
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[1][1].name,'003-severity-structure-repair.json')
        self.assertIn('只修复ID、枚举、字段、锚点和完整性',calls[1][0][-1]['content'])
        with patch('severity_review.complete',return_value=invalid) as call:
            self.assertEqual(assess(trial,payload)['status'],'failed')
            self.assertEqual(call.call_count,2)

if __name__=='__main__':unittest.main()
