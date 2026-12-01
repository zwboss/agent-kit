"""Codex: the same snake_case events as Claude Code; replies are strict JSON on stdout (unknown keys are
rejected), so every reply uses only the keys of Codex's hook output schema."""
import json
import os

from . import claude, patch_paths, shell_exit_code, shell_text, tool


def patch_lines(patch):
    """The lines a patch adds and the lines it removes (what Claude's Edit calls new and old text)."""
    added, removed = [], []
    for line in patch.splitlines():
        if line.startswith('***') or line.startswith('@@'):
            continue
        if line.startswith('+'):
            added.append(line[1:])
        elif line.startswith('-'):
            removed.append(line[1:])
    return '\n'.join(added), '\n'.join(removed)

SHELL = ('Bash', 'shell', 'local_shell', 'exec_command', 'unified_exec', 'container.exec')


def to_tool(name, inp, cwd=''):
    inp = inp or {}
    if name in SHELL or (name not in claude.WRITE and ('command' in inp or 'cmd' in inp)
                         and 'Begin Patch' not in shell_text(inp.get('command', ''))):
        tl = tool(name, 'shell', command=shell_text(inp.get('command', inp.get('cmd', ''))))
        workdir = inp.get('workdir')
        if isinstance(workdir, str) and workdir:
            tl['workdir'] = os.path.abspath(os.path.join(cwd, os.path.expanduser(workdir)))
        return tl
    patch = inp.get('input') or inp.get('patch') or (shell_text(inp.get('command')) if 'command' in inp else '')
    if name == 'apply_patch' or '*** Begin Patch' in str(patch):
        added, removed = patch_lines(str(patch))
        t = tool(name, 'write', paths=patch_paths(str(patch)), text=added)
        t['old'] = removed
        return t
    return claude.to_tool(name, inp, cwd)


def parse(data):
    e = claude.parse(data)
    e.update(harness='codex', turn_id=data.get('turn_id'))
    if e['event'] in ('before_tool', 'after_tool'):
        e['tool'] = to_tool(data.get('tool_name', ''), data.get('tool_input'), e['cwd'])
        if e['event'] == 'after_tool':
            if 'tool_response' in data:
                e['tool']['response'] = data['tool_response']
            if e['tool']['kind'] == 'shell':
                e['tool']['exit_code'] = shell_exit_code(e['tool'].get('response'))
    if e['event'] in ('turn_stop', 'subagent_stop'):
        e['reply'] = data.get('last_assistant_message') or ''
    if e['event'] == 'session_start' and e.get('reason') == 'fork':
        e['reason'] = 'resume'
    return e


EVENT_NAME = {'session_start': 'SessionStart', 'user_turn': 'UserPromptSubmit', 'before_tool': 'PreToolUse',
              'after_tool': 'PostToolUse'}


def render(e, r):
    ev = e['event']
    out = {}
    if ev == 'before_tool' and r.get('block'):
        reason = '\n'.join(f'[{rule}] {msg}' for rule, msg in r['block'])
        out = {'decision': 'block', 'reason': reason,
               'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                      'permissionDecisionReason': reason}}
    elif ev == 'turn_stop' and r.get('block'):
        out = {'decision': 'block', 'reason': '\n'.join(f'[{rule}] {msg}' for rule, msg in r['block'])}
    elif ev == 'turn_stop' and r.get('notice'):
        out = {'systemMessage': r['notice']}
    elif ev == 'after_tool' and r.get('feedback'):
        out = {'decision': 'block', 'reason': '\n'.join(r['feedback'] + r.get('inject', []))}
    elif ev in EVENT_NAME and r.get('inject'):
        out = {'hookSpecificOutput': {'hookEventName': EVENT_NAME[ev], 'additionalContext': '\n'.join(r['inject'])}}
    return (json.dumps(out, ensure_ascii=False) if out else ''), '', 0
