"""The daily run (scheduled by the installer). One seat reviews: the journal seat (tag `journal`) when one
is registered, else governance. Everything it needs is put into one inbox item, `daily-review`:

  disk           configured paths at or above their usage thresholds
  norms          size and cleanliness, items that only exist as text (candidates for a rule), broken rule refs
  global memory  format, expired, failed verify, rules waiting for confirmation, rules that never fire
  domain memory  format, expired, failed verify, entries that look like rules or to-dos
  seat memory    format, expired, failed verify, entries that look like rules, the same fact in several seats
                 (candidates for global memory)
  look-back      every seat's turns since the last run, from the journal (corrections and standing
                 instructions first, what came of each beside, the transcript to read): what should outlive
                 the conversation becomes memory or norms
  inbox          items open for more than a week

The journal seat tidies memory itself (every window's and the global facts) and briefs the user; what is
governance's (norms, rules, the registry, the policy) it hands over with `agent-kit propose`.
Seats see their own to-do changes on their next message. The rule self-test and the weekly digest run too,
and the journal's page for each finished day (see journal). Verify commands use the shared to-do approval policy.
"""
import errno
import hashlib
import json
import os
import shutil
import subprocess
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path

from . import activity, config, govern, journal, memory, norms, rules, seats, session, store, todo
from .i18n import t


def store_findings(d, label, verify_audit=None):
    lines = []
    memory.index(d)
    errors, warnings = memory.lint(d)
    lines += [f'{label}: {x}' for x in errors]
    markers = ('reads like a rule', '像一条规则', 'looks like a to-do', '像一条待办')
    lines += [f'{label}: {x}' for x in warnings if any(marker in x for marker in markers)]
    lines += [f'{label}: ' + t('memory.expired', f=p.name, date=date) for p, date in memory.expired(d)]
    seat, owner = memory.verify_context(d)
    for p, cmd in memory.verify_commands(d):
        title = f'{label}/{p.name}'
        source = todo.approval_source(cmd)
        if not source:
            UNAPPROVED.append(dict(title=title, output=cmd[:200], cmd=cmd, state='unapproved', source='memory',
                                   seat=owner))
            continue
        code, out = todo.run_verify(cmd, seat)
        if verify_audit is not None:
            verify_audit.append(dict(title=title, cmd=cmd, approval=source, code=code, seat=owner))
        if code != 0:
            lines.append(f'{label}: ' + t('memory.verify-failed', f=p.name, out=out[-150:]))
    return lines


UNAPPROVED = []


def rule_hits(days=90):
    return govern.rule_hits(days=days)


def _parse_local_iso(stamp):
    text = str(stamp or '').strip()
    if len(text) < 19:
        return 0.0
    try:
        return time.mktime(time.strptime(text[:19], '%Y-%m-%dT%H:%M:%S'))
    except (ValueError, OverflowError):
        return 0.0


