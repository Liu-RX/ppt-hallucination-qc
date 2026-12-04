"""Prepare bounded, trace-only page inputs. No model, shell execution or workspace reads."""
import argparse
import ast
import copy
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import posixpath
import re
import shlex
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'lib'))
from trace_memory import memory_sources
import xml.etree.ElementTree as ET

VERSION = 'trace-input-4-memory'
WORKSPACE = '/home/ma-user/.openclaw/workspace'
MUTATORS = {'write', 'write_file', 'edit', 'edit_file', 'exec', 'bash', 'shell', 'apply_patch'}
TOOL_ALIASES = {
    'exec_command': 'exec', 'bash': 'bash', 'shell': 'shell', 'exec': 'exec',
    'write': 'write', 'write_file': 'write_file', 'edit': 'edit', 'edit_file': 'edit_file',
    'read': 'read', 'read_file': 'read_file', 'apply_patch': 'apply_patch',
}
TASK_RE = re.compile(r'PPT|幻灯片|演示|presentation|slide|deck|课件|片子', re.I)


class Hold(ValueError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def save(path, obj):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def text(value):
    if isinstance(value, str): return value
    if isinstance(value, list): return '\n'.join(v.get('text', '') for v in value if isinstance(v, dict))
    return ''


def canonical_tool_name(value):
    value = str(value or '')
    return TOOL_ALIASES.get(value.lower(), value)


def task_text(messages):
    """Use the actual task messages, not only a possible environment preamble."""
    return '\n'.join(m.get('content', '') for m in messages
                     if m.get('role') == 'user' and isinstance(m.get('content'), str))


def delivery_targets(value, cwd):
    """Recover delivered PPTX paths while preferring explicit delivery markers."""
    marked = re.findall(r'(?:MEDIA:|\[DELIVERED\])\s*[*`]*(/[^\n|`<>]*?\.pptx)', value, re.I)
    candidates = marked or re.findall(r'(?<![\w])((?:/|[A-Za-z]:[\\/])[^\n`<>|]*?\.pptx)',value,re.I)
    if not candidates:
        candidates = re.findall(r'[`"\']((?:\.\.?/)?[^`"\']+?\.pptx)[`"\']',value,re.I)
    targets = []
    for raw in candidates:
        raw = raw.strip().strip('*`"\'()[]{}，。；;,:：')
        try: target = resolve(raw, cwd, {})
        except Hold: continue
        if target not in targets: targets.append(target)
    return targets


def normalize(message, event_id=None):
    role = message.get('role')
    row = dict(message, role='tool' if role == 'toolResult' else role,
               content=text(message.get('content')), event_id=event_id)
    if role == 'toolResult': row['tool_call_id'] = message.get('toolCallId')
    if role == 'assistant' and isinstance(message.get('content'), list):
        row['tool_calls'] = [{'id': b.get('id'), 'function': {'name': b.get('name'), 'arguments': b.get('arguments', {})}}
                             for b in message['content'] if b.get('type') == 'toolCall']
    row.pop('reasoning_content', None)
    return row


def read_trace(path):
    """Stream converted records; raw sessions are indexed once for their parent chain."""
    path = Path(path)
    file_hash = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''): file_hash.update(chunk)
    with path.open(encoding='utf-8-sig') as stream:
        first = next((json.loads(line) for line in stream if line.strip()), None)
        if first is None: raise Hold('empty_trace')
        if not isinstance(first, dict): raise Hold('invalid_trace_record')
        if isinstance(first.get('messages'), list):
            stream.seek(0)
            for number, line in enumerate(stream, 1):
                if not line.strip(): continue
                obj = json.loads(line)
                if not isinstance(obj.get('messages'), list): raise Hold('mixed_trace_formats')
                source = obj.get('meta_info', {}).get('unique_info', {}).get('path', '')
                yield {'messages': [normalize(m) for m in obj['messages']], 'source': str(path.resolve()),
                       'line': number, 'source_sha256': file_hash.hexdigest(), 'task_source': source,
                       'record_sha256': hashlib.sha256(line.encode()).hexdigest(), 'cwd': WORKSPACE}
            return
        stream.seek(0)
        events = [json.loads(line) for line in stream if line.strip()]
    nodes = {e['id']: e for e in events if e.get('id') and e.get('type') != 'session'}
    leaf = next((e for e in reversed(events) if e.get('type') == 'message'), None)
    if not leaf: raise Hold('unsupported_trace_format: supply converted messages or original session JSONL')
    chain, seen = [], set()
    while leaf:
        if leaf['id'] in seen: raise Hold('cyclic_parent_chain')
        seen.add(leaf['id']); chain.append(leaf)
        parent = leaf.get('parentId')
        if not parent: break
        if parent not in nodes: raise Hold('incomplete_parent_chain')
        leaf = nodes[parent]
    messages = [normalize(e['message'], e['id']) for e in reversed(chain) if e.get('type') == 'message']
    call_ids = {c.get('id') for m in messages for c in m.get('tool_calls', [])}
    for e in events:
        if e.get('type') != 'message' or e.get('id') in seen: continue
        m = normalize(e['message'])
        if any(c.get('id') not in call_ids and canonical_tool_name(c.get('function', {}).get('name')) in MUTATORS
               for c in m.get('tool_calls', [])):
            raise Hold('unresolved_off_branch_side_effects')
    yield {'messages': messages, 'source': str(path.resolve()), 'line': None,
           'source_sha256': file_hash.hexdigest(), 'task_source': str(path),
           'record_sha256': digest(messages), 'cwd': events[0].get('cwd', WORKSPACE)}


def tool_calls(trace):
    responses = {}
    for message in trace['messages']:
        if message.get('role') == 'tool':
            ident = message.get('tool_call_id')
            if ident in responses and responses[ident].get('content') != message.get('content'):
                raise Hold('conflicting_tool_results')
            responses[ident] = message
    seen = {}
    for index, message in enumerate(trace['messages']):
        for call in message.get('tool_calls') or []:
            fn = call.get('function', call); args = fn.get('arguments', {})
            if isinstance(args, str):
                try: args = json.loads(args)
                except ValueError: raise Hold('malformed_tool_arguments')
            if not isinstance(args, dict): raise Hold('invalid_tool_arguments')
            ident = call.get('id')
            if not ident: raise Hold('missing_tool_call_id')
            name = canonical_tool_name(fn.get('name'))
            signature = digest([name, args])
            if ident in seen:
                if seen[ident] != signature: raise Hold('conflicting_tool_call_id')
                continue
            seen[ident] = signature
            reply = responses.get(ident, {}); result = reply.get('content', '')
            exit_code = reply.get('details', {}).get('exitCode')
            failed = reply.get('isError') is True or (isinstance(exit_code, int) and exit_code != 0) or bool(re.search(
                r'Traceback \(most recent call last\)|exited with code [1-9]|"status"\s*:\s*"error"', result))
            confirmed_success = reply.get('isError') is False or bool(re.search(
                r'Successfully (?:wrote|replaced|updated)|exited with code 0|"exitCode"\s*:\s*0', result))
            responded = bool(reply)
            yield {'index': index, 'id': ident, 'event_id': message.get('event_id'), 'name': name,
                   'args': args, 'result': result, 'success': responded and not failed,
                   'confirmed_success': confirmed_success and not failed,
                   'failed': failed, 'responded': responded}


def expand(value, env):
    value = re.sub(r'\$\{(\w+)\}|\$(\w+)', lambda m: env.get(m[1] or m[2], m[0]), value)
    if value.startswith('~/'): value = '/home/ma-user' + value[1:]
    return value


def resolve(value, cwd, env):
    value = expand(value, env)
    if '$' in value or '`' in value: raise Hold('unresolved_path_expression')
    return posixpath.normpath(value if value.startswith('/') else posixpath.join(cwd, value))


def shell_parts(command):
    """Split shell syntax without running it; attach literal heredocs to their headers."""
    cursor = 0
    pattern = re.compile(r'^([^\n]*?)<<(-?)\s*([\'\"]?)([A-Za-z_]\w*)\3([^\n]*)\n', re.M)
    for match in pattern.finditer(command):
        if match.start() < cursor: continue
        if match[2]: raise Hold('unsupported_tab_stripping_heredoc')
        end = re.search(r'^' + re.escape(match[4]) + r'\r?$', command[match.end():], re.M)
        if not end: raise Hold('truncated_heredoc')
        yield command[cursor:match.start()], None, True
        yield match[1] + match[5], command[match.end():match.end()+end.start()], bool(match[3])
        cursor = match.end()+end.end()
    yield command[cursor:], None, True


def patch_operations(payload, cwd, env):
    """Decode literal apply_patch add/update sections without touching the filesystem."""
    lines=payload.splitlines(keepends=True);index=0
    while index<len(lines):
        match=re.match(r'\*\*\* (Add|Update) File:\s*(.+?)\s*$',lines[index].rstrip('\r\n'))
        if not match:index+=1;continue
        action,path=match.groups();index+=1;body=[]
        while index<len(lines) and not lines[index].startswith('*** '):body.append(lines[index]);index+=1
        target=resolve(path,cwd,env)
        if action=='Add':
            value=''.join(line[1:] for line in body if line.startswith('+'))
            yield {'kind':'write','path':target,'text':value}
        else:yield {'kind':'text_patch','path':target,'lines':body}


