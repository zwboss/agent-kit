"""Antigravity: camelCase JSON in, JSON out. Differences the core works around:
- PostToolUse must answer {} and cannot reach the model, so feedback after a write is held and given at
  the next PreInvocation (before the next model call).
- There is no user-prompt event: PreInvocation carries lastUserInput and invocationNum. Invocation 0 may
  repeat stale input after a wakeup or continue a turn after a Stop check. USER_INPUT steps distinguish
  a repeated human request from a background wakeup.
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
        if name == 'write_file' and args.get('Append') is True:
            tl['append'] = True
        if name in ('edit_file', 'replace_file_content', 'multi_replace_file_content'):
            edits, indices = [], []
            chunks = [args]
            for key in ('ReplacementChunks', 'Edits'):
                if isinstance(args.get(key), list):
                    chunks.extend(c for c in args[key] if isinstance(c, dict))
            for chunk in chunks:
                old = chunk.get('TargetContent', chunk.get('Target'))
                new = chunk.get('ReplacementContent', chunk.get('Replacement'))
                if isinstance(old, str) and isinstance(new, str):
                    flags = ('ReplaceAll', 'AllowMultiple', 'replace_all')
                    options = chunk if any(k in chunk for k in flags) else args
                    replace_all = any(options.get(k) is True for k in flags)
                    if name == 'edit_file' and not any(k in options for k in flags):
                        replace_all = True
                    edit = dict(old=old, new=new, replace_all=replace_all)
                    for key, field in (('StartLine', 'start_line'), ('EndLine', 'end_line')):
                        line = chunk.get(key, args.get(key))
                        if type(line) is int and line > 0:
                            edit[field] = line
                    edits.append(edit)
                    # Indices survive path normalization against the session's working directory.
                    target = chunk.get('TargetFile')
                    indices.append(tl['paths'].index(str(target)) if str(target) in tl['paths'] else 0)
            if edits:
                tl['edits'] = edits
                if len(set(tl['paths'])) > 1:
                    tl['edit_path_indices'] = indices
        return tl
    if re.search(r'view|read|list|grep|find|search', name):
        return tool(name, 'read', paths=paths)
    tl = tool(name, 'other', paths=paths, text=json.dumps(args, ensure_ascii=False)[:2000])
    # Routing fields remain available even when a long prompt truncates the text preview.
    if name in ('invoke_subagent', 'call_mcp_tool', 'ConversationService/CreateConversation'):
        keys = ('TypeName', 'Workspace', 'Role', 'Model') if name == 'invoke_subagent' else (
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


def _steps(lines):
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            yield d


def _user_input_text(content):
    """Collect text blocks without letting a missing value hide the rest of the request."""
    if isinstance(content, dict):
        content = [content]
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict) or block.get('type') not in (None, 'text', 'input_text', 'output_text'):
                continue
            for key in ('text', 'content'):
                value = block.get(key)
                if isinstance(value, str) and value:
                    parts.append(value)
                    break
        content = '\n'.join(parts)
    text = content.strip() if isinstance(content, str) else ''
    wrapped = re.fullmatch(r'<USER_REQUEST>(.*)</USER_REQUEST>', text, re.S)
    return wrapped.group(1).strip() if wrapped else text


def user_input_tail_with_text(transcript):
    """Read the latest user step id, its text and the other-steps flag together."""
    has_steps = False
    for step in _steps(reversed(tail_lines(transcript, 200_000))):
        kind = step.get('type')
        if not isinstance(kind, str) or not kind.strip():
            continue
        if kind.upper() == 'USER_INPUT':
            # Indices can restart. Keep zero and disambiguate reused indices by creation time.
            idx, alt_idx, created = (str(step[k]).strip() if step.get(k) is not None else ''
                                     for k in ('step_index', 'stepIndex', 'created_at'))
            idx = idx or alt_idx
            step_id = f'{idx}:{created}' if idx and created else idx or created
            return step_id, _user_input_text(step.get('content') or step.get('text')), False
        has_steps = True
    return '', '', has_steps


def user_input_tail(transcript):
    """Return (latest user step id, tail contains only other steps) from the same read."""
    step_id, _, only_other_steps = user_input_tail_with_text(transcript)
    return step_id, only_other_steps


def last_user_input_step_and_text(transcript):
    """Return the latest USER_INPUT id and its text, without the harness request wrapper."""
    return user_input_tail_with_text(transcript)[:2]


def last_user_input_step(transcript):
    """The latest USER_INPUT step id, or '' when it cannot be established."""
    return user_input_tail(transcript)[0]


def last_external_message(transcript):
    """If the latest input boundary in `transcript` is an External Agent `[Message]` step (not `USER_INPUT`),
    return (step_id, cleaned_content); otherwise return ('', '')."""
    last_kind = ''
    last_id = ''
    last_text = ''
    for d in _steps(tail_lines(transcript, 200_000)):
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
    for d in _steps(tail_lines(transcript)):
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
    for d in _steps(line for line in tail_lines(transcript, 400_000) if 'CHECKPOINT' in line):
        if 'CHECKPOINT' in str(d.get('type', '')).upper():
            last = str(d.get('step_index', '')) or 'x'
    return last


def _parse_source_metadata(raw):
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    s = raw.strip()
    if s.startswith('{'):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    out = {}
    for key in ('rootConversationId', 'parentConversationId', 'conversationId', 'agentId', 'agent_id'):
        m = re.search(rf'\b{key}\s*[:=]\s*["\']?([0-9a-zA-Z_-]+)["\']?', s)
        if m:
            out[key] = m.group(1)
    if re.search(r'\b(?:isSubagent|is_subagent|subagent)\s*[:=]\s*(?:true|1)\b', s, re.I):
        out['isSubagent'] = True
    return out


def _detect_subagent(data, env=None):
    """Detect Antigravity subagent context from payload and ANTIGRAVITY_SOURCE_METADATA.

    Only uses env ANTIGRAVITY_SOURCE_METADATA when its conversationId matches payload conversationId
    (prevents shared-LS or outer-shell metadata from misclassifying unrelated conversations as subagents).
    Returns (is_subagent, parent_session_id, agent_id).
    """
    env = os.environ if env is None else env
    payload_conv = str(data.get('conversationId') or '').strip()
    if data.get('sourceMetadata'):
        meta = _parse_source_metadata(data.get('sourceMetadata'))
    else:
        env_meta = _parse_source_metadata(env.get('ANTIGRAVITY_SOURCE_METADATA', ''))
        env_conv = str(env_meta.get('conversationId') or '').strip()
        if payload_conv and env_conv and env_conv.lower() != payload_conv.lower():
            meta = {}
        elif payload_conv and not env_conv:
            meta = {}
        else:
            meta = env_meta
    conv_id = payload_conv or str(meta.get('conversationId') or '').strip()
    root_id = str(
        data.get('rootConversationId') or data.get('parentConversationId')
        or meta.get('rootConversationId') or meta.get('parentConversationId') or ''
    ).strip()
    explicit_agent = str(
        data.get('agentId') or data.get('agent_id') or meta.get('agentId') or meta.get('agent_id') or ''
    ).strip()
    explicit_flag = bool(
        data.get('isSubagent') or data.get('is_subagent') or data.get('subagent')
        or meta.get('isSubagent') or meta.get('is_subagent') or meta.get('subagent')
        or explicit_agent
    )
    root_differs = bool(root_id and conv_id and root_id.lower() != conv_id.lower())
    if not (root_differs or explicit_flag):
        return False, conv_id, ''
    parent_sid = root_id if root_differs else (root_id or conv_id)
    agent_id = explicit_agent or (conv_id if root_differs else '') or conv_id or 'subagent'
    return True, parent_sid, agent_id


def _response_text(resp):
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        return '\n'.join(t for v in resp.values() if (t := _response_text(v)))
    if isinstance(resp, list):
        return '\n'.join(t for x in resp if (t := _response_text(x)))
    return ''


def _transcript_last_step_background(transcript):
    if not transcript:
        return False
    last_generic = ''
    for line in tail_lines(transcript, 16_384):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and str(d.get('type') or '').upper() == 'GENERIC':
            last_generic = str(d.get('content') or '')
    return (bool(last_generic)
            and not re.search(r'\bCommand exited with code\b', last_generic)
            and bool(re.search(r'\brunning as a background task\b|\bbackground task\b.*\btask id\b', last_generic, re.I)))


def parse(data):
    name = data.get('hookEventName', '')
    cwd = data.get('cwd') or (data.get('workspacePaths') or [os.getcwd()])[0]
    is_subagent, session_id, agent_id = _detect_subagent(data)
    e = {'harness': 'antigravity', 'session': session_id, 'cwd': cwd,
         'transcript': data.get('transcriptPath', '') or '', 'prompt': data.get('lastUserInput', '') or ''}
    if is_subagent:
        e['is_subagent'] = True
        e['agent_id'] = agent_id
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
                resp = tl.get('response')
                if tl['exit_code'] is None and not error:
                    resp_text = _response_text(resp) if resp is not None else ''
                    if isinstance(resp, dict) and (
                        any(resp.get(k) for k in ('backgroundTaskId', 'background_task_id', 'taskId', 'task_id'))
                        or resp.get('background') is True
                        or resp.get('runInBackground') is True
                        or str(resp.get('status') or '').lower() in ('running', 'background')
                    ):
                        tl['run_in_background'] = True
                    elif (resp_text
                          and not re.match(r'\s*(?:Duration:[^\n]*\n)?Command exited with code\b', resp_text)
                          and re.search(r'\brunning as a background task\b|\bbackground task\b.*\btask id\b', resp_text, re.I)):
                        tl['run_in_background'] = True
                    elif not resp_text and _transcript_last_step_background(e['transcript']):
                        tl['run_in_background'] = True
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
