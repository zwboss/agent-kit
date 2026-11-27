"""agent-kit command line. Run `agent-kit help` for the list."""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import __version__, config, govern, memory, norms, rules, seats, store, todo
from .i18n import t


def resolve_seat(text):
    if ':' in text:
        return text
    reg = seats.registry()
    for s in list(reg['seats']) + list(reg.get('pending', {})):
        kind, _, key = s.partition(':')
        if (kind == 'name' and key == text) or (kind == 'dir' and os.path.basename(key) == text):
            return s
    return f'name:{text}'


def user_said(quote, seat=None):
    return govern.user_said(quote, seat)


def caller_seat():
    """The seat of the session running this command: its launcher's name, else its project directory."""
    sid = os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_SESSION_ID') or ''
    name = seats.seat_name(sid)
    return f'name:{name}' if name else f'dir:{seats.project_root(os.getcwd())}'


def human():
    return sys.stdin.isatty() and sys.stdout.isatty()


def cmd_init(a):
    from . import install
    if a.plan:
        print(json.dumps(install.plan(), ensure_ascii=False, indent=1))
        return 0
    hs = [x for x in a.harness.split(',') if x.strip()] if a.harness is not None else None
    must = [x.strip() for x in a.must_ask.split(';') if x.strip()] if a.must_ask is not None else None
    consolidate = a.consolidate
    daily = a.daily
    if not a.yes and human():
        p = install.plan()
        print(t('init.found', h=', '.join(p['harnesses']) or '-', home=p['data_dir']))
        for q in p['questions']:
            print('\n' + q['question'])
            for i, o in enumerate(q['options'], 1):
                print(f"  {i}. {o['label']}" + (f" — {o.get('description', '')}" if o.get('description') else ''))
            ans = input('> ').strip()
            if q['id'] == 'consolidate' and consolidate is None:
                consolidate = ans in ('', '1', 'y', 'yes')
            elif q['id'] == 'daily' and daily is None:
                daily = '09:00' if ans in ('', '1') else 'none' if ans == '2' else ans
            elif q['id'] == 'must_ask' and must is None and ans:
                keep = {int(x) for x in ans.replace(',', ' ').split() if x.isdigit()}
                must = [o['value'] for i, o in enumerate(q['options'], 1) if i in keep] or None
    out = install.apply(hs, bool(consolidate), daily or '09:00', must, a.dry_run)
    print('\n'.join(out))
    return 0


def cmd_off(a, on=False):
    if not human() and not user_said(a.quote):
        print(t('cli.need-user-quote'))
        return 1
    with store.update_json(store.state('paused.json')) as p:
        p.setdefault('projects', [])
        p.setdefault('sessions', [])
        if a.all:
            p['all'] = not on
        else:
            root = seats.project_root(os.getcwd())
            if on:
                p['projects'] = [x for x in p['projects'] if x != root]
                p['all'] = False if a.all else p.get('all', False)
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
    if a.action in (None, 'list'):
        reg = seats.registry()
        print(t('seat.list-head', gov=seats.label(seats.governance()) if seats.governance() else '-', tier=seats.tier()))
        for s, v in sorted(reg['seats'].items()):
            print(f"- {seats.label(s)} [{s}] {v.get('duty') or t('seat.no-duty')} {v.get('tags') or ''} ({v.get('by')}, {v.get('since')})")
        for s, v in sorted(reg.get('pending', {}).items()):
            print(f"- {seats.label(s)} [{s}] {t('seat.pending')}: {v.get('asked') or '-'}")
        return 0
    seat = resolve_seat(a.seat or '')
    if a.action == 'admit':
        seats.admit(seat, a.duty or '', [x for x in (a.tags or '').split(',') if x], by='governance')
        govern_close_admit(seat)
    elif a.action == 'approve':  # the user admits a waiting seat directly while governance is away
        if not human() and not user_said(a.quote, seat):
            print(t('cli.need-user-quote'))
            return 1
        seats.admit(seat, a.duty or '', [], by='user')
    elif a.action == 'drop':
        seats.drop(seat)
        g = seats.governance()
        if g:
            todo.reassign(seat, g)
    elif a.action == 'duty':
        seats.admit(seat, a.duty or '', None, by='governance')
    elif a.action == 'governance':
        if not human() and not govern.granted():
            print(t('cli.need-grant'))
            return 1
        seats.set_governance(seat)
    print(t('cli.done'))
    return 0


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
            tag = r['action'] + (' (pending)' if r['pending'] else '') if r['action'] else r['type']
            when = r['expires'] and f"expires {r['expires']}" or r['verify'] and 'verify' or r['source'] and 'source' or ''
            print(f"{r['store']:>14} {r['name']:28} {tag:16} {when:20} used {r['last_used'][:10] or '-':10} {r['description'][:70]}")
        return 0
    if a.action == 'promote':
        for f in a.names:
            dst = memory.promote(f)
            own = memory.seat_of_home(Path(f).expanduser().parent.parent)
            if own:
                govern.tell(own, t('seatbox.promoted', f=Path(f).name, dst=dst))
            print(dst)
        store.commit('memory: promote to global')
        return 0
    if a.action in ('confirm', 'reject'):
        if not human() and not user_said(a.quote):
            print(t('cli.need-user-quote'))
            return 1
        from . import front
        for name in a.names:
            p = memory.global_dir() / f'{name}.md'
            if not p.exists():
                print(t('inbox.no-item', id=name))
                continue
            if a.action == 'reject':
                p.unlink()
            else:
                raw, body = front.parse(p.read_text())
                raw.pop('pending', None)
                raw['confirmed'] = f'{store.today()} user: {a.quote}'
                store.write_text(p, '---\n' + front.dump(raw) + '\n---\n' + body)
        memory.index(memory.global_dir())
        store.commit(f'memory: {a.action} {", ".join(a.names)}')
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
        store.commit('memory: index')
    return code


