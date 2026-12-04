"""Trace input, final-version boundaries, legacy input and real worker integration."""
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from trace_input import (Hold, WORKSPACE, _recover_strict, digest, merge_results, prepare_manifest,
                         read_trace, recover_delivery, validate_delivery, pages_from_json)
from review_lite import documents
from types import SimpleNamespace


def trace(body='2+2=4', kind='json'):
    source=WORKSPACE+'/slides.json'; target=WORKSPACE+'/result.pptx'
    payload=json.dumps({'slides':[{'objects':[{'kind':'text','text':body}],'notes':'Read this.'}]})
    messages=[{'role':'user','content':'请制作一份 PPT。'}]
    def add(name,args,result='Successfully wrote file',okay=True):
        ident='call-'+str(len(messages))
        messages.append({'role':'assistant','content':'','tool_calls':[{'id':ident,'function':{'name':name,'arguments':args}}]})
        messages.append({'role':'tool','tool_call_id':ident,'content':result,'isError':not okay})
    add('write',{'path':source,'content':payload})
    add('exec',{'command':f'node /tools/render_ppt.js {source} {target}'},'slides=1')
    messages.append({'role':'assistant','content':'MEDIA:'+target})
    return {'messages':messages,'source':'trace.jsonl','line':1,'source_sha256':'a'*64,
            'record_sha256':'b'*64,'task_source':'batch-gen/task-1','cwd':WORKSPACE}


def insert_call(t,name,args,result='Successfully replaced text',okay=True,before_build=False):
    pos=3 if before_build else len(t['messages'])-1; ident='extra-'+str(len(t['messages']))
    t['messages'][pos:pos]=[
        {'role':'assistant','content':'','tool_calls':[{'id':ident,'function':{'name':name,'arguments':args}}]},
        {'role':'tool','content':result,'isError':not okay,'tool_call_id':ident}]


