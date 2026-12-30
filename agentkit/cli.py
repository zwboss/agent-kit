"""agent-kit command line. Run `agent-kit help` for the list."""
import argparse
import hashlib
import json
import os
import shlex
import sys
import time
from pathlib import Path

from . import __version__, config, govern, memory, norms, rules, seats, store, todo
from .i18n import scope_policy_lines, t


def _match_display_name(label_text, reg):
    matches = [s for s, entry in (reg.get('seats') or {}).items()
               if isinstance(entry, dict) and entry.get('name') == label_text]
    if not matches:
        matches = [s for s, entry in (reg.get('pending') or {}).items()
                   if isinstance(entry, dict) and entry.get('name') == label_text]
    return matches[0] if len(matches) == 1 else ''


def resolve_seat(text, reg=None):
    if ':' in text and not os.path.exists(text):
        if text.startswith('name:'):
            reg = seats.registry() if reg is None else reg
            if text not in (reg.get('seats') or {}) and text not in (reg.get('pending') or {}):
                by_name = _match_display_name(text[5:], reg)
                if by_name:
                    return by_name
        return text
    if os.path.isdir(os.path.expanduser(text)):
        return f'dir:{seats.project_root(os.path.expanduser(text))}' 
    reg = seats.registry() if reg is None else reg
    for s in list(reg['seats']) + list(reg.get('pending', {})):
        kind, _, key = s.partition(':')
        if (kind == 'name' and key == text) or (kind == 'dir' and os.path.basename(key) == text):
            return s
    by_name = _match_display_name(text, reg)
    if by_name:
        return by_name
    return f'name:{text}'


SESSION_ENV = {'CLAUDE_CODE_SESSION_ID': 'claude', 'CODEX_THREAD_ID': 'codex', 'CODEX_SESSION_ID': 'codex',
               'ANTIGRAVITY_CONVERSATION_ID': 'antigravity', 'AGENT_KIT_SESSION': ''}
AGENT_ENV = (*SESSION_ENV, 'CLAUDECODE', 'CODEX_CI', 'CODEX_SANDBOX', 'ANTIGRAVITY_AGENT',
             'ANTIGRAVITY_LS_ADDRESS', 'AGENT_KIT_EPHEMERAL')


def caller_session():
    return next((os.environ[v] for v in SESSION_ENV if os.environ.get(v)), '')


def harness_context():
    return any(v in os.environ for v in AGENT_ENV)


def caller_seat(*, saved_only=False):
    """A harness session's identity comes only from its saved session state."""
    from . import session
    sid = caller_session()
    if sid:
        state = session._load_state(sid) if saved_only else session.load(sid)
        return state.get('seat', '') if state.get('sid') == sid and not state.get('ephemeral') else ''
    if harness_context() or seats.ephemeral({'cwd': os.getcwd()}):
        return ''
    name = seats.seat_name(sid)
    return f'name:{name}' if name else f'dir:{seats.project_root(os.getcwd())}'


def human():
    """The user at a terminal: a terminal on both ends, no agent harness around it, and an explicit yes."""
    if harness_context() or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        return input(t('cli.confirm-human') + ' ').strip().lower() in ('y', 'yes', '是', '确认')
    except EOFError:
        return False


def consent(action, quote, seat=None):
    """The user runs this in a terminal, or the agent quotes the user's own words (from this session when it
    is known, else this seat; last 30 minutes) that say this action. A guard against slips, not authentication."""
    if human():
        return True
    sid = caller_session()
    return govern.user_said(quote, seat if seat is not None else caller_seat(), action=action, session=sid or None)


def consent_once(action, quote):
    """The user's words approve one action once: the same words cannot approve something else later."""
    if human():
        return True
    key = hashlib.sha1(f'{caller_session()}|{action}|{quote.strip()}'.encode()).hexdigest()
    with store.update_json(store.state('quotes-used.json')) as used:
        if key in used:
            return False
        used[key] = store.now()
    return True


def governs(seat):
    return seats.authorize(seat, caller_session(), 'govern')


def caller(*, saved_only=False):
    return caller_seat(saved_only=saved_only), caller_session()


def history_actor():
    return caller() if harness_context() else None


def cmd_init(a):
    from . import install
    hs = [x for x in a.harness.split(',') if x.strip()] if a.harness is not None else None
    if a.profile:
        profile = store.expand_path(a.profile)
        if not profile.is_dir():
            print(t('init.no-profile', d=a.profile))
            return 2
        if a.plan or a.dry_run:
            config.PREVIEW['dir'] = str(profile)  # shown as if copied in; nothing is written
        else:
            install.load_profile(a.profile)
    if a.plan:
        print(json.dumps(install.plan(hs), ensure_ascii=False, indent=1))
        return 0
    preset = config.config().get('init') or {}
    manage = a.manage if a.manage is not None else preset.get('manage')
    daily = a.daily if a.daily is not None else preset.get('daily')
    if not install.valid_time(daily):
        print(t('init.bad-time', at=daily))
        return 2
    if not a.yes and not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(t('init.need-yes'))
        return 2
    if not a.yes:
        p = install.plan(hs)
        print(t('init.found', h=', '.join(p['harnesses']) or '-', home=p['data_dir']))
        for q in p['questions']:
            if (q['id'] == 'manage' and manage is not None) or (q['id'] == 'daily' and daily is not None):
                continue
            print('\n' + q['question'])
            for i, o in enumerate(q['options'], 1):
                print(f"  {i}. {o['label']}" + (f" — {o.get('description', '')}" if o.get('description') else ''))
            while True:
                ans = input('> ').strip()
                if q['id'] == 'manage' and ans in ('', '1', '2', 'y', 'n', 'yes', 'no'):
                    manage = ans in ('', '1', 'y', 'yes')
                    break
                if q['id'] == 'daily':
                    cand = '09:00' if ans in ('', '1') else 'none' if ans == '2' else ans
                    if install.valid_time(cand):
                        daily = cand
                        break
                print(t('init.again'))
    out = install.apply(hs, True if manage is None else manage, daily or '09:00', a.dry_run)
    print('\n'.join(out))
    return 1 if any(x.startswith('!!') for x in out) else 0


def cmd_off(a, on=False, *, terminal=False, recovery=None, session_only=False):
    l1, sid = False, ''
    action = 'resume' if on else 'pause'
    action_key = 'action.resume' if on else 'action.pause'
    if session_only:
        from . import session
        sid = caller_session()
        state = session._load_state(sid) if sid else {}
        if not sid or state.get('sid') != sid or state.get('ephemeral'):
            raise ValueError('no registered seat for this harness session')
        if not govern.user_said(a.quote, action=action, session=sid):
            print(t('cli.need-user-quote', action=t(action_key)))
            return 1
    elif not terminal:
        me, sid = caller(saved_only=recovery is not None)
        l1 = (seats.authorize(me, sid, 'hierarchy') if recovery is None else
              seats.recovery_governance(recovery, me, sid))
        if not l1 and (a.all or not sid and seats.governance()):
            terminal = human()
            if not terminal:
                print(t('cli.need-governance'))
                return 1
        if not terminal and not consent(action, a.quote, me):
            print(t('cli.need-user-quote', action=t(action_key)))
            return 1
    project_control = l1 or not sid
    key = 'projects' if project_control else 'sessions'
    root = seats.project_root(os.getcwd()) if project_control else sid
    with store.update_json(store.state('paused.json')) as p:
        if not session_only:
            p.setdefault('projects', [])
        p.setdefault('sessions', [])
        if a.all:
            p['all'] = not on
            if on:
                p['projects'] = []
                p['sessions'] = []
        elif on:
            p[key] = [x for x in p[key] if x != root]
        else:
            if root not in p[key]:
                p[key].append(root)
    print(t('cli.on' if on else 'cli.off', scope='all' if a.all else root))
    return 0


def cmd_uninstall():
    from . import install
    print('\n'.join(install.uninstall()))
    return 0


