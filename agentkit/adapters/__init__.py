"""Turn each harness's hook payload into one unified event, and the core's result back into its reply.

Unified event (a dict):
  harness     'claude' | 'codex' | 'antigravity'
  event       'session_start' | 'user_turn' | 'before_tool' | 'after_tool' | 'tool_failure' | 'turn_stop' | 'step'
  session     session id;  cwd  working directory;  transcript  transcript path or ''
  turn_id     Codex's active turn id, when available;  agent_id  the subagent's id, when present
  subagent_start / subagent_stop   Codex and Claude Code subagent lifecycle events
  reason      session_start only: 'startup' | 'resume' | 'clear' | 'compact'
  prompt      user_turn: the user's message
  tool        before_tool / after_tool / tool_failure: {'name', 'kind': 'shell'|'write'|'read'|'other', 'command', 'paths', 'text',
              'response' (after_tool, when the harness gives it), 'run_in_background' (Claude Bash),
              'execution_unconfirmed' (Antigravity error without evidence that the tool ran),
              'delete_only' (dedicated deletion tool), 'publication' (Claude Artifact publish: filename, title, edits)};
              paths are absolute after normalize()
  reply       turn_stop: the assistant's final text ('' when the harness does not give it)
  stop_active turn_stop: a stop check already sent the agent back once this turn

Result (a dict the core returns):
  block     [(rule_id, message)]   refuse the tool call, or send the agent back before it stops
  feedback  [text]                 after a tool ran: problems the agent must fix now
  inject    [text]                 context added for the agent (session start, user turn, after a tool)
  notice    text                   turn_stop: one line shown to the user, not to the agent (where the harness can)
"""
import json
import os
import re
from pathlib import Path

PATCH_FILE = re.compile(r'^\*\*\* (?:Update|Add|Delete) File: (.+)$', re.M)
PATCH_MOVE = re.compile(r'^\*\*\* Move to: (.+)$', re.M)
QUESTION_TOOLS = {'claude': ('AskUserQuestion',), 'codex': ('request_user_input_async', 'request_user_input'),
                  'antigravity': ('ask_question', 'ask_user')}


def patch_paths(text):
    return [p.strip() for p in PATCH_FILE.findall(text or '') + PATCH_MOVE.findall(text or '')]


def shell_text(command):
    """A command given as a list (['bash', '-lc', 'script']) or a string, as one string."""
    if isinstance(command, list):
        if len(command) >= 3 and Path(str(command[0])).name in ('bash', 'sh', 'zsh') and command[1] in ('-c', '-lc', '-ic'):
            return str(command[2])
        return ' '.join(str(c) for c in command)
    return str(command or '')


def shell_exit_code(response, *, claude_bash=False):
    """Read the harness's completion status, outside the command's stdout and stderr."""
    if isinstance(response, dict):
        if any(response.get(key) for key in ('interrupted', 'is_error', 'isError', 'error', 'backgroundTaskId',
                                             'background_task_id')):
            return None
        for key in ('exit_code', 'exitCode', 'returncode', 'exit_status', 'exitStatus'):
            if key in response:
                code = response[key]
                return int(code) if type(code) is int or isinstance(code, str) and re.fullmatch(r'-?\d{1,5}', code) else None
        if claude_bash and isinstance(response.get('stdout'), str) and isinstance(response.get('stderr'), str):
            return 0  # Claude's successful Bash result is structured; tool errors are reported separately.
        response = response.get('content') or response.get('text')
    if isinstance(response, list):
        response = text_of(response)
    if isinstance(response, str):
        match = re.match(r'Chunk ID: [^\n]+\nWall time: [^\n]+\nProcess exited with code (-?\d{1,5})\b', response)
        if match:
            return int(match[1])
    return None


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


def tail_lines(path, max_bytes=2_000_000):
    """The last lines of a long transcript, without reading all of it."""
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode('utf-8', 'replace')
    except (OSError, TypeError):
        return []
    lines = data.splitlines()
    return lines[1:] if size > max_bytes else lines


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


def normalize(e):
    """Tool paths made absolute against the session's working directory (Codex patches use relative paths)."""
    tl = e.get('tool')
    if not tl or not tl.get('paths'):
        return e
    from .. import shell
    base = e.get('cwd') or os.getcwd()
    out = []
    for p in tl['paths']:
        q = os.path.expanduser(str(p))
        q = q if os.path.isabs(q) else os.path.join(base, q)
        resolved = shell.resolve_path(q)
        if tl.get('delete_only') or (tl.get('kind') == 'write' and os.path.islink(q.rstrip('/'))):
            resolved = shell.ShellPath(resolved, None, shell.resolve_entry(q))
        out.append(resolved)
    tl['paths'] = out
    return e