class TraceInputTests(unittest.TestCase):
    def test_non_object_slide_objects_are_unsupported_not_invented(self):
        for obj in ['text without an object schema', None, 42, []]:
            state={'text':json.dumps({'slides':[{'objects':[obj]}]})}
            with self.assertRaisesRegex(Hold,'unsupported_page_object'):
                pages_from_json(state)

    def test_malformed_slide_object_does_not_abort_other_intake_rows(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); bad=trace(); good=trace('supported claim')
            bad['messages'][1]['tool_calls'][0]['function']['arguments']['content']=json.dumps(
                {'slides':[{'objects':['an unsupported object']} ]})
            records=[{'messages':bad['messages'],'meta_info':{'unique_info':{'path':'bad-task'}}},
                     {'messages':good['messages'],'meta_info':{'unique_info':{'path':'good-task'}}}]
            source=root/'intake.jsonl';source.write_text('\n'.join(json.dumps(r) for r in records)+'\n')
            report=prepare_manifest([source],root/'prepared')
            self.assertEqual(len(report['documents']),2)
            self.assertEqual([r['status'] for r in report['documents']],['no_content','full_review'])
            self.assertEqual(report['model_calls'],0)

    def test_ready_uses_only_trace_text_and_separates_notes(self):
        with patch.object(Path,'read_text',side_effect=AssertionError('must not read workspace')):
            status,d,materials,_=recover_delivery(trace())
        self.assertEqual(status,'full_review');self.assertEqual(materials,[])
        self.assertEqual([(b['kind'],b['text']) for b in d['blocks']],[('body','2+2=4'),('notes','Read this.')])
        self.assertEqual(set(d['trace_origin']['block_sources']),{'D1.1','D1.2'})

    def test_exact_edit_before_build_changes_input(self):
        t=trace('old relation')
        insert_call(t,'edit',{'path':WORKSPACE+'/slides.json','oldText':'old relation','newText':'new relation'},before_build=True)
        self.assertEqual(recover_delivery(t)[1]['blocks'][0]['text'],'new relation')

    def test_edit_after_build_is_not_retroactively_applied(self):
        t=trace('built relation')
        insert_call(t,'edit',{'path':WORKSPACE+'/slides.json','oldText':'built relation','newText':'unbuilt draft'})
        d=recover_delivery(t)[1]
        self.assertEqual(d['blocks'][0]['text'],'built relation')
        self.assertEqual(len(d['trace_origin']['block_sources']['D1.1']['events']),1)

    def test_failed_write_does_not_replace_built_source(self):
        t=trace('valid')
        insert_call(t,'write',{'path':WORKSPACE+'/slides.json','content':'broken'},okay=False,before_build=True)
        with self.assertRaisesRegex(Hold,'dirty'):_recover_strict(t)

    def test_failed_rebuild_cannot_reuse_previous_artifact_recipe(self):
        t=trace();insert_call(t,'exec',{'command':f'node /tools/render_ppt.js {WORKSPACE}/slides.json {WORKSPACE}/result.pptx'},result='failed',okay=False)
        with self.assertRaisesRegex(Hold,'failed_later'):_recover_strict(t)

    def test_missing_result_holds_the_target(self):
        t=trace();t['messages'].pop(4)
        with self.assertRaises(Hold):_recover_strict(t)

    def test_artifact_edit_after_build_holds(self):
        t=trace();insert_call(t,'edit',{'path':WORKSPACE+'/result.pptx','oldText':'old','newText':'new'})
        with self.assertRaisesRegex(Hold,'artifact_edited'):_recover_strict(t)

    def test_unknown_named_postprocessor_holds(self):
        t=trace();insert_call(t,'exec',{'command':'python repair.py '+WORKSPACE+'/result.pptx'},result='done')
        with self.assertRaisesRegex(Hold,'unmodeled'):_recover_strict(t)

    def test_unmodeled_json_modification_holds(self):
        t=trace()
        command="python3 - <<'PY'\nimport json\np='"+WORKSPACE+"/slides.json'\nd=json.load(open(p))\ntransform_unknown(d)\njson.dump(d,open(p,'w'))\nPY\n"
        insert_call(t,'exec',{'command':command},result='done',before_build=True)
        with self.assertRaisesRegex(Hold,'dirty'):_recover_strict(t)

    def test_straight_line_literal_patch_supported(self):
        t=trace('old relation')
        command="python3 - <<'PY'\np='"+WORKSPACE+"/slides.json'\ns=open(p).read()\ns=s.replace('old relation','new relation')\nopen(p,'w').write(s)\nPY\n"
        insert_call(t,'exec',{'command':command},result='done',before_build=True)
        self.assertEqual(recover_delivery(t)[1]['blocks'][0]['text'],'new relation')

    def test_json_field_patch_and_layout_loop_are_replayed(self):
        t=trace('old relation')
        command="python3 - <<'PY'\nimport json\np='"+WORKSPACE+"/slides.json'\nd=json.load(open(p))\nn=0\nfor s in d['slides']:\n for o in s.get('objects',[]):\n  if o['kind']=='text':\n   o['text']=o['text'].replace('old','new'); n+=1\njson.dump(d,open(p,'w'),ensure_ascii=False)\nprint(n)\nPY\n"
        insert_call(t,'exec',{'command':command},result='done',before_build=True)
        self.assertEqual(recover_delivery(t)[1]['blocks'][0]['text'],'new relation')

    def test_metadata_log_does_not_dirty_referenced_artifact(self):
        t=trace()
        command="python3 - <<'PY'\nimport os\nsrc='"+WORKSPACE+"/result.pptx'\nsize=os.path.getsize(src)\nopen('DELIVERED.txt','w').write(src)\nPY\n"
        insert_call(t,'exec',{'command':command},result='logged')
        self.assertEqual(recover_delivery(t)[0],'full_review')

    def test_standard_watermark_is_recorded(self):
        t=trace();insert_call(t,'exec',{'command':f'python /skill/scripts/ppt_aigc_mark.py {WORKSPACE}/result.pptx'},result='marked')
        d=recover_delivery(t)[1]
        self.assertIn('内容由AI生成',[b['text'] for b in d['blocks']])

    def test_patch_code_cannot_execute_host_operations(self):
        with tempfile.TemporaryDirectory() as temp:
            marker=Path(temp)/'not-created'
            command="python3 - <<'PY'\n__import__('pathlib').Path("+repr(str(marker))+").write_text('bad')\nPY\n"
            t=trace();insert_call(t,'exec',{'command':command},result='done')
            recover_delivery(t)
            self.assertFalse(marker.exists())

    def test_shell_variables_and_literal_heredoc(self):
        t=trace();data=t['messages'][1]['tool_calls'][0]['function']['arguments']['content']
        t['messages'][1]['tool_calls'][0]['function']={'name':'exec','arguments':{'command':"P='"+WORKSPACE+"'\ncat > \"$P/slides.json\" <<'EOF'\n"+data+"\nEOF\n"}}
        t['messages'][3]['tool_calls'][0]['function']['arguments']['command']="P='"+WORKSPACE+"'\nnode /tools/render_ppt.js \"$P/slides.json\" \"$P/result.pptx\""
        self.assertEqual(recover_delivery(t)[0],'full_review')

    def test_explicit_copy_to_delivery_is_followed(self):
        t=trace();insert_call(t,'exec',{'command':f'cp {WORKSPACE}/result.pptx {WORKSPACE}/final.pptx'},result='copied')
        t['messages'][-1]['content']='MEDIA:'+WORKSPACE+'/final.pptx'
        self.assertEqual(recover_delivery(t)[0],'full_review')

    def test_page_count_mismatch_and_planning_json_hold(self):
        t=trace();t['messages'][4]['content']='slides=2'
        with self.assertRaisesRegex(Hold,'page_count'):_recover_strict(t)
        t=trace();t['messages'][1]['tool_calls'][0]['function']['arguments']['content']='{"slides":[{"title":"draft"}]}'
        with self.assertRaisesRegex(Hold,'planning_json'):_recover_strict(t)

    def test_editing_task_skipped_and_ambiguous_target_held(self):
        t=trace();t['messages'][0]['content']='请修改已有PPT。'
        self.assertEqual(recover_delivery(t)[0],'skipped_edit')
        t=trace();t['messages'][-1]['content']+='\nMEDIA:/different.pptx'
        with self.assertRaisesRegex(Hold,'multiple_delivery'):_recover_strict(t)

    def test_generated_source_not_used_as_material(self):
        t=trace();name=WORKSPACE+'/report_imp_1234abcd.md'
        insert_call(t,'write',{'path':name,'content':'generated assertion'})
        insert_call(t,'read',{'path':name},result='generated assertion')
        self.assertEqual(recover_delivery(t)[2],[])

    def test_original_material_can_be_recovered(self):
        t=trace();insert_call(t,'read',{'path':WORKSPACE+'/report_imp_1234abcd.md'},result='User original')
        self.assertEqual(recover_delivery(t)[2][0]['text'],'User original')

    def test_svg_no_notes_and_missing_page_guard(self):
        t=trace();path=WORKSPACE+'/project/svg_output/01.svg'
        t['messages'][1]['tool_calls'][0]['function']['arguments']={'path':path,'content':'<svg><text>page one</text></svg>'}
        t['messages'][3]['tool_calls'][0]['function']['arguments']['command']=f'python /tools/svg_to_pptx.py {WORKSPACE}/project -o {WORKSPACE}/result.pptx --no-notes'
        self.assertEqual(recover_delivery(t)[1]['blocks'][0]['text'],'page one')
        t['messages'][1]['tool_calls'][0]['function']['arguments']['path']=path.replace('01.svg','02.svg')
        with self.assertRaisesRegex(Hold,'missing_or_ambiguous'):_recover_strict(t)

    def test_prepared_validation_rejects_forged_block_index(self):
        d=recover_delivery(trace())[1];d['blocks']=[]
        with self.assertRaisesRegex(ValueError,'block index'):validate_delivery(d)

    def test_union_recovers_invoked_python_generator_without_target_or_task_keyword(self):
        script=WORKSPACE+'/build/gen.py'
        code="""from pptx import Presentation
prs=Presentation()
slide=prs.slides.add_slide(prs.slide_layouts[6])
box=slide.shapes.add_textbox(0,0,1,1)
box.text='第一页最终文案'
slide=prs.slides.add_slide(prs.slide_layouts[6])
box=slide.shapes.add_textbox(0,0,1,1)
box.text='第二页关键数字 42%'
prs.save('result.pptx')
"""
        messages=[{'role':'user','content':'请做一份汇报材料。'}]
        def add(name,args,result='done'):
            ident='u-'+str(len(messages));messages.extend([
                {'role':'assistant','content':'','tool_calls':[{'id':ident,'function':{'name':name,'arguments':args}}]},
                {'role':'tool','tool_call_id':ident,'content':result,'isError':False}])
        add('write',{'path':script,'content':code});add('exec',{'command':'cd '+WORKSPACE+'/build && python3 gen.py'})
        messages.append({'role':'assistant','content':'已完成。'})
        t={'messages':messages,'source':'trace.jsonl','line':1,'source_sha256':'a'*64,
           'record_sha256':'b'*64,'task_source':'batch-gen/task-python','cwd':WORKSPACE}
        status,delivery,_,reason=recover_delivery(t)
        self.assertEqual(status,'partial_review');self.assertEqual(reason,'uncertain_task_kind')
        self.assertEqual([b['text'] for b in delivery['blocks']],['第一页最终文案','第二页关键数字 42%'])
        self.assertEqual(delivery['trace_origin']['selected_route'],'python_generator')

    def test_plain_delivery_path_exec_command_and_non_error_reply_are_recovered(self):
        t=trace('plain path content')
        t['messages'][1]['tool_calls'][0]['function']['name']='Write'
        t['messages'][2].pop('isError')
        t['messages'][3]['tool_calls'][0]['function']['name']='exec_command'
        t['messages'][4].pop('isError')
        t['messages'][-1]['content']='Final PPTX: `'+WORKSPACE+'/result.pptx`'
        status,delivery,_,_=recover_delivery(t)
        self.assertEqual(status,'partial_review')
        self.assertEqual(delivery['blocks'][0]['text'],'plain path content')

    def test_html_pages_and_convert_command_are_recovered(self):
        messages=[{'role':'user','content':'Create a presentation'}]
        def add(name,args,result='done'):
            ident='h-'+str(len(messages));messages.extend([
                {'role':'assistant','content':'','tool_calls':[{'id':ident,'function':{'name':name,'arguments':args}}]},
                {'role':'tool','tool_call_id':ident,'content':result,'isError':False}])
        pages=WORKSPACE+'/pages'
        add('write_file',{'path':pages+'/slide-1.html','content':'<html><style>.x{}</style><h1>Final title</h1><p>Claim 42%</p></html>'})
        add('write_file',{'path':pages+'/slide-2.html','content':'<html><h1>Second page</h1><script>ignore()</script></html>'})
        add('bash',{'command':'node /tool/pptx-craft/cli.js convert '+pages+' '+WORKSPACE+'/html.pptx'})
        messages.append({'role':'assistant','content':'PPTX ready at '+WORKSPACE+'/html.pptx'})
        t={'messages':messages,'source':'trace.jsonl','line':1,'source_sha256':'a'*64,
           'record_sha256':'b'*64,'task_source':'batch-gen/html','cwd':WORKSPACE}
        status,delivery,_,_=recover_delivery(t)
        self.assertEqual(status,'full_review')
        self.assertEqual(len(delivery['slides']),2)
        self.assertIn('Claim 42%',delivery['blocks'][0]['text'])
        self.assertNotIn('ignore()',delivery['blocks'][1]['text'])

    def test_complete_trace_read_can_seed_an_existing_html_page(self):
        messages=[{'role':'user','content':'Create a presentation'}]
        def add(name,args,result):
            ident='r-'+str(len(messages));messages.extend([
                {'role':'assistant','content':'','tool_calls':[{'id':ident,'function':{'name':name,'arguments':args}}]},
                {'role':'tool','tool_call_id':ident,'content':result,'isError':False}])
        page=WORKSPACE+'/pages/slide-1.html'
        add('read_file',{'file_path':page},'<html><h1>Draft title</h1><p>Final fact</p></html>')
        add('edit_file',{'file_path':page,'old_string':'Draft title','new_string':'Final title'},'Successfully replaced text')
        messages.append({'role':'assistant','content':'PPTX: '+WORKSPACE+'/final.pptx'})
        t={'messages':messages,'source':'trace.jsonl','line':1,'source_sha256':'a'*64,
           'record_sha256':'b'*64,'task_source':'batch-gen/read-html','cwd':WORKSPACE}
        status,delivery,_,_=recover_delivery(t)
        self.assertEqual(status,'partial_review')
        self.assertIn('Final title',delivery['blocks'][0]['text'])

    def test_artifact_text_readback_is_a_candidate(self):
        first=('Final title. The first page states the audited baseline, explains the reporting scope, '
               'and records the central claim with enough context for factual verification. ')
        second=('Second title. The conclusion compares the two periods, attributes the change to three '
                'named causes, and gives the final recommendation and its limitations. ')
        messages=[{'role':'user','content':'Create a presentation'},
                  {'role':'assistant','content':'','tool_calls':[{'id':'rb-1','function':{'name':'exec','arguments':{
                      'command':'python extract_pptx_text.py '+WORKSPACE+'/final.pptx'}}}]},
                  {'role':'tool','tool_call_id':'rb-1','isError':False,
                   'content':'Slide 01 - '+first+'\nSlide 02 - '+second},
                  {'role':'assistant','content':'Final: '+WORKSPACE+'/final.pptx'}]
        t={'messages':messages,'source':'trace.jsonl','line':1,'source_sha256':'a'*64,
           'record_sha256':'b'*64,'task_source':'batch-gen/readback','cwd':WORKSPACE}
        status,delivery,_,_=recover_delivery(t)
        self.assertEqual(status,'partial_review')
        self.assertEqual(len(delivery['slides']),2)
        self.assertIn('audited baseline',delivery['blocks'][0]['text'])

    def test_artifact_diagnostics_are_not_page_content(self):
        messages=[{'role':'user','content':'Create a presentation'},
                  {'role':'assistant','content':'','tool_calls':[{'id':'rb-noise','function':{'name':'exec','arguments':{
                      'command':'python validate.py '+WORKSPACE+'/final.pptx'}}}]},
                  {'role':'tool','tool_call_id':'rb-noise','isError':False,
                   'content':('Slide 01 - 165 chars\nSlide 02 - 17 text shapes, pitfall=True, first=Agenda\n'
                              'Slide 03 - CJK=194 latin/digit=12 total=206 /usr/bin/sh: cannot create /dev/null: Permission denied\n'
                              "Slide 04 - tables=1 rows=5 cols=3 header: ['case', 'result', 'note']")},
                  {'role':'assistant','content':'Final: '+WORKSPACE+'/final.pptx'}]
        t={'messages':messages,'source':'trace.jsonl','line':1,'source_sha256':'a'*64,
           'record_sha256':'b'*64,'task_source':'batch-gen/readback-noise','cwd':WORKSPACE}
        status,delivery,_,reason=recover_delivery(t)
        self.assertEqual(status,'no_content')
        self.assertIsNone(delivery)
        self.assertIn('no_trace_page_candidate',reason)

    def test_inline_python_generator_is_a_candidate(self):
        code="""from pptx import Presentation
prs=Presentation()
slide=prs.slides.add_slide(prs.slide_layouts[6])
box=slide.shapes.add_textbox(0,0,1,1)
box.text='Inline final claim'
prs.save('/home/ma-user/.openclaw/workspace/inline.pptx')
"""
        messages=[{'role':'user','content':'Make a deck'},
                  {'role':'assistant','content':'','tool_calls':[{'id':'i-1','function':{'name':'exec','arguments':{'command':"python3 - <<'PY'\n"+code+"PY\n"}}}]},
                  {'role':'tool','tool_call_id':'i-1','content':'done','isError':False},
                  {'role':'assistant','content':'Created '+WORKSPACE+'/inline.pptx'}]
        t={'messages':messages,'source':'trace.jsonl','line':1,'source_sha256':'a'*64,
           'record_sha256':'b'*64,'task_source':'batch-gen/inline','cwd':WORKSPACE}
        status,delivery,_,_=recover_delivery(t)
        self.assertEqual(status,'partial_review')
        self.assertEqual(delivery['blocks'][0]['text'],'Inline final claim')
        self.assertEqual(delivery['trace_origin']['selected_route'],'inline_python_generator')

    def test_union_keeps_dirty_structured_source_as_partial(self):
        t=trace('recover this page')
        command="python3 - <<'PY'\nimport json\np='"+WORKSPACE+"/slides.json'\nd=json.load(open(p))\ntransform_unknown(d)\njson.dump(d,open(p,'w'))\nPY\n"
        insert_call(t,'exec',{'command':command},result='done',before_build=True)
        status,delivery,_,_=recover_delivery(t)
        self.assertEqual(status,'partial_review')
        self.assertIn('recover this page',[b['text'] for b in delivery['blocks']])

    def test_python_generator_uses_page_builder_invocations_as_boundaries(self):
        from trace_input import _python_pages
        code="""def add_slide(prs):
    return prs.slides.add_slide(prs.slide_layouts[6])
slide=add_slide(prs)
add_text(slide, '第一页标题')
add_text(slide, '第一页正文')
slide=add_slide(prs)
add_text(slide, '第二页标题')
add_header(slide, spec={'text': '第二页副标题'})
"""
        pages,issues=_python_pages(code,'/gen.py')
        self.assertEqual(len(pages),2);self.assertEqual(issues,[])
        self.assertEqual([x[1] for x in pages[0][0]],['第一页标题','第一页正文'])
        self.assertEqual([x[1] for x in pages[1][0]],['第二页标题','第二页副标题'])

    def test_python_json_generator_uses_slide_append_helpers_as_boundaries(self):
        from trace_input import _python_pages
        code="""slides=[]
def newslide(title):
    slide={'objects':[{'kind':'text','text':title}]}
    slides.append(slide)
    return slide
def riskpage(title, facts):
    slide=newslide(title)
    slide['objects'].append({'kind':'text','text':facts})
slide={'objects':[]}
slide['objects'].append({'kind':'text','text':'Cover claim'})
slides.append(slide)
slide=newslide('Summary claim')
riskpage('Risk title','Risk fact 42%')
"""
        pages,issues=_python_pages(code,'/gen.py')
        self.assertEqual(issues,[])
        self.assertEqual(len(pages),3)
        self.assertIn('Cover claim',[x[1] for x in pages[0][0]])
        self.assertIn('Summary claim',[x[1] for x in pages[1][0]])
        self.assertIn('Risk fact 42%',[x[1] for x in pages[2][0]])

    def test_shell_apply_patch_add_file_recovers_generator(self):
        t=trace('unused')
        patch_text="""*** Begin Patch
*** Add File: gen.py
+from pptx import Presentation
+prs=Presentation()
+slide=prs.slides.add_slide(prs.slide_layouts[6])
+box=slide.shapes.add_textbox(0,0,1,1)
+box.text='Patch generated claim'
+prs.save('result.pptx')
*** End Patch
"""
        t['messages'][1]['tool_calls'][0]['function']={'name':'exec_command','arguments':{'cmd':"cd "+WORKSPACE+"\napply_patch <<'PATCH'\n"+patch_text+"PATCH\n"}}
        t['messages'][3]['tool_calls'][0]['function']={'name':'exec_command','arguments':{'cmd':'cd '+WORKSPACE+' && python3 gen.py'}}
        t['messages'][-1]['content']='Final: '+WORKSPACE+'/result.pptx'
        status,delivery,_,_=recover_delivery(t)
        self.assertEqual(status,'partial_review')
        self.assertEqual(delivery['blocks'][0]['text'],'Patch generated claim')

    def test_converted_stream_and_all_task_accounting(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);p=root/'input.jsonl';one=trace();two=trace();two['task_source']='batch-gen/task-2';two['messages'][0]['content']='请修改已有PPT。'
            objs=[{'messages':t['messages'],'meta_info':{'unique_info':{'path':t['task_source']}}} for t in [one,two]]
            p.write_text('\n'.join(json.dumps(o) for o in objs),encoding='utf-8')
            report=prepare_manifest([p],root/'prepared')
            self.assertEqual(report['counts'],{'full_review':1,'partial_review':0,'conflict_review':0,'no_content':0,'skipped_edit':1})
            self.assertEqual(report['model_calls'],0)
            manifest=json.loads((root/'prepared/manifest.json').read_text())
            self.assertEqual(len(manifest['documents']),1)

    def test_duplicate_task_fragments_are_not_silently_joined(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);p=root/'input.jsonl'
            objs=[{'messages':trace(b)['messages'],'meta_info':{'unique_info':{'path':'same-task'}}} for b in ['v1','v2']]
            p.write_text('\n'.join(json.dumps(o) for o in objs))
            report=prepare_manifest([p],root/'prepared')
            self.assertEqual(report['counts']['no_content'],2)
            self.assertEqual(json.loads((root/'prepared/manifest.json').read_text())['documents'],[])

    def test_raw_parent_chain_and_unique_side_effect_boundary(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'session.jsonl'
            events=[{'type':'session','id':'header'},
                    {'type':'message','id':'u','parentId':None,'message':{'role':'user','content':'PPT'}},
                    {'type':'message','id':'old','parentId':'u','message':{'role':'assistant','content':'old response'}},
                    {'type':'message','id':'new','parentId':'u','message':{'role':'assistant','content':'final response'}}]
            p.write_text('\n'.join(json.dumps(e) for e in events))
            t=list(read_trace(p))[0]
            self.assertEqual([m['content'] for m in t['messages']],['PPT','final response'])
            events[2]['message']['content']=[{'type':'toolCall','id':'off-branch','name':'write','arguments':{'path':'x','content':'y'}}]
            p.write_text('\n'.join(json.dumps(e) for e in events))
            with self.assertRaisesRegex(Hold,'off_branch'):list(read_trace(p))

    def test_manifest_hash_and_legacy_ppt_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);d=recover_delivery(trace())[1];(root/'delivery.json').write_text(json.dumps(d))
            m=root/'manifest.json';m.write_text(json.dumps({'documents':[{'id':'t','delivery':'delivery.json'}]}))
            args=SimpleNamespace(manifest=str(m),ppt=None,input_dir=None)
            first=documents(args)[0];self.assertNotIn('input_error',first)
            d['blocks'][0]['text']='different';d['slides'][0]['blocks'][0]['text']='different'
            (root/'delivery.json').write_text(json.dumps(d))
            self.assertNotEqual(first['delivery_sha256'],documents(args)[0]['delivery_sha256'])
            (root/'legacy.pptx').write_bytes(b'legacy')
            m.write_text(json.dumps({'documents':[{'id':'t','ppt':'legacy.pptx'}]}))
            legacy=documents(args)[0];self.assertIn('ppt_sha256',legacy);self.assertNotIn('delivery',legacy)
            m.write_text(json.dumps({'documents':[{'id':'t','ppt':'legacy.pptx','delivery':'delivery.json'}]}))
            with self.assertRaisesRegex(ValueError,'exactly one'):documents(args)

    def test_merge_keeps_preparation_holds_and_missing_run(self):
        prepared={'documents':[{'id':'a','status':'full_review'},{'id':'b','status':'no_content'},{'id':'c','status':'skipped_edit'}]}
        result=merge_results(prepared,{}, {})
        self.assertEqual(len(result['documents']),3)
        self.assertEqual(result['documents'][0]['final_disposition'],'unresolved')
        self.assertIn('missing_review',result['documents'][0]['review_flags'])
        self.assertEqual(result['documents'][1]['policies'],{})
        self.assertEqual(result['documents'][1]['review_flags'],['no_content_extracted'])
        self.assertEqual(result['documents'][1]['content_coverage']['status'],'none')
        self.assertNotIn('policies',result['documents'][2])
        self.assertEqual(result['documents'][2]['final_disposition'],'not_applicable')
        self.assertEqual(result['documents'][2]['content_coverage']['status'],'not_applicable')

    def test_stale_severity_and_missing_content_cannot_pass_merge(self):
        prepared={'documents':[{'id':'a','status':'full_review','delivery_sha256':'a'*64}]}
        review={'documents':[]};severity={'source_report_sha256':digest(review),'documents':{'a':{'summary':{'policies':{'severe_only':'pass'}}}}}
        missing=merge_results(prepared,review,severity)['documents'][0]
        self.assertEqual(missing['policies'],{})
        self.assertEqual(missing['final_disposition'],'unresolved')
        self.assertIn('missing_review',missing['review_flags'])
        severity['source_report_sha256']='bad'
        with self.assertRaisesRegex(ValueError,'source report'):merge_results(prepared,review,severity)

    def test_partial_extraction_keeps_model_policy_and_reports_coverage(self):
        prepared={'documents':[{'id':'a','status':'partial_review','delivery_sha256':'a'*64,
                                'coverage':{'recovered_pages':3,'page_slots':5,'complete':False}}]}
        review={'documents':[{'document':{'id':'a','delivery_sha256':'a'*64},'status':'complete'}]}
        policies={'training_default':'pass','strict_any_error':'exclude','severe_only':'pass'}
        severity={'source_report_sha256':digest(review),'documents':{'a':{'status':'complete','summary':{'policies':policies}}}}
        result=merge_results(prepared,review,severity)['documents'][0]
        self.assertEqual(result['policies'],policies)
        self.assertEqual(result['final_disposition'],'retain')
        self.assertEqual(result['content_coverage'],{'status':'partial','recovered_pages':3,'page_slots':5,'ratio':.6})
        self.assertIn('partial_content_coverage',result['review_flags'])
        prepared['documents'][0]['source_grade']='generator_weak'
        weak=merge_results(prepared,review,severity)['documents'][0]
        self.assertEqual(weak['policies'],policies)
        self.assertEqual(weak['final_disposition'],'unresolved')
        self.assertIn('weak_static_extraction',weak['review_flags'])

    def test_incomplete_execution_can_still_exclude_a_supported_severe_error(self):
        prepared={'documents':[{'id':'a','status':'full_review','delivery_sha256':'a'*64}]}
        review={'documents':[{'document':{'id':'a','delivery_sha256':'a'*64},'status':'incomplete'}]}
        policies={'training_default':'exclude','strict_any_error':'exclude','severe_only':'exclude'}
        severity={'source_report_sha256':digest(review),'documents':{
            'a':{'status':'complete','summary':{'policies':policies}}}}
        result=merge_results(prepared,review,severity)['documents'][0]
        self.assertEqual(result['execution_status'],'incomplete')
        self.assertEqual(result['final_disposition'],'exclude')
        self.assertIn('pipeline_incomplete',result['review_flags'])