def collect_friction(now=None, *, top_n=10):
    """Aggregate 3 language-independent high-SNR friction signals for daily review and state/daily.json."""
    now = time.time() if now is None else float(now)

    # 1. Open errors: repeated key (>=2 occurrences or >=2 seats) + stale (>3 days) open count.
    err_items = store.read_json(store.path(*govern.ERRORS), {}).get('items', [])
    open_errs = [it for it in err_items if isinstance(it, dict) and it.get('status') == 'open']
    by_key = {}
    stale_open_ids = []
    for it in open_errs:
        key = str(it.get('key') or '').strip()
        if key:
            by_key.setdefault(key, []).append(it)
        ts = _parse_local_iso(it.get('at', ''))
        if ts and now - ts > 3 * 86400:
            stale_open_ids.append(it.get('id', ''))
    repeated_errors = []
    for key, group in by_key.items():
        occurrences = sum(max(1, int(it.get('count') or 1)) for it in group)
        seat_set = sorted({it.get('seat', '') for it in group if it.get('seat')})
        if len(seat_set) >= 2 or occurrences >= 2 or len(group) >= 2:
            repeated_errors.append({
                'key': key,
                'count': occurrences,
                'entries': len(group),
                'seats': seat_set,
                'ids': [it.get('id', '') for it in group],
            })
    repeated_errors.sort(key=lambda x: (-x['count'], x['key']))

    # 2. High-frequency real blocks in the last 7 days (action == 'block' only, excluding off rules).
    since_7d = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now - 7 * 86400))
    off_rules = govern._off_rule_ids()
    block_counts = Counter()
    block_seats = {}
    bl = store.path('governance', 'blocks.jsonl')
    if bl.exists():
        for line in bl.read_text(errors='replace').splitlines():
            try:
                b = json.loads(line)
            except ValueError:
                continue
            rule = b.get('rule', '')
            if not rule or b.get('t', '') < since_7d or rule in off_rules:
                continue
            if b.get('action') != 'block':
                continue
            block_counts[rule] += 1
            if b.get('seat'):
                block_seats.setdefault(rule, set()).add(b['seat'])
    top_blocks_7d = [
        {'rule': rule, 'count': cnt, 'seats': sorted(block_seats.get(rule, ()))}
        for rule, cnt in sorted(block_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top_n]
    ]

    # 3. Structured abnormal collaboration signals in last 24h (language-independent).
    since_24h = now - 86400
    inbox_items = govern.inbox().get('items', [])
    by_seat_reply = {}
    domain_global_reason = []
    for it in inbox_items:
        if not isinstance(it, dict):
            continue
        created = float(it.get('created_unix') or 0.0)
        closed_ts = _parse_local_iso(it.get('closed', ''))
        recent_24h = (created >= since_24h) or (closed_ts >= since_24h)
        if created >= since_24h and it.get('kind') in ('proposal', 'crossseat') and it.get('seat'):
            reply_to = str(it.get('reply_to') or '').strip()
            by_seat_reply.setdefault((it['seat'], reply_to), []).append(it)
        if (recent_24h and it.get('origin_domain') and it.get('handler') == 'governance'
                and it.get('status') == 'closed'
                and not str(it.get('reply_to') or '').strip()
                and str(it.get('left') or '').startswith('reason')
                and it.get('left') != govern.AUTO_EXPIRED):
            domain_global_reason.append({
                'id': it.get('id', ''),
                'seat': it.get('seat', ''),
                'origin_domain': it.get('origin_domain', ''),
                'item_kind': it.get('kind', ''),
                'left': it.get('left', ''),
            })
    bursts = []
    for (seat, reply_to), group in sorted(by_seat_reply.items()):
        ordered = sorted(group, key=lambda x: float(x.get('created_unix') or 0.0))
        cluster = []
        for it in ordered:
            ts = float(it.get('created_unix') or 0.0)
            if not cluster:
                cluster = [it]
            elif ts - float(cluster[0].get('created_unix') or 0.0) <= 300.0:
                cluster.append(it)
            else:
                if len(cluster) >= 2:
                    bursts.append({
                        'seat': seat,
                        'reply_to': reply_to,
                        'count': len(cluster),
                        'ids': [x.get('id', '') for x in cluster],
                    })
                cluster = [it]
        if len(cluster) >= 2:
            bursts.append({
                'seat': seat,
                'reply_to': reply_to,
                'count': len(cluster),
                'ids': [x.get('id', '') for x in cluster],
            })
    bursts.sort(key=lambda x: (-x['count'], x['seat'], x['reply_to']))

    return {
        'repeated_errors': repeated_errors,
        'stale_open_errors': {'count': len(stale_open_ids), 'ids': stale_open_ids},
        'top_blocks_7d': top_blocks_7d,
        'inbox_anomalies_24h': {
            'bursts': bursts,
            'domain_global_reason': domain_global_reason,
        },
    }


