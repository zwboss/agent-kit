"""Structured cross-seat inspection reminder and optional governance pre-check reminder."""
from pathlib import Path

from agentkit import config, seats, shell, store


def prefer_structured_seat_inspect(e, ctx):
    """Remind to inspect other seats via structured tools instead of raw `tmux capture-pane` dumps."""
    tl = e.get('tool') or {}
    if tl.get('kind') != 'shell':
        return None
    cmd = tl.get('command', '')
    if not cmd or 'capture-pane' not in cmd:
        return None
    cwd = e.get('cwd') or ctx.get('cwd') or str(store.home())
    for c, _ in shell.walk(cmd, cwd):
        if c.name != 'tmux':
            continue
        args = [a for a in c.argv[1:] if not a.startswith('-')]
        if any(flag in ('-h', '--help') for flag in c.argv[1:]):
            continue
        if 'capture-pane' in c.argv[1:] or (args and args[0] == 'capture-pane'):
            return (
                'Prefer structured seat inspection (`agent-kit transcript`, `agent-kit journal`, '
                '`state/org-snapshot.json`, or `ConversationService`) over raw `tmux capture-pane` terminal dumps.'
            )
    return None


def _target_is_reviewer(argv, reviewer, reg):
    if not reviewer:
        return False
    slug = reviewer.partition(':')[2] if ':' in reviewer else reviewer
    entry = (reg.get('seats') or {}).get(reviewer) or {}
    aliases = {reviewer, slug, entry.get('name', '')} - {''}
    pos = [a for a in argv if not a.startswith('-')]
    return bool(pos and pos[0] in aliases)


def governance_precheck(e, ctx):
    """When governance has a registered reviewer/journal seat, remind to consult it before substantial changes."""
    if not ctx.get('governance'):
        return None
    pol = config.default_policy() if ctx.get('self_test') else config.policy()
    if pol.get('governance_precheck', True) is False:
        return None
    reg = ctx.get('registry') if ctx.get('registry') is not None else e.get('registry')
    if reg is None:
        try:
            reg = seats.registry(cache_import=False)
        except Exception:
            return None
    reviewer = seats.reviewer(reg)
    if not reviewer or reviewer == ctx.get('seat'):
        return None

    tl = e.get('tool') or {}
    triggered = False
    if tl.get('kind') == 'write':
        for p in tl.get('paths', []):
            name = Path(str(p)).name
            rel = (store.rel(p) or '').replace('\\', '/')
            if name in ('norms.md', 'policy.json') or rel.startswith('rules/'):
                triggered = True
                break
    elif tl.get('kind') == 'shell':
        cmd = tl.get('command', '')
        cwd = e.get('cwd') or ctx.get('cwd') or str(store.home())
        for c, _ in shell.walk(cmd, cwd):
            if c.name != 'agent-kit' or any(f in ('-h', '--help') for f in c.argv[1:]):
                continue
            sub = [a for a in c.argv[1:] if not a.startswith('-')]
            if not sub:
                continue
            if sub[0] == 'dispatch':
                if not _target_is_reviewer(c.argv[2:], reviewer, reg):
                    triggered = True
                    break
            elif sub[0] == 'grant':
                triggered = True
                break
            elif sub[0] == 'seat' and len(sub) >= 2 and sub[1] in ('new', 'admit', 'drop', 'rename'):
                if not _target_is_reviewer(c.argv[3:], reviewer, reg):
                    triggered = True
                    break
    if not triggered:
        return None
    label = seats.label(reviewer, (reg.get('seats') or {}))
    return (
        f'Before substantial governance changes or cross-seat dispatches, consider consulting the reviewer seat '
        f'({label}) as an independent challenger and verifying its evidence objectively.'
    )


_DEMO_REG = {
    'governance': 'dir:/workspace/gov',
    'seats': {
        'dir:/workspace/gov': {'name': 'Control', 'tags': []},
        'name:reviewer': {'name': 'Reviewer', 'tags': ['journal']},
        'name:worker-a': {'name': 'Worker A', 'tags': []},
    },
}

RULES = [
    {
        'id': 'PK-prefer-structured-seat-inspect',
        'on': ['before_tool'],
        'check': prefer_structured_seat_inspect,
        'action': 'remind',
        'fields': {
            'reversible': 'yes, lightweight reminder only',
            'evidence': 'raw tmux capture-pane dumps noisy terminal UI and misses full structured transcripts',
            'detect': 'shell commands invoking tmux capture-pane',
        },
        'examples': [
            ({'event': 'before_tool', 'tool': {'name': 'run_command', 'kind': 'shell',
                                               'command': 'tmux capture-pane -pt %2 -S -80'}}, 'block'),
            ({'event': 'before_tool', 'tool': {'name': 'run_command', 'kind': 'shell',
                                               'command': 'agent-kit transcript worker-a'}}, 'pass'),
            ({'event': 'before_tool', 'tool': {'name': 'run_command', 'kind': 'shell',
                                               'command': 'rg "tmux capture-pane" tests/'}}, 'pass'),
        ],
    },
    {
        'id': 'PK-governance-precheck',
        'on': ['before_tool'],
        'check': governance_precheck,
        'action': 'remind',
        'fields': {
            'reversible': 'yes, advisory reminder only when a reviewer seat is registered',
            'evidence': 'independent challenge before major governance changes or dispatches catches blind spots early',
            'detect': 'governance edits to norms/policy/rules or cross-seat dispatch/seat management targeting non-reviewer seats',
        },
        'examples': [
            ({'event': 'before_tool', 'governance': True, 'seat': 'dir:/workspace/gov', 'registry': _DEMO_REG,
              'tool': {'name': 'run_command', 'kind': 'shell',
                       'command': 'agent-kit dispatch name:worker-a "implement feature"'}}, 'block'),
            ({'event': 'before_tool', 'governance': True, 'seat': 'dir:/workspace/gov', 'registry': _DEMO_REG,
              'tool': {'name': 'edit_file', 'kind': 'write', 'paths': ['/workspace/.agent-kit/norms.md']}}, 'block'),
            ({'event': 'before_tool', 'governance': True, 'seat': 'dir:/workspace/gov', 'registry': _DEMO_REG,
              'tool': {'name': 'run_command', 'kind': 'shell',
                       'command': 'agent-kit dispatch name:reviewer "challenge this plan"'}}, 'pass'),
            ({'event': 'before_tool', 'governance': True, 'seat': 'dir:/workspace/gov',
              'registry': {'governance': 'dir:/workspace/gov', 'seats': {'dir:/workspace/gov': {'name': 'Control', 'tags': []}}},
              'tool': {'name': 'run_command', 'kind': 'shell',
                       'command': 'agent-kit dispatch name:worker-a "implement feature"'}}, 'pass'),
            ({'event': 'before_tool', 'governance': False, 'seat': 'name:worker-a', 'registry': _DEMO_REG,
              'tool': {'name': 'run_command', 'kind': 'shell',
                       'command': 'agent-kit dispatch name:worker-a "implement feature"'}}, 'pass'),
        ],
    },
]