class PipelineHandler(BaseHTTPRequestHandler):
    stages=[]
    def log_message(self,*args):pass
    def do_POST(self):
        request=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        data=json.loads(next(m['content'] for m in request['messages'] if m['role']=='user'))
        if 'groups' in data:
            type(self).stages.append('severity');obj={'page_roles':[{'page':1,'role':'content'}],'assessments':[], 'document_impact':{'decision':'not_severe','group_ids':[],'reason':'未检出问题','impact_anchors':[]}}
        elif 'slides' in data:
            type(self).stages.append('scan');obj={'pages_read':[1],'candidates':[{'id':'C1','kind':'internal','anchors':['D1.1'],'question':'2+2=4','keywords':[]}],'omitted_risks':'none'}
        else:
            type(self).stages.append('verify');obj={'items':[{'id':'C1','issues':[{'id':'C1.1','anchors':['D1.1'],'kind':'internal','status':'cleared','claim_relation':'2+2=4','source_relation':'2+2=4','reason':'consistent','calculation':'2+2=4','evidence_ids':[]}]}]}
        response={'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':json.dumps(obj),'reasoning_content':''}}],'usage':{'prompt_tokens':10,'completion_tokens':10,'total_tokens':20}}
        self.send_response(200);self.end_headers();self.wfile.write(json.dumps(response).encode())