def friction_summary(data, *, max_lines=6):
    """Render compact <=max_lines friction summary lines for review_text() (before lookback)."""
    if not isinstance(data, dict):
        return []
    lines = []
    rep = data.get('repeated_errors') or []
    if rep:
        items = ', '.join(
            f"{x['key']}×{x['count']}" + (f"({len(x['seats'])}s)" if len(x.get('seats') or ()) >= 2 else '')
            for x in rep[:4]
        )
        lines.append(f'open repeated errors: {items}')
    stale = data.get('stale_open_errors') or {}
    if int(stale.get('count') or 0) > 0:
        ids = ', '.join((stale.get('ids') or [])[:5])
        lines.append(f"stale open errors (>3d): {stale['count']} ({ids})")
    top_b = data.get('top_blocks_7d') or []
    if top_b:
        items = ', '.join(f"{x['rule']}×{x['count']}" for x in top_b[:5])
        lines.append(f'7d top blocks: {items}')
    anom = data.get('inbox_anomalies_24h') or {}
    bursts = anom.get('bursts') or []
    if bursts:
        items = ', '.join(
            f"{seats.label(x['seat'])}×{x['count']}" + (f"({x['reply_to']})" if x.get('reply_to') else '')
            for x in bursts[:3]
        )
        lines.append(f'24h bursts (<=5m): {items}')
    dgr = anom.get('domain_global_reason') or []
    if dgr:
        ids = ', '.join(x['id'] for x in dgr[:5] if x.get('id'))
        lines.append(f'24h domain->governance reason-closed: {len(dgr)} ({ids})')
    return lines[:max_lines]


FRICTION = {}


def review(verify_audit=None):
    out = {'norms': [], 'global': [], 'domains': [], 'seats': [], 'promote': [], 'friction': [], 'lookback': [], 'inbox': []}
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
        out['global'] += store_findings(memory.global_dir(), 'global', verify_audit)
        hits = rule_hits()
        for r in rules.global_rule_list():
            if getattr(r, 'unconfirmed', False):
                out['global'].append(t('review.pending', name=r.id, n=hits.get(r.id, 0)))
        zero_hits = govern.zero_hit_rules(days=90, hits=hits)
        FRICTION['zero_hit_rules'] = zero_hits
        if zero_hits:
            sample = ', '.join(x['id'] for x in zero_hits[:5])
            if len(zero_hits) > 5:
                sample += ', ...'
            out['global'].append(t('review.no-hits-summary', n=len(zero_hits), names=sample))
        for d in memory.domain_stores():
            out['domains'] += store_findings(d, f'domain:{d.parent.name}', verify_audit)
        names = Counter()
        for d in memory.all_stores()[1:]:
            seat = memory.seat_of_home(d.parent)
            out['seats'] += store_findings(d, seats.label(seat) if seat else d.parent.name, verify_audit)
            for row in memory.summary(d):
                names[row['name']] += 1
        out['promote'] = [n for n, c in names.items() if c > 1]
    friction_data = collect_friction()
    FRICTION['data'] = friction_data
    out['friction'] = friction_summary(friction_data, max_lines=6)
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


def _disk_size(size):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB'):
        if size < 1024 or unit == 'EiB':
            return f'{size:.1f} {unit}'
        size /= 1024


def _du_sizes(paths, stdout, *, partial=False):
    """Accept only this batch's operands and, on timeout, only complete records."""
    if isinstance(stdout, bytes):
        stdout = stdout.decode('utf-8', errors='replace')
    if not stdout:
        return {}
    if len(paths) == 1 and ('\n' in paths[0] or '\r' in paths[0]):
        # The path itself can contain what looks like another du record.
        fields = stdout.split(None, 1)
        if len(fields) == 2 and fields[0].isdecimal() and fields[1] == paths[0] + '\n':
            return {paths[0]: int(fields[0]) * 1024}
        return {}

    allowed = set(paths)
    sizes = {}
    if partial:
        stdout = stdout.rpartition('\n')[0]
    for line in stdout.split('\n'):
        fields = line.split(None, 1)
        if len(fields) == 2 and fields[1] in allowed and fields[0].isdecimal():
            sizes[fields[1]] = int(fields[0]) * 1024
    return sizes


