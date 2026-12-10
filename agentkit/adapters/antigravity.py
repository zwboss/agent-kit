"""Antigravity: camelCase JSON in, JSON out. Differences the core works around:
- PostToolUse must answer {} and cannot reach the model, so feedback after a write is held and given at
  the next PreInvocation (before the next model call).
- There is no user-prompt event: PreInvocation carries lastUserInput and invocationNum; the first invocation
  of an execution (invocationNum 0) or a changed lastUserInput starts a user turn, unless a Stop check just
  sent the agent back (that continuation belongs to the same turn). Later invocations are steps.
- Stop does not carry the reply text; it is read from the transcript when possible (fail-open).
- There is no compaction event: a CHECKPOINT step in the transcript is taken as one (`checkpoint`), and the
  core also gives the base picture again every few turns."""
import json
import os
import re

from . import shell_exit_code, tail_lines, text_of, tool

PATH_KEYS = ('TargetFile', 'AbsolutePath', 'FilePath', 'Path', 'File', 'file_path', 'path', 'target_file')
TEXT_KEYS = ('CodeContent', 'ReplacementContent', 'Replacement', 'Content', 'content', 'new_string')


def conversation_reuse_reason(args):
    """Read a reuse reason from a conversation call's arguments or nested arguments."""
    if not isinstance(args, dict):
        return ''
    payloads = [args]
    for key in ('Arguments', 'arguments', 'ToolArgs', 'toolArgs', 'tool_arguments'):
        nested = args.get(key)
        if isinstance(nested, str):
            try:
                nested = json.loads(nested)
            except ValueError:
                continue
        if isinstance(nested, dict):
            payloads.append(nested)
    reasons = [value for payload in payloads for key in ('reuse_reason', 'reuse_checked', 'AGENT_KIT_REUSE_CHECKED')
               if isinstance((value := payload.get(key)), str)]
    return max(reasons, key=lambda reason: len(reason.strip()), default='')


def to_tool(call):
    call = call or {}
    name = call.get('name', '')
    args = call.get('args') or {}
    if name == 'run_command' or 'CommandLine' in args:
        return tool(name, 'shell', command=str(args.get('CommandLine') or args.get('command') or ''))
    paths = [str(args[k]) for k in PATH_KEYS if isinstance(args.get(k), str)]
    for k in ('ReplacementChunks', 'Edits'):
        if isinstance(args.get(k), list):
            paths += [str(c.get('TargetFile')) for c in args[k] if isinstance(c, dict) and c.get('TargetFile')]
    text = '\n'.join(str(args[k]) for k in TEXT_KEYS if isinstance(args.get(k), str))
    for k in ('ReplacementChunks', 'Edits', 'Chunks'):  # several replacements in one call
        for c in args.get(k) or []:
            if isinstance(c, dict):
                text += ''.join('\n' + str(c[x]) for x in ('ReplacementContent', 'Replacement', 'new_string', 'NewContent')
                                if isinstance(c.get(x), str))
    if re.search(r'write|replace|edit|create|delete|move|rename', name):
        tl = tool(name, 'write', paths=paths, text=text)
        if name == 'delete_file':
            tl['delete_only'] = True
        return tl
    if re.search(r'view|read|list|grep|find|search', name):
        return tool(name, 'read', paths=paths)
    tl = tool(name, 'other', paths=paths, text=json.dumps(args, ensure_ascii=False)[:2000])
    # Routing fields remain available even when a long prompt truncates the text preview.
    if name in ('invoke_subagent', 'call_mcp_tool', 'ConversationService/CreateConversation'):
        keys = ('TypeName',) if name == 'invoke_subagent' else (
            'ServerName', 'ToolName', 'MethodName', 'method', 'methodName')
        tl['args'] = {k: args[k] for k in keys if isinstance(args.get(k), str)}
        if name != 'invoke_subagent' and (reason := conversation_reuse_reason(args)):
            tl['args']['reuse_reason'] = reason
    return tl


def is_external_message_step(step):
    """Return True if a transcript step is an External Agent `[Message]` delivery (not a hook injection)."""
    if not isinstance(step, dict):
        return False
    if str(step.get('type') or '').upper() != 'SYSTEM_MESSAGE':
        return False
    content = str(step.get('content') or '')
    return '[Message]' in content and 'PreInvocation hook:' not in content


