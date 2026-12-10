"""The daily run (scheduled by the installer). One seat reviews: the journal seat (tag `journal`) when one
is registered, else governance. Everything it needs is put into one inbox item, `daily-review`:

  norms          size and cleanliness, items that only exist as text (candidates for a rule), broken rule refs
  global memory  format, expired, failed verify, rules waiting for confirmation, rules that never fire
  seat memory    format, expired, failed verify, entries that look like rules, the same fact in several seats
                 (candidates for global memory)
  look-back      every seat's turns since the last run, from the journal (corrections and standing
                 instructions first, what came of each beside, the transcript to read): what should outlive
                 the conversation becomes memory or norms
  inbox          items open for more than a week

The journal seat tidies memory itself (every window's and the global facts) and briefs the user; what is
governance's (norms, rules, the registry, the policy) it hands over with `agent-kit propose`.
Seats see their own to-do changes on their next message. The rule self-test and the weekly digest run too,
and the journal's page for each finished day (see journal). Verify commands run only when the user approved them.
"""
import hashlib
import json
import subprocess
import time
from collections import Counter
from pathlib import Path

from . import activity, config, govern, journal, memory, norms, rules, seats, session, store, todo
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
    """Every seat's turns since the last daily run (the watermark), from the journal."""
    st = store.read_json(store.state('daily.json'), {})
    LOOKBACK['until'] = time.time()
    last = st.get('read_from_unix') or st.get('run') or time.time() - 86400
    return journal.lookback(last, per_seat)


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
    """Earlier versions kept the user's messages in state/prompts.jsonl (the journal has them now): its lines
    age out as before, and the file goes when none is left."""
    pl = store.state('prompts.jsonl')
    if not pl.exists():
        return
    cutoff = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - days * 86400))
    with store.locked(pl):  # the lock store.append_line takes
        keep = []
        for line in pl.read_text().splitlines():
            try:
                if json.loads(line).get('t', '') >= cutoff:
                    keep.append(line)
            except ValueError:
                continue
        if keep:
            store.write_text(pl, '\n'.join(keep) + '\n')
        else:
            pl.unlink()


DAILY_WAKEUP_FILE = 'daily-wakeup.json'
DAILY_WAKEUP_TTL = 30 * 86400


def _read_daily_wakeup():
    data = store.read_json(store.state(DAILY_WAKEUP_FILE), {})
    return data if isinstance(data, dict) else {}


def _record_daily_wakeup(section, key, payload, *, now=None):
    now = time.time() if now is None else float(now)
    cutoff = now - DAILY_WAKEUP_TTL
    path = store.state(DAILY_WAKEUP_FILE)
    with store.update_json(path, within=store.state()) as d:
        sec = d.setdefault(section, {})
        for k in list(sec):
            if isinstance(sec.get(k), dict) and float(sec[k].get('at', 0)) < cutoff:
                sec.pop(k, None)
        entry = dict(payload)
        entry['at'] = now
        sec[key] = entry


def _inbox_item_by_id(iid):
    if not iid:
        return None
    for it in govern.inbox().get('items') or []:
        if isinstance(it, dict) and it.get('id') == iid:
            return it
    return None


def _open_inbox_by_dedupe(dedupe, *, kind='', origin=None):
    if not dedupe:
        return ''
    for it in reversed(govern.open_items()):
        if it.get('dedupe') != dedupe:
            continue
        if kind and it.get('kind') != kind:
            continue
        if origin is not None and it.get('origin_domain', '') != origin:
            continue
        return it.get('id', '')
    return ''


