"""The daily run (scheduled by the installer). Only the governance seat reviews; everything it needs is put
into one inbox item, `daily-review`:

  norms          size and cleanliness, items that only exist as text (candidates for a rule), broken rule refs
  global memory  format, expired, failed verify, rules waiting for confirmation, rules that never fire
  seat memory    format, expired, failed verify, entries that look like rules, the same fact in several seats
                 (candidates for global memory)
  look-back      every seat's user messages since the last run (corrections and standing instructions first),
                 with the transcript to read: governance turns what should outlive the conversation into
                 memory or norms
  inbox          items open for more than a week

Seats see their own to-do changes on their next message. The rule self-test and the weekly digest run too.
Verify commands run only when the user approved them.
"""
import json
import subprocess
import time
from collections import Counter
from pathlib import Path

from . import activity, config, govern, memory, norms, rules, seats, session, store, todo
from .i18n import t


def store_findings(d, label):
    lines = []
    memory.index(d)
    errors, warnings = memory.lint(d)
    lines += [f'{label}: {x}' for x in errors]
    lines += [f'{label}: {x}' for x in warnings if 'reads like a rule' in x or '像一条规则' in x]
    lines += [f'{label}: ' + t('memory.expired', f=p.name, date=date) for p, date in memory.expired(d)]
    seat = memory.seat_of_home(Path(d).parent) if not memory.is_global(d) else ''
    for p, cmd in memory.verify_commands(d):
        if not todo.approved(cmd):
            UNAPPROVED.append(dict(title=f'{label}/{p.name}', output=cmd[:200], cmd=cmd, state='unapproved', seat=seat))
            continue
        code, out = todo.run_verify(cmd, seat)
        if code != 0:
            lines.append(f'{label}: ' + t('memory.verify-failed', f=p.name, out=out[-150:]))
    return lines


UNAPPROVED = []


def rule_hits(days=90):
    since = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - days * 86400))
    hits = Counter()
    bl = store.path('governance', 'blocks.jsonl')
    if bl.exists():
        for line in bl.read_text().splitlines():
            try:
                b = json.loads(line)
            except ValueError:
                continue
            if b.get('t', '') >= since:
                hits[b['rule']] += 1
    for month, counts in store.read_json(store.path('governance', 'blocks-summary.json'), {}).items():
        if month >= since[:7]:
            hits.update(counts)
    return hits


def review():
    out = {'norms': [], 'global': [], 'seats': [], 'promote': [], 'lookback': [], 'inbox': []}
    if config.feature('norms'):
        out['norms'] += norms.problems(norms.global_file(), 'global')
        cov = norms.coverage()
        out['norms'] += [t('review.norm-missing', id=r.id, norm=norms.phrase(r)) for r in norms.orphans()]
        text_only = sorted({r['text'][:200] for r in cov if r['force'] == 'text'})
        seen = store.read_json(store.state('norms-text-only.json'), {}).get('norms')
        added = [x for x in text_only if seen is None or x not in seen]
        gone = [x for x in seen or [] if x not in text_only]
        if added or gone:  # the same text-only norms are not reported again every day; doctor lists them all
            out['norms'].append(t('review.norm-text', n=len(text_only), added=len(added), gone=len(gone))
                                + ''.join(f"\n    + {x[:100]}" for x in added[:8]) + ''.join(f"\n    - {x[:100]}" for x in gone[:8]))
        store.write_json(store.state('norms-text-only.json'), {'norms': text_only})
    if config.feature('memory'):
        out['global'] += store_findings(memory.global_dir(), 'global')
        hits = rule_hits()
        for r in rules.global_rule_list():
            if getattr(r, 'unconfirmed', False):
                out['global'].append(t('review.pending', name=r.id, n=hits.get(r.id, 0)))
            elif hits.get(r.id, 0) == 0 and r.action == 'block':
                out['global'].append(t('review.no-hits', name=r.id))
        names = Counter()
        for d in memory.all_stores()[1:]:
            seat = memory.seat_of_home(d.parent)
            out['seats'] += store_findings(d, seats.label(seat) if seat else d.parent.name)
            for row in memory.summary(d):
                names[row['name']] += 1
        out['promote'] = [n for n, c in names.items() if c > 1]
    out['lookback'] = lookback()
    out['inbox'] = [t('review.overdue', id=x['id'], kind=x['kind'], days=int((time.time() - x.get('created_unix', 0)) / 86400),
                      text=x['text'][:80]) for x in govern.open_items() if time.time() - x.get('created_unix', 0) > 7 * 86400]
    out['global'] += knowledge_dirs()
    return out