def apply_text_patch(value, lines):
    hunks=[];old=[];new=[]
    def flush():
        if old or new:hunks.append((''.join(old),''.join(new)));old.clear();new.clear()
    for line in lines:
        if line.startswith('@@'):flush();continue
        if line.startswith(' '):old.append(line[1:]);new.append(line[1:])
        elif line.startswith('-'):old.append(line[1:])
        elif line.startswith('+'):new.append(line[1:])
    flush()
    for before,after in hunks:
        if not before or value.count(before)!=1:return None
        value=value.replace(before,after,1)
    return value


def operations(call, cwd):
    a = call['args']; name = call['name']; path = a.get('path', a.get('file_path', ''))
    if name in {'write', 'write_file'}:
        yield {'kind': 'write', 'path': resolve(path, cwd, {}), 'text': a.get('content', a.get('text'))}; return
    if name in {'edit', 'edit_file'}:
        yield {'kind': 'edit', 'path': resolve(path, cwd, {}), 'edits': a.get('edits', [a])}; return
    if name not in {'exec', 'bash', 'shell'}:
        if name in MUTATORS: yield {'kind': 'unknown', 'code': json.dumps(a, ensure_ascii=False)}
        return
    env = {}; cwd = a.get('cwd', a.get('workdir', cwd))
    for part, payload, quoted in shell_parts(a.get('command', a.get('cmd', ''))):
        lexer = shlex.shlex(part, posix=True, punctuation_chars=';&|\n<>')
        lexer.whitespace = ' \t\r'; lexer.whitespace_split = True
        tokens = list(lexer); segments = []; segment = []
        for token in tokens + ['\n']:
            if re.fullmatch(r'[;&|\n]+', token):
                if segment: segments.append(segment); segment = []
            else: segment.append(token)
        for words in segments:
            while words and re.fullmatch(r'[A-Za-z_]\w*=.*', words[0], re.S):
                key, value = words.pop(0).split('=', 1); env[key] = expand(value, env)
            if not words: continue
            if words[0] == 'cd' and len(words) == 2:
                cwd = resolve(words[1], cwd, env); continue
            cmd = posixpath.basename(words[0])
            if cmd == 'cat' and payload is not None and any(t in words for t in ['>', '>>']):
                op = '>>' if '>>' in words else '>'; pos = words.index(op)
                value = payload if quoted else expand(payload, env)
                yield {'kind': 'append' if op == '>>' else 'write', 'path': resolve(words[pos+1], cwd, env), 'text': value}
            elif re.fullmatch(r'python[\d.]*', cmd) and payload is not None:
                yield {'kind': 'patch', 'code': payload if quoted else expand(payload, env), 'cwd': cwd}
            elif cmd=='apply_patch' and payload is not None:
                yield from patch_operations(payload if quoted else expand(payload,env),cwd,env)
            elif re.fullmatch(r'python[\d.]*', cmd) and len(words)>2 and words[1]=='-c':
                yield {'kind':'patch','code':words[2],'cwd':cwd}
            elif len(words) >= 4 and posixpath.basename(words[1]) == 'render_ppt.js':
                yield {'kind': 'build_json', 'source': resolve(words[2], cwd, env), 'target': resolve(words[3], cwd, env)}
            elif len(words) >= 3 and posixpath.basename(words[1]) == 'svg_to_pptx.py':
                if '-o' not in words or any(x in words for x in ['--native-charts-and-tables', '--native-charts', '--native-tables']):
                    yield {'kind': 'unknown', 'code': expand(' '.join(words), env)}
                else:
                    yield {'kind': 'build_svg', 'source': resolve(words[2], cwd, env),
                           'target': resolve(words[words.index('-o')+1], cwd, env), 'notes': '--no-notes' not in words}
            elif 'convert' in words:
                position=words.index('convert');values=[v for v in words[position+1:] if not v.startswith('-')]
                if len(values)>=2 and values[-1].lower().endswith('.pptx'):
                    yield {'kind':'build_html','source':resolve(values[-2],cwd,env),'target':resolve(values[-1],cwd,env)}
                else:yield {'kind':'unknown','code':expand(' '.join(words),env),'cwd':cwd}
            elif len(words)>=3 and posixpath.basename(words[1])=='ppt_aigc_mark.py':
                args=[v for v in words[2:] if v not in {'2','>','>&','1'}]
                if len(args) not in {1,2}:yield {'kind':'unknown','code':expand(' '.join(words),env)}
                else:yield {'kind':'watermark','source':resolve(args[0],cwd,env),'target':resolve(args[-1],cwd,env)}
            elif cmd in {'cp', 'mv'}:
                values = [v for v in words[1:] if not v.startswith('-')]
                if len(values) == 2:
                    src=resolve(values[0],cwd,env);dst=resolve(values[1],cwd,env)
                    if values[1].endswith('/') or dst in {WORKSPACE,cwd}:dst=posixpath.join(dst,posixpath.basename(src))
                    yield {'kind': 'copy', 'source': src, 'target': dst}
                else: yield {'kind': 'unknown', 'code': expand(' '.join(words), env)}
            elif cmd not in {'echo', 'printf', 'ls', 'stat', 'grep', 'head', 'tail', 'wc', 'find', 'mkdir', 'true'}:
                code = expand(' '.join(words), env)
                yield {'kind': 'unknown', 'code': code, 'cwd': cwd}


def patch_literals(code, files, cwd, origin):
    """Bounded string/JSON patch replay, not a Python or generator interpreter."""
    variables = {}; changed = set(); steps=0
    work={p:dict(s,dirty=list(s['dirty']),origins=list(s.get('origins',[s['origin']]))) for p,s in files.items()}
    def write(p,body):
        if p not in work or not isinstance(body,str):raise ValueError()
        previous=work[p]
        work[p]={'text':body,'origin':origin,'dirty':list(previous['dirty']),'origins':previous['origins']+[origin]}
        changed.add(p);return len(body)
    def value(n):
        if isinstance(n, ast.Constant): return n.value
        if isinstance(n, ast.Name): return variables[n.id]
        if isinstance(n,(ast.List,ast.Tuple)):return [value(v) for v in n.elts]
        if isinstance(n,ast.Dict):return {value(k):value(v) for k,v in zip(n.keys,n.values)}
        if isinstance(n,ast.Subscript):return value(n.value)[value(n.slice)]
        if isinstance(n,ast.Slice):return slice(value(n.lower) if n.lower else None,value(n.upper) if n.upper else None,value(n.step) if n.step else None)
        if isinstance(n,ast.UnaryOp):
            if isinstance(n.op,ast.USub):return -value(n.operand)
            if isinstance(n.op,ast.Not):return not value(n.operand)
        if isinstance(n,ast.BinOp):
            a,b=value(n.left),value(n.right)
            if isinstance(n.op,ast.Add):return a+b
            if not isinstance(a,(int,float)) or not isinstance(b,(int,float)):raise ValueError()
            if isinstance(n.op,ast.Sub):return a-b
            if isinstance(n.op,ast.Mult):return a*b
            if isinstance(n.op,ast.Div):return a/b
        if isinstance(n,ast.JoinedStr):return ''.join(value(v) for v in n.values)
        if isinstance(n,ast.FormattedValue):
            v=value(n.value)
            if n.conversion==114:v=repr(v)
            elif n.conversion==115:v=str(v)
            return format(v,value(n.format_spec) if n.format_spec else '')
        if isinstance(n,ast.Compare) and len(n.ops)==1:
            a,b=value(n.left),value(n.comparators[0]);op=n.ops[0]
            if isinstance(op,ast.Eq):return a==b
            if isinstance(op,ast.NotEq):return a!=b
            if isinstance(op,ast.In):return a in b
            if isinstance(op,ast.NotIn):return a not in b
            if isinstance(op,ast.Gt):return a>b
            if isinstance(op,ast.Lt):return a<b
            if isinstance(op,ast.GtE):return a>=b
            if isinstance(op,ast.LtE):return a<=b
        if isinstance(n,ast.BoolOp):
            for part in n.values:
                result=value(part)
                if isinstance(n.op,ast.And) and not result:return result
                if isinstance(n.op,ast.Or) and result:return result
            return result
        if isinstance(n, ast.Call):
            args = [value(x) for x in n.args]
            kw={k.arg:value(k.value) for k in n.keywords if k.arg}
            if isinstance(n.func, ast.Name) and n.func.id in {'open', 'Path'}:
                return ('file', resolve(args[0], cwd, {}))
            if isinstance(n.func,ast.Name) and n.func.id=='len':return len(args[0])
            if isinstance(n.func,ast.Name) and n.func.id in {'str','int','float'}:return {'str':str,'int':int,'float':float}[n.func.id](*args)
            if isinstance(n.func,ast.Name) and n.func.id=='enumerate':return list(enumerate(*args))
            if isinstance(n.func, ast.Attribute):
                if isinstance(n.func.value,ast.Name) and n.func.value.id=='json':
                    if n.func.attr=='load':return json.loads(work[args[0][1]]['text'])
                    if n.func.attr=='loads':return json.loads(args[0])
                    if n.func.attr=='dump':return write(args[1][1],json.dumps(args[0],**kw))
                    if n.func.attr=='dumps':return json.dumps(args[0],**kw)
                owner = value(n.func.value)
                if isinstance(owner, tuple) and owner[0] == 'file':
                    p = owner[1]
                    if n.func.attr in {'read', 'read_text'}: return work[p]['text']
                    if n.func.attr in {'write', 'write_text'}:
                        return write(p,args[0])
                if isinstance(owner,str) and n.func.attr in {'replace','endswith','startswith','strip','lower'}:
                    return getattr(owner,n.func.attr)(*args,**kw)
                if isinstance(owner,dict) and n.func.attr=='get':return owner.get(*args)
                if isinstance(owner,dict) and n.func.attr in {'items','values','keys'}:return list(getattr(owner,n.func.attr)())
                if isinstance(owner,dict) and n.func.attr=='update':return owner.update(*args,**kw)
                if isinstance(owner,list) and n.func.attr in {'append','extend'}:
                    if len(owner)>1000:raise ValueError()
                    return getattr(owner,n.func.attr)(*args)
        raise ValueError()
    def assign(n,v):
        if isinstance(n,ast.Name):variables[n.id]=v
        elif isinstance(n,ast.Subscript):value(n.value)[value(n.slice)]=v
        elif isinstance(n,(ast.Tuple,ast.List)) and len(n.elts)==len(v):
            for target,item in zip(n.elts,v):assign(target,item)
        else:raise ValueError()
    def statements(body):
        nonlocal steps
        for n in body:
            steps+=1
            if steps>20000:raise ValueError()
            if isinstance(n,ast.Assign):
                v=value(n.value)
                for target in n.targets:assign(target,v)
            elif isinstance(n,ast.AugAssign) and isinstance(n.op,ast.Add):assign(n.target,value(n.target)+value(n.value))
            elif isinstance(n,ast.Delete):
                for target in n.targets:
                    if not isinstance(target,ast.Subscript):raise ValueError()
                    del value(target.value)[value(target.slice)]
            elif isinstance(n,ast.For):
                seq=value(n.iter)
                if not isinstance(seq,(list,tuple)) or len(seq)>1000:raise ValueError()
                for item in seq:assign(n.target,item);statements(n.body)
            elif isinstance(n,ast.If):statements(n.body if value(n.test) else n.orelse)
            elif isinstance(n,ast.Assert):
                if not value(n.test):raise ValueError()
            elif isinstance(n,ast.With):
                for item in n.items:
                    handle=value(item.context_expr)
                    if not isinstance(handle,tuple) or handle[0]!='file':raise ValueError()
                    if item.optional_vars:assign(item.optional_vars,handle)
                statements(n.body)
            elif isinstance(n,ast.Expr):
                if isinstance(n.value,ast.Call) and isinstance(n.value.func,ast.Name) and n.value.func.id=='print':continue
                value(n.value)
            elif not isinstance(n,(ast.Import,ast.ImportFrom,ast.Pass)):raise ValueError()
    try:
        statements(ast.parse(code).body)
    except (SyntaxError, ValueError, KeyError, TypeError, IndexError, ZeroDivisionError, OverflowError):
        return False, changed
    for p in changed:files[p]=work[p]
    return True, changed


