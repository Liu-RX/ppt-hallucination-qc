"""DeepSeek-compatible transport for the current content-review pipeline."""
import copy
import json
import socket
import time
import urllib.request
import urllib.error

from runtime import from_config, save


TRANSIENT_HTTP_STATUS = {408, 429, 500, 502, 503, 504}
RETRY_DELAYS = (1, 3)


def build_payload(judge, messages, *, thinking='enabled', tools=None,
                  tool_choice=None, json_output=True, reasoning_effort='high'):
    if thinking not in {'enabled', 'disabled'}:
        raise ValueError('thinking must be enabled or disabled')
    if reasoning_effort not in {'low', 'high', 'max'}:
        raise ValueError('unsupported reasoning effort')
    payload = {'model': judge.model, 'max_tokens': judge.max_tokens,
               'messages': copy.deepcopy(messages), 'thinking': {'type': thinking}}
    if thinking == 'enabled':
        payload['reasoning_effort'] = reasoning_effort
    else:
        payload['temperature'] = judge.temperature
    # Constrain ordinary final answers, not native function arguments. The
    # configured gateway corrupts forced tool arguments when both are enabled.
    if json_output and (tools is None or tool_choice == 'none'):
        payload['response_format'] = {'type': 'json_object'}
        if not any('json' in str(m.get('content', '')).lower() for m in messages
                   if m.get('role') in {'system', 'user'}):
            # JSON mode requires an explicit JSON instruction. Legacy coverage
            # preparation only supplied an object example, without that word.
            payload['messages'].insert(0, {'role': 'system', 'content': '输出必须为有效 JSON 对象。'})
    if tools is not None:
        payload.update(tools=copy.deepcopy(tools), tool_choice=tool_choice or 'auto')
        if thinking == 'enabled':
            # Never invent missing reasoning, and never silently lose it.
            for message in messages:
                if message.get('role') == 'assistant' and 'reasoning_content' not in message:
                    raise ValueError('DeepSeek tool history missing native reasoning_content')
    return payload


def complete(cfg, messages, log_path, *, thinking='enabled', tools=None,
             tool_choice=None, json_output=True, reasoning_effort='high', allow_invalid_json=False):
    judge = from_config(cfg)
    payload = build_payload(judge, messages, thinking=thinking, tools=tools,
                            tool_choice=tool_choice, json_output=json_output,
                            reasoning_effort=reasoning_effort)
    record = {'request': payload, 'started': time.time()}
    save(log_path, record)
    req = urllib.request.Request(judge.base + '/chat/completions',
        data=json.dumps(payload).encode(), method='POST',
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + judge.key})
    attempts = []
    try:
        for attempt in range(len(RETRY_DELAYS) + 1):
            attempt_started = time.time()
            try:
                with judge._opener.open(req, timeout=judge.timeout) as response:
                    raw = json.load(response)
                record['raw_response'] = raw
                record['response'] = {'usage': raw.get('usage', {})}
                choice = raw['choices'][0]
                if choice.get('finish_reason') in {'length', 'content_filter'}:
                    raise ValueError('service finish_reason=' + choice['finish_reason'])
                message = choice['message']
                for call in message.get('tool_calls') or []:
                    if not isinstance(json.loads(call['function']['arguments']), dict):
                        raise ValueError('tool arguments must be a JSON object')
                if not message.get('content') and not message.get('tool_calls'):
                    raise ValueError('empty assistant answer')
                if json_output and not message.get('tool_calls'):
                    try:
                        obj = json.loads(message['content'])
                        if not isinstance(obj, dict):
                            raise ValueError('JSON output must be an object')
                    except (json.JSONDecodeError, ValueError) as exc:
                        if not allow_invalid_json:
                            raise
                        # Caller owns one bounded structure repair; never silently edit text.
                        record['output_validation_error'] = str(exc)
                attempts.append({'status': 'complete', 'elapsed': time.time() - attempt_started})
                record['attempts'] = attempts
                return raw
            except Exception as exc:
                detail = exc.read(4000).decode('utf-8', errors='replace') if isinstance(exc, urllib.error.HTTPError) else ''
                error = (str(exc) + (': ' + detail if detail else '')).replace(judge.key, '[REDACTED]')
                retryable = ((isinstance(exc, urllib.error.HTTPError) and exc.code in TRANSIENT_HTTP_STATUS)
                             or (not isinstance(exc, urllib.error.HTTPError)
                                 and isinstance(exc, (urllib.error.URLError, socket.timeout,
                                                      TimeoutError, ConnectionError))))
                attempts.append({'status': 'failed', 'error': error, 'retryable': retryable,
                                 'elapsed': time.time() - attempt_started})
                record['attempts'] = attempts
                if retryable and attempt < len(RETRY_DELAYS):
                    save(log_path, record)
                    time.sleep(RETRY_DELAYS[attempt])
                    continue
                record['error'] = error
                raise ValueError(error) from None
    finally:
        record['elapsed'] = time.time() - record['started']
        save(log_path, record)
