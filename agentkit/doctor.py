"""`agent-kit doctor`: is everything installed and alive, how each rule takes effect on each harness,
and how much of each size budget is used."""
import os
import platform
import sys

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
        last = max((v for v in beat.get(name, {}).values()), default='')
        rendered = norms.rendered(name)
        out.append(('OK' if last else '..') + f' {name}: ' + (t('doctor.last-hook', at=last) if last else t('doctor.no-hook-yet-codex' if name == 'codex' else 'doctor.no-hook-yet', name=name))
                   + '; ' + (t('doctor.norms-rendered') if rendered else t('doctor.norms-injected')))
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
    text_lines = [x for x in gn.read_text().splitlines() if x.strip().startswith(('-', '*'))] if gn.exists() else []
    out.append(t('doctor.text-only', n=len(text_lines)))
    out.append('')
    out.append(t('doctor.budgets'))
    cap = config.budget('global_norms')
    out.append(f'  norms.md: {len(gn.read_text()) if gn.exists() else 0}/{cap}')
    root = seats.project_root(cwd or os.getcwd())
    for f in norms.project_files(root):
        out.append(f'  {f}: {len(f.read_text())}/{config.budget("project_norms")}')
    for d in memory.stores(root):
        out.append(f'  {d}: {len(memory.notes(d))}/{config.budget("memory_notes")} {t("doctor.notes")}')
    for f in todo.files(root):
        counts = {}
        for it in todo.parse(f):
            counts[it['section']] = counts.get(it['section'], 0) + 1
        out.append(f'  {f}: ' + (', '.join(f'{k}={v}/{config.budget("todo_items")}' for k, v in counts.items()) or '0'))
    items = govern.open_items()
    out.append('')
    out.append(t('doctor.inbox', n=len(items), b=sum(1 for x in items if x.get('blocking'))))
    out.append(t('doctor.tier', tier=seats.tier(), gov=seats.label(seats.governance()) if seats.governance() else '-'))
    return out


def main(cwd=None):
    print('\n'.join(lines(cwd)))
    return 0

