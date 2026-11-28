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

from . import tail_lines, text_of, tool

PATH_KEYS = ('TargetFile', 'AbsolutePath', 'FilePath', 'Path', 'File', 'file_path', 'path', 'target_file')
TEXT_KEYS = ('CodeContent', 'ReplacementContent', 'Replacement', 'Content', 'content', 'new_string')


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
        return tool(name, 'write', paths=paths, text=text)
    if re.search(r'view|read|list|grep|find|search', name):
        return tool(name, 'read', paths=paths)
    return tool(name, 'other', paths=paths, text=json.dumps(args, ensure_ascii=False)[:2000])


def last_reply(transcript):
    """Best effort: the last assistant/model text in the transcript. Unknown shapes give ''."""
    text = ''
    for line in tail_lines(transcript):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if str(d.get('type') or '').upper() == 'USER_INPUT':
            text = ''  # a new user input: earlier replies are not this turn's
            continue
        role = d.get('role') or d.get('type') or (d.get('message') or {}).get('role') or ''
        if str(role).lower() in ('assistant', 'model', 'planner_response', 'agent'):
            t = text_of(d.get('content') or (d.get('message') or {}).get('content') or d.get('text'))
            if t.strip():
                text = t
    return text


def turn_texts(transcript):
    """The model's texts since the last user input."""
    out = []
    for line in tail_lines(transcript):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        kind = str(d.get('type') or '').upper()
        if kind == 'USER_INPUT':
            out = []
        elif kind == 'PLANNER_RESPONSE' and str(d.get('content') or '').strip():
            out.append(str(d['content']))
    return out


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
        if name == 'PostToolUse':
            e['tool']['response'] = data.get('toolResponse') or data.get('toolResult') or data.get('result')
    elif name == 'Stop':
        e.update(event='turn_stop', reply=last_reply(e['transcript']), turn_texts=turn_texts(e['transcript']),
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
