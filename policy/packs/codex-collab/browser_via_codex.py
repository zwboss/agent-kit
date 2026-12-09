"""Remind the coordinator to use the configured browser collaboration workflow."""
import json

from agentkit.adapters.antigravity import to_tool


def check(e, ctx):
    tl = e.get('tool') or {}
    if e.get('harness') != 'antigravity' or tl.get('kind') != 'other':
        return None
    args = tl.get('args') or tl.get('input') or {}
    if not args and tl.get('text'):
        try:
            args = json.loads(tl['text'])
        except (TypeError, ValueError):
            args = {}
    if not isinstance(args, dict):
        return None
    is_browser = tl.get('name') == 'invoke_subagent' and args.get('TypeName') == 'browser'
    is_chrome_mcp = tl.get('name') == 'call_mcp_tool' and args.get('ServerName') == 'chrome-devtools'
    if is_browser or is_chrome_mcp:
        return ('Route browser work through codex-task start --browser chrome. The Playwright Chrome extension '
                'MCP reuses the local Chrome login state without a 9222 debugging prompt.')
    return None


def invocation(name, args, harness='antigravity'):
    return {'event': 'before_tool', 'harness': harness, 'tool': to_tool({'name': name, 'args': args})}


RULES = [dict(
    id='PK-browser-via-codex', on=['before_tool'], check=check, action='remind',
    fields={'reversible': 'yes, browser work can be routed to another task',
            'evidence': 'browser tasks need the local Chrome login state',
            'detect': 'Antigravity browser subagent and chrome-devtools MCP calls'},
    examples=[
        (invocation('invoke_subagent', {'TypeName': 'browser'}), 'block'),
        (invocation('call_mcp_tool', {'ServerName': 'chrome-devtools'}), 'block'),
        (invocation('invoke_subagent', {'TypeName': 'research'}), 'pass'),
        (invocation('invoke_subagent', {'TypeName': 'browser'}, 'codex'), 'pass'),
    ],
)]