def cmd_propose(a):
    me, sid = caller()
    origin = seats.domain(me, sid)
    kind_name = a.kind or ('proposal' if origin else 'rule')
    kind = 'crossseat' if a.kind == 'crossseat' else 'proposal'
    target = a.target
    if target == 'domain' and not origin:
        raise ValueError('this session has no domain')
    if kind == 'crossseat':
        peer = resolve_seat(a.seat) if a.seat else ''
        same_domain = False
        if peer and origin:
            reg = seats.registry()
            peer_entry = reg['seats'].get(peer, {})
            same_domain = (
                peer_entry.get('parent_domain') == origin
                or peer_entry.get('leads_domain') == origin
                or peer == seats.lead_of(origin, reg)
            )
        if same_domain:
            if target == 'global':
                raise ValueError(t('propose.same-domain-global', seat=seats.label(peer, reg['seats'])))
        elif peer or target != 'domain':
            target = 'global'
    elif a.kind in ('rule', 'policy') or (a.kind == 'norm' and a.target != 'domain'):
        target = 'global'
    reply_to = getattr(a, 'reply_to', '') or ''
    iid = govern.add(kind, f'[{kind_name}] {a.text}', me, seats.project_root(os.getcwd()), session=sid,
                     target=target, ref=peer if kind == 'crossseat' else '', reply_to=reply_to)
    wake_flag = getattr(a, 'wakeup', None)
    explicit_wakeup = wake_flag is True
    auto_wakeup = wake_flag is None
    if explicit_wakeup or auto_wakeup:
        from . import dispatch
        res = None
        if explicit_wakeup:
            res = dispatch.wake_upstream(
                iid,
                source_seat=me,
                reply_to=reply_to,
                trigger=getattr(a, 'trigger', '') or '',
                auto_open=bool(getattr(a, 'auto_open', False)),
            )
        else:
            try:
                if dispatch.has_multi_window_upstream(iid, source_seat=me):
                    res = dispatch.wake_upstream(
                        iid,
                        source_seat=me,
                        reply_to=reply_to,
                        trigger=getattr(a, 'trigger', '') or '',
                        auto_open=False,
                    )
            except Exception:
                res = None
        if res is not None and (explicit_wakeup or res.get('action') != 'no-window'):
            if getattr(a, 'json', False):
                print(json.dumps(res, ensure_ascii=False, indent=1))
                return 0
            seat_label = seats.label(res['seat']) if res.get('seat') else '-'
            act = res.get('action')
            if act == 'woken':
                print(t('propose.woken', id=iid, seat=seat_label, window=res['window'], state=res.get('run_state', '')))
            elif act == 'launched':
                print(t('propose.launched', id=iid, seat=seat_label, window=res['window']))
            elif act == 'queued':
                print(t('propose.queued', id=iid, seat=seat_label, state=res.get('run_state', '')))
            elif act == 'cooldown':
                print(t('propose.cooldown', id=iid, seat=seat_label, sec=res.get('cooldown_remaining', 0)))
            elif act == 'degraded-max-hops':
                print(t('propose.degraded-max-hops', id=iid, seat=seat_label, chain=res.get('chain_id', iid),
                        hops=res.get('hops', 0), max_hops=res.get('max_hops', dispatch.DEFAULT_MAX_HOPS)))
            elif act == 'already-woken':
                print(t('propose.already-woken', id=iid))
            else:
                print(t('propose.no-window', id=iid, seat=seat_label))
            return 0
    if getattr(a, 'json', False):
        print(json.dumps({'id': iid, 'reply_to': reply_to, 'action': 'passive'}, ensure_ascii=False, indent=1))
        return 0
    print(t('cli.proposed', id=iid))
    return 0


def _approval_reminder(text):
    """Check the stored footer in either language, even after a language change."""
    from .i18n import M
    now = todo.pending()
    body, _, footer = text.rpartition('\n')
    template = next((s for s in M['verify.confirm'] if footer.startswith(s.partition('{id}')[0])), None)
    if now and (not template or footer == template.format(id=todo.list_id(now), n=len(now))):
        return text
    history = body if template else text
    first, _, rest = history.partition('\n')
    if first in M['daily.unapproved']:
        history = rest
    return t('verify.stale' if now else 'verify.empty') + '\n' + history


def cmd_inbox(a, *, reg=None, recovery=False):
    actor = caller(saved_only=recovery)
    if a.action in (None, 'list', 'show'):
        reg = seats.registry() if reg is None else reg

    def visible(item):
        if not recovery:
            return govern.allowed(actor, item, reg=reg)
        # Without the live registry, domain membership and reviewer delegation cannot be established.
        return seats.recovery_governance(reg, *actor) or (bool(actor[0]) and item.get('seat') == actor[0]
                and not item.get('origin_domain') and item.get('handler', 'governance') in ('governance', 'review', ''))

    if a.action == 'list' or not a.action:
        items = govern.open_items() if not a.all else govern.inbox()['items']
        items = [it for it in items if visible(it)]
        for it in items:
            print(f"{it['id']} [{it['kind']}]{' !' if it.get('blocking') else ''} {it['status']} {it['created'][:16]} "
                  f"{seats.label(it['seat'], reg['seats']) if it.get('seat') else '-'}: {it['text'][:160]}")
        if not items:
            print(t('cli.inbox-empty'))
        return 0
    if a.action == 'show':
        it = next((x for x in govern.inbox()['items'] if x['id'] == a.id and visible(x)), None)
        if it and it['kind'] == 'unapproved':
            it = it.copy()
            it['text'] = _approval_reminder(it.pop('full_text', it['text']))
        print(json.dumps(it, ensure_ascii=False, indent=1) if it else t('inbox.no-item', id=a.id))
        return 0 if it else 1
    if a.action in ('close', 'escalate'):
        err = (govern.close(a.id, a.left or '', a.note or '', who=actor[0], actor=actor) if a.action == 'close' else
               govern.escalate(a.id, a.note or '', actor=actor))
        print(err or (t('cli.closed', id=a.id) if a.action == 'close' else t('cli.done')))
        return 1 if err else 0
    return 2


def cmd_error(a):
    actor = caller()
    if a.action == 'report':
        eid = govern.record_error('reported', actor[0], seats.project_root(os.getcwd()), context=a.text, session=actor[1])
        print(eid)
        return 0
    if a.action == 'classify':
        n = govern.classify(a.id, a.key, actor=actor)
        print(t('cli.classified', id=a.id, key=a.key, n=n) if n >= 0 else t('inbox.no-item', id=a.id))
        return 0 if n >= 0 else 1
    if a.action == 'close':
        err = govern.close_error(a.id, a.left or '', a.note or '', who=actor[0], actor=actor)
        print(err or t('cli.closed', id=a.id))
        return 1 if err else 0
    for it in store.read_json(store.path(*govern.ERRORS), {}).get('items', [])[-40:]:
        if not govern.error_visible(actor, it['id']):
            continue
        print(f"{it['id']} {it['status']:7} {it['source']:15} {it.get('key', '') or '-':20} {it['at'][:16]} "
              f"{(it.get('said') or it.get('context') or '')[:100]}")
    return 0


def cmd_bootstrap_governance(a, sid):
    from . import session, transcripts

    cwd = os.getcwd()
    identity = {}
    seat = seats.identify({'session': sid, 'cwd': cwd}, identity)
    if not seat:
        raise ValueError('no registered seat for this harness session')
    harness = next(h for var, h in SESSION_ENV.items() if os.environ.get(var))
    path = transcripts.bootstrap_path(harness, sid)
    if not govern.user_said(a.quote, seat, action='governance', session=sid, transcript=(harness, path)):
        print(t('cli.need-user-quote', action=t('action.governance')))
        return 1

    with session.lock(sid):
        if caller_seat():  # A hook registered this session while the command was starting.
            return cmd_seat(a)
        state = session.load(sid)
        if state.get('seat') or state.get('ephemeral'):
            raise ValueError('no registered seat for this harness session')
        store.ensure_repo()
        seats.set_governance(seat, session_id=sid, name=a.name, actor=(seat, sid), bootstrap=True)
        state.update(identity, sid=sid, harness=harness, cwd=cwd, transcript=str(path))
        session.save(sid, state)
    print(t('seat.governance-set', seat=seats.label(seat)))
    return 0


