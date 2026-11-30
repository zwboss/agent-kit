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
from .i18n import t


def resolve_seat(text):
    if ':' in text and not os.path.exists(text):
        return text
    if os.path.isdir(os.path.expanduser(text)):
        return f'dir:{seats.project_root(os.path.expanduser(text))}' 
    reg = seats.registry()
    for s in list(reg['seats']) + list(reg.get('pending', {})):
        kind, _, key = s.partition(':')
        if (kind == 'name' and key == text) or (kind == 'dir' and os.path.basename(key) == text):
            return s
    return f'name:{text}'


SESSION_ENV = ('CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'AGENT_KIT_SESSION')
AGENT_ENV = ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CODEX_CI', 'CODEX_SANDBOX',
             'ANTIGRAVITY_AGENT', 'AGENT_KIT_EPHEMERAL')


def caller_session():
    return next((os.environ[v] for v in SESSION_ENV if os.environ.get(v)), '')


def caller_seat():
    """The seat of the session running this command: the one its hooks fixed, else its launcher's name, else
    its project directory."""
    from . import session
    sid = caller_session()
    if sid:
        fixed = session.load(sid).get('seat')
        if fixed:
            return fixed
    name = seats.seat_name(sid)
    return f'name:{name}' if name else f'dir:{seats.project_root(os.getcwd())}'


