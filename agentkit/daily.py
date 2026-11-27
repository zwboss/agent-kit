"""The daily run (scheduled by the installer). Only the governance seat reviews; everything it needs is put
into one inbox item, `daily-review`:

  norms          size and cleanliness, items that only exist as text (candidates for a rule), broken rule refs
  global memory  format, expired, failed verify, rules waiting for confirmation, rules that never fire
  seat memory    format, expired, failed verify, entries that look like rules, the same fact in several seats
                 (candidates for global memory)
  look-back      yesterday's user messages that read like corrections or standing instructions

Seats see their own to-do changes on their next message. The rule self-test and the weekly digest run too.
"""
import json
import subprocess
import time
from collections import Counter

from . import config, govern, memory, norms, rules, seats, session, store, todo
from .i18n import t


def store_findings(d, label):
    lines = []
    memory.index(d)
    errors, warnings = memory.lint(d)
    lines += [f'{label}: {x}' for x in errors]
    lines += [f'{label}: {x}' for x in warnings if 'reads like a rule' in x or '像一条规则' in x]
    lines += [f'{label}: ' + t('memory.expired', f=p.name, date=date) for p, date in memory.expired(d)]
    for p, cmd in memory.verify_commands(d):
        if not todo.approved(cmd):
            continue
        try:
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                lines.append(f'{label}: ' + t('memory.verify-failed', f=p.name, out=(r.stdout + r.stderr).strip()[-150:]))
        except subprocess.TimeoutExpired:
            lines.append(f'{label}: ' + t('memory.verify-failed', f=p.name, out='timeout'))
    return lines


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
    out = {'norms': [], 'global': [], 'seats': [], 'promote': [], 'lookback': []}
    if config.feature('norms'):
        out['norms'] += norms.problems(norms.global_file(), 'global')
        cov = norms.coverage()
        out['norms'] += [t('review.norm-broken', f=r['file'], line=r['line'], ids=', '.join(r['missing'])) for r in cov if r['force'] == 'broken']
        text_only = [r for r in cov if r['force'] == 'text']
        if text_only:
            out['norms'].append(t('review.norm-text', n=len(text_only)) + ''.join(f"\n    - {r['text'][:100]}" for r in text_only[:8]))
    if config.feature('memory'):
        out['global'] += store_findings(memory.global_dir(), 'global')
        hits = rule_hits()
        for spec in memory.global_rules():
            if spec.get('pending'):
                out['global'].append(t('review.pending', name=spec['id'], n=hits.get(spec['id'], 0)))
            elif hits.get(spec['id'], 0) == 0 and spec.get('action') == 'block':
                out['global'].append(t('review.no-hits', name=spec['id']))
        names = Counter()
        for d in memory.all_stores()[1:]:
            seat = memory.seat_of_home(d.parent)
            out['seats'] += store_findings(d, seats.label(seat) if seat else d.parent.name)
            for row in memory.summary(d):
                names[row['name']] += 1
        out['promote'] = [n for n, c in names.items() if c > 1]
    since = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - 86400))
    pl = store.state('prompts.jsonl')
    if pl.exists():
        for line in pl.read_text().splitlines():
            try:
                p = json.loads(line)
            except ValueError:
                continue
            if p.get('t', '') >= since and p.get('flags'):
                out['lookback'].append(f"{seats.label(p['seat'])} [{','.join(p['flags'])}]: {p['prompt'][:160]}")
    return out


def review_text(r):
    parts = [t('daily.review')]
    for key in ('norms', 'global', 'seats', 'lookback'):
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
    rows = todo.check_all() if config.feature('todo') else []
    unapproved = [x for x in rows if x['state'] == 'unapproved']
    if unapproved:
        govern.add('unapproved', t('daily.unapproved') + ''.join(f"\n- {x['title']}: {x['output']}" for x in unapproved),
                   dedupe='unapproved')
    r = review()
    govern.add('daily-review', review_text(r), dedupe='daily-review')
    fails = rules.self_test()
    if fails:
        govern.add('selfcheck', t('daily.selfcheck') + ''.join(f'\n- {i} (want {e}): {ex}' for i, e, ex in fails[:20]),
                   dedupe='selfcheck')
    last = store.read_json(store.state('daily.json'), {})
    if time.localtime().tm_wday == weekly_day or time.time() - last.get('digest_unix', 0) > 8 * 86400:
        govern.digest()
        digest_unix = time.time()
    else:
        digest_unix = last.get('digest_unix', 0)
    govern.rotate_blocks()
    govern.prune_errors()
    govern.prune_inbox()
    prune_prompts()
    session.prune()
    store.write_json(store.state('daily.json'), {'checked': store.now(), 'todo': rows, 'selftest': fails,
                                                 'review': r, 'digest_unix': digest_unix})
    store.commit('daily')
    findings = sum(len(r[k]) for k in ('norms', 'global', 'seats'))
    return t('daily.summary', todo=len([x for x in rows if x['state'] != 'open']), memory=findings, fails=len(fails))
