"""Encourage reuse of registered windows and direct handoffs to active windows."""
import json
import re

from agentkit import cli, config, seats, shell
from agentkit.adapters.antigravity import conversation_reuse_reason


def _seat_arguments(argv):
    value_options = {'--name', '--duty', '--tags', '--scope', '--adopt', '--parent', '--reassign', '--replace',
                     '--session', '--read-scope', '--to', '--harness', '--quote'}
    args = iter(argv)
    seat, parent = '', None
    for arg in args:
        if arg == '--':
            seat = seat or next(args, '')
            break
        option, equals, value = arg.partition('=')
        if option.startswith('--') and '--parent'.startswith(option):
            parent = value if equals else next(args, None)
        elif arg in value_options:
            next(args, None)
        elif not seat and not arg.startswith('-'):
            seat = arg
    return seat, parent


def _parent_domain(parent, registry):
    entries = registry.get('seats', {})
    if parent in ('', 'governance', registry.get('governance')):
        return ''
    seat = cli.resolve_seat(parent, reg=registry)
    seat = seats.canonical_seat(seat, registry)
    return entries.get(seat, {}).get('leads_domain', '')


def _registered(registry):
    entries = registry.get('seats', {})
    return ', '.join(sorted(entries)) or '(none)'


def _creation(command):
    argv = command.argv
    if (not argv or command.name in shell.READ_COMMANDS | {'git', 'sed'} or shell.simple_read_only(command)
            or '--help' in argv or '-h' in argv):
        return False, ''
    seat_action = (argv[2] if command.name in ('agent-kit', 'agent-kit-codex') and len(argv) >= 3
                   and argv[1] == 'seat' and argv[2] in ('new', 'admit') else '')
    conversation = (command.name == 'agentapi' and argv[1:2] == ['new-conversation']) or any(
        'ConversationService/CreateConversation' in word for word in argv)
    return bool(seat_action or conversation), seat_action


def _conversation_tool(tool):
    name = tool.get('name', '')
    if name == 'ConversationService/CreateConversation':
        return True
    if name != 'call_mcp_tool':
        return False
    args = tool.get('args')
    if not isinstance(args, dict) or not args:
        try:
            args = json.loads(tool.get('text', ''))
        except (TypeError, ValueError):
            return False
    if not isinstance(args, dict):
        return False
    methods = [args.get(key) for key in ('ToolName', 'MethodName', 'method', 'methodName')]
    return ('ConversationService/CreateConversation' in methods
            or args.get('ServerName') == 'ConversationService' and 'CreateConversation' in methods)


def _tool_reuse_reason(tool):
    if len(conversation_reuse_reason(tool.get('args')).strip()) >= 8:
        return True
    try:
        args = json.loads(tool.get('text', ''))
    except (TypeError, ValueError):
        return False
    return len(conversation_reuse_reason(args).strip()) >= 8


