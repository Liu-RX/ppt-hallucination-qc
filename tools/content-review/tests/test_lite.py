import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from lite_engine import Sources, gate, extract, validate_scan, LiteTrial
from lite_numbers import parameter_mismatches, chinese_integer


class LiteTests(unittest.TestCase):
    def test_verify_length_retry_is_local_identical_and_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            t=object.__new__(LiteTrial);t.calls=7;t.folder=Path(d);t.cfg={'judge':{'max_tokens':16000}}
            t.interventions={'retry_verify_length':True};t.length_retried_stages=set()
            messages=[{'role':'user','content':'same candidates and evidence'}]
            with patch('lite_engine.complete',side_effect=[ValueError('service finish_reason=length'),{'ok':True}]) as f:
                self.assertEqual(t.call('verify-2',messages,force=True),{'ok':True})
                self.assertEqual(t.calls,9)
                first,second=f.call_args_list
                self.assertEqual(first.args[:2],second.args[:2]);self.assertEqual(first.kwargs,second.kwargs)
                self.assertNotEqual(first.args[2],second.args[2])
            with patch('lite_engine.complete',side_effect=ValueError('service finish_reason=length')) as f:
                with self.assertRaises(ValueError):t.call('verify-2',messages,force=True)
                self.assertEqual(f.call_count,1)

    def test_retry_does_not_mask_network_schema_or_repair_errors(self):
        with tempfile.TemporaryDirectory() as d:
            for stage,error in [('verify-1','network failure'),('verify-1','invalid JSON'),('verify-1-repair','service finish_reason=length')]:
                t=object.__new__(LiteTrial);t.calls=0;t.folder=Path(d);t.cfg={'judge':{'max_tokens':16000}}
                t.interventions={'retry_verify_length':True};t.length_retried_stages=set()
                with patch('lite_engine.complete',side_effect=ValueError(error)) as f:
                    with self.assertRaises(ValueError):t.call(stage,[])
                    self.assertEqual(f.call_count,1)

    def test_low_effort_applies_only_to_verification(self):
        with tempfile.TemporaryDirectory() as d:
            t=object.__new__(LiteTrial);t.calls=0;t.folder=Path(d);t.cfg={'judge':{'max_tokens':16000}}
            t.interventions={'verify_effort':'low'}
            with patch('lite_engine.complete',return_value={}) as f:
                t.call('scan',[]);self.assertEqual(f.call_args.kwargs['reasoning_effort'],'high')
                t.call('verify-1',[]);self.assertEqual(f.call_args.kwargs['reasoning_effort'],'low')

    def test_fallback_changes_only_effort_after_length(self):
        with tempfile.TemporaryDirectory() as d:
            t=object.__new__(LiteTrial);t.calls=0;t.folder=Path(d);t.cfg={'judge':{'max_tokens':16000}}
            t.interventions={'retry_verify_length':True,'length_retry_effort':'low'};t.length_retried_stages=set()
            messages=[{'role':'user','content':'unchanged evidence'}]
            with patch('lite_engine.complete',side_effect=[ValueError('service finish_reason=length'),{}]) as f:
                t.call('verify-1',messages,tools=True)
                a,b=f.call_args_list
                self.assertEqual(a.args[:2],b.args[:2])
                self.assertEqual(a.kwargs['reasoning_effort'],'high');self.assertEqual(b.kwargs['reasoning_effort'],'low')
                self.assertEqual({k:v for k,v in a.kwargs.items() if k!='reasoning_effort'},
                                 {k:v for k,v in b.kwargs.items() if k!='reasoning_effort'})
            with patch('lite_engine.complete',return_value={}) as f:
                t.call('verify-2',messages);self.assertEqual(f.call_args.kwargs['reasoning_effort'],'high')
    def test_invalid_final_shape_enters_bounded_repair_path(self):
        c={'id':'C1','kind':'external','original_blocks':[]}
        for obj in [[], {'items':[None]}, {'items':[]}, {'items':[{'id':'C2'}]}]:
            with self.subTest(obj=obj), self.assertRaises(ValueError):
                gate(obj,[c],{},set())
    def test_scan_length_fallback_is_bounded_and_logged(self):
        with tempfile.TemporaryDirectory() as d:
            t=object.__new__(LiteTrial);t.calls=0;t.folder=Path(d);t.cfg={'judge':{'max_tokens':16000,'scan_max_tokens':32768}}
            with patch('lite_engine.complete',side_effect=[ValueError('service finish_reason=length'),{'ok':True}]) as f:
                self.assertEqual(t.call('scan',[]),{'ok':True})
                self.assertEqual(t.calls,2)
                self.assertEqual(f.call_args.kwargs['thinking'],'disabled')
                self.assertTrue((Path(d)/'scan_fallback.json').exists())
            with patch('lite_engine.complete',side_effect=ValueError('network failure')) as f:
                with self.assertRaises(ValueError):t.call('scan',[])
                self.assertEqual(f.call_count,1)
    def test_parameter_units_and_ambiguous_variants(self):
        blocks=[{'block_id':'D1.1','text':'ModelX-120B'},{'block_id':'D1.2','text':'ModelX 一百二十亿参数'}]
        d={'slides':[{'page':1,'blocks':blocks}]}
        self.assertEqual(len(parameter_mismatches(d)),1)
        blocks[1]['text']='ModelX 一千二百亿参数'
        self.assertEqual(parameter_mismatches(d),[])
        blocks[1]['text']='ModelX 一百二十亿参数'
        blocks.append({'block_id':'D1.3','text':'ModelX-12B'})
        self.assertEqual(parameter_mismatches(d),[])
        self.assertEqual(chinese_integer('二〇二六'),2026)
    def test_archived_search_cannot_be_decisive(self):
        sources = Sources()
        sources.load_archived([{'kind':'archived_serper_results','text':'number 10','id':'old'}])
        ex = sources.retrieve('10')[0]
        candidate = {'id':'C1','kind':'external','original_blocks':[]}
        obj = {'items':[{'id':'C1','status':'error','claim_relation':'a','source_relation':'b',
                         'reason':'contradiction','evidence_ids':[ex['excerpt_id']]}]}
        accepted,_ = gate(obj,[candidate],sources.excerpts,{ex['excerpt_id']})
        self.assertEqual(accepted[0]['status'],'unresolved')

    def test_internal_calculation_does_not_require_external_source(self):
        c = {'id':'C1','kind':'derivation','original_blocks':[{'text':'2+2=5'}]}
        obj = {'items':[{'id':'C1','status':'error','claim_relation':'2+2=5','source_relation':'2+2=4',
            'reason':'arithmetic','evidence_ids':[],'calculation':'2+2=4, not 5'}]}
        accepted,_ = gate(obj,[c],{},set())
        self.assertEqual(accepted[0]['status'],'error')

    def test_unseen_evidence_rejected(self):
        c = {'id':'C1','kind':'external','original_blocks':[]}
        obj = {'items':[{'id':'C1','status':'error','claim_relation':'a','source_relation':'b',
                         'reason':'wrong','evidence_ids':['unseen']}]}
        self.assertEqual(gate(obj,[c],{},set())[0][0]['status'],'unresolved')

    def test_derivation_can_be_refuted_by_explicit_original_source(self):
        c={'id':'C1','kind':'derivation','original_blocks':[{'text':'left=right'}]}
        obj={'items':[{'id':'C1','status':'error','claim_relation':'left=right','source_relation':'weighted left=right',
            'reason':'missing factor','evidence_ids':['E1'],'calculation':''}]}
        e={'E1':{'kind':'web_page','text':'weighted left=right'}}
        self.assertEqual(gate(obj,[c],e,{'E1'})[0][0]['status'],'error')
        e['E1']['kind']='discovery'
        self.assertEqual(gate(obj,[c],e,{'E1'})[0][0]['status'],'unresolved')

    def test_sources_keep_full_text_and_offsets(self):
        s=Sources(); sid=s.add('x'*25000+'target', 'web_page','url')
        e=s.excerpt(sid,25000)
        self.assertEqual(e['text'],'target')
        self.assertEqual(e['total_characters'],25006)

    def test_source_alias_only_binds_visible_excerpts(self):
        c={'id':'C1','kind':'external','original_blocks':[]}
        obj={'items':[{'id':'C1','status':'error','claim_relation':'a','source_relation':'b',
            'reason':'contradiction','evidence_ids':['S1']}]}
        e={'S1:0:4':{'source_id':'S1','kind':'web_page','text':'seen'},
           'S1:4:9':{'source_id':'S1','kind':'web_page','text':'unseen'}}
        rows,audit=gate(obj,[c],e,{'S1:0:4'})
        self.assertEqual(rows[0]['evidence_ids'],['S1:0:4'])
        self.assertEqual(rows[0]['status'],'error')
        self.assertTrue(audit[0]['source_id_aliases'])

    def test_scan_original_blocks_and_page_coverage(self):
        delivery={'slides':[{'page':1}], 'blocks':[{'block_id':'D1.1','text':'原文不变'}]}
        obj={'pages_read':[1], 'candidates':[{'id':'C1','anchors':['D1.1'], 'kind':'internal',
             'question':'是否成立','keywords':[]}]}
        self.assertEqual(validate_scan(obj,delivery)[0]['original_blocks'][0]['text'],'原文不变')
        obj['pages_read']=[]
        with self.assertRaises(ValueError):validate_scan(obj,delivery)

    def test_notes_extracted_and_slide_numbers_excluded(self):
        ns='xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'test.pptx'
            with zipfile.ZipFile(path,'w') as z:
                z.writestr('ppt/slides/slide1.xml',f'<p:sld {ns}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>540B</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
                z.writestr('ppt/slides/_rels/slide1.xml.rels','<Relationships><Relationship Type="x/notesSlide" Target="../notesSlides/notesSlide1.xml"/></Relationships>')
                z.writestr('ppt/notesSlides/notesSlide1.xml',f'<p:notes {ns}><p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>五百四十亿</a:t></a:r></a:p></p:txBody></p:sp></p:notes>')
            self.assertEqual([(b['kind'],b['text']) for b in extract(path)['blocks']], [('body','540B'),('notes','五百四十亿')])


if __name__=='__main__':unittest.main()