def human():
    """The user at a terminal: a terminal on both ends, no agent harness around it, and an explicit yes."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or any(os.environ.get(v) for v in AGENT_ENV):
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
    return seats.tier() == 0 or seats.is_governance(seat, caller_session() or None)


def cmd_init(a):
    from . import install
    hs = [x for x in a.harness.split(',') if x.strip()] if a.harness is not None else None
    if a.profile:
        if not Path(a.profile).expanduser().is_dir():
            print(t('init.no-profile', d=a.profile))
            return 2
        if a.plan or a.dry_run:
            config.PREVIEW['dir'] = str(Path(a.profile).expanduser())  # shown as if copied in; nothing is written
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


def cmd_off(a, on=False):
    me = caller_seat()
    if a.all and not human() and not governs(me):
        print(t('cli.need-governance'))
        return 1
    if not consent('resume' if on else 'pause', a.quote):
        print(t('cli.need-user-quote', action=t('action.resume' if on else 'action.pause')))
        return 1
    with store.update_json(store.state('paused.json')) as p:
        p.setdefault('projects', [])
        p.setdefault('sessions', [])
        root = seats.project_root(os.getcwd())
        if a.all:
            p['all'] = not on
            if on:
                p['projects'] = []
        elif on:
            p['projects'] = [x for x in p['projects'] if x != root]
        elif root not in p['projects']:
            p['projects'].append(root)
    print(t('cli.on' if on else 'cli.off', scope='all' if a.all else seats.project_root(os.getcwd())))
    return 0


def cmd_propose(a):
    kind = 'crossseat' if a.kind == 'crossseat' else 'proposal'
    iid = govern.add(kind, f'[{a.kind}] {a.text}', caller_seat(), seats.project_root(os.getcwd()))
    print(t('cli.proposed', id=iid))
    return 0


def cmd_inbox(a):
    if a.action == 'list' or not a.action:
        items = govern.open_items() if not a.all else govern.inbox()['items']
        for it in items:
            print(f"{it['id']} [{it['kind']}]{' !' if it.get('blocking') else ''} {it['status']} {it['created'][:16]} "
                  f"{seats.label(it['seat']) if it.get('seat') else '-'}: {it['text'][:160]}")
        if not items:
            print(t('cli.inbox-empty'))
        return 0
    if a.action == 'show':
        it = next((x for x in govern.inbox()['items'] if x['id'] == a.id), None)
        print(json.dumps(it, ensure_ascii=False, indent=1) if it else t('inbox.no-item', id=a.id))
        return 0 if it else 1
    if a.action == 'close':
        err = govern.close(a.id, a.left or '', a.note or '')
        print(err or t('cli.closed', id=a.id))
        return 1 if err else 0
    return 2


def cmd_error(a):
    if a.action == 'report':
        eid = govern.record_error('reported', caller_seat(), seats.project_root(os.getcwd()), context=a.text)
        print(eid)
        return 0
    if a.action == 'classify':
        n = govern.classify(a.id, a.key)
        print(t('cli.classified', id=a.id, key=a.key, n=n) if n >= 0 else t('inbox.no-item', id=a.id))
        return 0 if n >= 0 else 1
    for it in store.read_json(store.path(*govern.ERRORS), {}).get('items', [])[-40:]:
        print(f"{it['id']} {it['status']:7} {it['source']:15} {it.get('key', '') or '-':20} {it['at'][:16]} "
              f"{(it.get('said') or it.get('context') or '')[:100]}")
    return 0


def cmd_seat(a):
    me = caller_seat()
    if a.action in (None, 'list'):
        reg = seats.registry()
        gov = seats.governance()
        print(t('seat.list-head', gov=seats.label(gov, reg['seats']) if gov else '-', tier=seats.tier()))
        for s_, v in sorted(reg['seats'].items()):
            print(f"- {seats.label(s_, reg['seats'])} [{s_}] {v.get('duty') or t('seat.no-duty')} {v.get('tags') or ''} "
                  f"{('scope=' + ','.join(v['scope'])) if v.get('scope') else ''} "
                  f"{('read_scope=' + ','.join(v['read_scope'])) if v.get('read_scope') else ''} ({v.get('by')}, {v.get('since')})")
        for s_, v in sorted(reg.get('pending', {}).items()):
            print(f"- {seats.label(s_, reg['seats'])} [{s_}] {t('seat.pending')}: {v.get('asked') or '-'}")
        return 0
    if a.action == 'propose-duty':  # a new window: the duty the user confirmed, for governance to register
        duty = a.seat or a.duty or ''
        if not duty or not consent('approve', a.quote):
            print(t('cli.need-user-quote', action=t('action.approve')))
            return 1
        if seats.tier() == 0:
            seats.admit(me, duty, None, by='user')
        else:
            govern.add('admit', t('seat.duty-proposed', seat=seats.label(me), duty=duty), me, seats.project_root(os.getcwd()),
                       ref=me, dedupe=f'admit:{me}')
        print(t('cli.done'))
        return 0
    if a.action == 'governance':  # the user names the governance seat: tier 1 from now on
        seat = resolve_seat(a.seat) if a.seat else me
        if not human():
            if seats.governance() and not seats.is_governance(me, caller_session() or None):
                print(t('cli.need-governance'))
                return 1
            if not govern.user_said(a.quote, me, action='governance', session=caller_session() or None):
                print(t('cli.need-user-quote', action=t('action.governance')))
                return 1
        seats.set_governance(seat, session_id=caller_session() if seat == me else '', name=a.name)
        print(t('seat.governance-set', seat=seats.label(seat)))
        return 0
    if not human() and not governs(me):
        print(t('cli.need-governance'))
        return 1
    ref = a.seat or ''
    seat = f"name:{ref.removeprefix('name:')}" if a.action == 'new' else resolve_seat(ref)
    scope = [x for x in (a.scope or '').split(',') if x] or None
    reads = [x for x in (a.read_scope or '').split(',') if x] or None
    if a.action == 'admit':
        if scope is None and seat.startswith('dir:') and (a.name is None or seat not in seats.registry()['seats']):
            scope = [seat[4:]]
        tags = None if a.name is not None and a.tags is None else [x for x in (a.tags or '').split(',') if x]
        seats.admit(seat, a.duty or '', tags, by='governance', scope_=scope, read_scope_=reads,
                    session_id=pending_session(seat), name=a.name)
        govern_close_admit(seat)
    elif a.action == 'new':  # governance opens a window with its duty set before it starts
        seats.admit(seat, a.duty or '', [x for x in (a.tags or '').split(',') if x], by='governance', scope_=scope,
                    read_scope_=reads, name=a.name)
        name = seat.partition(':')[2]
        quoted_name = shlex.quote(name)
        if quoted_name == name:
            quoted_name = f'"{name}"'
        print(t('seat.start-command', cmd=f'AGENT_KIT_SEAT={quoted_name} {shlex.quote(a.harness or "claude")}'))
    elif a.action == 'approve':  # the user admits a waiting seat directly while governance is away
        if not consent('approve', a.quote, me):
            print(t('cli.need-user-quote', action=t('action.approve')))
            return 1
        seats.admit(seat, a.duty or '', [], by='user', scope_=scope, session_id=pending_session(seat))
        govern_close_admit(seat)
    elif a.action == 'rename':  # agent-kit seat rename <old> --to <new>
        if not a.to:
            print(t('seat.rename-usage'))
            return 1
        try:
            left = seats.rename(seat, resolve_seat(a.to) if ':' in a.to else f'name:{a.to}')
        except ValueError as error:
            print(error)
            return 1
        print(t('seat.renamed', old=seats.label(seat), new=a.to))
        if left:
            print(t('seat.rename-left', files=', '.join(left), old=seat[5:], new=a.to))
    elif a.action == 'drop':
        seats.drop(seat)
        g = seats.governance()
        if g:
            todo.reassign(seat, g)
    elif a.action == 'duty':
        seats.admit(seat, a.duty or '', None, by='governance', scope_=scope, read_scope_=reads)
    print(t('cli.done'))
    return 0


def pending_session(seat):
    """The session that asked to be admitted (strict tier without inherit_dir_sessions admits that session)."""
    return (seats.registry().get('pending', {}).get(seat) or {}).get('session', '')


def govern_close_admit(seat):
    for it in govern.open_items():
        if it['kind'] in ('admit', 'admit-review') and it.get('ref') == seat:
            govern.close(it['id'], f'seat:{seat}', 'admitted')


def dump(rows, as_json):
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    return 0


def cmd_memory(a):
    if a.action == 'list':
        if a.all:
            dirs = memory.all_stores()
        elif a.globally:
            dirs = [memory.global_dir()]
        else:
            seat = resolve_seat(a.seat) if a.seat else caller_seat()
            dirs = [memory.global_dir(), memory.seat_dir(seat)]
        rows = []
        for d in dirs:
            for r in memory.summary(d):
                r['store'] = 'global' if memory.is_global(d) else seats.label(memory.seat_of_home(d.parent))
                rows.append(r)
        if a.json:
            return dump(rows, True)
        for r in rows:
            tag = r['action'] or r['type']
            when = r['expires'] and f"expires {r['expires']}" or r['verify'] and 'verify' or r['source'] and 'source' or ''
            print(f"{r['store']:>14} {r['name']:28} {tag:16} {when:20} used {r['last_used'][:10] or '-':10} {r['description'][:70]}")
        return 0
    if a.action == 'promote':
        for f in a.names:
            dst = memory.promote(f)
            print(dst)
            store.commit('memory: promote to global', 'governance', [f, dst, Path(f).expanduser().with_suffix(''), dst.with_suffix(''),
                                                                    Path(f).expanduser().parent / 'MEMORY.md',
                                                                    memory.global_dir() / 'MEMORY.md'])
        return 0
    if a.action in ('confirm', 'reject'):
        if not consent('confirm', a.quote):
            print(t('cli.need-user-quote', action=t('action.confirm')))
            return 1
        from . import rules as rules_mod
        done = []
        for name in a.names:
            p = memory.global_dir() / f'{memory.safe(name)}.md'
            if not p.exists():
                print(t('inbox.no-item', id=name))
                continue
            if a.action == 'reject':
                p.unlink()
                for it in govern.open_items():
                    if it['kind'] == 'confirm' and it.get('ref') == name:
                        govern.close(it['id'], 'done', f'rejected by the user: {a.quote[:100]}')
            else:
                fm, body = memory.parse(p)
                govern.confirm(name, rules_mod.content_digest(memory.spec_of(fm, body, p)), a.quote)
            done.append(p)
        memory.index(memory.global_dir())
        store.commit(f'memory: {a.action} {", ".join(a.names)}', 'user', done + [memory.global_dir() / 'MEMORY.md'])
        print(t('cli.done'))
        return 0
    code = 0
    for d in (memory.all_stores() if not a.dir else [config.expand(a.dir)]):
        if a.action == 'index':
            memory.index(d)
        errors, warnings = memory.lint(d)
        for x in errors:
            print(f'ERROR {d.parent.name}: {x}')
            code = 1
        for x in warnings:
            print(f'WARN  {d.parent.name}: {x}')
    if a.action == 'index':
        store.commit('memory: index', 'agent-kit', [d / 'MEMORY.md' for d in memory.all_stores()])
    return code


def cmd_todo(a):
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
        now = todo.pending()
        for c in now:
            print(f'- {c}')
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
        todo.add(seat, a.text, a.done_when or 'waiting: user')
        print(t('cli.done'))
        return 0
    if a.action == 'check':
        for r in todo.check_all():
            print(f"[{r['state']}] {seats.label(r['seat'])}: {r['title']} ({r['output']})")
        return 0
    if a.action == 'list':
        seat = resolve_seat(a.seat) if a.seat else caller_seat()
        rows = todo.mine(seat)
        if a.json:
            return dump(rows, True)
        for r in rows:
            print(f"- {r['title']}  ({r.get('verify') and 'verify' or r.get('due') or r.get('waiting') and 'waiting' or '-'})")
        return 0
    code = 0
    for f in todo.all_files():
        for x in todo.lint(f):
            print('ERROR ' + x)
            code = 1
    return code


def cmd_norms(a):
    if a.action == 'render':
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
    ap.add_argument('--cwd', help='the directory it would run in')
    ap.add_argument('--write', help='a file written with the write tool, in place of a command')
    ap.add_argument('--text', help='what is written to it')
    ap.add_argument('--from', dest='source', help='a file holding the command line (text a rule would stop on the way in)')
    ap.add_argument('--harness')
    a = ap.parse_intermixed_args(argv)
    if not human() and not governs(caller_seat()):
        print(t('cli.need-governance'))
        return 1
    from . import hook
    command = Path(a.source).read_text() if a.source else (a.command or '')
    if not command and not a.write:
        print(t('rules.try-usage'))
        return 1
    seat = resolve_seat(a.seat) if a.seat else caller_seat()
    cwd = os.path.abspath(os.path.expanduser(a.cwd or os.getcwd()))
    blocks, reminders, trials = hook.judge(seat, cwd, command=command, write=a.write or '', text=a.text or '',
                                           harness=a.harness or 'claude')
    for kind, rows in (('block', blocks), ('remind', reminders), ('trial', trials)):
        for rule, msg in rows:
            print(f'{kind:6} {rule}: {msg}')
    if not (blocks or reminders or trials):
        print(t('rules.try-pass', seat=seats.label(seat), cwd=cwd))
    return 2 if blocks else 0


def cmd_rules(a):
    if a.action == 'test':
        fails = rules.self_test()
        for r, e, ex in fails:
            print(f'FAIL {r} want={e} {ex}')
        print(t('doctor.selftest', n=len(fails)))
        return 1 if fails else 0
    from .daily import rule_hits
    hits = rule_hits()
    for r in rules.all_rules():
        print(f'{r.id:26} {r.action:7} {r.source:16} hits(90d)={hits.get(r.id, 0):<4} {", ".join(sorted(r.on))}')
    return 0


def cmd_import_memory(a):
    """Copy notes from another directory into global memory or a seat's memory (governance tool)."""
    from . import install
    src = config.expand(a.src)
    target = memory.seat_dir(resolve_seat(a.seat)) if a.seat else memory.global_dir()
    n, _ = install.import_notes(src, target, f'imported on {store.today()} from {src}')
    store.commit(f'memory: import {n} notes from {src}', 'governance', [target])
    print(t('init.memory-imported', n=n, src=src, dst=target))
    return 0