def _item_digest(item):
    if not isinstance(item, dict):
        return ''
    blob = json.dumps([
        item.get('id', ''),
        item.get('kind', ''),
        item.get('text', ''),
        item.get('fingerprint', ''),
        item.get('handler', ''),
        item.get('origin_domain', ''),
    ], ensure_ascii=False)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _wake_daily_todos(rows, *, today=None, env=None, start_watcher=True, now=None):
    """Aggregate actionable (due/changed, non-waiting) todos per seat into at most 1 daily dispatch."""
    from . import dispatch
    today = today or store.today()
    reg = seats.registry(cache_import=False)
    registered = set((reg.get('seats') or {}).keys())
    by_seat = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        seat = row.get('seat', '')
        if not seat or seat not in registered:
            continue
        if row.get('state') not in ('due', 'changed'):
            continue
        if row.get('waiting'):
            continue
        by_seat.setdefault(seat, []).append(row)
    if not by_seat:
        return []
    state = _read_daily_wakeup().get('todo') or {}
    results = []
    for seat, items in by_seat.items():
        dedupe_key = f'daily-todo:{today}:{seat}'
        if dedupe_key in state:
            continue
        lines = [f'今日待办提醒（{len(items)} 项到期/状态变化，请空闲时处理）：']
        for it in items[:10]:
            out_s = str(it.get('output') or '').strip()
            suffix = f' ({out_s[:100]})' if out_s else ''
            lines.append(f"- [{it['state']}] {it['title']}{suffix}")
        if len(items) > 10:
            lines.append(f'... 另有 {len(items) - 10} 项，请查看本席位 todo.md')
        text = '\n'.join(lines)
        res = dispatch.dispatch(
            seat, text, actor=None, source_seat='system', auto_open=False,
            start_watcher=start_watcher, env=env, now=now,
        )
        _record_daily_wakeup('todo', dedupe_key, {
            'seat': seat,
            'count': len(items),
            'notice_id': res.get('notice_id', ''),
            'action': res.get('action', ''),
        }, now=now)
        results.append(res)
    return results


def _wake_inbox_item(iid, *, env=None, start_watcher=True, now=None):
    """Wake the upstream handler of an open inbox item only when newly created or content/fingerprint changed."""
    if not iid:
        return None
    item = _inbox_item_by_id(iid)
    if not item or item.get('status') != 'open':
        return None
    fp = _item_digest(item)
    seen = (_read_daily_wakeup().get('inbox') or {}).get(iid)
    if isinstance(seen, dict) and seen.get('fp') == fp:
        return {'item_id': iid, 'action': 'deduped'}
    from . import dispatch
    res = dispatch.wake_upstream(
        iid, source_seat='system', auto_open=False,
        start_watcher=start_watcher, env=env, now=now, guard_key=f'{iid}:{fp[:12]}',
    )
    _record_daily_wakeup('inbox', iid, {
        'fp': fp,
        'kind': item.get('kind', ''),
        'seat': res.get('seat', ''),
        'action': res.get('action', ''),
    }, now=now)
    return res


def brief_reader(item, pages, *, digest_id='', env=None, start_watcher=True, now=None):
    """The journal seat does the review: notify and natively wake it once per change (no duplicate tell)."""
    reader = journal.reporter()
    if not reader:
        return None
    recent_pages = [str(p) for p in (pages or ())[-3:]]
    text = t('journal.brief', id=item, pages=', '.join(recent_pages) or '-')
    if digest_id and digest_id not in text:
        text = f'{text} (digest: {digest_id})'
    review_item = _inbox_item_by_id(item)
    digest_item = _inbox_item_by_id(digest_id) if digest_id else None
    fp = hashlib.sha256(json.dumps([
        item or '',
        _item_digest(review_item) if review_item else str(item or ''),
        digest_id or '',
        _item_digest(digest_item) if digest_item else str(digest_id or ''),
        recent_pages,
    ], ensure_ascii=False).encode('utf-8')).hexdigest()
    review_fp = _item_digest(review_item) if review_item else str(item or '')
    digest_fp = _item_digest(digest_item) if digest_item else str(digest_id or '')
    seen = (_read_daily_wakeup().get('brief') or {}).get(reader)
    if isinstance(seen, dict) and (
        seen.get('fp') == fp
        or (
            seen.get('review_fp') == review_fp
            and seen.get('pages') == recent_pages
            and (not digest_id or seen.get('digest_fp') == digest_fp)
        )
    ):
        return {'seat': reader, 'action': 'deduped'}
    from . import dispatch
    res = dispatch.dispatch(
        reader, text, actor=None, source_seat='system', auto_open=False,
        start_watcher=start_watcher, env=env, now=now,
    )
    govern.push(reader, text)
    _record_daily_wakeup('brief', reader, {
        'fp': fp,
        'review_fp': review_fp,
        'digest_fp': digest_fp,
        'pages': recent_pages,
        'review_id': item or '',
        'digest_id': digest_id or '',
        'notice_id': res.get('notice_id', ''),
        'action': res.get('action', ''),
    }, now=now)
    return res