def written_paths(code,cwd):
    """Recognize actual write targets, including metadata-only logging scripts."""
    known={};targets=set();unknown=False
    try:tree=ast.parse(code)
    except SyntaxError:return None
    def literal(n):
        if isinstance(n,ast.Constant):return n.value
        if isinstance(n,ast.Name):return known[n.id]
        if isinstance(n,ast.BinOp) and isinstance(n.op,ast.Add):return literal(n.left)+literal(n.right)
        raise ValueError()
    for n in ast.walk(tree):
        try:
            if isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Name):
                try:known[n.targets[0].id]=literal(n.value)
                except (KeyError,ValueError,TypeError):pass
            if not isinstance(n,ast.Call):continue
            pure_names={'open','Path','print','len','str','int','float','list','dict','range','enumerate','Presentation'}
            pure_methods={'load','loads','dump','dumps','read','read_text','write','write_text','save','replace',
                          'get','endswith','startswith','strip','lower','append','extend','update','getsize',
                          'now','strftime','ZipFile','namelist','keys','values','items'}
            if isinstance(n.func,ast.Name) and n.func.id not in pure_names:unknown=True
            if isinstance(n.func,ast.Attribute) and n.func.attr not in pure_methods:unknown=True
            if isinstance(n.func,ast.Name) and n.func.id=='open':
                mode=literal(n.args[1]) if len(n.args)>1 else next((literal(k.value) for k in n.keywords if k.arg=='mode'),'r')
                if any(c in mode for c in 'wa+x'):targets.add(resolve(literal(n.args[0]),cwd,{}))
            elif isinstance(n.func,ast.Attribute) and n.func.attr=='save':targets.add(resolve(literal(n.args[0]),cwd,{}))
            elif isinstance(n.func,ast.Attribute) and n.func.attr=='write_text':
                owner=n.func.value
                if isinstance(owner,ast.Call) and isinstance(owner.func,ast.Name) and owner.func.id=='Path':targets.add(resolve(literal(owner.args[0]),cwd,{}))
                else:unknown=True
        except (KeyError,ValueError,TypeError,IndexError):unknown=True
    return None if unknown else targets


def unknown_effect(code, files, outputs, reason, cwd=WORKSPACE):
    write_signal = bool(re.search(r'write|dump|replace|\.save\(|writestr|sed\s+-i|(?:^|\s)rm\s|apply_patch|finalize_svg', code, re.I))
    script = re.search(r'(?:python[\d.]*|node)\s+(\S+\.(?:py|js))', code)
    readers = {'check_pptx.py','pptx_delivery_check.py','check_layout_bounds.py','check_chart_contract.py',
               'content_check.py','chart_check.py','consistency_check.py','svg_quality_checker.py','render_slides.py','render_and_review.py'}
    if script and posixpath.basename(script[1]) not in readers:
        write_signal = True
        try: script_state = files.get(resolve(script[1], cwd, {}))
        except Hold: script_state = None
        if script_state: code += '\n' + script_state['text']
    if not write_signal: return
    targets=written_paths(code,cwd) if reason=='unsupported_python_modification' else None
    # Paths in a script are only matched against already reconstructed inputs;
    # never read an actual historical file to fill a gap.
    for path, state in list(files.items()) + list(outputs.items()):
        affected=path in targets if targets is not None else (path in code or posixpath.basename(path) in code or ('finalize_svg' in code and path.endswith('.svg')))
        if affected:
            state.setdefault('dirty', []).append(reason)


def strings(value):
    if isinstance(value, str): return value
    if isinstance(value, (int, float)): return str(value)
    if isinstance(value, list): return ''.join(strings(v.get('text', '')) if isinstance(v, dict) else strings(v) for v in value)
    raise Hold('unsupported_text_value')


def pages_from_json(state):
    try: slides = json.loads(state['text'])['slides']
    except (ValueError, KeyError, TypeError): raise Hold('invalid_slide_json')
    if not isinstance(slides, list) or not slides: raise Hold('empty_slide_json')
    pages = []
    for slide in slides:
        if not isinstance(slide, dict) or not isinstance(slide.get('objects'), list): raise Hold('planning_json_not_renderer_content')
        blocks = []; images = 0
        for index, obj in enumerate(slide['objects']):
            if not isinstance(obj, dict):
                raise Hold('unsupported_page_object')
            kind = obj.get('kind', obj.get('type'))
            if 'text' in obj: blocks.append(('body', strings(obj['text']), f'/objects/{index}/text'))
            elif kind in {'table', 'chart'}:
                data = {k:v for k,v in obj.items() if k in {'title', 'data', 'rows', 'series', 'labels', 'columns', 'units'}}
                if not data: raise Hold('missing_' + kind + '_data')
                if any(isinstance(v,str) and re.search(r'\.(?:json|csv|xlsx?)$',v) for v in data.values()):
                    raise Hold('unresolved_' + kind + '_data_reference')
                blocks.append((kind, json.dumps(data, ensure_ascii=False), f'/objects/{index}'))
            elif kind in {'image', 'picture'}: images += 1
            elif kind not in {'shape', 'line', 'icon'}: raise Hold('unsupported_page_object')
        if slide.get('notes'): blocks.append(('notes', strings(slide['notes']), '/notes'))
        pages.append((blocks, images))
    return pages