def cmd_seat(a, bootstrap=False, *, reg=None):
    if a.adopt is not None and (a.action not in ('new', 'admit') or not a.lead):
        raise ValueError('--adopt requires seat new or seat admit with --lead')
    if a.session is not None and (a.action not in ('new', 'admit') or not a.session):
        raise ValueError('--session requires seat new or seat admit and a session ID')
    if a.clear and (a.action != 'governance' or a.seat or a.name is not None):
        raise ValueError('--clear requires seat governance without a seat or --name')
    if a.action in (None, 'list'):
        reg = seats.registry() if reg is None else reg
        gov = seats.governance_of(reg)
        tier = 2 if seats.strict() else int(bool(gov))
        print(t('seat.list-head', gov=seats.label(gov, reg['seats']) if gov else '-',
                tier=tier))
        for line in scope_policy_lines(tier):
            print(line)
        if a.tree:
            seat_tree(reg, gov)
            return 0
        for s_, v in sorted(reg['seats'].items()):
            print(f"- {seats.label(s_, reg['seats'])} [{s_}] {v.get('duty') or t('seat.no-duty')} {v.get('tags') or ''} "
                  f"{('scope=' + ','.join(v['scope'])) if v.get('scope') else ''} "
                  f"{('read_scope=' + ','.join(v['read_scope'])) if v.get('read_scope') else ''} ({v.get('by')}, {v.get('since')})")
        for s_, v in sorted(reg.get('pending', {}).items()):
            print(f"- {seats.label(s_, reg['seats'])} [{s_}] {t('seat.pending')}: {v.get('asked') or '-'}")
        return 0
    actor = caller()
    me, sid = actor
    if a.action == 'propose-duty':  # a new window: the duty the user confirmed, for governance to register
        duty = a.seat or a.duty or ''
        if not duty or not consent('approve', a.quote):
            print(t('cli.need-user-quote', action=t('action.approve')))
            return 1
        if seats.tier() == 0:
            seats.admit(me, duty, None, by='user')
        else:
            govern.add('admit', t('seat.duty-proposed', seat=seats.label(me), duty=duty), me, seats.project_root(os.getcwd()),
                       ref=me, dedupe=f'admit:{me}', session=sid)
        print(t('cli.done'))
        return 0
    if a.action == 'governance':
        if bootstrap:
            return cmd_bootstrap_governance(a, sid)
        if a.clear:
            terminal = human()
            if not terminal and not govern.user_said(a.quote, me, action='clear-governance', session=sid or None):
                print(t('cli.need-user-quote', action=t('action.clear-governance')))
                return 1
            seats.downgrade(clear=True, actor=None if terminal else actor)
            print(t('seat.governance-cleared'))
            return 0
        seat = resolve_seat(a.seat) if a.seat else me
        if not human():
            if seats.governance():
                seats._require(actor, 'hierarchy')
            if not govern.user_said(a.quote, me, action='governance', session=caller_session() or None):
                print(t('cli.need-user-quote', action=t('action.governance')))
                return 1
        seats.set_governance(seat, session_id=sid if seat == me else '', name=a.name, actor=actor)
        print(t('seat.governance-set', seat=seats.label(seat)))
        return 0
    if a.action == 'flatten':
        if a.seat:
            raise ValueError('seat flatten applies to all leads and takes no seat ID')
        seats.downgrade(actor=actor)
        print(t('cli.done'))
        return 0
    ref = a.seat or ''
    if not ref:
        raise ValueError('this seat command requires a seat ID')
    seat = f"name:{ref.removeprefix('name:')}" if a.action == 'new' else resolve_seat(ref)
    scope = None if a.scope is None else [x for x in a.scope.split(',') if x]
    reads = None if a.read_scope is None else [x for x in a.read_scope.split(',') if x]
    parent = seats.KEEP_PARENT if a.parent is None else parent_seat(a.parent)
    if a.action in ('admit', 'new'):
        if scope is None and a.action == 'admit' and seat.startswith('dir:') and parent is seats.KEEP_PARENT and (
                not a.lead and not seats.lead_domain(*actor) and
                not any(seats.registry()['seats'].get(seat, {}).get(k) for k in ('parent_domain', 'leads_domain')) and
                (a.name is None or seat not in seats.registry()['seats'])):
            scope = [seat[4:]]
        tags = None if a.tags is None else [x for x in a.tags.split(',') if x]
        if a.replace and not a.lead:
            raise ValueError('--replace requires --lead')
        if a.session and seat.startswith('dir:') and not a.lead:
            raise ValueError('--session must identify a known session of the directory lead')
        adopt = [child.strip() for child in a.adopt.split(',')] if a.adopt is not None else []
        if '' in adopt:
            raise ValueError('--adopt requires comma-separated seat IDs')
        seats.admit(seat, a.duty or '', tags, by=me, scope_=scope, read_scope_=reads,
                    session_id=a.session or '', name=a.name, actor=actor, lead=a.lead, parent=parent,
                    replace=resolve_seat(a.replace) if a.replace else '', adopt=tuple(map(resolve_seat, adopt)))
        if a.action == 'admit':
            govern_close_admit(seat, actor)
        task_id = ''
        if getattr(a, 'task', ''):
            task_id = govern.tell(seat, a.task, actor=actor, kind='dispatch')
        if a.session and seat.startswith('name:'):
            print(t('seat.bound-session', seat=seats.label(seat), sid=a.session))
        should_open_tmux = (
            a.action == 'new'
            and not getattr(a, 'no_tmux', False)
            and (
                getattr(a, 'tmux', False)
                or bool(a.session)
                or (a.harness or '').lower() == 'antigravity'
                or (not a.harness and bool(os.environ.get('ANTIGRAVITY_AGENT') or os.environ.get('ANTIGRAVITY_CONVERSATION_ID')))
            )
        )
        opened_tmux = False
        if should_open_tmux:
            from . import antigravity_api, tmux
            if tmux.in_tmux():
                fresh_reg = seats.registry(cache_import=False)
                init_prompt = ''
                if getattr(a, 'task', ''):
                    init_prompt = (f'请查收收件箱任务 {task_id} 并按要求执行'
                                   if len(a.task) > 280 else f'请查收收件箱任务 {task_id} 并按要求执行：{a.task}')
                res = tmux.open_seat_window(
                    seat,
                    fresh_reg,
                    session_id=a.session or '',
                    cwd=getattr(a, 'cwd', '') or '',
                    harness=a.harness or '',
                    prompt=init_prompt,
                    focus=bool(getattr(a, 'focus', False)),
                )
                if res.get('ok'):
                    opened_tmux = True
                    key = 'seat.tmux-existing' if res.get('action') == 'existing' else 'seat.tmux-opened'
                    print(t(key, window=res['window_name'], index=res['window_index'], cmd=res.get('command', '')))
                    try:
                        snap = antigravity_api.collect_org_snapshot(include_tmux=True)
                        tmux.sync_status_badges(snap)
                    except Exception:
                        pass
                else:
                    print(t('seat.tmux-failed', err=res.get('error', 'unknown')), file=sys.stderr)
        if a.session and seat.startswith('name:'):
            return 0
        if a.action == 'new' and not opened_tmux:
            name = seat.partition(':')[2]
            quoted_name = shlex.quote(name)
            if quoted_name == name:
                quoted_name = f'"{name}"'
            print(t('seat.start-command', cmd=f'AGENT_KIT_SEAT={quoted_name} {shlex.quote(a.harness or "claude")}'))
    elif a.action == 'approve':  # the user admits a waiting seat directly while governance is away
        user_at_terminal = not governs(me) and human()
        if not user_at_terminal:
            seats._require(actor, 'govern')
        if not user_at_terminal and not consent('approve', a.quote, me):
            print(t('cli.need-user-quote', action=t('action.approve')))
            return 1
        approval_actor = None if user_at_terminal else actor
        seats.admit(seat, a.duty or '', by='user', scope_=scope, actor=approval_actor)
        govern_close_admit(seat, approval_actor)
    elif a.action == 'rename':  # agent-kit seat rename <old> --to <new>
        if not a.to:
            print(t('seat.rename-usage'))
            return 1
        try:
            left = seats.rename(seat, resolve_seat(a.to) if ':' in a.to else f'name:{a.to}', actor=actor)
        except ValueError as error:
            print(error)
            return 1
        print(t('seat.renamed', old=seats.label(seat), new=a.to))
        if left:
            print(t('seat.rename-left', files=', '.join(left), old=seat[5:], new=a.to))
    elif a.action == 'drop':
        seats.drop(seat, parent_seat(a.reassign) if a.reassign else seats.KEEP_PARENT, actor=actor)
        g = seats.governance()
        if g:
            todo.reassign(seat, g)
    elif a.action == 'demote':
        seats.downgrade(seat, actor=actor)
    elif a.action == 'duty':
        seats.admit(seat, a.duty or '', by=me, scope_=scope, read_scope_=reads, actor=actor, name=a.name)
    elif a.action == 'move':
        if parent is seats.KEEP_PARENT:
            raise ValueError('seat move requires --parent')
        seats.move(seat, parent, actor=actor)
    print(t('cli.done'))
    return 0