def cmd_activity(a):
    from . import activity
    if a.session:  # the pane beside the chat names its session
        from . import session as session_mod
        seat = session_mod.load(a.session).get('seat') or caller_seat()
    else:
        seat = resolve_seat(a.seat) if a.seat else (None if a.all else caller_seat())
    if a.cmd == 'watch':
        return activity.watch(seat)
    since = time.time() - (a.days or 2) * 86400
    rows = activity.rows(seat, since)
    for r in rows[-(a.limit or 60):]:
        print(activity.fmt(r))
    if not rows:
        print(t('activity.none'))
    return 0


def cmd_journal(a):
    """A day's page (today by default), every window's for the user and for governance and the journal seat,
    a window's own otherwise. --since: the turns written since then, the look-back's view."""
    from . import journal
    me = caller_seat() if caller_session() else ''
    seat = resolve_seat(a.seat) if a.seat else None
    if me and not (seats.is_governance(me, caller_session()) or 'journal' in seats.tags(me)):
        if seat and seat != me:
            print(t('journal.own-only'))
            return 1
        seat = me
    if a.since:
        ts = time.mktime(time.strptime(a.since[:19], '%Y-%m-%dT%H:%M:%S' if 'T' in a.since else '%Y-%m-%d'))
        rows = journal.since(ts, seat)
        if a.json:
            print('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows))
        else:
            print('\n'.join(journal.lookback(ts, per_seat=10 ** 6)) or t('journal.none', day=a.since))
        return 0
    day = {'today': store.today(), 'yesterday': journal.days_back(2)[1]}.get(a.day or 'today', a.day)
    if a.json:
        print('\n'.join(json.dumps(r, ensure_ascii=False) for r in journal.turns(day, seat)))
    else:
        print(journal.render(day, seat, detail=a.detail), end='')
    return 0


def cmd_tell(a):
    print(govern.tell(resolve_seat(a.seat), a.text))
    return 0


def cmd_transcript(a):
    from . import transcripts
    text = transcripts.render(resolve_seat(a.seat), tail=a.tail, paths_only=a.paths)
    print(text or t('transcript.none'))
    return 0 if text else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['hook']:
        harness = argv[argv.index('--harness') + 1] if '--harness' in argv else 'claude'
        from . import hook
        return hook.main(harness)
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
    p = sub.add_parser('setup', description=t('setup.description'), help=t('setup.description'))
    p.add_argument('--json', action='store_true', help=t('setup.json-help'))
    setup = p.add_mutually_exclusive_group()
    setup.add_argument('--done', dest='action', action='store_const', const='done', help=t('setup.done-help'))
    setup.add_argument('--skip', dest='action', action='store_const', const='skipped', help=t('setup.skip-help'))
    setup.add_argument('--reset', dest='action', action='store_const', const='pending', help=t('setup.reset-help'))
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
    p.add_argument('--kind', default='rule', choices=['rule', 'norm', 'skill', 'memory', 'crossseat'])
    p = sub.add_parser('inbox')
    p.add_argument('action', nargs='?', choices=['list', 'show', 'close'])
    p.add_argument('id', nargs='?')
    p.add_argument('--left')
    p.add_argument('--note')
    p.add_argument('--all', action='store_true')
    p = sub.add_parser('error')
    p.add_argument('action', nargs='?', choices=['list', 'report', 'classify'])
    p.add_argument('id', nargs='?')
    p.add_argument('key', nargs='?')
    p.add_argument('--text', default='')
    p = sub.add_parser('seat')
    p.add_argument('action', nargs='?', choices=['list', 'admit', 'approve', 'drop', 'duty', 'governance', 'new', 'propose-duty',
                                                 'rename'])
    p.add_argument('seat', nargs='?')
    p.add_argument('--name', help=t('seat.name-help'))
    p.add_argument('--duty')
    p.add_argument('--tags')
    p.add_argument('--scope')
    p.add_argument('--read-scope', dest='read_scope', help='directories outside the scope it takes inputs from')
    p.add_argument('--to', help='rename: the new name')
    p.add_argument('--harness')
    p.add_argument('--quote', default='')
    p = sub.add_parser('grant')
    p.add_argument('quote')
    p = sub.add_parser('memory')
    p.add_argument('action', nargs='?', choices=['list', 'lint', 'index', 'promote', 'confirm', 'reject'], default='list')
    p.add_argument('names', nargs='*')
    p.add_argument('--dir')
    p.add_argument('--seat')
    p.add_argument('--global', dest='globally', action='store_true')
    p.add_argument('--all', action='store_true')
    p.add_argument('--json', action='store_true')
    p.add_argument('--quote', default='')
    p = sub.add_parser('todo')
    p.add_argument('action', nargs='?', choices=['list', 'lint', 'check', 'pending', 'approve', 'revoke', 'assign'], default='list')
    p.add_argument('seat', nargs='?', default='')
    p.add_argument('text', nargs='?', default='')
    p.add_argument('--done-when', dest='done_when', default='')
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
    reading = {'doctor': None, 'status': None, 'rules': None, 'norms': ('list', 'check'), 'memory': ('list', 'lint'),
               'todo': ('list', 'lint', 'check'), 'inbox': (None, 'list', 'show'), 'error': (None, 'list'), 'seat': (None, 'list'),
               'activity': None, 'watch': None, 'journal': None, 'init': None, 'setup': None, 'uninstall': None}
    if a.cmd not in reading or (reading[a.cmd] is not None and getattr(a, 'action', None) not in reading[a.cmd]):
        store.ensure_repo()  # only commands that write create the data directory
    if a.cmd == 'init':
        return cmd_init(a)
    if a.cmd == 'setup':
        from . import onboarding
        return onboarding.main(a.action, a.json)
    if a.cmd == 'uninstall':
        from . import install
        print('\n'.join(install.uninstall()))
        return 0
    if a.cmd in ('doctor', 'status'):
        from . import doctor
        return doctor.main()
    if a.cmd == 'daily':
        from . import daily
        print(daily.run())
        return 0
    if a.cmd in ('off', 'on'):
        return cmd_off(a, on=a.cmd == 'on')
    if a.cmd == 'propose':
        return cmd_propose(a)
    if a.cmd == 'inbox':
        return cmd_inbox(a)
    if a.cmd == 'error':
        if a.action == 'report' and not a.text:
            a.text = a.id or ''
        return cmd_error(a)
    if a.cmd == 'seat':
        return cmd_seat(a)
    if a.cmd in ('activity', 'watch'):
        return cmd_activity(a)
    if a.cmd == 'grant':
        err = govern.grant(a.quote, caller_seat())
        print(err or t('cli.granted'))
        return 1 if err else 0
    if a.cmd == 'tell':
        return cmd_tell(a)
    if a.cmd == 'transcript':
        return cmd_transcript(a)
    if a.cmd == 'journal':
        return cmd_journal(a)
    return {'memory': cmd_memory, 'todo': cmd_todo, 'norms': cmd_norms, 'rules': cmd_rules,
            'import-memory': cmd_import_memory}[a.cmd](a)


if __name__ == '__main__':
    sys.exit(main())