def pages_from_svg(files, project, notes):
    prefix = project.rstrip('/') + '/svg_output/'
    chosen = [(p, s) for p, s in files.items() if p.startswith(prefix) and p.endswith('.svg')]
    if any(p.startswith(project.rstrip('/')+'/svg_final/') for p in files): raise Hold('unsupported_svg_finalization')
    chosen.sort()
    indices = [int(re.match(r'(\d+)', posixpath.basename(p))[1]) if re.match(r'\d+', posixpath.basename(p)) else -1 for p,_ in chosen]
    if not indices or indices != list(range(1, len(indices)+1)): raise Hold('missing_or_ambiguous_svg_pages')
    if notes: raise Hold('svg_notes_dependency_not_supported: use explicit --no-notes builds')
    pages = []
    for path, state in chosen:
        if state['dirty']: raise Hold('unreplayed_svg_modification')
        try: root = ET.fromstring(state['text'])
        except ET.ParseError: raise Hold('malformed_svg')
        blocks = [('body', ''.join(n.itertext()), (path, f'/text/{i}'))
                  for i,n in enumerate(n for n in root.iter() if n.tag.split('}')[-1] == 'text')]
        images = sum(n.tag.split('}')[-1] == 'image' for n in root.iter())
        pages.append((blocks, images))
    return pages


REVIEWABLE = {'ready', 'full_review', 'partial_review', 'conflict_review'}


def validate_delivery(delivery):
    if not isinstance(delivery, dict) or delivery.get('trace_origin', {}).get('status') not in REVIEWABLE: raise ValueError('prepared delivery is not reviewable')
    slides = delivery.get('slides'); blocks = delivery.get('blocks'); limits = delivery.get('limitations')
    if not isinstance(slides, list) or not slides or not isinstance(blocks, list) or not isinstance(limits, list): raise ValueError('invalid prepared delivery structure')
    ids = set(); flat = []
    for page, slide in enumerate(slides, 1):
        if slide.get('page') != page or not isinstance(slide.get('blocks'), list): raise ValueError('invalid page order')
        for b in slide['blocks']:
            if b.get('page') != page or not isinstance(b.get('block_id'), str) or b['block_id'] in ids: raise ValueError('invalid block identity')
            if b.get('kind') not in {'body', 'notes', 'chart', 'table'} or not isinstance(b.get('text'), str) or not b['text'].strip(): raise ValueError('invalid page block')
            ids.add(b['block_id']); flat.append(b)
    if flat != blocks or not flat: raise ValueError('inconsistent or empty block index')
    origin = delivery['trace_origin']
    if origin.get('adapter_version') != VERSION or not re.fullmatch(r'[a-f0-9]{64}', origin.get('source_sha256', '')): raise ValueError('invalid trace provenance')
    if set(origin.get('block_sources', {})) != ids: raise ValueError('missing block provenance')
    return delivery


def _recover_strict(trace):
    messages = trace['messages']; user = task_text(messages)
    source = trace['task_source']
    if re.search(r'\bedit[_/-]|已有\s*PPT|修改.{0,8}(?:PPT|幻灯片)|(?:调整|修改).{0,8}第\s*\d+\s*页', source + '\n' + user, re.I):
        return 'skipped_edit', None, [], 'editing_task'
    if not TASK_RE.search(user): raise Hold('uncertain_task_kind')
    final = '\n'.join([m['content'] for m in messages if m.get('role')=='assistant' and m['content'].strip()][-3:])
    references = delivery_targets(final,trace['cwd'])
    if not references: raise Hold('no_explicit_delivery_target')
    targets = set(references)
    if len(targets) != 1: raise Hold('multiple_delivery_targets')
    target = targets.pop(); calls = list(tool_calls(trace)); files = {}; outputs = {}; generated = set(); materials = []
    for call in calls:
        name = call['name']; a = call['args']
        if name in {'read', 'read_file'} and call['success']:
            p = a.get('path', a.get('file_path', '')); body = call['result']
            if (re.search(r'_(?:syn|imp|gov)_[a-f0-9]{8}\.md$|[a-z]+_\d{2}_\d_.*\.md$', p)
                    and 'truncated' not in body.lower()): materials.append({'id':p,'kind':'original_material','text':body})
        if name not in MUTATORS: continue
        origin = {'message':call['index'],'event_id':call['event_id'],'tool_call_id':call['id']}
        try:
            ops = list(operations(call, trace['cwd']))
        except (ValueError, IndexError) as exc:
            unknown_effect(json.dumps(a,ensure_ascii=False),files,outputs,'unsupported_shell_syntax')
            continue
        for op in ops:
            kind = op['kind']; path = op.get('path')
            if path: generated.add(path)
            if call['failed']:
                if path in files:files[path]['dirty'].append('failed_write_may_be_partial')
                affected=op.get('target') or path
                if affected in outputs:outputs[affected]['dirty'].append('failed_later_artifact_operation')
                if kind in {'patch','unknown'}:unknown_effect(op['code'],files,outputs,'failed_modification',op.get('cwd',trace['cwd']))
                continue
            if not call['confirmed_success']:
                if path and path in files: files[path]['dirty'].append('unconfirmed_tool_result')
                affected = path or op.get('target')
                if affected in outputs: outputs[affected]['dirty'].append('unconfirmed_tool_result')
                unknown_effect(json.dumps(a,ensure_ascii=False),files,outputs,'unconfirmed_tool_result')
                continue
            if kind in {'write','append'}:
                if not isinstance(op['text'],str): raise Hold('nontext_file_write')
                if kind=='append' and path not in files: files[path]={'text':'','origin':origin,'dirty':['missing_append_base'],'origins':[]}
                old=files.get(path, {})
                files[path]={'text':(old.get('text','') if kind=='append' else '')+op['text'],
                             'origin':origin,'dirty':old.get('dirty',[]) if kind=='append' else [],
                             'origins':(old.get('origins',[]) if kind=='append' else [])+[origin]}
                if path in outputs: outputs[path]['dirty'].append('artifact_overwritten')
            elif kind=='edit':
                if path in outputs: outputs[path]['dirty'].append('artifact_edited')
                if path not in files: continue
                for edit in op['edits']:
                    old=edit.get('oldText',edit.get('old_string')); new=edit.get('newText',edit.get('new_string'))
                    if not isinstance(old,str) or not isinstance(new,str) or not old or files[path]['text'].count(old)!=1:
                        files[path]['dirty'].append('nonunique_edit'); continue
                    files[path]['text']=files[path]['text'].replace(old,new,1); files[path]['origin']=origin
                    files[path].setdefault('origins',[]).append(origin)
            elif kind=='text_patch':
                if path not in files:continue
                updated=apply_text_patch(files[path]['text'],op['lines'])
                if updated is None:files[path]['dirty'].append('unreplayed_text_patch')
                else:
                    files[path]['text']=updated;files[path]['origin']=origin
                    files[path].setdefault('origins',[]).append(origin)
            elif kind=='patch':
                okay,changed=patch_literals(op['code'],files,op['cwd'],origin)
                generated.update(changed)
                if not okay: unknown_effect(op['code'],files,outputs,'unsupported_python_modification',op['cwd'])
            elif kind.startswith('build_'):
                try:
                    if 'truncated' in call['result'].lower(): raise Hold('truncated_build_result')
                    if kind=='build_json':
                        state=files.get(op['source'])
                        if not state or state['dirty']: raise Hold('missing_or_dirty_build_input')
                        pages=pages_from_json(state)
                    elif kind=='build_html':
                        pages,issues=_html_candidate(files,op['source'])
                        if issues:raise Hold('; '.join(issues))
                    else: pages=pages_from_svg(files,op['source'],op['notes'])
                    counts=[int(n) for n in re.findall(r'(?:slides|pages)\s*[:=]\s*(\d+)',call['result'],re.I)]
                    counts += [int(n) for n in re.findall(r'(\d+)\s*(?:slides\b|pages\b|页)',call['result'],re.I)]
                    if counts and any(n!=len(pages) for n in counts): raise Hold('build_page_count_mismatch')
                    inputs = {p:s for p,s in files.items() if p==op['source'] or p.startswith(op['source'].rstrip('/')+'/')}
                    versions = {p:{'sha256':hashlib.sha256(s['text'].encode()).hexdigest(),
                                   'events':copy.deepcopy(s.get('origins',[s['origin']]))} for p,s in inputs.items()}
                    outputs[op['target']]={'pages':pages,'origin':origin,'source':op['source'],'versions':versions,'dirty':[]}
                except Hold as exc: outputs[op['target']]={'dirty':[str(exc)]}
            elif kind=='copy':
                if op['source'] in files:
                    files[op['target']]=copy.deepcopy(files[op['source']])
                    files[op['target']].setdefault('origins',[]).append(origin)
                if op['source'] in outputs: outputs[op['target']]=copy.deepcopy(outputs[op['source']])
                elif op['target'] in outputs: outputs[op['target']]['dirty'].append('unknown_artifact_copy')
            elif kind=='watermark':
                if op['source'] in outputs:
                    outputs[op['target']]=copy.deepcopy(outputs[op['source']])
                    if 'pages' in outputs[op['target']]:
                        outputs[op['target']]['pages'][0][0].append(('body','内容由AI生成','/standard-aigc-mark'))
                    outputs[op['target']]['watermark_origin']=origin
            else: unknown_effect(op['code'],files,outputs,'unmodeled_modification',op.get('cwd',trace['cwd']))
    recipe=outputs.get(target)
    if not recipe: raise Hold('no_supported_successful_build_for_target')
    if recipe['dirty']: raise Hold('; '.join(dict.fromkeys(recipe['dirty'])))
    slides=[]; sources={}
    for page,(chunks,images) in enumerate(recipe['pages'],1):
        blocks=[]
        for kind,body,pointer in chunks:
            if not body.strip(): continue
            bid=f'D{page}.{len(blocks)+1}'
            blocks.append({'block_id':bid,'page':page,'kind':kind,'text':body})
            if pointer=='/standard-aigc-mark':sources[bid]=dict(recipe['watermark_origin'],source_path='standard:ppt_aigc_mark.py',pointer=pointer)
            else:
                source_path, location = pointer if isinstance(pointer,tuple) else (recipe['source'],f'/slides/{page-1}'+pointer)
                sources[bid]=dict(source_path=source_path,pointer=location,**recipe['versions'][source_path])
        slides.append({'page':page,'blocks':blocks,'image_count':images})
    delivery={'slides':slides,'blocks':[b for s in slides for b in s['blocks']],
              'limitations':['Trace-recovered build input; rendered PPT unavailable. Images and unsupported visual relationships are not verified.'],
              'trace_origin':{k:trace[k] for k in ['source','line','source_sha256','record_sha256']}}
    delivery['trace_origin'].update(status='full_review',adapter_version=VERSION,target=target,
                                    build=recipe['origin'],block_sources=sources)
    validate_delivery(delivery)
    materials=[m for m in materials if m['id'] not in generated]
    return 'full_review',delivery,materials,''