def parent_seat(value):
    return value if value == 'governance' else resolve_seat(value)


def seat_tree(reg, gov):
    entries = reg['seats']
    print(seats.label(gov, entries) + ' [L1]' if gov else 'Seats')
    for seat, entry in sorted(entries.items()):
        if seat == gov or entry.get('parent_domain'):
            continue
        domain = entry.get('leads_domain')
        print(f'  - {seats.label(seat, entries)} [{seat}]' + (f' [L2 · {domain}]' if domain else ''))
        if domain:
            for child, info in sorted(entries.items()):
                if info.get('parent_domain') == domain:
                    print(f'    - {seats.label(child, entries)} [{child}] [L3]')


def govern_close_admit(seat, actor):
    if seat in seats.registry()['pending']:
        return
    for it in govern.open_items():
        if it['kind'] in ('admit', 'admit-review') and it.get('ref') == seat:
            govern.close(it['id'], f'seat:{seat}', 'admitted', who=actor[0] if actor else 'user', actor=actor)


def dump(rows, as_json):
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    return 0


def select_domain(selector, actor):
    if not selector:
        return seats.domain(*actor)
    reg = seats.registry()
    if seats.lead_of(selector, reg):
        return selector
    domain = reg['seats'].get(resolve_seat(selector), {}).get('leads_domain')
    if not domain:
        raise ValueError(f'{selector}: no active domain')
    return domain


def cmd_memory(a):
    actor = caller()
    domain = '' if a.globally else select_domain(a.domain, actor)
    if a.action == 'list':
        if a.domain is not None:
            if domain:
                seats._require(actor, 'domain_read', domain)
            dirs = [memory.domain_dir(domain)] if domain else []
        elif a.all:
            seats._require(actor, 'memory_review')
            dirs = memory.all_stores()
            if governs(actor[0]):
                dirs += [memory.domain_dir(v['leads_domain']) for v in seats.registry()['seats'].values()
                         if v.get('leads_domain')]
        elif a.globally:
            dirs = [memory.global_dir()]
        else:
            seat = resolve_seat(a.seat) if a.seat else actor[0]
            if seat != actor[0]:
                seats._require(actor, 'memory_review')
            dirs = memory.stores(seat, domain)
        rows = []
        for d in dirs:
            for r in memory.summary(d):
                r['store'] = ('global' if memory.is_global(d) else
                              memory.domain_of(d) or seats.label(memory.seat_of_home(d.parent)))
                rows.append(r)
        if a.json:
            return dump(rows, True)
        for r in rows:
            tag = r['action'] or r['type']
            when = r['expires'] and f"expires {r['expires']}" or r['verify'] and 'verify' or r['source'] and 'source' or ''
            print(f"{r['store']:>14} {r['name']:28} {tag:16} {when:20} used {r['last_used'][:10] or '-':10} {r['description'][:70]}")
        return 0
    if a.action == 'promote':
        seats._require(actor, 'memory_review')
        for f in a.names:
            if memory.domain_of(f) and not governs(actor[0]):
                raise ValueError('domain memory can be promoted only by governance')
            dst = memory.promote(f)
            print(dst)
            src = store.expand_path(f)
            store.commit('memory: promote to global', 'governance', [f, dst, src.with_suffix(''), dst.with_suffix(''),
                                                                    src.parent / 'MEMORY.md',
                                                                    memory.global_dir() / 'MEMORY.md'])
        return 0
    if a.action in ('confirm', 'reject'):
        if a.domain is not None and not domain:
            raise ValueError('this session has no domain')
        if domain:
            seats._require(actor, 'domain_write', domain)
        else:
            seats._require(actor, 'govern')
        terminal = human() if not actor[1] else False
        source = govern.quote_source(a.quote, actor[0], action=a.action, session=actor[1] or None)
        if not terminal and (not source or domain and not actor[1]):
            print(t('cli.need-user-quote', action=t(f'action.{a.action}')))
            return 1
        directory = memory.domain_dir(domain) if domain else memory.global_dir()
        store.managed_path(directory / 'MEMORY.md', directory)
        if not a.names:
            raise ValueError(f'memory {a.action} requires a rule name')
        selected = {}
        for name in a.names:
            p = directory / f'{memory.safe(Path(name).stem if name.endswith(".md") else name)}.md'
            store.managed_path(p, directory)
            if not p.is_file():
                raise ValueError(t('inbox.no-item', id=name))
            spec = memory.read_rule(p)
            if spec is None:
                raise ValueError(f'{name}: not a declarative rule')
            if not terminal and not govern.rule_action_named(source[2], a.action, spec['id'], p.stem):
                raise ValueError(t('cli.quote-rule-name', rule=p.stem))
            selected[p] = spec
        done = []
        replayed = False
        for p, spec in selected.items():
            digest = rules.content_digest(spec)
            if not terminal and not govern.consume_rule_quote(source, domain, p.stem, digest, a.action):
                print(t('cli.quote-used'))
                replayed = True
                continue
            if a.action == 'reject':
                p.unlink()
                if domain:
                    govern.confirm_needed(p)
                for it in govern.open_items():
                    if it['kind'] == 'confirm' and it.get('ref') == spec['id']:
                        govern.close(it['id'], 'done', f'rejected by the user: {a.quote[:100]}')
            else:
                govern.confirm(spec['id'], digest, a.quote)
            done.append(p)
        memory.index(directory)
        store.commit(f'memory: {a.action} {", ".join(a.names)}', 'user', done + [directory / 'MEMORY.md'])
        print(t('cli.done'))
        return int(replayed)
    code = 0
    if a.domain is not None or a.dir:
        dirs = ([memory.domain_dir(domain)] if domain else []) if a.domain is not None else [config.expand(a.dir)]
        if a.domain is not None and domain:
            seats._require(actor, 'domain_read', domain)
    elif seats.authorize(*actor, 'memory_review'):
        dirs = memory.all_stores()
    else:
        dirs = memory.stores(actor[0], domain)
        if a.action == 'index':
            dirs.remove(memory.global_dir())
            if domain and not seats.authorize(*actor, 'domain_write', domain):
                dirs.remove(memory.domain_dir(domain))
    for d in dirs:
        if a.action == 'index':
            seats_for_dir = (memory.seat_of_home(d.parent) == actor[0] and d.resolve() ==
                             (store.home().resolve() / 'seats' / memory.seat_key(actor[0]) / 'memory'))
            d_domain = memory.domain_of(d)
            if d_domain:
                seats._require(actor, 'domain_write', d_domain)
                if d.resolve() != store.home().resolve() / 'domains' / d_domain / 'memory':
                    raise ValueError('index requires the domain memory directory')
            elif not seats_for_dir:
                seats._require(actor, 'memory_review')
        elif a.dir and d.resolve() not in {p.resolve() for p in memory.stores(actor[0], domain)}:
            seats._require(actor, 'memory_review')
            if memory.domain_of(d):
                seats._require(actor, 'domain_read', memory.domain_of(d))
        if a.action == 'index':
            memory.index(d)
        errors, warnings = memory.lint(d)
        for x in errors:
            print(f'ERROR {d.parent.name}: {x}')
            code = 1
        for x in warnings:
            print(f'WARN  {d.parent.name}: {x}')
    if a.action == 'index':
        store.commit('memory: index', 'agent-kit', [d / 'MEMORY.md' for d in dirs])
    return code