def last_external_message(transcript):
    """If the latest input boundary in `transcript` is an External Agent `[Message]` step (not `USER_INPUT`),
    return (step_id, cleaned_content); otherwise return ('', '')."""
    last_kind = ''
    last_id = ''
    last_text = ''
    for line in tail_lines(transcript, 200_000):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        stype = str(d.get('type') or '').upper()
        if stype == 'USER_INPUT':
            last_kind, last_id, last_text = 'user', str(d.get('step_index', '')), ''
        elif is_external_message_step(d):
            raw = str(d.get('content') or '')
            m = re.search(r'content=(.*?)(?:</SYSTEM_MESSAGE>|$)', raw, re.S)
            extracted = (m.group(1) if m else raw).strip()
            last_kind = 'external'
            last_id = str(d.get('step_index', '')) or str(d.get('created_at', '')) or 'ext'
            last_text = ' '.join(extracted.splitlines()).strip()[:200]
    if last_kind == 'external':
        return last_id, last_text
    return '', ''


def last_reply(transcript):
    """Best effort: the last assistant/model text in the transcript. Unknown shapes give ''."""
    text = ''
    for line in tail_lines(transcript):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if str(d.get('type') or '').upper() == 'USER_INPUT' or is_external_message_step(d):
            text = ''  # a new user input or external wakeup: earlier replies are not this turn's
            continue
        role = d.get('role') or d.get('type') or (d.get('message') or {}).get('role') or ''
        if str(role).lower() in ('assistant', 'model', 'planner_response', 'agent'):
            t = text_of(d.get('content') or (d.get('message') or {}).get('content') or d.get('text'))
            if t.strip():
                text = t
    return text


def last_checkpoint(transcript):
    """Index of the last CHECKPOINT step (a compacted history) in the transcript tail, or ''."""
    last = ''
    for line in tail_lines(transcript, 400_000):
        if 'CHECKPOINT' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if 'CHECKPOINT' in str(d.get('type', '')).upper():
            last = str(d.get('step_index', '')) or 'x'
    return last


def parse(data):
    name = data.get('hookEventName', '')
    cwd = data.get('cwd') or (data.get('workspacePaths') or [os.getcwd()])[0]
    e = {'harness': 'antigravity', 'session': data.get('conversationId', ''), 'cwd': cwd,
         'transcript': data.get('transcriptPath', '') or '', 'prompt': data.get('lastUserInput', '') or ''}
    if name == 'SessionStart':
        e.update(event='session_start', reason='startup')
    elif name == 'PreInvocation':
        e.update(event='pre_invocation', invocation=data.get('invocationNum', 0), checkpoint=last_checkpoint(e['transcript']))
    elif name == 'PostInvocation':
        e.update(event='step')
    elif name in ('PreToolUse', 'PostToolUse'):
        e.update(event='before_tool' if name == 'PreToolUse' else 'after_tool', tool=to_tool(data.get('toolCall')))
        e['tool_use_id'] = data.get('toolUseId') or (data.get('toolCall') or {}).get('id')
        if name == 'PostToolUse':
            tl = e['tool']
            if any(key in data for key in ('toolResponse', 'toolResult', 'result')):
                tl['response'] = data.get('toolResponse') or data.get('toolResult') or data.get('result')
            error = data.get('error')
            if tl['kind'] == 'shell':
                tl['exit_code'] = shell_exit_code(tl.get('response'))
                if tl['exit_code'] is None and isinstance(error, str):
                    if status := re.match(r'exit status (-?\d{1,5})[ \t]*(?:\r?\n|$)', error.strip()):
                        tl['exit_code'] = int(status[1])
            if error and tl.get('exit_code') is None:
                tl['execution_unconfirmed'] = True
    elif name == 'Stop':
        e.update(event='turn_stop', reply=last_reply(e['transcript']),
                 stop_active=bool(data.get('continuationActive')),
                 stop_reason=data.get('terminationReason', ''))
    else:
        e['event'] = None
    return e


def steps(texts):
    return [{'systemMessage': {'systemMessage': t}} for t in texts if t]


def render(e, r):
    ev = e['event']
    if ev == 'before_tool':
        if r.get('block'):
            return json.dumps({'decision': 'deny', 'reason': '\n'.join(f'[{rule}] {msg}' for rule, msg in r['block'])},
                              ensure_ascii=False), '', 0
        return '', '', 0  # no output = no opinion; {} would be read as a denial, "allow" would skip the user's own permissions
    if ev == 'turn_stop':
        if r.get('block'):
            return json.dumps({'decision': 'continue', 'reason': '\n'.join(f'[{rule}] {msg}' for rule, msg in r['block'])},
                              ensure_ascii=False), '', 0
        return '{}', '', 0
    if ev in ('session_start', 'user_turn', 'step') and (r.get('inject') or r.get('feedback')):
        return json.dumps({'injectSteps': steps(r.get('feedback', []) + r.get('inject', []))}, ensure_ascii=False), '', 0
    return '{}', '', 0