class _LooseSvgText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.depth=0; self.current=[]; self.blocks=[]
    def handle_starttag(self, tag, attrs):
        if tag.lower()=='text': self.depth+=1
    def handle_endtag(self, tag):
        if tag.lower()=='text' and self.depth:
            self.depth-=1
            if not self.depth:
                self.blocks.append(''.join(self.current)); self.current=[]
    def handle_data(self, data):
        if self.depth: self.current.append(data)


class _HtmlPageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.hidden=0; self.values=[]; self.images=0
    def handle_starttag(self, tag, attrs):
        tag=tag.lower()
        if tag in {'script','style','noscript','template'}: self.hidden+=1
        if tag=='img': self.images+=1
    def handle_endtag(self, tag):
        if tag.lower() in {'script','style','noscript','template'} and self.hidden:self.hidden-=1
    def handle_data(self, data):
        value=re.sub(r'\s+',' ',data).strip()
        if not self.hidden and value:self.values.append(value)


def _html_candidate(files, directory):
    chosen=[(p,s) for p,s in files.items() if posixpath.dirname(p)==directory and p.lower().endswith(('.html','.htm'))]
    if not chosen:raise Hold('no_html_pages')
    numbered=[]
    for order,(path,state) in enumerate(sorted(chosen),1):
        stem=posixpath.splitext(posixpath.basename(path))[0]
        match=re.search(r'(?:^|[-_])(?:slide|page|p)?[-_]?(\d+)$',stem,re.I)
        numbered.append((int(match[1]) if match else order,path,state))
    numbers=[n for n,_,_ in numbered]
    issues=[]
    if len(set(numbers))!=len(numbers) or max(numbers)>len(numbers)*3:
        numbered=[(i,p,s) for i,(_,p,s) in enumerate(numbered,1)];issues.append('ambiguous_html_page_numbers')
    maximum=max(n for n,_,_ in numbered);pages=[([],0) for _ in range(maximum)]
    if sorted(set(n for n,_,_ in numbered))!=list(range(1,maximum+1)):issues.append('missing_html_pages')
    for number,path,state in numbered:
        reader=_HtmlPageText();reader.feed(state['text'])
        body='\n'.join(dict.fromkeys(reader.values))
        blocks=[('body',body,(path,'/visible-text'))] if body.strip() else []
        pages[number-1]=(blocks,reader.images);issues.extend(state.get('dirty',[]))
    if not any(blocks for blocks,_ in pages):raise Hold('html_pages_have_no_visible_text')
    return pages,list(dict.fromkeys(issues))


def _readback_pages(value):
    matches=list(re.finditer(r'(?im)(?:^|\n)\s*(?:slide|page)\s*0*(\d+)\s*[-:：]\s*',value))
    if not matches:return []
    maximum=max(int(match[1]) for match in matches)
    if maximum>60:return []
    pages=[([],0) for _ in range(maximum)]
    for index,match in enumerate(matches):
        body=value[match.end():matches[index+1].start() if index+1<len(matches) else len(value)].strip()
        body=re.sub(r'\s+-\s+','\n',body)
        # Validators often emit slide-numbered diagnostics that are not page
        # prose. Keep real text following a compact prefix, then reject common
        # geometry, font, character-count and assertion-only outputs.
        body=re.sub(r'(?is)^\s*(?:shapes=\d+\s+tables=\d+\s+pics=\d+|\d+\s+words?)\s*\|\s*','',body)
        diagnostic=(
            r'^\d+\s+chars?$', r'^CJK(?:=|\s+)\d+(?:\s+latin/digit=\d+\s+total=\d+)?$',
            r'^\d+\s+shapes?,\s*\d+\s+text$', r'^text extent\b', r'^size\s+\d+x\d+\b',
            r'^font size\b', r'^\d+\s+text shapes?,\s*pitfall=', r'^\d+\s+objs?,\s*dups?:',
            r'^tables=\d+\s+rows=\d+\s+cols=\d+\s+header:',
        )
        if (any(re.search(pattern,body,re.I|re.S) for pattern in diagnostic)
                or re.match(r'^CJK(?:=|\s+)\d+\b',body,re.I)
                or '/dev/null: Permission denied' in body
                or re.search(r'looking for\s*["\']|\bshape details\s*:',body,re.I)
                or re.search(r'\bfooter-top:.*\boverlaps?:',body,re.I|re.S)):
            body=''
        if body:pages[int(match[1])-1]=([('body',body,('/artifact-readback',f'/slide/{int(match[1])}'))],0)
    recovered=[blocks[0][1] for blocks,_ in pages if blocks]
    # A cover or one terse debug line cannot represent the important content
    # of a deck. Partial multi-page output and one dense content page remain
    # eligible for review.
    return pages if recovered and sum(map(len,recovered))>=240 else []


def _svg_candidate(files, directory):
    """Recover every numbered SVG page; preserve holes as empty page slots."""
    chosen=[(p,s) for p,s in files.items() if posixpath.dirname(p)==directory and p.endswith('.svg')]
    numbered=[]; issues=[]
    for order,(path,state) in enumerate(sorted(chosen),1):
        match=re.match(r'(\d+)',posixpath.basename(path)); number=int(match[1]) if match else order
        numbered.append((number,path,state))
    if not numbered: raise Hold('no_svg_pages')
    if len({n for n,_,_ in numbered})!=len(numbered): issues.append('ambiguous_svg_page_numbers')
    maximum=max(n for n,_,_ in numbered); pages=[([],0) for _ in range(maximum)]
    if sorted({n for n,_,_ in numbered})!=list(range(1,maximum+1)):issues.append('missing_svg_pages')
    for number,path,state in numbered:
        try:
            root=ET.fromstring(state['text'])
            values=[''.join(n.itertext()) for n in root.iter() if n.tag.split('}')[-1]=='text']
            images=sum(n.tag.split('}')[-1]=='image' for n in root.iter())
        except ET.ParseError:
            reader=_LooseSvgText();reader.feed(state['text']);values=reader.blocks;images=0
            issues.append('malformed_svg_tolerant_text_only')
        blocks=[('body',value,(path,f'/text/{i}')) for i,value in enumerate(values) if value.strip()]
        pages[number-1]=(blocks,images)
        issues.extend(state.get('dirty',[]))
    return pages,list(dict.fromkeys(issues))


def _literal_strings(node, known):
    if isinstance(node,ast.Constant) and isinstance(node.value,(str,int,float)):return [str(node.value)]
    if isinstance(node,ast.Name):return known.get(node.id,[])
    if isinstance(node,(ast.List,ast.Tuple,ast.Set)):
        return [v for item in node.elts for v in _literal_strings(item,known)]
    if isinstance(node,ast.Dict):
        return [v for item in node.values if item for v in _literal_strings(item,known)]
    if isinstance(node,ast.JoinedStr):
        return [''.join(v.value if isinstance(v,ast.Constant) and isinstance(v.value,str) else '{value}' for v in node.values)]
    if isinstance(node,ast.BinOp) and isinstance(node.op,ast.Add):
        left=_literal_strings(node.left,known);right=_literal_strings(node.right,known)
        return [left[0]+right[0]] if len(left)==len(right)==1 else left+right
    return []


def _content_literals(node, known):
    if isinstance(node,ast.Dict):
        values=[]
        content_keys={'text','title','subtitle','body','bullets','rows','data','series','labels','columns','notes','label','caption','source'}
        container_keys={'objects','slides','pages','cards','stats','items','content'}
        for key,value in zip(node.keys,node.values):
            name=key.value.lower() if isinstance(key,ast.Constant) and isinstance(key.value,str) else ''
            if name in content_keys:values.extend(_literal_strings(value,known))
            elif name in container_keys:values.extend(_content_literals(value,known))
        return values
    if isinstance(node,(ast.List,ast.Tuple)):
        return [value for item in node.elts for value in _content_literals(item,known)]
    return _literal_strings(node,known)


