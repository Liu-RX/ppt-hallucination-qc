import tempfile
from pathlib import Path
import sys
import unittest
HERE=Path(__file__).resolve().parents[1];sys.path.insert(0,str(HERE))
from review_lite import render_report
class ScreeningMetricsTests(unittest.TestCase):
    def test_conservative_groups_preserve_distinct_errors_and_failed_document_denominator(self):
        issue=lambda n,key:{'id':n,'status':'error','anchors':['D1.1'],'claim_relation':key,'source_relation':'source','reason':'reason','semantic_review':{'canonical_error':key}}
        docs=[{'id':'a','ppt':'a.pptx'},{'id':'b','ppt':'b.pptx'}]
        candidates=[{'id':'C1','question':'q'}]
        states={'a':{'scan':{'status':'complete','candidates':candidates},'evaluations':{'C1':{'status':'complete','items':[{'id':'C1','issues':[issue('C1.1','same'),issue('C1.2','same'),issue('C1.3','different'),{'id':'C1.4','status':'unresolved','reason':'unknown'}]}]}}},'b':{'scan':{'status':'failed','error':'timeout'}}}
        with tempfile.TemporaryDirectory() as d:
            report=render_report(d,docs,states,{'lite_budget':{},'lite_interventions':{'independent_decisions':True}})
            m=report['screening_metrics'];self.assertEqual(m['deduplicated_error_count'],2);self.assertEqual(m['detected_error_document_ratio'],.5)
            self.assertEqual(m['document_completion_ratio'],.5);self.assertEqual(m['candidate_completion_ratio'],1)
            self.assertEqual(m['unresolved_issue_ratio'],.25);self.assertIsNone(report['documents'][1]['unresolved_ratio'])
            text=(Path(d)/'report.md').read_text();self.assertIn('去重错误数',text);self.assertIn('未扫描/执行失败另列',text)
if __name__=='__main__':unittest.main()