def seat_reuse_guard(event, ctx):
    tool = event.get('tool') or {}
    if tool.get('kind') == 'shell':
        commands = [command for command, _ in shell.walk(tool.get('command', ''), event.get('cwd', ''))]
    elif tool.get('kind') == 'other' and _conversation_tool(tool):
        commands = [None]
    else:
        return None

    registry = {'seats': {}} if ctx.get('self_test') else ctx.get('registry')
    if registry is None:
        registry = seats.registry(cache_import=False)
    for command in commands:
        creates, seat_action = _creation(command) if command else (True, '')
        if not creates:
            continue
        if seat_action:
            ref, parent = _seat_arguments(command.argv[3:])
            if not ref:
                continue
            seat = (f"name:{ref.removeprefix('name:')}" if seat_action == 'new'
                    else cli.resolve_seat(ref, reg=registry))
            seat = seats.canonical_seat(seat, registry)
            if seat in registry.get('seats', {}):
                continue
        assignments = shell.command_assignments(command) if command else {}
        issues = []
        checked = (len(assignments.get('AGENT_KIT_REUSE_CHECKED', '').strip()) >= 8 if command
                   else _tool_reuse_reason(tool))
        if not checked:
            if command:
                issues.append('Check registered windows first and pass AGENT_KIT_REUSE_CHECKED="reason (at least 8 characters)".')
            else:
                issues.append('Check registered windows first and provide reuse_reason of at least 8 characters '
                              'in the tool arguments, or use AGENT_KIT_REUSE_CHECKED with agentapi new-conversation.')
        if seat_action and assignments.get('AGENT_KIT_ALLOW_OVER_LIMIT') != '1':
            domain = (_parent_domain(parent, registry) if parent is not None
                      else seats.lead_domain(ctx.get('seat', ''), ctx.get('session', ''), reg=registry))
            limit = config.policy().get('max_l3_per_lead', 4)
            if type(limit) is not int or limit < 0:
                limit = 4
            entries = registry.get('seats', {})
            children = sum(entry.get('parent_domain') == domain for entry in entries.values()) if domain else 0
            if domain and children >= limit:
                issues.append(f'The lead already has {children} work windows (limit {limit}); '
                              'set AGENT_KIT_ALLOW_OVER_LIMIT=1 to exceed it.')
        if issues:
            return ' '.join(issues) + ' Registered windows: ' + _registered(registry)
    return None


_CHINESE_HANDOFF = re.compile(
    r'(?P<action>点进|点击进入|进入|打开|切换到|跳转到|去)(?P<target>.{0,100}?)'
    r'(?P<continuation>继续|接着(?:再)?(?:推进|处理|完成|执行|做))',
    re.I | re.S,
)
_ENGLISH_HANDOFF = re.compile(
    r'(?P<action>click\s+into|open|switch\s+to)\s+(?P<target>.{0,100}?)\s+'
    r'(?P<continuation>to\s+continue|and\s+continue)', re.I | re.S,
)
_NAMED_SEAT = re.compile(r'\bname:[\w-]+', re.I)
_NON_AGENT_WINDOW = re.compile(r'终端|浏览器|设置|日志|编辑器|terminal|browser|settings|editor', re.I)
_AGENT_WINDOW = re.compile(r'工作窗口|协作窗口|主管窗口|agent.{0,12}(?:窗口|window)|'
                           r'(?:worker|assistant|lead)\s+(?:window|session|conversation)', re.I)
_WAKEUP = re.compile(
    r'agentapi\s+send-message|\bsend_message\b|\bRUN_STATE_RUNNING\b'
    r'|agent-kit\s+dispatch\b|agent-kit\s+propose\b(?![^。！？!?，,；;\n]*--no-wakeup\b)'
    r'|agent-kit\s+tell\b[^。！？!?，,；;\n]*--now\b|\bdispatch-queue\b',
    re.I,
)
_PASSIVE_PROPOSE = re.compile(
    r'(?:--no-wakeup\b[^。！？!?，,；;\n]*agent-kit\s+propose\b'
    r'|agent-kit\s+propose\b[^。！？!?，,；;\n]*--no-wakeup\b)',
    re.I,
)
_WAKEUP_DONE = re.compile(r'已|成功|完成|唤醒了|入队|排队|\b(?:sent|woke|woken|delivered|running|executed|queued)\b', re.I)
_WAKEUP_NEGATED = re.compile(r'未|没有|未能|失败|尚未|\b(?:not|failed|unable|didn.t)\b', re.I)
_SELF_ACTION = re.compile(r'(?:我|我们)(?:已经|已|正在|先|刚刚|刚|会|将|可以)?\s*$|'
                          r'(?:已|已经|正在|将)\s*$|\b(?:I|we)\s+(?:have\s+|will\s+)?$', re.I)


