"""`agent-kit doctor`: is everything installed and alive (with how long each hook event takes), how each rule
takes effect on each harness, and how much of each size budget is used."""
import os
import platform
import sys
import time

from . import config, govern, memory, norms, rules, seats, store, todo
from .i18n import t


def lines(cwd=None):
    out = []
    ok = sys.version_info >= (3, 9)
    out.append(('OK' if ok else '!!') + f' python {platform.python_version()}')
    h = store.home()
    out.append(('OK' if (h / '.git').exists() else '!!') + f' {t("doctor.data")} {h}')
    cfg = config.config()
    hs = cfg.get('harnesses') or []
    beat = store.read_json(store.state('heartbeat.json'), {})
    for name in ('claude', 'codex', 'antigravity'):
        if name not in hs:
            out.append(f'-- {name}: {t("doctor.not-installed")}')
            continue
        events = {k: (v if isinstance(v, dict) else {'at': v, 'ms': None}) for k, v in beat.get(name, {}).items()}
        last = max((v['at'] for v in events.values()), default='')
        rendered = norms.rendered(name)
        out.append(('OK' if last else '..') + f' {name}: ' + (t('doctor.last-hook', at=last) if last else t('doctor.no-hook-yet-codex' if name == 'codex' else 'doctor.no-hook-yet', name=name))
                   + '; ' + (t('doctor.norms-rendered') if rendered else t('doctor.norms-injected')))
        timing = ', '.join(f"{k}={v['ms']}ms" for k, v in sorted(events.items()) if v.get('ms') is not None)
        if timing:
            out.append(f'   {t("doctor.timing")}: {timing}')
    daily = store.read_json(store.state('daily.json'), {})
    out.append(('OK' if daily.get('checked') else '..') + ' ' + t('doctor.daily', at=cfg.get('daily', 'none'), last=daily.get('checked', '-')))
    errs = store.state('hook-errors.log')
    if errs.exists() and errs.stat().st_size:
        out.append('!! ' + t('doctor.hook-errors', f=errs))
    out.append('')
    out.append(t('doctor.rules'))
    for r in rules.all_rules():
        cover = ', '.join(f'{n}={rules.coverage(r, n)}' for n in hs) or rules.coverage(r, 'claude')
        out.append(f'  {r.id:24} {r.action:7} {r.source:16} {cover}')
    fails = rules.self_test()
    out.append(('OK ' if not fails else '!! ') + t('doctor.selftest', n=len(fails)))
    for r, e, ex in fails[:10]:
        out.append(f'   - {r} want={e} {ex}')
    gn = norms.global_file()
    out.append('')
    out.append(t('doctor.budgets'))
    cap = config.budget('global_norms')
    out.append(f'  norms.md: {len(gn.read_text()) if gn.exists() else 0}/{cap}')
    root = seats.project_root(cwd or os.getcwd())
    for f in norms.project_files(root):
        out.append(f'  {f}: {len(f.read_text())}/' + (t('doctor.norms-fixed') if norms.fixed(f) else str(config.budget('project_norms'))))
    for d in memory.all_stores():
        plain = [p for p in memory.notes(d) if not memory.triggered(memory.parse(p)[0])]
        out.append(f'  {d}: {len(plain)}/{config.budget("memory_notes")} {t("doctor.notes")}')
    for f in todo.all_files():
        out.append(f'  {f}: {len(todo.parse(f))}/{config.budget("todo_items")}')
    cov = norms.coverage(root)
    if cov:
        from collections import Counter
        c = Counter(r['force'] for r in cov)
        out.append(t('doctor.norm-force', counts=', '.join(f'{k}={v}' for k, v in sorted(c.items()))))
    reg = seats.registry()['seats']
    if reg:
        heard = {}
        d = store.state('sessions')
        for f in d.glob('*.json') if d.exists() else []:
            st = store.read_json(f, {})
            if st.get('seat') and st.get('harness') == 'claude':
                heard[st['seat']] = max(heard.get(st['seat'], 0), st.get('touched', 0))
        since = cfg.get('installed', '')
        out.append('')
        out.append(t('doctor.seats'))
        for seat in sorted(reg):
            at = heard.get(seat, 0)
            stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(at)) if at else ''
            ok = bool(at) and stamp >= since
            scope = seats.scope(seat)
            out.append(f"  {'OK' if ok else '..'} {seats.label(seat, reg):28} {stamp or '-':19} "
                       + (t('doctor.scope', dirs=', '.join(scope)) if scope else t('doctor.no-scope'))
                       + (t('doctor.read-scope', dirs=', '.join(seats.read_scope(seat))) if seats.read_scope(seat) else ''))
    out.append('')
    out.append(t('doctor.sessions'))
    for s in recent_sessions():
        base = time.strftime('%m-%d %H:%M', time.localtime(s['base_at'])) if s.get('base_at') else '-'
        late = s.get('compacted_at', 0) > s.get('base_at', 0)
        mark = '--' if s.get('ephemeral') else '!!' if late or not s.get('base_at') else 'OK'
        out.append(f"  {mark} {s.get('harness', '?'):11} "
                   f"{seats.label(s['seat'], reg) if s.get('seat') else ('ephemeral' if s.get('ephemeral') else '-'):28} "
                   + t('doctor.session-row', base=base, turns=s.get('turns_since_base', 0)))
    items = govern.open_items()
    out.append('')
    out.append(t('doctor.inbox', n=len(items), b=sum(1 for x in items if x.get('blocking'))))
    gov = seats.governance()
    out.append(t('doctor.tier', tier=seats.tier(), gov=seats.label(gov, reg) if gov else '-'))
    return out


def recent_sessions(n=10):
    d = store.state('sessions')
    rows = [store.read_json(f, {}) for f in d.glob('*.json')] if d.exists() else []
    return sorted(rows, key=lambda s: -s.get('touched', 0))[:n]


def main(cwd=None):
    print('\n'.join(lines(cwd)))
    return 0