def _scan_disk_dirs(result):
    """Share one deadline across enumeration, du batches and smaller retries."""
    deadline = time.monotonic() + result['timeout_seconds']
    sizes = {}

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired('du', result['timeout_seconds'])
        return seconds

    def measure(paths):
        timeout = remaining()
        # Text mode would translate a literal carriage return in the operand to a newline.
        output = {} if len(paths) == 1 and '\r' in paths[0] else dict(text=True, errors='replace')
        try:
            proc = subprocess.run(['du', '-skx', *paths], capture_output=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL, **output)
        except OSError as exc:
            if exc.errno != errno.E2BIG:
                raise
            if len(paths) == 1:
                result['scan_error'] = str(exc) or type(exc).__name__
                return
            mid = len(paths) // 2
            measure(paths[:mid])
            measure(paths[mid:])
            return
        except subprocess.TimeoutExpired as exc:
            sizes.update(_du_sizes(paths, exc.stdout, partial=True))
            raise
        measured = _du_sizes(paths, proc.stdout)
        sizes.update(measured)
        if proc.returncode or len(measured) != len(paths):
            result['scan_error'] = f'du exit {proc.returncode}, {len(measured)}/{len(paths)} directories'

    try:
        batch = []
        batch_bytes = 0
        with os.scandir(result['scan_dir']) as children:
            for entry in children:
                remaining()
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                path = entry.path
                if '\n' in path or '\r' in path:
                    measure([path])
                    continue
                cost = len(os.fsencode(path)) + 1
                if batch and batch_bytes + cost > 64 * 1024:
                    measure(sorted(batch))
                    batch = []
                    batch_bytes = 0
                batch.append(path)
                batch_bytes += cost
        if batch:
            measure(sorted(batch))
        remaining()
    except subprocess.TimeoutExpired:
        result['scan_timed_out'] = True
    except (OSError, ValueError) as exc:
        result['scan_error'] = str(exc) or type(exc).__name__
        if time.monotonic() >= deadline:
            result['scan_timed_out'] = True

    largest = sorted(sizes, key=lambda path: (-sizes[path], path))[:result['top_n']]
    result['top_dirs'] = []
    for path in largest:
        safe_path = path.encode('utf-8', errors='surrogateescape').decode('utf-8', errors='replace')
        result['top_dirs'].append(dict(name=os.path.basename(safe_path), path=safe_path, bytes=sizes[path],
                                       human=_disk_size(sizes[path])))


def check_disk_watch(entries=None):
    """Read dynamic usage once per configured path and scan only on an alert."""
    if entries is None:
        entries = config.policy().get('disk_watch') or []
    else:
        entries = config.validated_disk_watch(entries, [])
    results = []
    for entry in entries:
        result = dict(entry, status='unavailable', level='unavailable', top_dirs=[],
                      scan_timed_out=False, scan_error='')
        results.append(result)
        try:
            usage = shutil.disk_usage(entry['path'])
        except (OSError, ValueError) as exc:
            result['error'] = str(exc)
            continue
        if usage.total <= 0:
            continue
        pct = (usage.used / usage.total) * 100.0
        used = Decimal(usage.used) * 100
        total = Decimal(usage.total)
        if used >= Decimal(str(entry['critical_pct'])) * total:
            level = 'critical'
        elif used >= Decimal(str(entry['warn_pct'])) * total:
            level = 'warn'
        else:
            level = 'ok'
        result.update(status='ok', level=level, used_pct=pct, used_bytes=usage.used,
                      total_bytes=usage.total, free_bytes=usage.free)
        if level in ('warn', 'critical') and entry['scan_dir']:
            _scan_disk_dirs(result)
    return results