def _content_string(value):
    value=str(value).strip()
    if not value or re.fullmatch(r'#?[0-9A-Fa-f]{6,8}',value):return False
    if '{value}' in value or re.search(r'\b(?:Noto|Calibri|Arial|SimHei|CJK\s+SC)\b',value,re.I):return False
    if value.lower() in {'arial','calibri','microsoft yahei','微软雅黑','left','right','center','middle','top','bottom','object','objects'}:return False
    if re.fullmatch(r'[A-Za-z_][\w.]*\.(?:png|jpe?g|svg|pptx|json|py|js)',value,re.I):return False
    if re.match(r'^(?:txt|fig|chart|shape|line|box|img|icon|tbl)[-_]P?\d',value,re.I):return False
    if re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{2,}',value) and ('-' in value or '_' in value):return False
    return len(value)>=2


def _python_pages(code, source):
    """Static text-sink extraction only; never executes recovered generator code."""
    try:tree=ast.parse(code)
    except SyntaxError:return [],['malformed_python_generator']
    functions={n.name:n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
    builders=set()
    for name,node in functions.items():
        if any(isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and (
                n.func.attr=='add_slide' or (n.func.attr=='append' and isinstance(n.func.value,ast.Name)
                                             and n.func.value.id.lower() in {'slides','pages'})) for n in ast.walk(node)):
            builders.add(name)
        elif re.fullmatch(r'(?:p|page|slide)[-_]?\d+',name,re.I) and any(
                isinstance(n,ast.Dict) and any(isinstance(k,ast.Constant) and k.value=='text' for k in n.keys)
                for n in ast.walk(node)):
            builders.add(name)
    changed=True
    while changed:
        changed=False
        for name,node in functions.items():
            if name not in builders and any(isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id in builders for n in ast.walk(node)):
                builders.add(name);changed=True
    runtime=[]
    def visit(node):
        if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):return
        if isinstance(node,(ast.Call,ast.Assign,ast.AnnAssign)):runtime.append(node)
        for child in ast.iter_child_nodes(node):visit(child)
    for node in tree.body:visit(node)
    def slide_assignment(n):
        targets=n.targets if isinstance(n,ast.Assign) else [n.target] if isinstance(n,ast.AnnAssign) else []
        value=n.value if isinstance(n,(ast.Assign,ast.AnnAssign)) else None
        return isinstance(value,ast.Dict) and any(isinstance(t,ast.Name) and t.id.lower() in {'slide','sl','page'} for t in targets)
    def boundary(n, include_append=True):
        if slide_assignment(n):return True
        if not isinstance(n,ast.Call):return False
        if isinstance(n.func,ast.Name) and n.func.id in builders:return True
        return isinstance(n.func,ast.Attribute) and (n.func.attr=='add_slide' or (
            include_append and n.func.attr=='append' and isinstance(n.func.value,ast.Name) and n.func.value.id.lower() in {'slides','pages'}))
    has_assignments=any(slide_assignment(n) for n in runtime)
    invocations=[n for n in runtime if boundary(n,include_append=not has_assignments)]
    boundaries=sorted(dict.fromkeys(n.lineno for n in invocations))
    if not boundaries:return [],['no_python_slide_boundaries']
    known={}
    for n in ast.walk(tree):
        if isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Name):
            values=_literal_strings(n.value,known)
            if values:known[n.targets[0].id]=values
    sinks={'add_text','addtext','add_title','add_subtitle','add_body','add_label','add_table','add_chart','add_notes','set_text'}
    content_name_parts=('text','title','header','footer','para','note','label','caption','source','series','cell')
    found=[[] for _ in boundaries]
    def page_for(line):
        eligible=[i for i,start in enumerate(boundaries) if start<=line]
        return eligible[-1] if eligible else None
    for n in ast.walk(tree):
        values=[]
        kind='body'
        if isinstance(n,(ast.Assign,ast.AnnAssign)):
            targets=n.targets if isinstance(n,ast.Assign) else [n.target]
            if any(isinstance(t,ast.Attribute) and t.attr.lower() in {'text','title','subtitle','notes'} for t in targets):
                values=_literal_strings(n.value,known)
                if any(isinstance(t,ast.Attribute) and t.attr.lower()=='notes' for t in targets):kind='notes'
            elif isinstance(n.value,ast.Dict):values=_content_literals(n.value,known)
        elif isinstance(n,ast.Call):
            name=(n.func.attr if isinstance(n.func,ast.Attribute) else n.func.id if isinstance(n.func,ast.Name) else '').lower()
            if boundary(n) or name in sinks or any(part in name for part in content_name_parts):
                values=[v for arg in list(n.args)+[k.value for k in n.keywords] for v in _literal_strings(arg,known)]
                if 'note' in name:kind='notes'
            elif name=='append' and any(isinstance(arg,ast.Dict) for arg in n.args):
                values=[v for arg in n.args for v in _content_literals(arg,known)]
        page=page_for(getattr(n,'lineno',0))
        if page is not None:
            for value in values:
                item=(kind,value)
                if _content_string(value) and item not in found[page]:found[page].append(item)
    pages=[]
    for page,invocation in enumerate(invocations):
        if not isinstance(invocation,ast.Call) or not isinstance(invocation.func,ast.Name):continue
        function=functions.get(invocation.func.id)
        if not function:continue
        values=[]
        for node in ast.walk(function):
            if isinstance(node,ast.Dict):values.extend(_content_literals(node,known))
            elif isinstance(node,ast.Call):
                name=(node.func.attr if isinstance(node.func,ast.Attribute) else node.func.id if isinstance(node.func,ast.Name) else '').lower()
                if name in sinks or any(part in name for part in content_name_parts):
                    values.extend(v for arg in list(node.args)+[k.value for k in node.keywords] for v in _literal_strings(arg,known))
        for value in values:
            item=('body',value)
            if _content_string(value) and item not in found[page]:found[page].append(item)
    for page,values in enumerate(found,1):
        pages.append(([(kind,value,(source,f'/python/page/{page}')) for kind,value in values],0))
    issues=[]
    if any(not blocks for blocks,_ in pages):issues.append('python_pages_with_no_static_text')
    return pages,issues


def _balanced_calls(code, method):
    pattern=re.compile(r'\.'+re.escape(method)+r'\s*\(',re.I)
    for match in pattern.finditer(code):
        start=match.end();depth=1;quote=None;escape=False
        for pos in range(start,len(code)):
            char=code[pos]
            if quote:
                if escape:escape=False
                elif char=='\\':escape=True
                elif char==quote:quote=None
            elif char in "'\"`":quote=char
            elif char=='(':depth+=1
            elif char==')':
                depth-=1
                if depth==0:
                    yield match.start(),code[start:pos];break


def _js_pages(code, source):
    boundaries=[m.start() for m in re.finditer(r'\.addSlide\s*\(',code,re.I)]
    if not boundaries:return [],['no_javascript_slide_boundaries']
    found=[[] for _ in boundaries]
    for method in ['addText','addTable','addChart','addNotes']:
        for position,payload in _balanced_calls(code,method):
            page=max((i for i,start in enumerate(boundaries) if start<=position),default=None)
            if page is None:continue
            # Limit extraction to literals in the call. Styling tokens are filtered below.
            for match in re.finditer(r'([\'"`])((?:\\.|(?!\1).)*)\1',payload,re.S):
                value=re.sub(r'\\([\\\'"`])',r'\1',match[2]).strip()
                item=('notes' if method.lower()=='addnotes' else 'body',value)
                if _content_string(value) and item not in found[page]:found[page].append(item)
    pages=[([(kind,value,(source,f'/javascript/page/{page}')) for kind,value in values],0)
           for page,values in enumerate(found,1)]
    issues=[]
    if any(not blocks for blocks,_ in pages):issues.append('javascript_pages_with_no_static_text')
    return pages,issues


def _candidate_delivery(trace, candidate, status, targets, alternatives, strict_reason):
    slides=[];sources={};source=candidate['source'];state=candidate.get('state')
    for page,(chunks,images) in enumerate(candidate['pages'],1):
        blocks=[]
        for kind,body,pointer in chunks:
            if not str(body).strip():continue
            bid=f'D{page}.{len(blocks)+1}'
            blocks.append({'block_id':bid,'page':page,'kind':kind,'text':str(body)})
            source_path,location=pointer if isinstance(pointer,tuple) else (source,str(pointer))
            meta={'source_path':source_path,'pointer':location,'route':candidate['route'],'grade':candidate['grade']}
            source_state=candidate.get('files',{}).get(source_path) or (state if source_path==source else None)
            if source_state:
                meta['sha256']=hashlib.sha256(source_state['text'].encode()).hexdigest()
                meta['events']=copy.deepcopy(source_state.get('origins',[source_state.get('origin')]))
            sources[bid]=meta
        slides.append({'page':page,'blocks':blocks,'image_count':images})
    flat=[b for slide in slides for b in slide['blocks']]
    if not flat:raise Hold('candidate_has_no_page_text')
    recovered=sum(bool(slide['blocks']) for slide in slides)
    limitations=['Trace-recovered candidate text; rendered PPT unavailable. Images and unsupported visual relationships are not verified.']
    limitations.extend(candidate.get('issues',[]))
    if strict_reason:limitations.append('strict_chain_unresolved: '+strict_reason)
    delivery={'slides':slides,'blocks':flat,'limitations':list(dict.fromkeys(limitations)),
              'trace_origin':{k:trace[k] for k in ['source','line','source_sha256','record_sha256']}}
    delivery['trace_origin'].update(status=status,adapter_version=VERSION,target=targets,
        selected_route=candidate['route'],source_grade=candidate['grade'],build=candidate.get('origin'),
        coverage={'recovered_pages':recovered,'page_slots':len(slides),'complete':status=='full_review'},
        missing_pages=[s['page'] for s in slides if not s['blocks']],candidate_count=alternatives,
        block_sources=sources)
    validate_delivery(delivery)
    return delivery