def _seat_refs(text, registry):
    refs = {match.group(0) for match in _NAMED_SEAT.finditer(text)}
    for seat, entry in registry.get('seats', {}).items():
        aliases = [seat, seat.removeprefix('name:') if seat.startswith('name:') else '', entry.get('name', '')]
        for field in ('sessions', 'bound_sessions', 'lead_sessions'):
            aliases.extend(entry.get(field, []))
        for alias in filter(None, aliases):
            pattern = r'(?<![A-Za-z0-9_-])' + re.escape(alias) + r'(?![A-Za-z0-9_-])'
            if re.search(pattern, text, re.I):
                refs.add(seat)
                break
    return refs


def _woken(reply, targets, registry):
    prior_refs = set()
    for sentence in re.split(r'[。！？!?，,；;\n]|\.(?=\s|$)', reply):
        refs = _seat_refs(sentence, registry)
        effective = _PASSIVE_PROPOSE.sub('', sentence)
        if _WAKEUP.search(effective) and not _WAKEUP_NEGATED.search(effective):
            if 'RUN_STATE_RUNNING' in sentence.upper() or _WAKEUP_DONE.search(sentence):
                woken = refs or prior_refs
                if not targets or not woken or targets & woken:
                    return True
        if refs:
            prior_refs = refs
    return False


def tell_must_wakeup(event, ctx):
    reply = event.get('reply', '')
    registry = ctx.get('registry')
    if registry is None:
        registry = seats.registry(cache_import=False)
    for pattern in (_CHINESE_HANDOFF, _ENGLISH_HANDOFF):
        for match in pattern.finditer(reply):
            start = max(reply.rfind(mark, 0, match.start()) for mark in ('。', '！', '？', '!', '?', '\n')) + 1
            if _SELF_ACTION.search(reply[start:match.start()]):
                continue
            target = match.group('target')
            refs = _seat_refs(target, registry)
            agent_window = (_AGENT_WINDOW.search(target) or 'agent-kit tell' in reply.lower()
                            or pattern is _CHINESE_HANDOFF and '窗口' in target
                            and match.group('action') in ('点进', '点击进入', '去'))
            if (refs or agent_window and not _NON_AGENT_WINDOW.search(target)) and not _woken(reply, refs, registry):
                return ('Wake the existing window before handing work off, and report the wakeup '
                        '(agent-kit dispatch, agent-kit propose --wakeup, dispatch-queue, '
                        'agentapi send-message, send_message, or RUN_STATE_RUNNING).')
    return None


def _shell(command):
    return {'event': 'before_tool', 'tool': {'name': 'Bash', 'kind': 'shell', 'command': command}}


def _reply(text):
    return {'event': 'turn_stop', 'reply': text}