def cmd_todo(a):
    observer = history_actor()
    reg = seats.registry()
    targets = None if seats.authorize_actor(observer, 'hierarchy', reg=reg) else [
        seat for seat in sorted(set(reg['seats']) | {observer[0]})
        if seats.authorize_actor(observer, 'todo_read', seat, reg=reg)]
    if a.action == 'approve':  # the user approves verify commands for the unattended daily run
        if not human() and not governs(caller_seat()):
            print(t('cli.need-governance'))
            return 1
        if not consent('approve', a.quote):
            print(t('cli.need-user-quote', action=t('action.approve')))
            return 1
        cmds = [x for x in (a.seat, a.text) if x]
        if a.pending is not None:
            now = todo.pending()
            if a.pending != todo.list_id(now):  # the list the user saw, not whatever is pending by now
                print(t('todo.list-changed') if a.pending else t('todo.need-list-id'))
                return 1
            cmds += [c for c in now if c not in cmds]
        if not consent_once('approve', a.quote):
            print(t('cli.quote-used'))
            return 1
        for c in cmds:
            todo.approve(c)
            print(t('todo.approved', cmd=c[:120]))
        print(t('todo.approved-n', n=len(cmds)))
        return 0
    if a.action == 'pending':
        seats._require(observer, 'govern', reg=reg)
        now = todo.pending()
        if now:
            entries = todo.pending_items()
            if {item['cmd'] for item in entries} != set(now):
                print(t('todo.list-changed'))
                return 1
            print(todo.format_unapproved_summary(entries, pending_id=todo.list_id(now)))
        print(t('todo.list-id', id=todo.list_id(now), n=len(now)))
        return 0
    if a.action == 'revoke':  # taking an approval back needs no quote: it only removes a permission
        if not human() and not governs(caller_seat()):
            print(t('cli.need-governance'))
            return 1
        print(t('todo.revoked' if todo.revoke(a.seat) else 'todo.not-approved', cmd=a.seat[:120]))
        return 0
    if a.action == 'assign':
        seat = resolve_seat(a.seat)
        seats._require(caller(), 'assign', seat)
        todo.add(seat, a.text, a.done_when or 'waiting: user')
        print(t('cli.done'))
        return 0
    if a.action in ('check', 'lint') and a.seat:
        seat = resolve_seat(a.seat)
        seats._require(observer, 'todo_read', seat, reg=reg)
        targets = [seat]
    if a.action == 'check':
        for r in todo.check_all(targets):
            print(f"[{r['state']}] {seats.label(r['seat'])}: {r['title']} ({r['output']})")
        return 0
    if a.action == 'list':
        seat = resolve_seat(a.seat) if a.seat else caller_seat()
        seats._require(observer, 'todo_read', seat, reg=reg)
        rows = todo.mine(seat)
        if a.json:
            return dump(rows, True)
        for r in rows:
            status = r.get('due') or (r.get('waiting') and 'waiting')
            if r.get('after'):
                status = ', '.join(filter(None, (r.get('verify') and 'verify', status, f"after: {r['after']}")))
            elif r.get('verify'):
                status = 'verify'
            print(f"- {r['title']}  ({status or '-'})")
        return 0
    code = 0
    for f in todo.all_files() if targets is None else (todo.file_of(seat, create=False) for seat in targets):
        store.managed_path(f, f.parent)
        for x in todo.lint(f):
            print('ERROR ' + x)
            code = 1
    return code


def cmd_norms(a):
    if a.action == 'render':
        seats._require(caller(), 'govern')
        print('\n'.join(norms.render(config.config().get('harnesses') or [])) or t('cli.nothing'))
        return 0
    root = seats.project_root(os.getcwd())
    if a.action == 'list':
        rows = norms.coverage(root)
        if a.json:
            return dump(rows, True)
        for r in rows:
            print(f"{r['force']:9} {Path(r['file']).name}:{r['line']:<4} {r['text'][:90]}" + (f"  [{', '.join(r['rules'])}]" if r['rules'] else ''))
        return 0
    code = 0
    for f in [norms.global_file()] + norms.project_files(root):
        k = norms.kind(f, root)
        for x in norms.problems(f, k or 'project'):
            print(x)
            code = 1
    return code


def cmd_rules_try(argv):
    """`agent-kit rules try [--seat window] [--cwd dir] "<command>" | --from file | --write path [--text content]`:
    governance tries a command or a write as a window would meet it; nothing is recorded. Exit 2 when a rule
    blocks it."""
    ap = argparse.ArgumentParser(prog='agent-kit rules try')
    ap.add_argument('command', nargs='?', help='the command line to judge')
    ap.add_argument('--seat', help='the window it would come from (default: this one)')
    ap.add_argument('--session', help='test a particular session of a directory seat')
    ap.add_argument('--cwd', help='the directory it would run in')
    ap.add_argument('--write', help='a file written with the write tool, in place of a command')
    ap.add_argument('--text', help='what is written to it')
    ap.add_argument('--from', dest='source', help='a file holding the command line (text a rule would stop on the way in)')
    ap.add_argument('--harness')
    a = ap.parse_intermixed_args(argv)
    actor = caller()
    seat = resolve_seat(a.seat) if a.seat else actor[0]
    sid = rule_target_session(seat, actor, explicit_seat=bool(a.seat), session_id=a.session)
    if not seats.authorize(*actor, 'try_rules', (seat, sid)) and not human():
        print(t('cli.need-governance'))
        return 1
    from . import hook
    command = Path(a.source).read_text() if a.source else (a.command or '')
    if not command and not a.write:
        print(t('rules.try-usage'))
        return 1
    cwd = os.path.abspath(os.path.expanduser(a.cwd or os.getcwd()))
    blocks, reminders, trials = hook.judge(seat, cwd, command=command, write=a.write or '', text=a.text or '',
                                           harness=a.harness or 'claude', session_id=sid)
    for kind, rows in (('block', blocks), ('remind', reminders), ('trial', trials)):
        for rule, msg in rows:
            print(f'{kind:6} {rule}: {msg}')
    if not (blocks or reminders or trials):
        print(t('rules.try-pass', seat=seats.label(seat), cwd=cwd))
    return 2 if blocks else 0


def rule_target_session(seat, actor, *, explicit_seat=False, session_id=None):
    if session_id is not None:
        return session_id
    if not explicit_seat:
        return actor[1]
    reg = seats.registry()
    bound = reg['seats'].get(seat, {}).get('lead_sessions', [])
    if seat == seats.governance_of(reg) and seat.startswith('dir:'):
        bound = reg.get('governance_sessions', [])
    return next(iter(bound), actor[1] if seat == actor[0] else '')


def cmd_rules(a):
    catalog = rules.all_rules(domains=rules.visible_domains(history_actor()))
    if a.action == 'test':
        fails = rules.self_test(catalog)
        actor = caller()
        rules.record_domain_health(catalog, fails, lambda domain: seats.authorize(*actor, 'domain_write', domain))
        for r, e, ex in fails:
            print(f'FAIL {r} want={e} {ex}')
        print(t('doctor.selftest', n=len(fails)))
        return 1 if fails else 0
    from .daily import rule_hits
    hits = rule_hits()
    for r in catalog:
        print(f'{r.id:26} {r.action:7} {r.source:16} hits(90d)={hits.get(r.id, 0):<4} {", ".join(sorted(r.on))}')
    return 0


def cmd_import_memory(a):
    """Copy notes from another directory into global memory or a seat's memory (governance tool)."""
    from . import install
    seats._require(caller(), 'govern')
    src = config.expand(a.src)
    target = memory.seat_dir(resolve_seat(a.seat)) if a.seat else memory.global_dir()
    n, _ = install.import_notes(src, target, f'imported on {store.today()} from {src}')
    store.commit(f'memory: import {n} notes from {src}', 'governance', [target])
    print(t('init.memory-imported', n=n, src=src, dst=target))
    return 0


def cmd_activity(a):
    from . import activity
    actor = history_actor()
    reg = seats.registry()
    if a.session:  # the pane beside the chat names its session
        from . import session as session_mod
        seat = session_mod.load(a.session).get('seat') or caller_seat()
    else:
        seat = resolve_seat(a.seat) if a.seat else (None if a.all else caller_seat())
    if seat:
        seats._require(actor, 'history_target', seat, reg=reg)
    if a.cmd == 'watch':
        return activity.watch(seat, actor=history_actor)
    since = time.time() - (a.days or 2) * 86400
    rows = [r for r in activity.rows(seat, since) if activity.visible(r, actor, reg)]
    for r in rows[-(a.limit or 60):]:
        print(activity.fmt(r))
    if not rows:
        print(t('activity.none'))
    return 0