def cmd_todo(a):
    if a.action == 'approve':
        if not human() and not user_said(a.text):
            print(t('cli.need-user-quote'))
            return 1
        todo.approve(a.text)
        print(t('cli.done'))
        return 0
    if a.action == 'assign':
        seat = resolve_seat(a.seat)
        todo.add(seat, a.text, a.done_when or 'waiting: user')
        govern.tell(seat, t('seatbox.assigned', title=a.text))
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
        print('\n'.join(norms.render(config.config().get('harnesses'))) or t('cli.nothing'))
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
    n = 0
    for p in sorted(src.glob('*.md')):
        if p.name == 'MEMORY.md':
            continue
        fm, body = memory.parse(p)
        fm = fm or {}
        typ = install.TYPE_MAP.get(fm.get('type', ''), 'fact')
        extra = {k: fm[k] for k in memory.STALE_KEYS if fm.get(k)} or {'source': f'imported from {p} on {store.today()}'}
        memory.write_note(target, fm.get('name') or p.stem, fm.get('description', p.stem), typ, body, **extra)
        n += 1
    memory.index(target)
    store.commit(f'memory: import {n} notes from {src}')
    print(t('init.memory-imported', n=n, src=src, dst=target))
    return 0


def cmd_message(a):
    if a.cmd == 'reply':
        err = govern.reply(caller_seat(), a.id, a.text)
        print(err or t('cli.done'))
        return 1 if err else 0
    seat = resolve_seat(a.seat)
    mid = govern.ask(seat, a.text) if a.cmd == 'ask' else govern.tell(seat, a.text)
    print(mid)
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['hook']:
        harness = argv[argv.index('--harness') + 1] if '--harness' in argv else 'claude'
        from . import hook
        return hook.main(harness)
    ap = argparse.ArgumentParser(prog='agent-kit', description=t('cli.description'))
    sub = ap.add_subparsers(dest='cmd')
    p = sub.add_parser('init')
    p.add_argument('--plan', action='store_true')
    p.add_argument('--yes', action='store_true')
    p.add_argument('--harness')
    p.add_argument('--consolidate', dest='consolidate', action='store_true', default=None)
    p.add_argument('--no-consolidate', dest='consolidate', action='store_false')
    p.add_argument('--daily')
    p.add_argument('--must-ask')
    p.add_argument('--dry-run', action='store_true')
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
    p.add_argument('action', nargs='?', choices=['list', 'admit', 'approve', 'drop', 'duty', 'governance'])
    p.add_argument('seat', nargs='?')
    p.add_argument('--duty')
    p.add_argument('--tags')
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
    p.add_argument('action', nargs='?', choices=['list', 'lint', 'check', 'approve', 'assign'], default='list')
    p.add_argument('seat', nargs='?', default='')
    p.add_argument('text', nargs='?', default='')
    p.add_argument('--done-when', dest='done_when', default='')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('norms')
    p.add_argument('action', nargs='?', choices=['list', 'check', 'render'], default='list')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('rules')
    p.add_argument('action', nargs='?', choices=['list', 'test'], default='list')
    p = sub.add_parser('import-memory')
    p.add_argument('src')
    p.add_argument('--seat')
    for name in ('ask', 'tell'):
        p = sub.add_parser(name)
        p.add_argument('seat')
        p.add_argument('text')
    p = sub.add_parser('reply')
    p.add_argument('id')
    p.add_argument('text')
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
               'todo': ('list', 'lint', 'check'), 'inbox': (None, 'list', 'show'), 'error': (None, 'list'), 'seat': (None, 'list')}
    if a.cmd not in reading or (reading[a.cmd] is not None and getattr(a, 'action', None) not in reading[a.cmd]):
        store.ensure_repo()  # only commands that write create the data directory
    if a.cmd == 'init':
        return cmd_init(a)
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
    if a.cmd == 'grant':
        err = govern.grant(a.quote)
        print(err or t('cli.granted'))
        return 1 if err else 0
    if a.cmd in ('ask', 'tell', 'reply'):
        return cmd_message(a)
    if a.cmd == 'todo' and a.action == 'approve' and not a.text:
        a.text = a.seat
    return {'memory': cmd_memory, 'todo': cmd_todo, 'norms': cmd_norms, 'rules': cmd_rules,
            'import-memory': cmd_import_memory}[a.cmd](a)


if __name__ == '__main__':
    sys.exit(main())
