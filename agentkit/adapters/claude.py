"""Claude Code: snake_case JSON on stdin. A block is exit 2 with the reason on stderr; context for the
model is plain stdout (SessionStart, UserPromptSubmit) or hookSpecificOutput.additionalContext (PostToolUse)."""
import json
import os

from . import QUESTION_TOOLS, shell_exit_code, tail_lines, text_of, tool

EVENTS = {'SessionStart': 'session_start', 'UserPromptSubmit': 'user_turn', 'PreToolUse': 'before_tool',
          'PostToolUse': 'after_tool', 'Stop': 'turn_stop', 'SubagentStart': 'subagent_start', 'SubagentStop': 'subagent_stop'}
WRITE = ('Edit', 'Write', 'MultiEdit', 'NotebookEdit')
READ = ('Read', 'Glob', 'Grep', 'LS')


def to_tool(name, inp, cwd=''):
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
        base = inp.get('file_path') or inp.get('path') or ''
        pattern = inp.get('pattern') if name == 'Glob' else ''
        if name == 'Glob' and not base:
            base = cwd
        paths = [base] if base else []
        if isinstance(pattern, str) and '/' in pattern:
            paths.append(os.path.join(base, pattern))
        return tool(name, 'read', paths=paths)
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


def parse(data):
    name = data.get('hook_event_name', '')
    ev = EVENTS.get(name)
    if name == 'PostToolUseFailure' and data.get('tool_name') in QUESTION_TOOLS['claude']:
        ev = 'tool_failure'
    agent_id = data.get('agent_id')
    if ev in ('subagent_start', 'subagent_stop') and not agent_id:
        ev = None
    transcript_key = 'agent_transcript_path' if agent_id else 'transcript_path'
    e = {'harness': 'claude', 'event': ev, 'session': data.get('session_id', ''), 'agent_id': agent_id,
         'cwd': data.get('cwd') or os.getcwd(), 'transcript': data.get(transcript_key) or ''}
    if ev == 'session_start':
        e['reason'] = data.get('source', 'startup')
    elif ev == 'user_turn':
        e['prompt'] = data.get('prompt', '')
    elif ev in ('before_tool', 'after_tool'):
        e['tool'] = to_tool(data.get('tool_name', ''), data.get('tool_input'), e['cwd'])
        e['tool_use_id'] = data.get('tool_use_id')
        if ev == 'after_tool':
            e['tool']['response'] = data.get('tool_response')
            if e['tool']['kind'] == 'shell':
                e['tool']['exit_code'] = shell_exit_code(e['tool']['response'], claude_bash=True)
    elif ev in ('turn_stop', 'subagent_stop'):
        e['reply'] = data.get('last_assistant_message') or last_assistant_text(e['transcript'])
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