def cmd_journal(a):
    """A day's page (today by default), every window's for the user and for governance and the journal seat,
    a window's own otherwise. --since: the turns written since then, the look-back's view."""
    from . import journal
    actor = history_actor()
    seat = resolve_seat(a.seat) if a.seat else None
    if seat and not seats.authorize_actor(actor, 'history_target', seat):
        print(t('journal.own-only'))
        return 1
    if a.since:
        ts = time.mktime(time.strptime(a.since[:19], '%Y-%m-%dT%H:%M:%S' if 'T' in a.since else '%Y-%m-%d'))
        if a.json:
            print('\n'.join(json.dumps(r, ensure_ascii=False) for r in journal.since(ts, seat, actor=actor)))
        else:
            print('\n'.join(journal.lookback(ts, per_seat=10 ** 6, seat=seat, actor=actor)) or t('journal.none', day=a.since))
        return 0
    day = {'today': store.today(), 'yesterday': journal.days_back(2)[1]}.get(a.day or 'today', a.day)
    time.strptime(day, '%Y-%m-%d')
    if a.json:
        print('\n'.join(json.dumps(r, ensure_ascii=False) for r in journal.turns(day, seat, actor=actor)))
    else:
        print(journal.render(day, seat, detail=a.detail, actor=actor), end='')
    return 0


def cmd_tell(a):
    if getattr(a, 'now', False):
        return cmd_dispatch(a)
    seat, actor = resolve_seat(a.seat), caller()
    if getattr(a, 'cwd', None) is not None or getattr(a, 'harness', None) is not None:
        seats._require(actor, 'manage_child', seat)
    print(govern.tell(seat, a.text, actor=actor))
    return 0


def cmd_dispatch(a):
    from . import dispatch
    control = getattr(a, 'watch_queue', False) or getattr(a, 'drain', False)
    if (control or getattr(a, 'status', False)) and harness_context():
        reg = seats.registry()
        if seats.governance_of(reg) or seats.strict():
            actor = caller()
            if control:
                seats._require(actor, 'hierarchy', reg=reg)
            elif not (seats.authorize(*actor, 'hierarchy', reg=reg) or seats.lead_domain(*actor, reg=reg)):
                raise ValueError('seat authority denied: dispatch status')
    if getattr(a, 'watch_queue', False):
        return dispatch.watch_queue(poll_interval=getattr(a, 'poll', 3.0), max_seconds=getattr(a, 'max_seconds', 3600))
    if getattr(a, 'drain', False):
        events = dispatch.drain_queue()
        if getattr(a, 'json', False):
            print(json.dumps(events, ensure_ascii=False, indent=1))
        elif events:
            for ev in events:
                ref_id = ev.get('ids') or ev.get('notice_id') or ev.get('item_id') or ''
                print(f"{ev.get('seat')} {ref_id}: {ev.get('action')}")
        else:
            print(t('dispatch.empty'))
        return 0
    if getattr(a, 'status', False):
        items = dispatch.queue_items('queued')
        if getattr(a, 'json', False):
            print(json.dumps(items, ensure_ascii=False, indent=1))
        elif not items:
            print(t('dispatch.empty'))
        else:
            for it in items:
                ref_id = it.get('notice_id') or it.get('item_id') or ''
                direction = it.get('direction', 'downstream')
                print(f"{it['id']} [{direction}] {it['seat']} {ref_id} ({it.get('reason', '')}) {it.get('created', '')[:16]}")
        return 0
    if not getattr(a, 'seat', '') or not getattr(a, 'text', ''):
        raise ValueError('dispatch requires <seat> and <text> (or --status / --drain / --watch-queue)')
    seat = resolve_seat(a.seat)
    res = dispatch.dispatch(
        seat,
        a.text,
        actor=caller(),
        trigger=getattr(a, 'trigger', '') or '',
        auto_open=not getattr(a, 'no_open', False),
        cwd=getattr(a, 'cwd', None),
        harness=getattr(a, 'harness', None),
        reply_to=getattr(a, 'reply_to', '') or '',
    )
    if getattr(a, 'json', False):
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0
    label = seats.label(seat)
    act = res.get('action')
    if act == 'woken':
        print(t('dispatch.woken', id=res['notice_id'], seat=label, window=res['window'], state=res.get('run_state', '')))
    elif act == 'launched':
        print(t('dispatch.launched', id=res['notice_id'], seat=label, window=res['window']))
    elif act == 'queued':
        print(t('dispatch.queued', id=res['notice_id'], seat=label, state=res.get('run_state', '')))
    elif act == 'cooldown':
        print(t('dispatch.cooldown', id=res['notice_id'], seat=label, sec=res.get('cooldown_remaining', 0)))
    elif act == 'degraded-max-hops':
        print(t('dispatch.degraded-max-hops', id=res['notice_id'], seat=label, chain=res.get('chain_id', res['notice_id']),
                hops=res.get('hops', 0), max_hops=res.get('max_hops', dispatch.DEFAULT_MAX_HOPS)))
    elif act == 'already-woken':
        print(t('dispatch.already-woken', id=res['notice_id']))
    else:
        print(t('dispatch.no-window', id=res['notice_id'], seat=label))
    return 0


def cmd_org(a):
    from . import antigravity_api, org_tui, tmux
    if a.install_tmux:
        ok, err = tmux.install_tmux_ui()
        if not ok:
            print(t('org.not-in-tmux') if err == 'not inside tmux' else err, file=sys.stderr)
            return 1
        snap = antigravity_api.collect_org_snapshot(include_tmux=True)
        tmux.sync_status_badges(snap)
        print(t('org.tmux-installed'))
        return 0
    if a.sync_tmux:
        if not tmux.in_tmux():
            print(t('org.not-in-tmux'), file=sys.stderr)
            return 1
        snap = antigravity_api.collect_org_snapshot(include_tmux=True)
        n = tmux.sync_status_badges(snap)
        print(t('org.tmux-synced', n=n))
        return 0
    if a.popup:
        return org_tui.launch_popup()
    if a.follow_sidebar:
        return org_tui.attach_sidebar_to_active_window(width=a.width)
    if a.sidebar:
        mode = 'off' if a.off else ('on' if a.on else 'toggle')
        return org_tui.launch_sidebar(width=a.width or 34, mode=mode)
    if a.window:
        return org_tui.launch_window(focus=not a.background)
    if a.json:
        snap = antigravity_api.collect_org_snapshot(include_tmux=True)
        print(json.dumps(snap, ensure_ascii=False, indent=1))
        return 0
    if a.once or (not a.tui and not (sys.stdin.isatty() and sys.stdout.isatty())):
        snap = antigravity_api.collect_org_snapshot(include_tmux=True)
        print(org_tui.render_text(snap))
        return 0
    return org_tui.run_tui(close_on_select=a.close_on_select, compact=a.compact, refresh_s=a.refresh)


def cmd_transcript(a):
    from . import transcripts
    seat = resolve_seat(a.seat)
    actor = history_actor()
    seats._require(actor, 'history_target', seat)
    text = transcripts.render(seat, tail=a.tail, paths_only=a.paths, actor=actor)
    print(text or t('transcript.none'))
    return 0 if text else 1


def main(argv=None):
    try:
        return run(argv)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1


