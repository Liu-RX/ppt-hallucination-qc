import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

HERE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(HERE))
import deepseek_adapter as adapter


class DeepSeekTests(unittest.TestCase):
    def setUp(self):
        self.judge = SimpleNamespace(model='deepseek-v4.1-flash', max_tokens=32768, temperature=0)
        self.messages = [{'role': 'system', 'content': 'Return JSON.'}, {'role': 'user', 'content': 'test'}]

    def test_native_parameters_and_json(self):
        p = adapter.build_payload(self.judge, self.messages)
        self.assertEqual(p['thinking'], {'type': 'enabled'})
        self.assertEqual(p['reasoning_effort'], 'high')
        self.assertEqual(p['response_format'], {'type': 'json_object'})
        self.assertNotIn('temperature', p)
        self.assertNotIn('chat_template_kwargs', p)

    def test_disabled_and_plain_text(self):
        p = adapter.build_payload(self.judge, self.messages, thinking='disabled', json_output=False)
        self.assertEqual(p['thinking'], {'type': 'disabled'})
        self.assertNotIn('reasoning_effort', p)
        self.assertNotIn('response_format', p)

    def test_json_constraint_only_when_tools_disabled(self):
        self.assertNotIn('response_format', adapter.build_payload(self.judge, self.messages, tools=[]))
        self.assertEqual(adapter.build_payload(self.judge, self.messages, tools=[], tool_choice='none')['response_format'], {'type': 'json_object'})

    def test_missing_reasoning_rejected_with_tools(self):
        self.messages.append({'role': 'assistant', 'content': '{}'})
        with self.assertRaisesRegex(ValueError, 'missing native'):
            adapter.build_payload(self.judge, self.messages, tools=[])
        adapter.build_payload(self.judge, self.messages)
        adapter.build_payload(self.judge, self.messages, tools=[], thinking='disabled')

    def test_tool_history_not_mutated(self):
        self.messages += [{'role': 'assistant', 'content': None, 'reasoning_content': 'opaque',
                           'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'x', 'arguments': '{}'}}]},
                          {'role': 'tool', 'tool_call_id': 'c1', 'content': '{}'}]
        before = copy.deepcopy(self.messages)
        p = adapter.build_payload(self.judge, self.messages, tools=[], tool_choice='none')
        self.assertEqual(p['messages'], before)
        self.assertEqual(self.messages, before)
        self.assertEqual(p['tool_choice'], 'none')

    def test_invalid_thinking_fails(self):
        with self.assertRaises(ValueError):
            adapter.build_payload(self.judge, self.messages, thinking='sometimes')

    def test_effort_is_explicit_and_validated(self):
        self.assertEqual(adapter.build_payload(self.judge,self.messages,reasoning_effort='low')['reasoning_effort'],'low')
        with self.assertRaises(ValueError):adapter.build_payload(self.judge,self.messages,reasoning_effort='medium')

    def test_json_mode_adds_required_format_word(self):
        messages = [{'role': 'user', 'content': '返回 {"items":[]}'}]
        p = adapter.build_payload(self.judge, messages)
        self.assertIn('JSON', p['messages'][0]['content'])
        self.assertEqual(messages, [{'role': 'user', 'content': '返回 {"items":[]}'}])


class Response(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self,*args): self.close()


class Opener:
    def __init__(self, events): self.events=list(events);self.calls=0
    def open(self, request, timeout):
        self.calls+=1
        event=self.events.pop(0)
        if isinstance(event,Exception): raise event
        return Response(json.dumps(event).encode())


def http_error(status):
    return urllib.error.HTTPError('http://model',status,'error',{},io.BytesIO(b'{"error":"temporary"}'))


def judge(opener):
    return SimpleNamespace(model='m',max_tokens=100,temperature=0,base='http://model/v1',
                           key='secret',timeout=5,_opener=opener)


def success():
    return {'choices':[{'finish_reason':'stop','message':{'content':'{"ok":true}'}}],
            'usage':{'prompt_tokens':1,'completion_tokens':1,'total_tokens':2}}


class DeepSeekAdapterRetryTests(unittest.TestCase):
    def test_retries_transient_http_errors_then_succeeds(self):
        with tempfile.TemporaryDirectory() as d:
            opener=Opener([http_error(502),http_error(503),success()]);log=Path(d)/'call.json'
            with patch.object(adapter,'from_config',return_value=judge(opener)),patch.object(adapter.time,'sleep') as sleep:
                result=adapter.complete({},[{'role':'user','content':'JSON'}],log,thinking='disabled')
            self.assertEqual(result['usage']['total_tokens'],2);self.assertEqual(opener.calls,3)
            self.assertEqual([c.args[0] for c in sleep.call_args_list],[1,3])
            record=json.loads(log.read_text());self.assertEqual([a['status'] for a in record['attempts']],['failed','failed','complete'])
            self.assertNotIn('secret',log.read_text())

    def test_does_not_retry_nontransient_http_error(self):
        with tempfile.TemporaryDirectory() as d:
            opener=Opener([http_error(400)]);log=Path(d)/'call.json'
            with patch.object(adapter,'from_config',return_value=judge(opener)),patch.object(adapter.time,'sleep') as sleep:
                with self.assertRaisesRegex(ValueError,'HTTP Error 400'):
                    adapter.complete({},[{'role':'user','content':'JSON'}],log,thinking='disabled')
            self.assertEqual(opener.calls,1);sleep.assert_not_called()


if __name__=='__main__':unittest.main()