def _union_recover(trace, strict_reason):
    messages=trace['messages'];user=task_text(messages)
    if re.search(r'\bedit[_/-]|已有\s*PPT|修改.{0,8}(?:PPT|幻灯片)|(?:调整|修改).{0,8}第\s*\d+\s*页',trace['task_source']+'\n'+user,re.I):
        return 'skipped_edit',None,[],'editing_task'
    final='\n'.join([m['content'] for m in messages if m.get('role')=='assistant' and m['content'].strip()][-3:])
    targets=delivery_targets(final,trace['cwd'])
    calls=list(tool_calls(trace));files={};generated=set();materials=[];candidates=[];invoked={}
    def add_candidate(route,grade,pages,source,origin,issues=None,target=None):
        if pages and any(blocks for blocks,_ in pages):
            candidates.append({'route':route,'grade':grade,'pages':pages,'source':source,'origin':origin,
                               'issues':list(dict.fromkeys(issues or [])),'target':target,'files':copy.deepcopy(files),
                               'state':copy.deepcopy(files.get(source))})
    for call in calls:
        name=call['name'];a=call['args']
        if name in {'read','read_file'} and call['success']:
            path=a.get('path',a.get('file_path',''));body=call['result']
            if re.search(r'_(?:syn|imp|gov)_[a-f0-9]{8}\.md$|[a-z]+_\d{2}_\d_.*\.md$',path) and 'truncated' not in body.lower():
                materials.append({'id':path,'kind':'original_material','text':body})
            # A complete tool read is still trace evidence. It can seed an existing
            # page source that is subsequently edited, without reading the workspace.
            if (path.lower().endswith(('.json','.svg','.html','.htm','.py','.js','.mjs'))
                    and not any(k in a for k in {'offset','limit','start_line','end_line'})
                    and body.strip() and 'truncated' not in body.lower()):
                try:source_path=resolve(path,a.get('cwd',a.get('workdir',trace['cwd'])),{})
                except Hold:source_path=''
                if source_path and source_path not in files:
                    read_origin={'message':call['index'],'event_id':call['event_id'],'tool_call_id':call['id']}
                    files[source_path]={'text':body,'origin':read_origin,'origins':[read_origin],
                                        'dirty':['source_seeded_from_complete_trace_read']}
        if name not in MUTATORS or not call['success']:continue
        origin={'message':call['index'],'event_id':call['event_id'],'tool_call_id':call['id']}
        call_issues=[] if call['confirmed_success'] else ['tool_success_inferred_from_non_error_response']
        command=a.get('command',a.get('cmd','')) if name in {'exec','bash','shell'} else ''
        readback=_readback_pages(call['result'])
        if readback:
            readback_targets=delivery_targets(command,a.get('cwd',a.get('workdir',trace['cwd'])))
            target=next((p for p in readback_targets if p in targets),readback_targets[-1] if readback_targets else None)
            add_candidate('artifact_text_readback','build_consumed',readback,'/artifact-readback',origin,
                          call_issues+['trace_captured_artifact_text_readback'],target)
        for match in re.finditer(r'(?:python[\d.]*|node)\s+(["\']?[^\s"\']+\.(?:py|m?js))["\']?',command):
            try:invoked[resolve(match[1],a.get('cwd',a.get('workdir',trace['cwd'])),{})]=origin
            except Hold:pass
        try:ops=list(operations(call,trace['cwd']))
        except (ValueError,IndexError):continue
        for op in ops:
            kind=op['kind'];path=op.get('path')
            if path:generated.add(path)
            if kind in {'write','append'} and isinstance(op.get('text'),str):
                old=files.get(path,{})
                files[path]={'text':(old.get('text','') if kind=='append' else '')+op['text'],'origin':origin,
                             'origins':(old.get('origins',[]) if kind=='append' else [])+[origin],
                             'dirty':list(dict.fromkeys(old.get('dirty',[])+call_issues))}
            elif kind=='edit' and path in files:
                files[path]['dirty']=list(dict.fromkeys(files[path].get('dirty',[])+call_issues))
                for edit in op['edits']:
                    old=edit.get('oldText',edit.get('old_string'));new=edit.get('newText',edit.get('new_string'))
                    if isinstance(old,str) and isinstance(new,str) and old and files[path]['text'].count(old)==1:
                        files[path]['text']=files[path]['text'].replace(old,new,1);files[path]['origins'].append(origin)
                    else:files[path]['dirty'].append('unreplayed_edit')
            elif kind=='text_patch' and path in files:
                updated=apply_text_patch(files[path]['text'],op['lines'])
                if updated is None:files[path]['dirty'].append('unreplayed_text_patch')
                else:files[path]['text']=updated;files[path]['origin']=origin;files[path]['origins'].append(origin)
            elif kind=='patch':
                pages,issues=_python_pages(op['code'],'trace-inline:'+call['id'])
                inline_targets=delivery_targets(op['code'],op['cwd'])
                add_candidate('inline_python_generator','generator_static',pages,'trace-inline:'+call['id'],origin,
                              issues+call_issues,inline_targets[-1] if inline_targets else None)
                okay,_=patch_literals(op['code'],files,op['cwd'],origin)
                if not okay:
                    for state in files.values():state.setdefault('dirty',[]).append('unreplayed_python_modification')
            elif kind=='build_json':
                state=files.get(op['source'])
                if state:
                    try:add_candidate('build_json','build_consumed',pages_from_json(state),op['source'],origin,state.get('dirty',[])+call_issues,op['target'])
                    except Hold:pass
            elif kind=='build_svg':
                directories={posixpath.dirname(p) for p in files if p.endswith('.svg') and p.startswith(op['source'].rstrip('/')+'/')}
                preferred=[d for d in directories if d.endswith('/svg_final')] or [d for d in directories if d.endswith('/svg_output')] or sorted(directories)
                for directory in preferred:
                    try:
                        pages,issues=_svg_candidate(files,directory);add_candidate('build_svg','build_consumed',pages,directory,origin,issues+call_issues+(['notes_not_recovered'] if op.get('notes') else []),op['target'])
                    except Hold:pass
            elif kind=='build_html':
                try:
                    pages,issues=_html_candidate(files,op['source'])
                    add_candidate('build_html','build_consumed',pages,op['source'],origin,issues+call_issues,op['target'])
                except Hold:pass
            elif kind=='copy':
                if op['source'] in files:
                    files[op['target']]=copy.deepcopy(files[op['source']]);files[op['target']]['origins'].append(origin)
                for candidate in [c for c in candidates if c.get('target')==op['source']]:
                    copied=copy.deepcopy(candidate);copied.update(target=op['target'],origin=origin)
                    copied['issues']=list(dict.fromkeys(copied.get('issues',[])+call_issues));candidates.append(copied)
            elif kind=='watermark':
                for candidate in [c for c in candidates if c.get('target')==op['source']]:
                    copied=copy.deepcopy(candidate);copied.update(target=op['target'],origin=origin)
                    copied['issues']=list(dict.fromkeys(copied.get('issues',[])+call_issues));candidates.append(copied)
            elif kind=='unknown':
                # operations() has already resolved any preceding `cd`; use that cwd to
                # associate a custom generator invocation with its reconstructed source.
                for match in re.finditer(r'(?:python[\d.]*|node)\s+(["\']?[^\s"\']+\.(?:py|m?js))["\']?',op.get('code','')):
                    try:invoked[resolve(match[1],op.get('cwd',trace['cwd']),{})]=origin
                    except Hold:pass
    # Union fallbacks: structured page sources or an invoked generator script.
    for path,state in files.items():
        if path.endswith('.json'):
            try:add_candidate('structured_json','structured_source',pages_from_json(state),path,state['origin'],state.get('dirty'))
            except Hold:pass
    directories={posixpath.dirname(p) for p in files if p.endswith('.svg')}
    for directory in directories:
        try:
            pages,issues=_svg_candidate(files,directory);add_candidate('page_svg','structured_source',pages,directory,max((s['origin'] for p,s in files.items() if posixpath.dirname(p)==directory),key=lambda x:x['message']),issues)
        except Hold:pass
    directories={posixpath.dirname(p) for p in files if p.lower().endswith(('.html','.htm'))}
    for directory in directories:
        try:
            pages,issues=_html_candidate(files,directory)
            origin=max((s['origin'] for p,s in files.items() if posixpath.dirname(p)==directory),key=lambda x:x['message'])
            add_candidate('page_html','structured_source',pages,directory,origin,issues)
        except Hold:pass
    for path,origin in invoked.items():
        state=files.get(path)
        if not state:continue
        if path.endswith('.py'):
            pages,issues=_python_pages(state['text'],path);route='python_generator';source_grade='generator_static'
        else:
            pages,issues=_js_pages(state['text'],path);route='javascript_generator';source_grade='generator_weak'
        add_candidate(route,source_grade,pages,path,origin,issues)
    if not candidates:
        return 'no_content',None,[m for m in materials if m['id'] not in generated],'no_trace_page_candidate: '+strict_reason
    grade={'generator_weak':0,'generator_static':1,'structured_source':2,'build_consumed':3}
    def score(c):
        associated=int(bool(c.get('target') and (not targets or c['target'] in targets)))
        page_text=sum(bool(blocks) for blocks,_ in c['pages'])
        return associated,grade[c['grade']],page_text,len(c['pages']),c['origin']['message']
    candidates.sort(key=score,reverse=True);selected=candidates[0]
    top_key=score(selected)[:4]
    peers=[c for c in candidates if score(c)[:4]==top_key]
    conflict=len(targets)>1 and len({c.get('target') for c in peers if c.get('target')})>1
    status='conflict_review' if conflict else 'partial_review'
    delivery=_candidate_delivery(trace,selected,status,targets,len(candidates),strict_reason)
    return status,delivery,[m for m in materials if m['id'] not in generated],strict_reason