def run(weekly_day=0):
    store.ensure_repo()
    UNAPPROVED.clear()
    rows = todo.check_all() if config.feature('todo') else []
    govern.prune_inbox()
    r = review()
    rows += UNAPPROVED  # verify commands in memory wait for the same approval
    unapproved = [x for x in rows if x['state'] == 'unapproved']
    unapproved_id = ''
    if unapproved:
        commands = sorted((x['title'], x.get('cmd') or x['output']) for x in unapproved)
        fingerprint = hashlib.sha256(json.dumps(commands).encode()).hexdigest()
        command_digests = sorted(hashlib.sha256(json.dumps(command).encode()).hexdigest() for command in commands)
        unapproved_id = govern.add(
            'unapproved', t('daily.unapproved') + ''.join(f"\n- {x['title']}: {x['output']}" for x in unapproved),
            dedupe='unapproved', fingerprint=fingerprint, command_digests=command_digests,
        )
    catalog = rules.all_rules(domains=rules.active_domains())
    fails = rules.self_test(catalog)
    rules.record_domain_health(catalog, fails, lambda domain: True)
    confirm_ids = []
    if config.policy().get('confirm_new_rules'):
        for rule in catalog:
            if rule.domain and getattr(rule, 'unconfirmed', False):
                if govern.confirm_needed(rule.file):
                    cid = _open_inbox_by_dedupe(f'confirm:{rule.id}', kind='confirm', origin=rule.domain)
                    if cid and cid not in confirm_ids:
                        confirm_ids.append(cid)
    last = store.read_json(store.state('daily.json'), {})
    result = {'checked': store.now(), 'read_from_unix': LOOKBACK.get('until'), 'run': time.time(), 'todo': rows, 'selftest': fails, 'review': r, 'digest_unix': last.get('digest_unix', 0)}
    store.write_json(store.state('daily.json'), result)  # saved first: nothing below can lose today's results
    review_id = govern.add('daily-review', review_text(r), dedupe='daily-review')
    selftest_id = ''
    if fails:
        selftest_id = govern.add(
            'selfcheck', t('daily.selfcheck') + ''.join(f'\n- {i} (want {e}): {ex}' for i, e, ex in fails[:20]),
            dedupe='selfcheck',
        )
    from . import adopt
    checked = adopt.checks()
    failed = [(c, code, tail) for c, code, tail in checked if code != 0]
    result['checks'] = [dict(cmd=c, code=code) for c, code, _ in checked]
    store.write_json(store.state('daily.json'), result)
    checks_id = ''
    if failed:
        log = store.state('checks', f'{store.today()}.log')  # the whole output: the inbox gets the failing lines
        store.write_text(log, ''.join(f'$ {c}\n(exit {code})\n{out}\n\n' for c, code, out in checked))
        checks_id = govern.add(
            'selfcheck', t('daily.checks', log=log) + ''.join(
                f'\n- {c} (exit {code}):' + ''.join(f'\n    {x[:200]}' for x in adopt.failing_lines(out)) for c, code, out in failed),
            dedupe='checks',
        )
    if time.localtime().tm_wday == weekly_day or time.time() - last.get('digest_unix', 0) > 8 * 86400:
        govern.digest()
        result['digest_unix'] = time.time()
        store.write_json(store.state('daily.json'), result)
    digest_id = _open_inbox_by_dedupe(f'digest:{store.today()}', kind='digest')
    pages = journal.write_pages()
    if journal.reporter():
        store.audit(brief_reader, review_id, pages, digest_id=digest_id)
    else:
        store.audit(_wake_inbox_item, review_id)
        if digest_id:
            store.audit(_wake_inbox_item, digest_id)
    store.audit(_wake_daily_todos, rows)
    for iid in [unapproved_id, *confirm_ids, selftest_id, checks_id]:
        if iid:
            store.audit(_wake_inbox_item, iid)
    journal.prune()
    govern.rotate_blocks()
    govern.prune_inbox()
    govern.prune_errors()
    prune_prompts()
    session.prune()
    activity.prune()
    store.commit('daily', 'agent-kit', [store.path('governance')] + [d / 'MEMORY.md' for d in memory.all_stores()])
    findings = sum(len(r[k]) for k in ('norms', 'global', 'seats'))
    return t('daily.summary', todo=len([x for x in rows if x['state'] != 'open']), memory=findings, fails=len(fails))