def run(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['hook']:
        harness = argv[argv.index('--harness') + 1] if '--harness' in argv else 'claude'
        from . import hook
        return hook.main(harness)
    if (os.environ.get('ANTIGRAVITY_LS_ADDRESS')
            and argv[:1] not in ([], ['help'], ['version'])
            and not (argv[:1] == ['dispatch'] and '--watch-queue' in argv)
            and not (argv[:1] == ['init'] and ('--dry-run' in argv or '--plan' in argv))
            and store.home().exists()):
        from . import antigravity_api
        store.audit(antigravity_api.record_ls_env)
    if argv[:2] == ['rules', 'try']:
        return cmd_rules_try(argv[2:])
    ap = argparse.ArgumentParser(prog='agent-kit', description=t('cli.description'))
    sub = ap.add_subparsers(dest='cmd')
    p = sub.add_parser('init')
    p.add_argument('--plan', action='store_true')
    p.add_argument('--yes', action='store_true')
    p.add_argument('--harness')
    p.add_argument('--manage', dest='manage', action='store_true', default=None)
    p.add_argument('--no-manage', dest='manage', action='store_false')
    p.add_argument('--daily')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--profile', help='a directory with policy.json, config.json and rules/ to install with')
    sub.add_parser('refresh-claude-hooks', help=t('refresh-claude-hooks.help'))
    p = sub.add_parser('setup', description=t('setup.description'), help=t('setup.description'))
    p.add_argument('--json', action='store_true', help=t('setup.json-help'))
    setup = p.add_mutually_exclusive_group()
    setup.add_argument('--done', dest='action', action='store_const', const='done', help=t('setup.done-help'))
    setup.add_argument('--skip', dest='action', action='store_const', const='skipped', help=t('setup.skip-help'))
    setup.add_argument('--reset', dest='action', action='store_const', const='pending', help=t('setup.reset-help'))
    setup.add_argument('--level', type=int, choices=(1, 2, 3), help=t('setup.level-help'))
    sub.add_parser('uninstall')
    sub.add_parser('doctor')
    sub.add_parser('status')
    sub.add_parser('daily')
    for name in ('off', 'on'):
        p = sub.add_parser(name)
        p.add_argument('--all', action='store_true')
        p.add_argument('--quote', default='')
    p = sub.add_parser('propose')
    p.add_argument('text')
    p.add_argument('--kind', choices=['rule', 'norm', 'policy', 'skill', 'memory', 'crossseat'])
    p.add_argument('--target', choices=['global', 'domain'])
    p.add_argument('--seat', help='recipient of a crossseat proposal')
    wake_grp = p.add_mutually_exclusive_group()
    wake_grp.add_argument('--wakeup', dest='wakeup', action='store_true', default=None,
                          help='state-aware wakeup of the upstream handler in tmux (default in multi-window environments; queues if busy)')
    wake_grp.add_argument('--no-wakeup', dest='wakeup', action='store_false',
                          help='passive proposal only; do not wake the upstream handler')
    p.add_argument('--reply-to', dest='reply_to', default='', help='link proposal to an upstream dispatch notice ID (e.g. N-0005)')
    p.add_argument('--trigger', default='', help='with --wakeup: custom short trigger line')
    p.add_argument('--open', dest='auto_open', action='store_true', help='with --wakeup: allow opening upstream tmux window if unopened')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('inbox')
    p.add_argument('action', nargs='?', choices=['list', 'show', 'close', 'escalate'])
    p.add_argument('id', nargs='?')
    p.add_argument('--left')
    p.add_argument('--note')
    p.add_argument('--all', action='store_true')
    p = sub.add_parser('error')
    p.add_argument('action', nargs='?', choices=['list', 'report', 'classify', 'close'])
    p.add_argument('id', nargs='?')
    p.add_argument('key', nargs='?')
    p.add_argument('--text', default='')
    p.add_argument('--left')
    p.add_argument('--note', default='')
    p = sub.add_parser('seat')
    p.add_argument('action', nargs='?', choices=['list', 'admit', 'approve', 'drop', 'duty', 'governance', 'new', 'propose-duty',
                                                 'rename', 'move', 'demote', 'flatten'])
    p.add_argument('seat', nargs='?')
    p.add_argument('--name', help=t('seat.name-help'))
    p.add_argument('--duty')
    p.add_argument('--tags')
    p.add_argument('--scope', help='writable directories; recommended for a domain lead')
    p.add_argument('--lead', action='store_true')
    p.add_argument('--adopt', help='with --lead: take these comma-separated direct work seats into the domain')
    p.add_argument('--clear', action='store_true', help='governance: return to single-window use')
    p.add_argument('--parent')
    p.add_argument('--reassign', help='drop: move the lead’s children to this lead or governance')
    p.add_argument('--replace', help='with --lead: take over this lead’s existing domain')
    p.add_argument('--session', help=t('seat.session-help'))
    p.add_argument('--tree', action='store_true')
    p.add_argument('--read-scope', dest='read_scope', help='directories outside the scope it takes inputs from')
    p.add_argument('--to', help='rename: the new name')
    p.add_argument('--harness')
    p.add_argument('--tmux', action='store_true', help='new: open a matching named tmux window')
    p.add_argument('--no-tmux', dest='no_tmux', action='store_true', help='new: do not open a tmux window')
    p.add_argument('--focus', action='store_true', help='new: switch focus to the opened tmux window')
    p.add_argument('--task', '--prompt', dest='task', default='', help='new/admit: initial task dispatched to the seat')
    p.add_argument('--cwd', default='', help='new: working directory for the tmux window')
    p.add_argument('--quote', default='')
    p = sub.add_parser('grant')
    p.add_argument('quote')
    p = sub.add_parser('memory')
    p.add_argument('action', nargs='?', choices=['list', 'lint', 'index', 'promote', 'confirm', 'reject'], default='list')
    p.add_argument('names', nargs='*')
    p.add_argument('--dir')
    p.add_argument('--seat')
    mem_scope = p.add_mutually_exclusive_group()
    mem_scope.add_argument('--global', dest='globally', action='store_true')
    mem_scope.add_argument('--domain', nargs='?', const='', metavar='DOMAIN_OR_LEAD',
                           help='use this domain’s shared memory, defaulting to the current domain')
    p.add_argument('--all', action='store_true')
    p.add_argument('--json', action='store_true')
    p.add_argument('--quote', default='')
    p = sub.add_parser('todo')
    p.add_argument('action', nargs='?', choices=['list', 'lint', 'check', 'pending', 'approve', 'revoke', 'assign'], default='list')
    p.add_argument('seat', nargs='?', default='')
    p.add_argument('text', nargs='?', default='')
    p.add_argument('--done-when', default='',
                   help='to-do fields, one per line (verify: <command> with open-if: <output>, '
                        'due: YYYY-MM-DD, or waiting: user). Add after: <dependency> on its own line. '
                        'Use each field at most once')
    p.add_argument('--json', action='store_true')
    p.add_argument('--pending', nargs='?', const='', default=None, metavar='LIST_ID',
                   help='approve the list `agent-kit todo pending` showed (its id), nothing added since')
    p.add_argument('--quote', default='')
    p = sub.add_parser('norms')
    p.add_argument('action', nargs='?', choices=['list', 'check', 'render'], default='list')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('rules')
    p.add_argument('action', nargs='?', choices=['list', 'test'], default='list')  # `rules try` has its own parser
    p = sub.add_parser('import-memory')
    p.add_argument('src')
    p.add_argument('--seat')
    p = sub.add_parser('tell')
    p.add_argument('seat')
    p.add_argument('text')
    p.add_argument('--now', action='store_true', help='actively dispatch and wake an idle seat (or queue if busy)')
    p.add_argument('--trigger', default='', help='with --now: short trigger line sent to the idle tmux pane')
    p.add_argument('--no-open', dest='no_open', action='store_true', help='with --now: do not auto-open a tmux window')
    p.add_argument('--cwd', help='with --now: working directory if launching a window')
    p.add_argument('--harness', help='with --now: harness override if launching a window')
    p.add_argument('--reply-to', dest='reply_to', default='', help='with --now: link dispatch to a prior item ID (e.g. I-0007)')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('dispatch')
    p.add_argument('seat', nargs='?', default='')
    p.add_argument('text', nargs='?', default='')
    p.add_argument('--trigger', default='', help='short trigger line sent to an idle seat tmux pane')
    p.add_argument('--no-open', dest='no_open', action='store_true', help='do not auto-open a tmux window if unopened')
    p.add_argument('--cwd', help='working directory if auto-opening a tmux window')
    p.add_argument('--harness', help='harness override if auto-opening a tmux window')
    p.add_argument('--reply-to', dest='reply_to', default='', help='link dispatch to a prior item ID (e.g. I-0007) for chain tracking')
    p.add_argument('--status', action='store_true', help='show queued dispatches waiting for busy seats')
    p.add_argument('--drain', action='store_true', help='attempt one pass draining queued dispatches')
    p.add_argument('--watch-queue', dest='watch_queue', action='store_true', help='run single-instance background queue watcher')
    p.add_argument('--poll', type=float, default=3.0)
    p.add_argument('--max-seconds', dest='max_seconds', type=int, default=3600)
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('org')
    p.add_argument('--popup', action='store_true', help='open clickable collaboration graph in a tmux popup')
    p.add_argument('--sidebar', action='store_true', help='toggle persistent compact collaboration graph sidebar across tmux windows')
    p.add_argument('--on', action='store_true', help='with --sidebar: ensure persistent sidebar is open')
    p.add_argument('--off', action='store_true', help='with --sidebar: close persistent sidebar and remove follow hook')
    p.add_argument('--follow-sidebar', dest='follow_sidebar', action='store_true', help='internal tmux hook: attach sidebar to the active window')
    p.add_argument('--window', action='store_true', help='open or focus a dedicated tmux window for the collaboration graph')
    p.add_argument('--background', action='store_true', help='with --window: open in background without switching focus')
    p.add_argument('--tui', action='store_true', help='run interactive curses collaboration graph in current terminal')
    p.add_argument('--close-on-select', dest='close_on_select', action='store_true', help='exit TUI after switching to a seat window')
    p.add_argument('--compact', action='store_true', help='compact layout for sidebar pane')
    p.add_argument('--once', action='store_true', help='print snapshot once as plain text')
    p.add_argument('--json', action='store_true', help='print raw snapshot JSON')
    p.add_argument('--sync-tmux', dest='sync_tmux', action='store_true', help='sync live status badges to tmux windows')
    p.add_argument('--install-tmux', dest='install_tmux', action='store_true', help='configure tmux status badges, prefix+g popup, prefix+G sidebar, and clickable status-right button')
    p.add_argument('--width', type=int, default=None)
    p.add_argument('--refresh', type=float, default=2.0)
    p = sub.add_parser('transcript')
    p.add_argument('seat')
    p.add_argument('--tail', type=int, default=40)
    p.add_argument('--paths', action='store_true')
    p = sub.add_parser('journal')
    p.add_argument('day', nargs='?', help='today (default), yesterday or YYYY-MM-DD')
    p.add_argument('--seat')
    p.add_argument('--since', help='the turns written since YYYY-MM-DD[THH:MM:SS]')
    p.add_argument('--detail', action='store_true')
    p.add_argument('--json', action='store_true')
    for name in ('activity', 'watch'):
        p = sub.add_parser(name)
        p.add_argument('--seat')
        p.add_argument('--session')
        p.add_argument('--all', action='store_true')
        p.add_argument('--days', type=float)
        p.add_argument('--limit', type=int)
    sub.add_parser('version')
    sub.add_parser('help')
    a = ap.parse_args(argv)
    if a.cmd in (None, 'help'):
        ap.print_help()
        return 0
    if a.cmd == 'version':
        print(__version__)
        return 0
    if a.cmd in ('doctor', 'status'):
        from . import doctor
        return doctor.main(actor=caller(saved_only=True) if harness_context() else None)
    if not harness_context():
        if a.cmd == 'uninstall':
            return cmd_uninstall()
        if a.cmd in ('off', 'on') and a.all:
            if not human():
                print(t('cli.need-governance'))
                return 1
            return cmd_off(a, on=a.cmd == 'on', terminal=True)
    reading = {'doctor': None, 'status': None, 'rules': None, 'norms': ('list', 'check'), 'memory': ('list', 'lint'),
               'todo': ('list', 'lint', 'check'), 'inbox': (None, 'list', 'show'), 'error': (None, 'list'), 'seat': (None, 'list'),
               'activity': None, 'watch': None, 'journal': None, 'transcript': None, 'init': None, 'setup': None,
               'uninstall': None, 'refresh-claude-hooks': None, 'org': None}
    cache_import = a.cmd not in ('setup', 'refresh-claude-hooks') and not (a.cmd == 'init' and (a.plan or a.dry_run))
    try:
        reg = seats.registry(cache_import=cache_import)
    except seats.RegistryError as exc:
        if a.cmd in ('off', 'on'):
            if a.all:
                print(f'{exc}\n{seats.recovery_message(exc)}', file=sys.stderr)
                return cmd_off(a, on=a.cmd == 'on', recovery=seats.recovery_registry())
            return cmd_off(a, on=a.cmd == 'on', session_only=True)
        if (a.cmd == 'seat' and a.action in (None, 'list') or
                a.cmd == 'inbox' and a.action in (None, 'list', 'show')):
            print(t('cli.partial-registry', error=exc) + '\n' + seats.recovery_message(exc), file=sys.stderr)
            partial = seats.recovery_registry()
            if a.cmd == 'seat':
                try:
                    with seats._with_imports(partial) as (effective, _, _):
                        partial = effective
                except seats.RegistryError:
                    pass
                return cmd_seat(a, reg=partial)
            return cmd_inbox(a, reg=partial, recovery=True)
        raise
    governed = bool(seats.governance_of(reg)) or seats.strict()
    reading_only = (
        (a.cmd in reading and (reading[a.cmd] is None or getattr(a, 'action', None) in reading[a.cmd]))
        or (a.cmd == 'dispatch' and a.status and not (a.watch_queue or a.drain))
    )
    needs_session = (not reading_only or a.cmd in ('daily', 'journal', 'activity', 'watch', 'transcript', 'uninstall',
                                                  'refresh-claude-hooks')
                     or a.cmd in ('setup', 'todo', 'rules') and a.action in ('done', 'skipped', 'pending', 'check', 'test')
                     or a.cmd == 'init' and not (a.plan or a.dry_run))
    bootstrap = False
    if needs_session and harness_context() and (governed or a.cmd not in ('init', 'setup')) and not caller_seat():
        bootstrap = (not governed and a.cmd == 'seat' and a.action == 'governance'
                     and not a.clear and not a.seat and bool(caller_session()))
        if not bootstrap:
            raise ValueError('no registered seat for this harness session')
    if a.cmd == 'daily' and harness_context():
        seats._require(caller(), 'hierarchy', reg=reg)
    if a.cmd in ('init', 'uninstall', 'refresh-claude-hooks') and needs_session and seats.governance_of(reg):
        actor = caller()
        if harness_context():
            seats._require(actor, 'govern', reg=reg)
    if not reading_only and not bootstrap:
        store.ensure_repo()  # only commands that write create the data directory
    if a.cmd == 'init':
        return cmd_init(a)
    if a.cmd == 'refresh-claude-hooks':
        from . import install
        ok, msg = install.refresh_claude_hooks()
        print(msg, file=sys.stdout if ok else sys.stderr)
        return int(not ok)
    if a.cmd == 'setup':
        from . import onboarding
        return onboarding.main(a.action, a.json, a.level)
    if a.cmd == 'uninstall':
        return cmd_uninstall()
    if a.cmd == 'daily':
        from . import daily
        print(daily.run())
        return 0
    if a.cmd in ('off', 'on'):
        return cmd_off(a, on=a.cmd == 'on')
    if a.cmd == 'propose':
        return cmd_propose(a)
    if a.cmd == 'inbox':
        return cmd_inbox(a, reg=reg)
    if a.cmd == 'error':
        if a.action == 'report' and not a.text:
            a.text = a.id or ''
        return cmd_error(a)
    if a.cmd == 'seat':
        return cmd_seat(a, bootstrap, reg=reg)
    if a.cmd in ('activity', 'watch'):
        return cmd_activity(a)
    if a.cmd == 'grant':
        seats._require(caller(), 'govern')
        err = govern.grant(a.quote, caller_seat())
        print(err or t('cli.granted'))
        return 1 if err else 0
    if a.cmd == 'tell':
        return cmd_tell(a)
    if a.cmd == 'dispatch':
        return cmd_dispatch(a)
    if a.cmd == 'org':
        return cmd_org(a)
    if a.cmd == 'transcript':
        return cmd_transcript(a)
    if a.cmd == 'journal':
        return cmd_journal(a)
    return {'memory': cmd_memory, 'todo': cmd_todo, 'norms': cmd_norms, 'rules': cmd_rules,
            'import-memory': cmd_import_memory}[a.cmd](a)


if __name__ == '__main__':
    sys.exit(main())
