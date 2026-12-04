import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import unittest
from lite_engine import gate, tokenize
from lite_interventions import gate_independent, supplementation_targets


class InterventionTests(unittest.TestCase):
    def setUp(self):
        self.c = {'id':'C1','kind':'external','priority':'high','keywords':['Quasar report'],
                  'question':'Quasar report identity', 'original_blocks':[
                      {'block_id':'D1.1','text':'release 2020'}, {'block_id':'D1.2','text':'same release 2021'}]}

    def test_independent_internal_error_survives_external_abstention(self):
        common = {'claim_relation':'claim','source_relation':'relation','reason':'reason','evidence_ids':[]}
        obj = {'items':[{'id':'C1','issues':[
            dict(common,id='C1.1',anchors=['D1.1','D1.2'],kind='internal',status='error',calculation='same event has conflicting dates'),
            dict(common,id='C1.2',anchors=['D1.1'],kind='external',status='unresolved',calculation='')]}]}
        rows,_ = gate_independent(obj,[self.c],{},set(),gate)
        self.assertEqual(rows[0]['status'],'error')
        self.assertEqual([i['status'] for i in rows[0]['issues']],['error','unresolved'])
        obj['items'][0]['issues'][0]['anchors']=['invented']
        with self.assertRaises(ValueError):gate_independent(obj,[self.c],{},set(),gate)

    def test_each_child_needs_its_own_evidence(self):
        item={'id':'C1.1','anchors':['D1.1'],'kind':'external','status':'error',
              'claim_relation':'a','source_relation':'b','reason':'c','evidence_ids':['unseen']}
        rows,_=gate_independent({'items':[{'id':'C1','issues':[item]}]},[self.c],{},set(),gate)
        self.assertEqual(rows[0]['status'],'unresolved')

    def test_cross_candidate_anchor_requires_visible_same_document(self):
        c2=dict(self.c,id='C2',original_blocks=[{'block_id':'D2.1','text':'same report context'}])
        child={'id':'C1.1','anchors':['D1.1','D2.1'],'kind':'internal','status':'error',
               'claim_relation':'a','source_relation':'b','reason':'c','calculation':'a conflicts with b','evidence_ids':[]}
        other=dict(child,id='C2.1',anchors=['D2.1'],status='unresolved')
        obj={'items':[{'id':'C1','issues':[child]},{'id':'C2','issues':[other]}]}
        self.assertEqual(gate_independent(obj,[self.c,c2],{},set(),gate)[0][0]['status'],'error')
        c2['document_id']='another-document'
        with self.assertRaises(ValueError):gate_independent(obj,[self.c,c2],{},set(),gate)

    def test_scheduler_only_uses_visible_urls_and_excludes_attempts(self):
        e={'E':{'source_id':'S','kind':'discovery','text':'Quasar report https://example.org/paper'},
           'hidden':{'source_id':'T','kind':'discovery','text':'Quasar report https://hidden.org/secret'}}
        obj={'items':[{'id':'C1','status':'error','evidence_ids':['S']}]}
        got=supplementation_targets(obj,[self.c],e,{'E'},set(),tokenize)
        self.assertEqual(got,[{'candidate_id':'C1','url':'https://example.org/paper'}])
        self.assertEqual(supplementation_targets(obj,[self.c],e,{'E'},{got[0]['url']},tokenize),[])
        self.assertEqual(supplementation_targets(obj,[self.c],e,{'E'},set(),tokenize,0),[])

    def test_scheduler_does_not_repeat_existing_opened_evidence(self):
        e={'E':{'source_id':'S','kind':'web_page','text':'Quasar report https://example.org/paper'}}
        obj={'items':[{'id':'C1','status':'unresolved','evidence_ids':['E']}]}
        self.assertEqual(supplementation_targets(obj,[self.c],e,{'E'},set(),tokenize),[])

    def test_nested_json_escape_is_not_part_of_url(self):
        e={'E':{'source_id':'S','kind':'discovery',
                'text':'Quasar report https://example.org/paper\\" and Quasar report https://example.org/paper'}}
        obj={'items':[{'id':'C1','status':'unresolved','evidence_ids':['E']}]}
        self.assertEqual(supplementation_targets(obj,[self.c],e,{'E'},set(),tokenize),
                         [{'candidate_id':'C1','url':'https://example.org/paper'}])


if __name__=='__main__':unittest.main()