class PipelineIntegrationTests(unittest.TestCase):
    def test_prepared_trace_runs_workers_severity_and_resume_without_ppt(self):
        PipelineHandler.stages=[];server=ThreadingHTTPServer(('127.0.0.1',0),PipelineHandler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                root=Path(temp);p=root/'trace.jsonl';p.write_text(json.dumps({'messages':trace()['messages']}))
                prepare_manifest([p],root/'prepared')
                base='http://127.0.0.1:'+str(server.server_port)
                cfg={'judge':{'base_url':base,'api_key_env':'TRACE_TEST_KEY','model':'test','max_tokens':500,'scan_max_tokens':500,'timeout':5},
                     'web':{k:{'url':base+url,'api_key_env':'TRACE_TEST_KEY'} for k,url in [('search','/search'),('reader','/read')]},
                     'execution':{'workers':1,'process_timeout':20},'lite_budget':{'max_web_calls':0,'max_tool_calls':0},
                     'lite_interventions':{'independent_decisions':True}}
                (root/'config.json').write_text(json.dumps(cfg));env=dict(os.environ,TRACE_TEST_KEY='fake')
                command=[sys.executable,str(HERE/'review_lite.py'),'--config',str(root/'config.json'),'--manifest',str(root/'prepared/manifest.json'),'--out',str(root/'review')]
                def run(cmd):
                    result=subprocess.run(cmd,env=env,text=True,capture_output=True,timeout=40)
                    self.assertEqual(result.returncode,0,result.stderr)
                run(command+['--preflight']);self.assertEqual(PipelineHandler.stages,[])
                run(command);self.assertEqual(PipelineHandler.stages,['scan','verify'])
                run(command+['--resume']);self.assertEqual(PipelineHandler.stages,['scan','verify'])
                report=json.loads((root/'review/report.json').read_text());self.assertEqual(report['documents'][0]['status'],'complete')
                self.assertIn('轨迹恢复',(root/'review/report.md').read_text())
                run([sys.executable,str(HERE/'review_severity.py'),'--config',str(root/'config.json'),'--report',str(root/'review/report.json'),
                     '--delivery-root',str(root/'review/documents'),'--out',str(root/'severity'),'--workers','1'])
                self.assertEqual(PipelineHandler.stages,['scan','verify','severity'])
                severity=json.loads((root/'severity/report.json').read_text())
                self.assertEqual(severity['policy_counts']['severe_only']['pass'],1)
                manifest=json.loads((root/'prepared/manifest.json').read_text())
                delivery=root/'prepared'/manifest['documents'][0]['delivery'];data=json.loads(delivery.read_text())
                data['trace_origin']['source_sha256']='c'*64;delivery.write_text(json.dumps(data))
                changed=subprocess.run(command+['--resume'],env=env,text=True,capture_output=True)
                self.assertNotEqual(changed.returncode,0);self.assertEqual(len(PipelineHandler.stages),3)
        finally:server.shutdown();server.server_close()


if __name__=='__main__':unittest.main()