def _disk_label(value, limit=80):
    text = ''.join(c if c.isprintable() else repr(c)[1:-1] for c in value)
    if len(text) <= limit:
        return text
    return text[:limit // 2] + '…' + text[-(limit // 2 - 1):]


def _disk_details(alerts):
    """Yield optional fragments in priority order, with the alert each belongs to."""
    for i, result in enumerate(alerts):
        if result['scan_timed_out'] or result['scan_error']:
            yield i, '\n    ' + t('review.disk-scan-fallback', path=_disk_label(result['scan_dir']))
    for i, result in enumerate(alerts):
        for j, directory in enumerate(result['top_dirs']):
            item = f"{_disk_label(directory['name'], 40)} ({directory['human']})"
            if j == 0:
                yield i, '\n    ' + t('review.disk-top', path=_disk_label(result['scan_dir']), dirs=item)
            else:
                yield i, ', ' + item


def disk_summary(results, *, max_chars=520):
    """Budget the rendered section, including its heading and bullet prefixes."""
    alerts = sorted((r for r in results if r['level'] in ('critical', 'warn')),
                    key=lambda r: r['level'] != 'critical')
    if not alerts:
        return []
    remaining = max_chars - len(t('review.disk'))
    bullet = len('\n  - ')
    cleanup = ' ' + t('review.disk-cleanup') if alerts[0]['level'] == 'critical' else ''
    lines = []
    sizes = []
    for result in alerts:
        level = result['level']
        line = t(f'review.disk-{level}', path=_disk_label(result['path']), pct=result['used_pct'],
                 threshold=result[f'{level}_pct'])
        cost = bullet + len(line) + (0 if lines else len(cleanup))
        if cost > remaining:
            break
        lines.append(line)
        remaining -= cost
        sizes.append(f" ({_disk_size(result['used_bytes'])} / {_disk_size(result['total_bytes'])})")

    # Drop byte counts before dropping any alert. Reserve a link for omitted details.
    missing = len(alerts) - len(lines)
    extras = [] if missing else list(_disk_details(alerts))
    size_chars = sum(map(len, sizes))
    detail_chars = sum(len(text) for _, text in extras)
    if (missing or size_chars + detail_chars > remaining or any('…' in line for line in lines)
            or any('…' in text for _, text in extras)):
        while True:
            note = t('review.disk-more', n=missing) if missing else t('review.disk-details')
            if bullet + len(note) <= remaining:
                lines.append(note)
                remaining -= bullet + len(note)
                break
            if not lines:
                count = f'+{missing}'
                return [count] if bullet + len(count) <= remaining else []
            remaining += bullet + len(lines.pop())
            if not lines:
                remaining += len(cleanup)
            missing += 1

    if not missing and size_chars <= remaining:
        for i, size in enumerate(sizes):
            lines[i] += size
        remaining -= size_chars
    if missing < len(alerts):
        lines[0] += cleanup
    if missing:
        return lines
    for i, text in extras:
        if len(text) > remaining:
            break
        lines[i] += text
        remaining -= len(text)
    return lines


def review_text(r):
    parts = [t('daily.review')]
    if r.get('disk'):
        parts.append(t('review.disk') + ''.join(f'\n  - {line}' for line in r['disk']))
    keys = ['norms', 'global', 'domains', 'seats', 'inbox', 'friction', 'lookback']
    if r.get('disk') and r.get('friction'):
        # Keep both signals ahead of unbounded findings in the 1500-character inbox.
        keys.remove('friction')
        keys.insert(0, 'friction')
    for key in keys:
        rows = r.get(key) or []
        if key == 'domains' and not rows:
            continue
        heading = t(f'review.{key}', n=len(rows))
        rows = rows[:6] if key == 'friction' else rows[:15]
        if key == 'friction' and rows and r.get('disk'):
            # A single unbounded error key must not hide the other signal types.
            space = 1500 - len('\n'.join(parts + [heading])) - len('\n  - ') * len(rows)
            if sum(map(len, rows)) > space:
                width = max(1, space // len(rows))
                rows = [row if len(row) <= width else row[:width - 1] + '…' for row in rows]
        parts.append(heading + (''.join(f'\n  - {x}' for x in rows) if rows else ' ' + t('review.clean')))
    if r.get('promote'):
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
    from . import dispatch
    fp = _item_digest(item)
    guard_key = f'{iid}:{fp[:12]}'
    seen = (_read_daily_wakeup().get('inbox') or {}).get(iid)
    if isinstance(seen, dict) and seen.get('fp') == fp:
        if seen.get('action') in ('woken', 'already-woken'):
            return {'item_id': iid, 'action': 'deduped'}
        if seen.get('action') == 'queued':
            if guard_key in (dispatch._read_guard().get('woken_items') or {}):
                return {'item_id': iid, 'action': 'deduped'}
            if any(q.get('item_id') == iid and (not q.get('guard_key') or q['guard_key'] == guard_key)
                   for q in dispatch.queue_items('queued')):
                if start_watcher and dispatch.has_multi_window_upstream(iid, source_seat='system', env=env):
                    dispatch.ensure_watcher(env=env)
                return {'item_id': iid, 'action': 'deduped'}
    options = dict(source_seat='system', start_watcher=start_watcher, env=env, now=now, guard_key=guard_key)
    if item.get('kind') in ('unapproved', 'admit', 'admit-review'):
        res = dispatch.enqueue_upstream_debounced(iid, delay_seconds=5.0, reason='daily_debounce', **options)
    else:
        res = dispatch.wake_upstream(iid, auto_open=False, **options)
    if isinstance(res, dict) and res.get('action') in ('woken', 'queued', 'already-woken'):
        _record_daily_wakeup('inbox', iid, {
            'fp': fp,
            'kind': item.get('kind', ''),
            'seat': res.get('seat', ''),
            'action': res['action'],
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
    memory_verify = []
    r = review(memory_verify)
    disk_watch = check_disk_watch()
    if disk_watch:
        r['disk'] = disk_summary(disk_watch)
    rows += UNAPPROVED  # verify commands in memory wait for the same approval
    unapproved = [x for x in rows if x['state'] == 'unapproved']
    unapproved_id = ''
    if unapproved:
        commands = sorted((x['title'], x.get('cmd') or x['output']) for x in unapproved)
        fingerprint = hashlib.sha256(json.dumps(commands).encode()).hexdigest()
        command_digests = sorted(hashlib.sha256(json.dumps(command).encode()).hexdigest() for command in commands)
        opening = t('daily.unapproved') + '\n'
        actual_pending = todo.pending()
        shown = {(x.get('cmd') or x['output']).strip(' \t') for x in unapproved}
        pending_id = todo.list_id(actual_pending) if actual_pending and set(actual_pending) == shown else None
        # A shortened command is only a preview. Keep the confirmation with the complete list.
        preview = None
        if any(x.get('cmd') and 'output' in x and x['cmd'] != x['output'] for x in unapproved):
            preview = opening + todo.format_unapproved_summary(unapproved, pending_id=pending_id, preview=True)
        unapproved_id = govern.add(
            'unapproved', opening + todo.format_unapproved_summary(unapproved, pending_id=pending_id), preview=preview,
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
    result = {'checked': store.now(), 'read_from_unix': LOOKBACK.get('until'), 'run': time.time(),
              'todo': rows, 'memory_verify': memory_verify, 'selftest': fails, 'review': r,
              'disk_watch': disk_watch,
              'friction': FRICTION.get('data', {}), 'zero_hit_rules': FRICTION.get('zero_hit_rules', []),
              'digest_unix': last.get('digest_unix', 0)}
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
    indexes = [d / 'MEMORY.md' for d in memory.all_stores() + memory.domain_stores()]
    store.commit('daily', 'agent-kit', [store.path('governance')] + indexes)
    findings = sum(len(r[k]) for k in ('norms', 'global', 'domains', 'seats'))
    return t('daily.summary', todo=len([x for x in rows if x['state'] != 'open']), memory=findings, fails=len(fails))
