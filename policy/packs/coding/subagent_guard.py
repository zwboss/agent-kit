"""Subagent workspace isolation, write/push boundaries, and live concurrency guard."""
import json
from pathlib import Path

from agentkit import builtin, config, shell, store
from agentkit.i18n import t

READONLY_TYPES = {'research', 'image-generator'}
ISOLATED_WORKSPACES = {'branch', 'share'}


def _subagent_args(tl):
    args = tl.get('args')
    if isinstance(args, dict) and args:
        return args
    text = tl.get('text') or ''
    if isinstance(text, str) and text.lstrip().startswith('{'):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _is_todo_path(path):
    if not path:
        return False
    from agentkit import todo
    return todo.is_todo_file(path) or Path(str(path)).name == 'todo.md'


def subagent_isolation(e, ctx):
    """Block unisolated `self` subagents, subagent todo.md edits / git push, and >cap live subagents."""
    tl = e.get('tool') or {}
    is_sub = bool(e.get('is_subagent') or e.get('agent_id') or ctx.get('is_subagent') or ctx.get('agent_id'))
    if is_sub:
        if tl.get('kind') == 'write':
            for p in tl.get('paths', []):
                if _is_todo_path(p):
                    return t('rule.subagent-todo', path=p)
        elif tl.get('kind') == 'shell':
            cmd = tl.get('command', '')
            if shell.pushes(cmd):
                return t('rule.subagent-push')
            cwd = e.get('cwd') or ctx.get('cwd') or str(store.home())
            reads = builtin.extra_reads()
            for c, here in shell.walk(cmd, cwd):
                if shell.simple_read_only(c, reads):
                    continue
                sure, named = shell.touched(c, here)
                for p in [*sure, *named, *shell.redirect_targets(c, here)]:
                    if _is_todo_path(p):
                        return t('rule.subagent-todo', path=p)

    if tl.get('name') == 'invoke_subagent':
        args = _subagent_args(tl)
        tname = str(args.get('TypeName') or '').strip()
        ws = str(args.get('Workspace') or '').strip().lower()
        if tname == 'self' and ws not in ISOLATED_WORKSPACES:
            return t('rule.subagent-workspace-block', type_name=tname)

        pol = config.default_policy() if ctx.get('self_test') else config.policy()
        cap = pol.get('subagent_max_concurrent', 2)
        if isinstance(cap, bool) or not isinstance(cap, int):
            cap = 2
        if cap > 0:
            live = ctx.get('live_subagents')
            if live is None:
                live = e.get('live_subagents')
            count = (
                len(live) if isinstance(live, (list, tuple, set))
                else (int(live) if isinstance(live, int) and not isinstance(live, bool) else 0)
            )
            if count >= cap:
                return t('rule.subagent-concurrency', n=count, cap=cap)
    return None


def subagent_workspace_remind(e, ctx):
    """Remind when a custom non-readonly subagent omits Workspace=branch/share."""
    tl = e.get('tool') or {}
    if tl.get('name') != 'invoke_subagent':
        return None
    args = _subagent_args(tl)
    tname = str(args.get('TypeName') or '').strip()
    ws = str(args.get('Workspace') or '').strip().lower()
    if not tname or tname == 'self' or tname.lower() in READONLY_TYPES:
        return None
    if 'readonly' in tname.lower() or 'read-only' in tname.lower():
        return None
    if ws not in ISOLATED_WORKSPACES:
        return t('rule.subagent-workspace-remind', type_name=tname)
    return None


RULES = [
    {
        'id': 'PK-subagent-isolation',
        'on': ['before_tool'],
        'check': subagent_isolation,
        'action': 'block',
        'fields': {
            'reversible': 'yes, prevents concurrent workspace clobbering and unreviewed pushes',
            'evidence': 'unisolated subagents caused dirty-tree conflicts, todo.md races, and runaway background workers',
            'detect': 'invoke_subagent TypeName/Workspace args, live_subagents count, and subagent todo.md/git push tools',
        },
        'examples': [
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'self', 'Workspace': 'inherit'}}}, 'block'),
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'self'}}}, 'block'),
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'self', 'Workspace': 'branch'}}}, 'pass'),
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'research'}}}, 'pass'),
            ({'event': 'before_tool', 'is_subagent': True,
              'tool': {'name': 'edit_file', 'kind': 'write', 'paths': ['/workspace/seats/a/todo.md']}}, 'block'),
            ({'event': 'before_tool', 'is_subagent': True,
              'tool': {'name': 'run_command', 'kind': 'shell', 'command': 'git push origin main'}}, 'block'),
            ({'event': 'before_tool', 'is_subagent': True,
              'tool': {'name': 'run_command', 'kind': 'shell', 'command': 'cat /workspace/seats/a/todo.md'}}, 'pass'),
            ({'event': 'before_tool', 'is_subagent': False,
              'tool': {'name': 'edit_file', 'kind': 'write', 'paths': ['/workspace/seats/a/todo.md']}}, 'pass'),
            ({'event': 'before_tool', 'live_subagents': ['s1', 's2'],
              'tool': {'name': 'invoke_subagent', 'kind': 'other',
                       'args': {'TypeName': 'self', 'Workspace': 'branch'}}}, 'block'),
            ({'event': 'before_tool', 'live_subagents': ['s1'],
              'tool': {'name': 'invoke_subagent', 'kind': 'other',
                       'args': {'TypeName': 'self', 'Workspace': 'branch'}}}, 'pass'),
        ],
    },
    {
        'id': 'PK-subagent-workspace-remind',
        'on': ['before_tool'],
        'check': subagent_workspace_remind,
        'action': 'remind',
        'fields': {
            'reversible': 'yes, advisory reminder for custom subagent types',
            'evidence': 'custom subagents may write files if launched without an isolated workspace',
            'detect': 'invoke_subagent with custom non-readonly TypeName omitting Workspace=branch/share',
        },
        'examples': [
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'code-worker'}}}, 'block'),
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'code-worker', 'Workspace': 'branch'}}}, 'pass'),
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'research'}}}, 'pass'),
            ({'event': 'before_tool', 'tool': {'name': 'invoke_subagent', 'kind': 'other',
                                               'args': {'TypeName': 'self'}}}, 'pass'),
        ],
    },
]
