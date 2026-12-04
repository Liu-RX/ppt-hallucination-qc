import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
HERE=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(HERE)]
from semantic_review import review_errors

class SemanticReviewTests(unittest.TestCase):
    def trial(self):
        return SimpleNamespace(interventions={},cfg={'judge':{'max_tokens':32768}},calls=3,folder=Path('/unused'),
            delivery={'slides':[{'page':1,'blocks':[{'block_id':'D1.1','text':'上下文'}, {'block_id':'D1.2','text':'被核验的完整原文'}, {'block_id':'D1.3','text':'限定条件'}]}]})
    def result(self):
        return {'items':[{'id':'C1','issues':[{'id':'C1.1','status':'error','anchors':['D1.2'],'reason':'旧理由','evidence':[{'text':'证据原文'}]}, {'id':'C1.2','status':'cleared','reason':'原排除项'}]}]}
    def response(self, rows):return {'choices':[{'message':{'content':json.dumps({'reviews':rows})}}]}
    def test_reject_only_changes_target_and_passes_original_context_without_tools(self):
        t=self.trial();r=self.result();old=copy.deepcopy(r)
        with patch('semantic_review.complete',return_value=self.response([{'id':'C1.1','decision':'reject','reason':'新增全称不在原文','canonical_error':''}])) as call:
            out=review_errors(t,r)
        row=out['items'][0]['issues'][0]
        self.assertEqual(row['status'],'cleared');self.assertEqual(row['evidence'],old['items'][0]['issues'][0]['evidence'])
        self.assertEqual(out['items'][0]['issues'][1],old['items'][0]['issues'][1]);self.assertEqual(row['original_judgment']['status'],'error')
        args,kw=call.call_args;self.assertNotIn('tools',kw);self.assertEqual(kw['reasoning_effort'],'low');self.assertEqual(args[0]['judge']['max_tokens'],8192)
        self.assertEqual(len(args[1]),2);payload=json.loads(args[1][1]['content']);self.assertEqual(len(payload['original_context']),3)
    def test_keep_preserves_error_and_no_error_makes_no_request(self):
        with patch('semantic_review.complete',return_value=self.response([{'id':'C1.1','decision':'keep','reason':'同条件反证','canonical_error':'主体｜错误｜正确'}])) as call:
            out=review_errors(self.trial(),self.result());self.assertEqual(out['items'][0]['issues'][0]['status'],'error')
            out=review_errors(self.trial(),{'items':[{'status':'cleared'}]});self.assertEqual(call.call_count,1);self.assertEqual(out['semantic_review']['status'],'not_needed')
    def test_missing_or_foreign_ids_fail_closed_without_partial_application(self):
        for rows in [[],[{'id':'C2','decision':'reject','reason':'wrong ID'}]]:
            with patch('semantic_review.complete',return_value=self.response(rows)):
                out=review_errors(self.trial(),self.result())
            self.assertEqual(out['semantic_review']['status'],'failed');self.assertEqual(out['items'][0]['issues'][0]['status'],'unresolved')
            self.assertEqual(out['items'][0]['issues'][1]['status'],'cleared')
    def test_timeout_remains_visible_pending_not_cleared(self):
        with patch('semantic_review.complete',side_effect=ValueError('timed out')):
            out=review_errors(self.trial(),self.result())
        self.assertEqual(out['semantic_review']['status'],'failed');self.assertEqual(out['items'][0]['issues'][0]['status'],'unresolved')
        self.assertIn('timed out',out['semantic_review']['error'])
    def test_page_context_includes_distant_chart_without_changing_claim_anchors(self):
        t=self.trial();t.interventions={'semantic_review_context':'page'}
        t.delivery['slides'][0]['blocks'] += [{'block_id':'D1.4','text':'其他说明'}, {'block_id':'D1.5','kind':'chart','text':'指标A=180；指标B=17'}]
        with patch('semantic_review.complete',return_value=self.response([{'id':'C1.1','decision':'reject','reason':'图表对象不同','canonical_error':''}])) as call:
            review_errors(t,self.result())
        payload=json.loads(call.call_args.args[1][1]['content'])
        self.assertEqual(len(payload['original_context']),5)
        self.assertEqual(payload['issues'][0]['anchors'],['D1.2'])
    def test_review_can_hide_verdict_rationale_and_explicitly_anchor_assessment_date(self):
        t=self.trial();t.interventions={'semantic_review_hide_reason':True,'semantic_review_explicit_date':True};t.cfg['assessment_date']='2026-10-22'
        with patch('semantic_review.complete',return_value=self.response([{'id':'C1.1','decision':'unresolved','reason':'待核','canonical_error':''}])) as call:
            review_errors(t,self.result())
        payload=json.loads(call.call_args.args[1][1]['content'])
        self.assertNotIn('reason',payload['issues'][0]);self.assertNotIn('status',payload['issues'][0]);self.assertEqual(payload['assessment_date_utc'],'2026-10-22')
    def test_only_length_allows_one_same_input_larger_budget_retry(self):
        t=self.trial();t.interventions={'semantic_review_length_retry_tokens':32768}
        good=self.response([{'id':'C1.1','decision':'keep','reason':'同条件错误','canonical_error':'a|b|c'}])
        seen=[]
        def response(cfg,msgs,path,**kw):
            seen.append((copy.deepcopy(cfg),copy.deepcopy(msgs),path,kw))
            if len(seen)==1:raise ValueError('service finish_reason=length')
            return good
        with patch('semantic_review.complete',side_effect=response):out=review_errors(t,self.result())
        self.assertEqual(out['semantic_review']['status'],'complete');self.assertEqual(len(seen),2)
        self.assertEqual(seen[0][1],seen[1][1]);self.assertEqual(seen[0][0]['judge']['max_tokens'],8192);self.assertEqual(seen[1][0]['judge']['max_tokens'],32768)
        with patch('semantic_review.complete',side_effect=ValueError('service finish_reason=length')) as call:
            out=review_errors(t,self.result());self.assertEqual(call.call_count,2);self.assertEqual(out['semantic_review']['status'],'failed')

if __name__=='__main__':unittest.main()