def recover_delivery(trace):
    try:result = _recover_strict(trace)
    except Hold as exc:result = _union_recover(trace,str(exc))
    status, delivery, materials, reason = result
    return status, delivery, materials + memory_sources(trace), reason


def prepare_manifest(paths, out):
    out=Path(out); out.mkdir(parents=True,exist_ok=False); rows=[]; documents=[]; seen={}
    for path in paths:
        try:
            for trace in read_trace(path):
                ident='trace-'+digest([trace['task_source'],trace['record_sha256']])[:16]
                row={'id':ident,'source':trace['source'],'line':trace['line'],'task_source':trace['task_source']}
                if trace['task_source'] and trace['task_source'] in seen:
                    # Never guess how separate main/fold records should be joined.
                    previous=seen[trace['task_source']]
                    if previous['record_sha256']==trace['record_sha256']: continue
                    previous['row'].update(status='no_content',reason='multiple_task_fragments')
                    documents[:]=[d for d in documents if d['id']!=previous['row']['id']]
                    row.update(status='no_content',reason='multiple_task_fragments')
                else:
                    try:
                        status,delivery,materials,reason=recover_delivery(trace)
                        row.update(status=status,reason=reason)
                        if status in REVIEWABLE:
                            row.update(selected_route=delivery['trace_origin'].get('selected_route','strict_build_chain'),
                                       source_grade=delivery['trace_origin'].get('source_grade','strict'),
                                       coverage=delivery['trace_origin'].get('coverage',{'complete':True}))
                            folder=out/ident; folder.mkdir()
                            save(folder/'delivery.json',delivery);save(folder/'materials.json',materials)
                            row['delivery_sha256']=hashlib.sha256((folder/'delivery.json').read_bytes()).hexdigest()
                            documents.append({'id':ident,'delivery':ident+'/delivery.json','materials':ident+'/materials.json'})
                    except (Hold,ValueError,TypeError,KeyError,IndexError) as exc: row.update(status='no_content',reason=str(exc))
                seen[trace['task_source'] or ident]={'row':row,'record_sha256':trace['record_sha256']};rows.append(row)
        except (OSError,ValueError,TypeError) as exc:
            rows.append({'id':'file-'+digest(str(path))[:16],'source':str(path),'status':'no_content','reason':str(exc)})
    save(out/'manifest.json',{'documents':documents})
    report={'adapter_version':VERSION,'model_calls':0,'documents':rows,
            'counts':{s:sum(r['status']==s for r in rows) for s in ['full_review','partial_review','conflict_review','no_content','skipped_edit']}}
    save(out/'preparation_report.json',report)
    return report


def merge_results(prepared, review, severity):
    """Keep every intake row; native review/severity reports remain unchanged."""
    content={d['document']['id']:d for d in review.get('documents',[])}
    judgments=severity.get('documents',{})
    if judgments and severity.get('source_report_sha256')!=digest(review):raise ValueError('severity source report mismatch')
    rows=[]
    for row in prepared['documents']:
        merged=dict(row)
        flags=[]
        coverage=row.get('coverage',{})
        recovered=coverage.get('recovered_pages')
        slots=coverage.get('page_slots')
        if isinstance(recovered,int) and isinstance(slots,int) and slots>0:
            ratio=min(1.0,max(0.0,recovered/slots))
            coverage_status='complete' if recovered>=slots else ('partial' if recovered else 'none')
            merged['content_coverage']={'status':coverage_status,'recovered_pages':recovered,
                                        'page_slots':slots,'ratio':ratio}
        elif row['status']=='full_review':
            merged['content_coverage']={'status':'complete','ratio':1.0}
        elif row['status']=='no_content':
            merged['content_coverage']={'status':'none','ratio':0.0}
        elif row['status']=='skipped_edit':
            merged['content_coverage']={'status':'not_applicable','ratio':None}
        else:
            merged['content_coverage']={'status':'unknown','ratio':None}
        if merged['content_coverage']['status']=='partial':flags.append('partial_content_coverage')
        if row['status']=='partial_review':flags.append('partial_trace_recovery')
        if row['status']=='conflict_review':flags.append('conflicting_delivery_targets')
        if row.get('source_grade')=='generator_weak':flags.append('weak_static_extraction')
        if row['status'] in REVIEWABLE:
            d=content.get(row['id']); s=judgments.get(row['id'])
            policies=s.get('summary',{}).get('policies',{}) if s and s.get('status')=='complete' else {}
            hash_ok=bool(d and row.get('delivery_sha256')==d['document'].get('delivery_sha256'))
            if not d:flags.append('missing_review')
            elif not hash_ok:flags.append('prepared_input_hash_mismatch')
            elif d.get('status')!='complete':flags.append('pipeline_incomplete')
            if not s:flags.append('missing_severity')
            elif s.get('status')!='complete':flags.append('severity_failed')
            if not d or not s:merged['reason']='missing_review_or_severity'
            elif not hash_ok:merged['reason']='prepared_input_hash_mismatch';policies={}
            merged['review_status']=d.get('status') if d else 'missing'
            merged['severity_status']=s.get('status') if s else 'missing'
            merged['execution_status']='complete' if d and d.get('status')=='complete' and s and s.get('status')=='complete' and hash_ok else ('incomplete' if d or s else 'not_run')
            merged['model_policies']=policies
            # Keep this compatibility field, but never turn extraction or execution
            # limitations into a synthetic model hold.
            merged['policies']=dict(policies)
            severe=policies.get('severe_only')
            if severe=='hold' and merged['execution_status']=='complete':
                merged['hold_reason']='evidence_or_impact_uncertain';flags.append('evidence_insufficient')
            if severe=='exclude' and row.get('source_grade')!='generator_weak':
                merged['final_disposition']='exclude'
            elif merged['execution_status']!='complete' or row.get('source_grade')=='generator_weak' or severe in {None,'hold'}:
                merged['final_disposition']='unresolved'
            else:merged['final_disposition']='retain'
        elif row['status']=='no_content':
            merged['execution_status']='not_run';merged['model_policies']={};merged['policies']={}
            merged['final_disposition']='unresolved';flags.append('no_content_extracted')
        elif row['status']=='skipped_edit':
            merged['execution_status']='not_run';merged['final_disposition']='not_applicable'
        else:
            merged['execution_status']='not_run';merged['final_disposition']='unresolved';flags.append('unsupported_input_status')
        merged['review_flags']=list(dict.fromkeys(flags))
        rows.append(merged)
    return {'adapter_version':VERSION,'scope':'recovered build text, not rendered-artifact certification','documents':rows}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--trace',action='append');p.add_argument('--out',required=True)
    p.add_argument('--prepared-report');p.add_argument('--review-report');p.add_argument('--severity-report')
    a=p.parse_args()
    if a.prepared_report:
        if not a.review_report or not a.severity_report:p.error('merge requires review and severity reports')
        result=merge_results(*(json.loads(Path(v).read_text(encoding='utf-8-sig')) for v in [a.prepared_report,a.review_report,a.severity_report]))
        if Path(a.out).exists():p.error('merge output already exists')
        save(a.out,result)
    else:
        if not a.trace:p.error('supply --trace (repeatable)')
        result=prepare_manifest(a.trace,a.out)
    print(json.dumps({k:v for k,v in result.items() if k!='documents'},ensure_ascii=False))


if __name__=='__main__':main()