RULES = [
    {
        'id': 'PK-seat-reuse-guard',
        'on': ['before_tool'],
        'check': seat_reuse_guard,
        'action': 'block',
        'fields': {
            'reversible': 'yes, but duplicate windows split work and context',
            'evidence': 'duplicate windows and oversized teams complicate coordination',
            'detect': 'conversation creation and named seat registration commands',
        },
        'examples': [
            (_shell('agentapi new-conversation --title worker'), 'block'),
            (_shell('agent-kit seat new worker-a'), 'block'),
            (_shell('agent-kit seat admit worker-a'), 'block'),
            (_shell('agent-kit seat new worker-a AGENT_KIT_REUSE_CHECKED=checked-existing'), 'block'),
            (_shell('AGENT_KIT_REUSE_CHECKED=short agent-kit seat new worker-a'), 'block'),
            (_shell('grpcurl host ConversationService/CreateConversation'), 'block'),
            ({'event': 'before_tool', 'tool': {'kind': 'other', 'name': 'call_mcp_tool',
                                               'text': '{"MethodName":"ConversationService/CreateConversation"}'}}, 'block'),
            ({'event': 'before_tool', 'tool': {'kind': 'other', 'name': 'call_mcp_tool', 'text': 'truncated',
                                               'args': {'MethodName': 'ConversationService/CreateConversation'}}}, 'block'),
            ({'event': 'before_tool', 'tool': {'kind': 'other', 'name': 'call_mcp_tool', 'text': 'truncated',
                                               'args': {'MethodName': 'ConversationService/CreateConversation',
                                                        'reuse_reason': 'checked existing windows'}}}, 'pass'),
            (_shell('AGENT_KIT_REUSE_CHECKED="checked existing windows" agentapi new-conversation'), 'pass'),
            (_shell('env AGENT_KIT_REUSE_CHECKED=checked-existing agent-kit seat new worker-a'), 'pass'),
            (_shell('rg "agent-kit seat new|ConversationService/CreateConversation" .'), 'pass'),
            (_shell('rg "ConversationService/CreateConversation" . > /workspace/report.txt'), 'pass'),
            (_shell('git log -S "agent-kit seat new"'), 'pass'),
            (_shell('agent-kit seat new --help'), 'pass'),
            (_shell('agent-kit seat list'), 'pass'),
            ({'event': 'before_tool', 'tool': {'kind': 'other', 'name': 'search',
                                               'text': 'ConversationService/CreateConversation'}}, 'pass'),
            ({'event': 'before_tool', 'tool': {'kind': 'other', 'name': 'call_mcp_tool',
                                               'text': '{"query":"ConversationService/CreateConversation"}'}}, 'pass'),
        ],
    },
    {
        'id': 'PK-tell-must-wakeup',
        'on': ['turn_stop'],
        'check': tell_must_wakeup,
        'action': 'block',
        'fields': {
            'reversible': 'yes, but the work is delayed until the window is contacted',
            'evidence': 'manual handoffs can leave delegated work idle',
            'detect': 'instructions to open a window and continue without a wakeup',
        },
        'examples': [
            (_reply('你可以直接点进 name:worker-a 窗口接着推进。'), 'block'),
            (_reply('请点进工作窗口继续处理。'), 'block'),
            (_reply('Click into the worker window to continue.'), 'block'),
            (_reply('Click into name:worker-a to continue.'), 'block'),
            (_reply('请通过 send_message 唤醒，然后点进工作窗口继续处理。'), 'block'),
            (_reply('send_message 发送失败，请点进工作窗口继续处理。'), 'block'),
            (_reply('name:worker-a RUN_STATE_RUNNING. Click into name:worker-b to continue.'), 'block'),
            (_reply('已通过 agentapi send-message 唤醒 name:worker-a，请点进该窗口继续处理。'), 'pass'),
            (_reply('已通过 agent-kit dispatch 唤醒 name:worker-a，请点进该窗口继续处理。'), 'pass'),
            (_reply('已通过 agent-kit propose 唤醒 CEO，请点进总控窗口继续处理。'), 'pass'),
            (_reply('已通过 agent-kit propose --wakeup 唤醒 CEO，请点进总控窗口继续处理。'), 'pass'),
            (_reply('已通过 agent-kit propose --no-wakeup 提交给 CEO，请点进总控窗口继续处理。'), 'block'),
            (_reply('已通过 dispatch-queue 入队等待 name:worker-a，请点进该窗口继续处理。'), 'pass'),
            (_reply('agent-kit dispatch 失败，请点进工作窗口继续处理。'), 'block'),
            (_reply('Sent with send_message. Click into the worker window to continue.'), 'pass'),
            (_reply('The worker is RUN_STATE_RUNNING. Click into the worker window to continue.'), 'pass'),
            (_reply('请打开文档继续阅读。'), 'pass'),
            (_reply('请打开终端窗口继续查看日志。'), 'pass'),
            (_reply('我已打开工作窗口继续处理。'), 'pass'),
            (_reply('I opened the worker window to continue.'), 'pass'),
            (_reply('The existing window is working on the task.'), 'pass'),
        ],
    },
]
