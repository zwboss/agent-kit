"""Claude Code: snake_case JSON on stdin. A block is exit 2 with the reason on stderr; context for the
model is plain stdout (SessionStart, UserPromptSubmit) or hookSpecificOutput.additionalContext (PostToolUse)."""
import json
import os

from . import tail_lines, text_of, tool

EVENTS = {'SessionStart': 'session_start', 'UserPromptSubmit': 'user_turn', 'PreToolUse': 'before_tool',
          'PostToolUse': 'after_tool', 'Stop': 'turn_stop'}
WRITE = ('Edit', 'Write', 'MultiEdit', 'NotebookEdit')
READ = ('Read', 'Glob', 'Grep', 'LS')


def to_tool(name, inp):
    inp = inp or {}
    if name == 'Bash':
        return tool(name, 'shell', command=str(inp.get('command', '')))
    if name in WRITE:
        text = inp.get('content') or inp.get('new_string') or inp.get('new_source') or ''
        if name == 'MultiEdit':
            text = '\n'.join(e.get('new_string', '') for e in inp.get('edits', []) if isinstance(e, dict))
        t = tool(name, 'write', paths=[inp.get('file_path') or inp.get('notebook_path') or ''], text=text)
        t['old'] = inp.get('old_string') or ''
        return t
    if name in READ:
        return tool(name, 'read', paths=[inp.get('file_path') or inp.get('path') or ''])
    return tool(name, 'other', text=json.dumps(inp, ensure_ascii=False)[:2000])


def last_assistant_text(transcript):
    text = ''
    for line in tail_lines(transcript):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        msg = d.get('message') or {}
        if d.get('type') == 'user' and (isinstance(msg.get('content'), str) or any(
                isinstance(x, dict) and x.get('type') == 'text' for x in msg.get('content') or [])):
            text = ''  # a new user message: earlier replies are not this turn's
        elif d.get('type') == 'assistant' and not d.get('isApiErrorMessage') and msg.get('model') != '<synthetic>':
            t = text_of(msg.get('content'))
            if t.strip():
                text = t
    return text


def turn_texts(transcript):
    """The assistant's texts since the user's last message (what the user read during this turn)."""
    out = []
    for line in tail_lines(transcript):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        msg = d.get('message') or {}
        if d.get('type') == 'user' and (isinstance(msg.get('content'), str) or any(
                isinstance(x, dict) and x.get('type') == 'text' for x in msg.get('content') or [])):
            out = []
        elif d.get('type') == 'assistant' and not d.get('isApiErrorMessage') and msg.get('model') != '<synthetic>':
            t = text_of(msg.get('content'))
            if t.strip():
                out.append(t)
    return out


def parse(data):
    ev = EVENTS.get(data.get('hook_event_name', ''))
    e = {'harness': 'claude', 'event': ev, 'session': data.get('session_id', ''),
         'cwd': data.get('cwd') or os.getcwd(), 'transcript': data.get('transcript_path', '') or ''}
    if ev == 'session_start':
        e['reason'] = data.get('source', 'startup')
    elif ev == 'user_turn':
        e['prompt'] = data.get('prompt', '')
    elif ev in ('before_tool', 'after_tool'):
        e['tool'] = to_tool(data.get('tool_name', ''), data.get('tool_input'))
        if ev == 'after_tool':
            e['tool']['response'] = data.get('tool_response')
    elif ev == 'turn_stop':
        e['reply'] = data.get('last_assistant_message') or last_assistant_text(e['transcript'])
        e['turn_texts'] = turn_texts(e['transcript'])
        e['stop_active'] = bool(data.get('stop_hook_active'))
    return e


def render(e, r):
    """Returns (stdout, stderr, exit code)."""
    ev = e['event']
    if r.get('block') and ev in ('before_tool', 'turn_stop'):
        return '', '\n'.join(f'[{rule}] {msg}' for rule, msg in r['block']), 2
    if ev == 'after_tool':
        if r.get('feedback'):
            return '', '\n'.join(r['feedback'] + r.get('inject', [])), 2
        if r.get('inject'):
            return json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse',
                                                      'additionalContext': '\n'.join(r['inject'])}}, ensure_ascii=False), '', 0
        return '', '', 0
    if ev in ('session_start', 'user_turn') and r.get('inject'):
        return '\n'.join(r['inject']), '', 0
    if ev == 'turn_stop' and r.get('notice'):
        return json.dumps({'systemMessage': r['notice']}, ensure_ascii=False), '', 0
    return '', '', 0