def lookback(per_seat=12):
    """User messages of each seat since the last daily run (the watermark), flagged ones first, with the
    transcript they came from. The review shows `per_seat` of each; all of them go to
    governance/lookback/<date>.md, which the review names."""
    st = store.read_json(store.state('daily.json'), {})
    last = st.get('read_from') or st.get('checked') or \
        time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - 86400))
    LOOKBACK['until'] = store.now()
    by_seat = {}
    pl = store.state('prompts.jsonl')
    if pl.exists():
        for line in pl.read_text(errors='replace').splitlines():
            try:
                p = json.loads(line)
            except ValueError:
                continue
            if p.get('t', '') >= last and p.get('seat'):
                by_seat.setdefault(p['seat'], []).append(p)
    rows, full = [], []
    for seat, ps in sorted(by_seat.items()):
        ps.sort(key=lambda p: (not p.get('flags'), p.get('t', '')))
        files = sorted({p['transcript'] for p in ps if p.get('transcript')})
        rows.append(t('review.lookback-seat', seat=seats.label(seat), n=len(ps), files=', '.join(files[:3]) or '-'))
        rows += [f"  [{','.join(p['flags']) or '-'}] {p['prompt'][:160]}" for p in ps[:per_seat]]
        full.append(f"## {seats.label(seat)}\n" + ''.join(f"\n- {p['t']} [{','.join(p['flags']) or '-'}] {p['prompt']}" for p in ps))
    if full:
        f = store.path('governance', 'lookback', f'{store.today()}-{time.strftime("%H%M%S")}.md')
        store.write_text(f, f'# look-back {last} .. {LOOKBACK["until"]}\n\n' + '\n\n'.join(full) + '\n')
        rows.insert(0, t('review.lookback-file', f=f))
    return rows


LOOKBACK = {}


def knowledge_dirs():
    """Antigravity can write its own knowledge items into a project; governance takes them into memory."""
    out = []
    for seat in seats.registry()['seats']:
        if seat.startswith('dir:'):
            k = Path(seat[4:]) / 'knowledge'
            if k.is_dir() and any(k.iterdir()):
                out.append(t('review.knowledge', dir=k))
    return out


def review_text(r):
    parts = [t('daily.review')]
    for key in ('norms', 'global', 'seats', 'inbox', 'lookback'):
        rows = r[key]
        parts.append(t(f'review.{key}', n=len(rows)) + (''.join(f'\n  - {x}' for x in rows[:15]) if rows else ' ' + t('review.clean')))
    if r['promote']:
        parts.append(t('review.promote', names=', '.join(r['promote'][:10])))
    return '\n'.join(parts)


def prune_prompts(days=7):
    pl = store.state('prompts.jsonl')
    if not pl.exists():
        return
    cutoff = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - days * 86400))
    with store.locked(pl):  # the lock store.append_line takes: no message arriving meanwhile is lost
        keep = []
        for line in pl.read_text().splitlines():
            try:
                if json.loads(line).get('t', '') >= cutoff:
                    keep.append(line)
            except ValueError:
                continue
        store.write_text(pl, '\n'.join(keep) + ('\n' if keep else ''))


def run(weekly_day=0):
    store.ensure_repo()
    UNAPPROVED.clear()
    rows = todo.check_all() if config.feature('todo') else []
    r = review()
    rows += UNAPPROVED  # verify commands in memory wait for the same approval
    unapproved = [x for x in rows if x['state'] == 'unapproved']
    if unapproved:
        govern.add('unapproved', t('daily.unapproved') + ''.join(f"\n- {x['title']}: {x['output']}" for x in unapproved),
                   dedupe='unapproved')
    fails = rules.self_test()
    last = store.read_json(store.state('daily.json'), {})
    result = {'checked': store.now(), 'read_from': LOOKBACK.get('until'), 'run': time.time(), 'todo': rows, 'selftest': fails, 'review': r, 'digest_unix': last.get('digest_unix', 0)}
    store.write_json(store.state('daily.json'), result)  # saved first: nothing below can lose today's results
    govern.add('daily-review', review_text(r), dedupe='daily-review')
    if fails:
        govern.add('selfcheck', t('daily.selfcheck') + ''.join(f'\n- {i} (want {e}): {ex}' for i, e, ex in fails[:20]),
                   dedupe='selfcheck')
    from . import adopt
    checked = adopt.checks()
    failed = [(c, code, tail) for c, code, tail in checked if code != 0]
    result['checks'] = [dict(cmd=c, code=code) for c, code, _ in checked]
    store.write_json(store.state('daily.json'), result)
    if failed:
        log = store.state('checks', f'{store.today()}.log')  # the whole output: the inbox gets the failing lines
        store.write_text(log, ''.join(f'$ {c}\n(exit {code})\n{out}\n\n' for c, code, out in checked))
        govern.add('selfcheck', t('daily.checks', log=log) + ''.join(
            f'\n- {c} (exit {code}):' + ''.join(f'\n    {x[:200]}' for x in adopt.failing_lines(out)) for c, code, out in failed),
                   dedupe='checks')
    if time.localtime().tm_wday == weekly_day or time.time() - last.get('digest_unix', 0) > 8 * 86400:
        govern.digest()
        result['digest_unix'] = time.time()
        store.write_json(store.state('daily.json'), result)
    govern.rotate_blocks()
    govern.prune_errors()
    govern.prune_inbox()
    prune_prompts()
    session.prune()
    activity.prune()
    store.commit('daily', 'agent-kit', [store.path('governance')] + [d / 'MEMORY.md' for d in memory.all_stores()])
    findings = sum(len(r[k]) for k in ('norms', 'global', 'seats'))
    return t('daily.summary', todo=len([x for x in rows if x['state'] != 'open']), memory=findings, fails=len(fails))
