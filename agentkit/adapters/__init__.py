"""Turn each harness's hook payload into one unified event, and the core's result back into its reply.

Unified event (a dict):
  harness     'claude' | 'codex' | 'antigravity'
  event       'session_start' | 'user_turn' | 'before_tool' | 'after_tool' | 'turn_stop' | 'step'
  session     session id;  cwd  working directory;  transcript  transcript path or ''
  reason      session_start only: 'startup' | 'resume' | 'clear' | 'compact'
  prompt      user_turn: the user's message
  tool        before_tool / after_tool: {'name', 'kind': 'shell'|'write'|'read'|'other', 'command', 'paths', 'text'}
  reply       turn_stop: the assistant's final text ('' when the harness does not give it)
  stop_active turn_stop: a stop check already sent the agent back once this turn

Result (a dict the core returns):
  block     [(rule_id, message)]   refuse the tool call, or send the agent back before it stops
  feedback  [text]                 after a tool ran: problems the agent must fix now
  inject    [text]                 context added for the agent (session start, user turn, after a tool)
"""
import json
import re
from pathlib import Path

PATCH_FILE = re.compile(r'^\*\*\* (?:Update|Add|Delete) File: (.+)$', re.M)
PATCH_MOVE = re.compile(r'^\*\*\* Move to: (.+)$', re.M)


def patch_paths(text):
    return [p.strip() for p in PATCH_FILE.findall(text or '') + PATCH_MOVE.findall(text or '')]


def shell_text(command):
    """A command given as a list (['bash', '-lc', 'script']) or a string, as one string."""
    if isinstance(command, list):
        if len(command) >= 3 and Path(str(command[0])).name in ('bash', 'sh', 'zsh') and command[1] in ('-c', '-lc', '-ic'):
            return str(command[2])
        return ' '.join(str(c) for c in command)
    return str(command or '')


def tool(name, kind, command='', paths=None, text=''):
    return {'name': name or '', 'kind': kind, 'command': command, 'paths': [p for p in (paths or []) if p], 'text': text or ''}


def read_jsonl(p):
    out = []
    try:
        with open(p, errors='replace') as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except (OSError, TypeError):
        pass
    return out


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(x.get('text', '') for x in content if isinstance(x, dict) and x.get('type') in (None, 'text', 'output_text'))
    if isinstance(content, dict):
        return content.get('text', '')
    return ''


def get(name):
    if name == 'claude':
        from . import claude as m
    elif name == 'codex':
        from . import codex as m
    elif name == 'antigravity':
        from . import antigravity as m
    else:
        raise SystemExit(f'unknown harness: {name}')
    return m
