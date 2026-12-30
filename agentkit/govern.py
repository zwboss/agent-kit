"""The governance inbox, the error ledger, user grants and the weekly digest.

Code writes the inbox when something needs judgment; the governance seat works through it. Closing an item
requires naming what it left behind (a registered seat, a rule with tests, a norm or memory change, a
to-do, or a written reason), so nothing is closed by forgetting it.
"""
import json
import hashlib
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import config, redact, seats, store
from .i18n import t

INBOX = ('governance', 'inbox.json')
ERRORS = ('governance', 'errors.json')
AUTO_EXPIRED = 'reason:auto-expired'
EXPIRABLE_KINDS = ('error', 'unapproved')
BLOCKING = ('admit', 'selfcheck')
LEAVES = {
    'admit': ['seat', 'reason'], 'admit-review': ['seat', 'reason'],
    'proposal': ['memory', 'norm', 'skill', 'reason'],
    'error': ['memory', 'norm', 'reason'],
    'escalate': ['memory', 'norm', 'reason'],
    'daily-review': ['done'], 'selfcheck': ['memory', 'fix', 'retire', 'todo', 'reason'],
    'crossseat': ['todo', 'reason'], 'digest': ['relayed'], 'unapproved': ['reason', 'done'],
    'confirm': ['done'],
}
PROTECTED_KEYS = ('strict', 'strict_scope', 'governance_seat', 'permissions', 'inherit_dir_sessions', 'confirm_new_rules',
                  'features', 'ephemeral_env', 'ephemeral_paths', 'read_commands_extra', 'scope_extra', 'delete_extra',
                  'governance_files_extra', config.AUTO_APPROVE_READONLY_VERIFY, config.STRICT_READONLY_MEMORY_VERIFY)


# ------------------------------------------------------------ inbox

def inbox():
    d = store.read_json(store.path(*INBOX), {})
    d.setdefault('next', 1)
    d.setdefault('items', [])
    return d


def add(kind, text, seat='', project='', ref='', dedupe='', *, session='', target=None, origin=None,
        fingerprint='', command_digests=(), reply_to='', return_created=False, notify=True, preview=None):
    """Return the inbox ID, or (ID, appended) on request. Deferred callers can skip immediate notification."""
    reg = seats.registry()
    origin = seats.domain(seat, session, reg) if origin is None else origin
    requested = target or ('domain' if origin else 'global')
    if kind in REVIEW_KINDS or (not origin and target is None and kind == 'proposal' and text.startswith('[memory]')):
        route = 'review'
    elif kind in ('proposal', 'error', 'admit', 'crossseat', 'escalate', 'confirm') and requested == 'domain' and seats.lead_of(origin, reg):
        route = origin
    else:
        route = 'governance'
    # Approval lists must show every exact command and the confirmation at the end.
    stored_text = (preview or text) if kind == 'unapproved' and fingerprint else text[:1500]
    with store.update_json(store.path(*INBOX)) as d:
        if route == origin and origin and not seats.lead_of(origin):
            route = 'governance'  # the domain may have retired while this item was being queued
        d.setdefault('next', 1)
        d.setdefault('items', [])
        reopened_error = False
        if ref.startswith('E-'):
            errors = store.read_json(store.path(*ERRORS), {}).get('items', [])
            error = next((e for e in errors if e['id'] == ref), {})
            if kind == 'escalate' and error.get('landed_as') == AUTO_EXPIRED:
                with store.update_json(store.path(*ERRORS)) as ledger:
                    for entry in ledger.get('items', []):
                        if entry['id'] == ref and entry['status'] == 'closed' and entry.get('landed_as') == AUTO_EXPIRED:
                            entry['status'] = 'open'
                            entry.pop('landed_as', None)
                            entry.pop('closed', None)
                            reopened_error = True
                            break
            key = error.get('key', '')
            matching = [e for e in errors if key and e.get('key') == key]
            if repeated_error_is_global(key, origin, matching):
                route, requested = 'governance', 'global'
                escalate_errors(d, matching, key)
        if dedupe:
            for it in d['items']:
                if reopened_error and ref != it.get('ref'):
                    continue
                if it['status'] == 'open' and it.get('dedupe') == dedupe and it.get('origin_domain', '') == origin and (
                        not it.get('requested_scope') or it['requested_scope'] == requested):
                    only_removed = False
                    if kind == 'unapproved' and fingerprint:
                        if not it.get('fingerprint'):
                            continue
                        if it['fingerprint'] != fingerprint:
                            only_removed = not set(command_digests).difference(it.get('command_digests') or [])
                            if not only_removed:
                                it.update(created_unix=time.time(), created=store.now())
                        it['command_digests'] = command_digests
                        if preview:
                            it['full_text'] = text
                        else:
                            it.pop('full_text', None)
                    if fingerprint:
                        it['fingerprint'] = fingerprint
                    if not only_removed:
                        it['count'] = it.get('count', 1) + 1
                    it['text'] = stored_text
                    return (it['id'], False) if return_created else it['id']
        if kind == 'unapproved' and fingerprint:
            for it in reversed(d['items']):
                if it['kind'] != kind or it.get('dedupe') != dedupe:
                    continue
                if it['status'] == 'closed' and it.get('left') == AUTO_EXPIRED and it.get('fingerprint') == fingerprint:
                    return (it['id'], False) if return_created else it['id']
                break  # a change since the latest reminder is a new approval list
        iid = f"I-{d['next']:04d}"
        d['next'] += 1
        item = dict(id=iid, kind=kind, text=stored_text, seat=seat, project=project, ref=ref, dedupe=dedupe,
                    created=store.now(), created_unix=time.time(), status='open', blocking=kind in BLOCKING,
                    origin_domain=origin, requested_scope=requested, handler=route)
        if session:
            item['session'] = session
        if reply_to:
            item['reply_to'] = reply_to
        if fingerprint:
            item['fingerprint'] = fingerprint
            if kind == 'unapproved':
                item['command_digests'] = command_digests
                if preview:
                    item['full_text'] = text
        d['items'].append(item)
    store.commit(f'inbox: {iid} {kind}', 'agent-kit', [store.path(*INBOX), store.path(*ERRORS)])
    if notify and (kind in BLOCKING or kind == 'daily-review' and not seats.reviewer(reg)):
        receiver = (seats.reviewer(reg) if route == 'review' else seats.lead_of(route, reg)) or seats.governance_of(reg)
        if receiver:
            push(receiver, t('inbox.notify', id=iid, kind=kind, text=text[:200]))
        if kind in BLOCKING:
            def _wake_blocking():
                from . import dispatch
                dispatch.wake_upstream(iid, source_seat=seat, reply_to=reply_to, auto_open=False)
            store.audit(_wake_blocking)
    return (iid, True) if return_created else iid


def close_orphaned_admits(seat, *, who='governance'):
    """Auto-close open admit/admit-review inbox items left behind when `seat` is dropped."""
    path = store.path(*INBOX)
    if not seat or not path.exists():
        return []
    closed_ids = []
    now = time.time()
    with store.update_json(path) as d:
        for item in d.get('items', []):
            if item.get('status') != 'open' or item.get('kind') not in ('admit', 'admit-review'):
                continue
            if item.get('seat') == seat or item.get('ref') == seat:
                item.update(
                    status='closed',
                    left='reason:seat-dropped',
                    note=f'seat dropped: {seat}',
                    closed=store.now(),
                    closed_unix=now,
                    by=who or 'governance',
                )
                closed_ids.append(item['id'])
    if closed_ids:
        store.commit(f'inbox: auto-close dropped seat admit ({", ".join(closed_ids)})', who or 'governance', [path])
    return closed_ids


def reassign_retired_domains(domains):
    """Persist the governance route while retaining the item's original domain and requested scope."""
    path = store.path(*INBOX)
    if not domains or not path.exists():
        return []
    retired = set(domains)
    with store.locked(path):
        data = inbox()
        changed = False
        for item in data['items']:
            if item['status'] == 'open' and (item.get('handler') or item.get('origin_domain')) in retired:
                item['handler'] = 'governance'
                changed = True
        if changed:
            store.write_json(path, data)
    return [path] if changed else []


def open_items():
    return [it for it in inbox()['items'] if it['status'] == 'open']


def check_left(item, left, note, *, actor=None):
    """Is what the closer names as left behind real? Returns an error message or ''."""
    kind, _, ref = left.partition(':')
    allowed = LEAVES.get(item['kind'], ['reason'])
    if kind not in allowed:
        return t('inbox.bad-left', kind=item['kind'], allowed=', '.join(allowed))
    err = evidence_scope(actor, item, left)
    if err:
        return err
    created = item.get('created_unix', 0)
    if kind == 'seat':
        from . import seats
        return '' if ref in seats.registry()['seats'] else t('inbox.no-seat', ref=ref)
    if kind in ('norm', 'memory', 'skill', 'fix'):
        p = store.expand_path(ref)
        if not p.exists():
            return t('inbox.no-file', ref=ref)
        return '' if p.stat().st_mtime >= created - 5 else t('inbox.unchanged', ref=ref)
    if kind == 'todo':
        f, _, text = ref.partition('#')
        try:
            return '' if text and text in store.expand_path(f).read_text() else t('inbox.no-todo', ref=ref)
        except OSError:
            return t('inbox.no-todo', ref=ref)
    if len(note.strip()) < 10:
        return t('inbox.need-note')
    return ''


def close(iid, left, note='', who='governance', *, actor=None):
    with store.update_json(store.path(*INBOX)) as d:
        it = next((x for x in d.get('items', []) if x['id'] == iid), None)
        if not it or not allowed(actor, it, 'inbox_handle'):
            return t('inbox.no-item', id=iid)
        if it['status'] != 'open':
            return t('inbox.closed-already', id=iid)
        origin = it.get('origin_domain')
        if actor is not None and it['kind'] == 'confirm' and origin and seats.lead_of(origin):
            return t('confirm.use-command')
        err = check_left(it, left, note, actor=actor)
        if err:
            return err
        it.update(status='closed', left=left, note=note, closed=store.now(), by=who)
        if it.get('ref', '').startswith('E-'):
            land_error(it['ref'], left)
        done = dict(it)
    store.commit(f'inbox: close {iid} ({left})', who, [store.path(*INBOX), store.path(*ERRORS)])
    if done.get('seat') and done['kind'] in ('proposal', 'crossseat', 'error', 'escalate'):
        lead = seats.lead_domain(*actor) if actor else ''
        if not seats.is_governance(done['seat']) and (not lead or
                seats.authorize(*actor, 'tell', done['seat'])):
            closer = (actor[0] if actor and actor[0] else (seats.governance() if who == 'governance' else who)) or 'system'
            tell(done['seat'], t('seatbox.closed', id=iid, kind=done['kind'], left=left, note=note[:200]),
                 ref=iid, actor=actor if lead else None, sender=closer)
    return ''


def evidence_scope(actor, item, left):
    if actor is None or seats.authorize(*actor, 'govern'):
        return ''
    from . import memory, todo
    kind, _, ref = left.partition(':')
    domain = seats.lead_domain(*actor)
    if kind in ('reason', 'done', 'relayed'):
        return ''
    if kind == 'seat':
        if domain and seats.authorize(*actor, 'manage_child', ref) and ref == item.get('ref'):
            return ''
    elif kind in ('memory', 'norm', 'todo'):
        p = store.expand_path(ref.split('#', 1)[0]).resolve()
        if domain:
            if kind == 'norm' and p == memory.domain_norms_file(domain).resolve():
                return ''
            if kind == 'memory' and p.is_relative_to(memory.domain_dir(domain).resolve()):
                return ''
            if kind == 'todo':
                reg = seats.registry()
                lead_seat = seats.lead_of(domain, reg)
                for seat in reg['seats']:
                    if seat == lead_seat or seats.authorize(*actor, 'assign', seat, reg=reg):
                        target = todo.file_of(seat, create=False)
                        if p == target.resolve():
                            store.managed_path(target, target.parent)
                            return ''
        elif kind == 'memory' and p.parent in {d.resolve() for d in memory.all_stores()}:
            if p.is_file() and not memory.triggered(memory.parse(p)[0]):
                return ''
    return 'inbox evidence is outside the handler’s scope'


def escalate(iid, note, *, actor):
    if not note.strip():
        return 'escalation needs a reason'
    with store.update_json(store.path(*INBOX)) as d:
        it = next((x for x in d.get('items', []) if x['id'] == iid), None)
        if not it or not allowed(actor, it, 'inbox_escalate'):
            return t('inbox.no-item', id=iid)
        if it['status'] != 'open':
            return t('inbox.closed-already', id=iid)
        _escalate(it, note, actor[0])
    store.commit(f'inbox: escalate {iid}', actor[0], [store.path(*INBOX)])
    return ''


def _escalate(item, note, who):
    item.setdefault('history', []).append(dict(handler=item.get('handler'), note=note, by=who, at=store.now()))
    item['handler'] = 'governance'


def auto_expiry_note(item, reg, known_seats, ttl_days, now):
    seat = item.get('seat')
    if seat and (known_seats or reg.get('retired_domains')):
        canonical = seats.canonical_seat(seat, reg)
        if canonical not in known_seats and not (seats.strict() and not seats.strict_applies(canonical)):
            return f'source seat offline: {seat}'
    created = item.get('created_unix')
    if ttl_days > 0 and created and created < now - ttl_days * 86400:
        return f'auto-expired after {ttl_days} days without action'
    return ''


def prune_inbox(days=90, tier0_days=30, auto_expire_days=None):
    """Only errors and approval reminders can expire, including at tier 0."""
    now = time.time()
    cutoff = now - days * 86400
    stale = now - tier0_days * 86400
    ttl = auto_expire_days
    if ttl is None:
        budgets = config.policy().get('budgets', {})
        ttl = budgets.get('inbox_auto_expire_days', 7) if isinstance(budgets, dict) else 7
        if type(ttl) is not int or ttl < 0:
            ttl = 7
    elif type(ttl) is not int or ttl < 0:
        raise ValueError('auto_expire_days must be a non-negative integer')
    try:
        reg = seats.registry()
        known = (reg.get('seats', {}).keys() | reg.get('pending', {}).keys() |
                 seats.named_in_policy() | getattr(reg, 'invalid_imports', set()))
        tier_zero = not seats.strict() and not seats.governance_of(reg)
    except seats.RegistryError:
        reg = {}
        known = set()
        tier_zero = False
    expired_errors = set()
    previous_errors = set()
    with store.update_json(store.path(*INBOX)) as d:
        kept = []
        for item in d.get('items', []):
            created = item.get('created_unix') or 0
            if item['status'] == 'open' and item['kind'] in EXPIRABLE_KINDS:
                note = auto_expiry_note(item, reg, known, ttl, now)
                if note:
                    item.update(status='closed', left=AUTO_EXPIRED, note=note, closed=store.now(),
                                closed_unix=now, by='agent-kit')
                    if item['kind'] == 'error' and item.get('ref', '').startswith('E-'):
                        expired_errors.add(item['ref'])
                elif tier_zero and created < stale:
                    item.update(status='closed', left='reason:expired', note='tier 0: nobody governs', closed=store.now())
            elif item.get('left') == AUTO_EXPIRED and item['kind'] == 'error' and item.get('ref', '').startswith('E-'):
                previous_errors.add(item['ref'])
            if item['status'] == 'open' or item.get('closed_unix', created) > cutoff:
                kept.append(item)
        d['items'] = kept
        open_refs = {item.get('ref') for item in kept if item['status'] == 'open'}
        expired_errors -= open_refs
        previous_errors -= open_refs
    if previous_errors:
        # A later prune can finish a ledger update interrupted after the inbox write.
        for error in store.read_json(store.path(*ERRORS), {}).get('items', []):
            if error['id'] in previous_errors and error['status'] == 'open':
                expired_errors.add(error['id'])
    if expired_errors:
        with store.locked(store.path(*INBOX)):
            open_refs = {item.get('ref') for item in open_items()}
            for eid in expired_errors - open_refs:
                land_error(eid, AUTO_EXPIRED)


def notify(text):
    """Push a line to the governance seat when the user's environment can (policy notify_command). Work
    seats are never pushed to: their messages wait quietly for their next turn."""
    from . import seats
    g = seats.governance()
    if g:
        push(g, text)


# ------------------------------------------------------------ messages between governance and a seat

def seatbox(seat):
    from .memory import seat_home
    home = seat_home(seat)
    return store.managed_path(home / 'inbox.json', home)


REVIEW_KINDS = ('daily-review', 'digest')  # the journal seat's, when one is registered


def handler(item, reg=None):
    route = item.get('handler') or ('review' if for_review(item) else 'governance')
    if route not in ('review', 'governance') and not seats.lead_of(route, reg):
        return 'governance'
    return route


def allowed(actor, item, action='inbox_read', reg=None):
    reg = seats.registry() if reg is None else reg
    return seats.authorize_actor(actor, action, dict(item, handler=handler(item, reg)), reg=reg)


def items_for(seat, session_id):
    reg = seats.registry()
    # Older internal callers passed a governance flag. It is never used as authority.
    sid = session_id if isinstance(session_id, str) else None if session_id else ''
    return [it for it in open_items() if allowed((seat, sid), it, 'inbox_queue', reg)]


def for_review(item):
    """The daily review, the digest, and what windows propose for memory: the journal seat's work."""
    return item['kind'] in REVIEW_KINDS or (item['kind'] == 'proposal' and item.get('text', '').startswith('[memory]'))


NOTICE_SEQ = 'notice-seq.json'
NOTICE_HISTORY = 'notice-history.json'


def _next_notice_id(seatbox_next=1):
    """Allocate a globally monotonic N-xxxx notice ID across all seats (backward-compatible)."""
    seq_path = store.state(NOTICE_SEQ)
    with store.update_json(seq_path, within=store.state()) as seq:
        cur = int(seq.get('next') or 0)
        if cur <= 0:
            floor = max(1, int(seatbox_next or 1))
            seats_root = store.path('seats')
            if seats_root.is_dir():
                for box_file in seats_root.glob('*/inbox.json'):
                    try:
                        b = store.read_json(box_file, {})
                        floor = max(floor, int(b.get('next') or 1))
                    except (OSError, ValueError, TypeError):
                        pass
            cur = floor
        else:
            cur = max(cur, int(seatbox_next or 1))
        mid = f'N-{cur:04d}'
        seq['next'] = cur + 1
        return mid, cur + 1


def _record_delivered_history(seat, notices):
    if not notices:
        return
    now = time.time()
    cutoff = now - 7 * 86400
    hist_path = store.state(NOTICE_HISTORY)
    try:
        with store.update_json(hist_path, within=store.state()) as h:
            items = [x for x in (h.get('items') or []) if isinstance(x, dict) and float(x.get('delivered_unix') or 0) >= cutoff]
            for m in notices:
                items.append({
                    'id': m.get('id', ''),
                    'kind': m.get('kind', 'notice'),
                    'from': m.get('from', ''),
                    'to': seat,
                    'text': str(m.get('text', ''))[:240],
                    'ref': m.get('ref', ''),
                    'created': m.get('created', ''),
                    'created_unix': float(m.get('created_unix') or now),
                    'delivered_at': store.now(),
                    'delivered_unix': now,
                })
            h['items'] = items[-200:]
    except OSError:
        pass


def recent_delivered_notices(window_seconds=86400, *, now=None):
    """Return delivered notices recorded within the last `window_seconds` (newest last)."""
    now = time.time() if now is None else float(now)
    cutoff = now - window_seconds
    data = store.read_json(store.state(NOTICE_HISTORY), {})
    out = []
    for it in (data.get('items') or []):
        if isinstance(it, dict) and float(it.get('delivered_unix') or it.get('created_unix') or 0) >= cutoff:
            out.append(dict(it))
    return out


def tell(seat, text, ref='', *, actor=None, kind='notice', sender=None):
    """A line for a seat, shown in its context at its next message (never typed into its window)."""
    from . import activity
    reg = seats.registry()
    seats._require(actor, 'tell', seat, reg=reg)
    global_notice = actor is None or seats.authorize_actor(actor, 'hierarchy', reg=reg) or not seats.governance_of(reg)
    bound = reg['seats'].get(seat, {}).get('lead_sessions', [])
    domain_id, epoch = seats.membership(seat, next(iter(bound), ''), reg)
    if isinstance(actor, (tuple, list)) and actor and actor[0]:
        sender_id = actor[0]
    elif sender is not None:
        sender_id = sender
    else:
        sender_id = 'system'
    p = seatbox(seat)
    with store.update_json(p, within=p.parent) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        mid, next_seq = _next_notice_id(d['next'])
        d['next'] = max(int(d['next']), next_seq)
        d['items'].append(dict(id=mid, kind=kind, text=text[:1500], ref=ref, created=store.now(),
                               created_unix=time.time(), delivered=False, global_notice=global_notice,
                               domain=domain_id, domain_epoch=epoch, **{'from': sender_id}))
    activity.log(seat, 'dispatch' if kind == 'dispatch' else 'notice', text[:300], membership=(domain_id, epoch))
    return mid


def notice_valid(it, reg, seat):
    """A domain notice expires when the recipient's membership changes."""
    if it.get('global_notice') or ('domain' not in it and not seats.has_domains(reg)):
        return True
    bound = reg['seats'].get(seat, {}).get('lead_sessions', [])
    current = seats.membership(seat, next(iter(bound), ''), reg)
    return (it.get('domain'), it.get('domain_epoch')) == current


def deliver(seat, limit=2000, *, format_messages=None, session_id=''):
    """Undelivered notices for a seat, as many as fit in `limit` characters; only those are marked delivered."""
    out, used = [], 0
    p = seatbox(seat)
    if not p.exists():
        return out
    reg = seats.registry()
    if session_id and not (seats.session_registered(reg, seat, session_id) or
                           (seat.startswith('name:') and seats._is_governance(reg, seat, session_id))):
        return []
    with store.update_json(p, within=p.parent) as d:
        membership = seats.membership(seat, session_id, reg)
        d['items'] = [it for it in d.get('items', []) if notice_valid(it, reg, seat)]
        for it in d.get('items', []):
            if it.get('delivered') or (not it.get('global_notice') and 'domain' in it and
                                       (it['domain'], it.get('domain_epoch')) != membership):
                continue
            if format_messages and len(format_messages(out + [it])) > limit:
                break
            if out and used + len(it['text']) > limit:
                break
            it['delivered'] = True
            used += len(it['text'])
            out.append(dict(it))
        waiting = [x for x in d.get('items', []) if not x.get('delivered')]
        d['items'] = waiting  # what was given is dropped; nothing waiting is ever cut
    if out:
        _record_delivered_history(seat, out)
    return out



def push(seat, text, *, background=False):
    """Push to a running seat through the user's notify_command, when there is one."""
    cmd = config.policy().get('notify_command') or ''
    if not cmd or not seat.startswith('name:'):
        return
    cmd = cmd.replace('{seat}', shlex.quote(seat[5:])).replace('{text}', shlex.quote(text[:300]))
    try:
        if background:
            subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        else:
            subprocess.run(cmd, shell=True, timeout=15, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


# ------------------------------------------------------------ errors

def record_error(source, seat, project, said='', context='', key='', *, session=''):
    """A mistake signal. Returns the error id. Repeats of a landed mistake open an escalation."""
    said, context = redact.clean(said, 600), redact.clean(context, 800)  # errors.json is kept in git
    origin = seats.domain(seat, session)
    with store.update_json(store.path(*ERRORS)) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        if key:
            for it in d['items']:
                if it.get('key') == key and it.get('seat') == seat and it.get('domain', '') == origin and (
                        it['at'][:10] == store.today() and it['status'] == 'open'):
                    it['count'] = it.get('count', 1) + 1
                    return it['id']
        elif source == 'correction' and session and said:
            for it in d['items']:
                if (it.get('status') == 'open' and it.get('source') == source and it.get('seat') == seat
                        and it.get('domain', '') == origin and it.get('session') == session and it.get('said') == said):
                    it['count'] = it.get('count', 1) + 1
                    return it['id']
        eid = f"E-{d['next']:04d}"
        d['next'] += 1
        landed = [it for it in d['items'] if key and it.get('key') == key and it['status'] == 'landed']
        d['items'].append(dict(id=eid, source=source, seat=seat, project=project, session=session, key=key, said=said,
                               context=context, at=store.now(), status='open', count=1, domain=origin))
    if landed:
        add('escalate', t('error.escalate', key=key, n=len(landed) + 1, layer=landed[-1].get('landed_as', '')),
            seat, project, ref=eid, dedupe=f'escalate:{key}', origin=origin)
    elif source in config.policy()['inbox_error_sources']:
        add('error', t('error.new', source=source, said=said[:300] or context[:300]), seat, project, ref=eid,
            dedupe=f'error:{source}:{key}:{seat}' if key else '', origin=origin)
    return eid


def land_error(eid, left, note='', who=''):
    with store.update_json(store.path(*ERRORS)) as d:
        for it in d.get('items', []):
            if it['id'] == eid:
                if left == AUTO_EXPIRED and it['status'] != 'open':
                    return
                it['closed'] = store.now()
                kind, _, ref = left.partition(':')
                it['status'] = 'closed' if kind == 'reason' else 'landed'
                it['landed_as'] = left
                if note:
                    it['note'] = note
                if who:
                    it['by'] = who
                if kind == 'memory' and not it.get('key'):
                    it['key'] = Path(ref).stem


def close_error(eid, left, note='', who='governance', *, actor=None):
    """Formally close or land an open error ledger entry (errors.json) with permission and evidence checks."""
    if not eid:
        return t('inbox.no-item', id=eid or '')
    items = store.read_json(store.path(*ERRORS), {}).get('items', [])
    it = next((x for x in items if x.get('id') == eid), None)
    if not it or not error_visible(actor, eid, 'inbox_handle'):
        return t('inbox.no-item', id=eid)
    if it.get('status') != 'open':
        return t('inbox.closed-already', id=eid)
    kind, _, ref = (left or '').partition(':')
    allowed_kinds = LEAVES.get('error', ['memory', 'norm', 'reason'])
    if kind not in allowed_kinds:
        return t('inbox.bad-left', kind='error', allowed=', '.join(allowed_kinds))
    err = evidence_scope(actor, {'kind': 'error', 'ref': eid, 'seat': it.get('seat', '')}, left)
    if err:
        return err
    if kind in ('memory', 'norm'):
        p = store.expand_path(ref)
        if not ref or not p.exists():
            return t('inbox.no-file', ref=ref)
        note_text = (note or '').strip()
    else:
        note_text = (note or '').strip() or ref.strip()
        if len(note_text) < 10:
            return t('inbox.need-note')
    land_error(eid, left, note=note_text, who=who or 'governance')
    store.commit(f'error: close {eid} ({left})', who or 'governance', [store.path(*ERRORS)])
    return ''


def repeated_error_is_global(key, origin, matching):
    from . import memory
    rule = False
    if key and Path(key).name == key:
        note = memory.global_dir() / (key + '.md')
        rule = key.startswith(('AK-', 'PK-')) or store.path('rules', key + '.py').is_file() or (
            note.is_file() and memory.triggered(memory.parse(note)[0]))
    return bool(key and (rule or len({origin, *(x.get('domain', '') for x in matching)} - {''}) > 1))


def escalate_errors(inbox_data, matching, key):
    refs = {r['id'] for r in matching}
    for item in inbox_data.get('items', []):
        if item['status'] == 'open' and item.get('ref') in refs and item.get('handler') != 'governance':
            _escalate(item, f'global or cross-domain error: {key}', 'agent-kit')


def route_repeated_error(key, origin, matching):
    global_scope = repeated_error_is_global(key, origin, matching)
    if global_scope and matching:
        with store.update_json(store.path(*INBOX)) as d:
            escalate_errors(d, matching, key)
    return global_scope


def error_visible(actor, eid, action='inbox_read'):
    reg = seats.registry()
    items = [it for it in inbox()['items'] if it.get('ref') == eid]
    if not items:
        return seats.authorize_actor(actor, 'govern', reg=reg)
    return any(allowed(actor, it, action, reg) for it in items)


def classify(eid, key, *, actor=None):
    """Give a mistake its kind (normally the id of the rule that covers it). Returns repeat count."""
    with store.update_json(store.path(*ERRORS)) as d:
        items = d.get('items', [])
        it = next((x for x in items if x['id'] == eid), None)
        if not it or not error_visible(actor, eid, 'inbox_handle'):
            return -1
        it['key'] = key
        matching = [x for x in items if x is not it and x.get('key') == key]
        repeats = [x for x in matching if x['status'] == 'landed']
    origin = it.get('domain', '')
    global_repeat = route_repeated_error(key, origin, matching + [it])
    if repeats:
        add('escalate', t('error.escalate', key=key, n=len(repeats) + 1, layer=repeats[-1].get('landed_as', '')),
            it['seat'], it['project'], ref=eid, dedupe=f'escalate:{key}', origin=origin,
            target='global' if global_repeat else None)
    return sum(error_visible(actor, x['id']) for x in repeats) if actor and seats.lead_domain(*actor) else len(repeats)


def prune_errors():
    days = config.budget('errors_days') or 90
    cutoff = time.strftime('%Y-%m-%d', time.localtime(time.time() - days * 86400))
    with store.update_json(store.path(*ERRORS)) as d:
        d['items'] = [x for x in d.get('items', []) if x['status'] == 'open' or x.get('closed', x['at'])[:10] >= cutoff]


# ------------------------------------------------------------ the user's own words unlock a protected change
#
# This is a guard against slips, not authentication: an agent that wants to can still copy the user's words.
# It makes the agent quote the user, from a message (or an answer to the harness's question tool) of the
# same session within the last 30 minutes, and the quote must say the thing it unlocks.

ACTION_WORDS = {
    'pause': r'暂停|关掉|关闭|停用|先停|\b(?:pause|off|disable|stop)\b',
    'resume': r'恢复|打开|开启|重新启用|\b(?:resume|on|enable)\b',
    'approve': r'批准|同意|允许|可以|通过|没问题|\b(?:approve|allow|yes|ok|okay|go ahead)\b',
    'confirm': r'确认|同意|可以|就这样|生效|(?<![\w:-])(?:confirm|yes|ok|okay|agreed)(?![\w-])',
    'reject': r'拒绝|驳回|否决|删除|(?<![\w:-])(?:reject|decline|discard|remove|delete)(?![\w-])',
    'governance': r'总控|治理|\bgovern',
    'clear-governance': (r'退回单窗口|取消总控|降回[一1]级|降级为[一1]级|单窗口|'
                         r'\b(?:single[ -]window|clear governance|tier 0|downgrade)\b'),
    'grant': r'同意|可以|允许|批准|改|\b(?:yes|ok|allow|approve|change)\b',
}
MIN_QUOTE = 6


NEGATION = (r'不要|别|不用|不需要|先不|暂不|不想|不能|不确认|不同意|不批准|不拒绝|不取消|不降级|不降回|不退回'
            r'|(?<![\w-])(?:don[’\']?t|can[’\']t|cannot|do not|not|never|no need)(?![\w-])')
APPROVAL_ACTIONS = {'confirm', 'reject', 'governance', 'clear-governance', 'approve'}
QUESTION = re.compile(r'[?？]|(?:要不要|是否|可以吗|能否|能不能)|'
                      r'(?:吗|么|呢)[。.]?\s*$|'
                      r'^\s*["\'“‘]*(?:(?:should|can|could|shall|would|may|will|do|did|are|is)\s+(?:we|i|you|it)\b)',
                      re.I)


def user_said(quote, seat=None, minutes=30, action=None, session=None, *, transcript=None):
    """True when `quote` is the user's own words: at least MIN_QUOTE characters, found in a user message or
    question answer of `session` (when known) or of `seat`'s sessions from the last `minutes`, and, with
    `action`, saying that action without negating it ("don't pause" is no consent to pause).
    First-time governance supplies the native record as a (harness, path) pair."""
    return bool(quote_source(quote, seat, minutes, action, session, transcript=transcript))


def quote_source(quote, seat=None, minutes=30, action=None, session=None, *, transcript=None):
    """Identify the recent user message that supplied the quote."""
    quote = (quote or '').strip().strip('"\'“”')
    # “单窗口” is also a complete answer when selecting a level.
    if len(quote) < (3 if action == 'clear-governance' else MIN_QUOTE):
        return None
    if action and not re.search(ACTION_WORDS[action], quote, re.I):
        return None
    now = time.time()
    fresh = now - minutes * 60
    d = store.state('sessions')
    matches = []
    if transcript is not None:
        from . import transcripts
        harness, path = transcript
        matches.extend((stamp, session, text) for stamp, text in transcripts.bootstrap_prompts(harness, path, session)
                       if fresh < stamp <= now and quote in text)
    for f in d.glob('*.json') if transcript is None and d.exists() else []:
        s = store.read_json(f, {})
        if session is not None and s.get('sid') != session:
            continue
        if seat is not None and s.get('seat') != seat:
            continue
        said = [*s.get('prompts', []), *s.get('answers', [])]
        said = [x for x in said if x.get('full') or len(x['text']) != 2000]  # old entries at the cutoff may be truncated
        prompt, stamp = s.get('prompt', ''), s.get('turn_start', 0)
        if stamp > fresh and not any(x.get('t', 0) >= stamp and x['text'] == prompt for x in s.get('prompts', [])):
            said.append({'t': stamp, 'text': prompt})
        matches.extend((x['t'], s.get('sid', ''), x['text']) for x in said if x.get('t', 0) > fresh and quote in x['text'])
    if not matches:
        return None
    stamp, sid, text = max(matches)
    if (action and re.search(NEGATION, text, re.I)) or (action in APPROVAL_ACTIONS and QUESTION.search(text)):
        return None
    if action == 'clear-governance' and re.search(
            r'降(?:回|级为)[二三23]级|\bdowngrade\s+to\s+(?:(?:level|tier)\s+)?(?:two|three|[23])\b', text, re.I):
        return None
    token = hashlib.sha256(json.dumps([stamp, text], ensure_ascii=False).encode()).hexdigest()
    return sid, token, text


CLAUSE = re.compile(r'[,;!?，；。！？\n]|\.(?=\s|$)|(?<![\w-])(?:and|but|keep)(?![\w-])|但|并\s*保留', re.I)


def rule_action_named(text, action, *names):
    """Require the action and the exact rule ID or filename stem in the same clause."""
    target = re.compile(r'(?<![\w:-])(?:' + '|'.join(map(re.escape, names)) + r')(?![\w-])', re.I)
    for clause in CLAUSE.split(text):
        remainder, count = target.subn(' ', clause)
        if count and re.search(ACTION_WORDS[action], remainder, re.I):
            return True
    return False


def consume_rule_quote(source, domain, name, digest, action):
    """Bind a user message to one operation on this rule, even after its content changes."""
    sid, token, _ = source
    key = json.dumps([sid, domain, name, token], ensure_ascii=False)
    with store.update_json(store.state('quotes-used.json')) as used:
        approvals = used.setdefault('rule_approvals', {})
        now = time.time()
        for old in list(approvals):
            if approvals[old]['used_at'] < now - 1800:
                del approvals[old]
        if key in approvals:
            return False
        approvals[key] = {'digest': digest, 'action': action, 'used_at': now}
    return True


def grant(quote, seat):
    """A protected policy change (strict, governance seat, permissions) for the next 30 minutes."""
    from . import seats
    if not seats.is_governance(seat) and seats.tier() >= 1:
        return t('cli.need-governance')
    if not user_said(quote, seat, action='grant'):
        return t('grant.not-found')
    store.write_json(store.state('grant.json'), {'until': time.time() + 1800, 'quote': quote})
    return ''


def granted():
    g = store.read_json(store.state('grant.json'), {})
    return g.get('until', 0) > time.time()


# ------------------------------------------------------------ new rules wait for the user (policy confirm_new_rules)

CONFIRMED = ('governance', 'confirmed.json')


def confirmed(name, digest):
    return store.read_json(store.path(*CONFIRMED), {}).get(name) == digest


def confirm(name, digest, quote):
    with store.update_json(store.path(*CONFIRMED)) as d:
        d[name] = digest
    for it in open_items():
        if it['kind'] == 'confirm' and it.get('ref') == name:
            close(it['id'], 'done', f'confirmed by the user: {quote[:100]}')
    store.commit(f'rules: {name} confirmed', 'user', [store.path(*CONFIRMED)])


def confirm_needed(path):
    """After a rule was written: with policy "confirm_new_rules" it runs as a trial until the user
    confirms this exact version (`agent-kit memory confirm <name> --quote "<the user's words>"`)."""
    from . import memory, rules
    p = Path(path)
    domain = memory.rule_domain(p)
    try:
        spec = memory.read_rule(p) if p.is_file() else None
    except (OSError, ValueError, TypeError, AttributeError):
        spec = None
    digest = rules.content_digest(spec) if spec else ''
    if domain:
        key = memory.rule_key(p.stem, domain)
        saved = store.read_json(store.path(*CONFIRMED), {}).get(key)
        if saved and saved != digest:
            with store.update_json(store.path(*CONFIRMED)) as d:
                if d.get(key) == saved:
                    d.pop(key)
            store.commit(f'rules: {key} changed', 'agent-kit', [store.path(*CONFIRMED)])
    if not spec or not config.policy().get('confirm_new_rules') or spec['action'] not in ('block', 'remind'):
        return []
    key = spec['id']
    overrides = config.policy().get('rule_overrides') or {}
    if confirmed(key, digest) or (overrides.get(key) or {}).get('action') == 'off':
        return []
    add('confirm', t('confirm.new', name=key), ref=key, dedupe=f"confirm:{key}", origin=domain)
    return [t('confirm.held', name=key)]


def protected_part(pol):
    out = {k: pol[k] for k in PROTECTED_KEYS if k in pol}
    overrides = pol.get('rule_overrides')
    out['builtin_overrides'] = {k: v for k, v in overrides.items() if k.startswith('AK-')} if isinstance(overrides, dict) else {}
    return out


def guard_policy_write(path, before=None):
    """After policy.json was written: protected parts may change only under a fresh user grant; otherwise
    they are put back from what the file held before this write (else the last committed version). Also
    validates seat registry integrity against the new policy and rolls back on RegistryError so a bad
    policy edit cannot lock out all windows. Returns feedback lines; a file that does not parse is
    reported and left for the writer to fix."""
    p = Path(path)
    if p.resolve() != store.path('policy.json').resolve():
        return []
    try:
        new = config.decode_policy(p.read_text())
    except (OSError, ValueError) as exc:
        return [t('policy.bad-json', err=str(exc))]
    try:
        old = config.decode_policy(before) if before is not None else config.committed_policy()
    except ValueError:
        old = config.committed_policy()
    msgs = []
    # JSON distinguishes booleans from numbers even when Python considers them equal.
    changed = json.dumps(protected_part(new), sort_keys=True) != json.dumps(protected_part(old), sort_keys=True)
    if changed and not granted():
        for k in PROTECTED_KEYS:
            if k in old:
                new[k] = old[k]
            else:
                new.pop(k, None)
        overrides = new.get('rule_overrides')
        ov = {k: v for k, v in overrides.items() if not k.startswith('AK-')} if isinstance(overrides, dict) else {}
        ov.update(protected_part(old)['builtin_overrides'])
        if ov:
            new['rule_overrides'] = ov
        else:
            new.pop('rule_overrides', None)
        store.write_json(p, new)
        msgs.append(t('policy.protected'))
    config._cache.clear()
    from . import seats
    try:
        seats.registry(cache_import=False)
    except seats.RegistryError as exc:
        if before is not None:
            store.write_text(p, before)
        else:
            store.write_json(p, old)
        config._cache.clear()
        return msgs + [t('policy.registry-invalid', err=str(exc))]
    return msgs + policy_problems(new)


def policy_problems(pol):
    """policy.json holds settings only; rules live in global memory."""
    return [t('policy.rules-moved')] if pol.get('rules') else []


# ------------------------------------------------------------ rule hit stats & weekly digest

def rule_hits(days=90):
    from collections import Counter
    since = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - days * 86400))
    hits = Counter()
    bl = store.path('governance', 'blocks.jsonl')
    if bl.exists():
        for line in bl.read_text(errors='replace').splitlines():
            try:
                b = json.loads(line)
            except ValueError:
                continue
            if b.get('t', '') >= since and b.get('rule'):
                hits[b['rule']] += 1
    for month, counts in store.read_json(store.path('governance', 'blocks-summary.json'), {}).items():
        if month >= since[:7] and isinstance(counts, dict):
            hits.update(counts)
    return hits


def _off_rule_ids(catalog=None):
    from . import rules
    if catalog is None:
        catalog = rules.all_rules(domains=rules.active_domains())
    off = {r.id for r in catalog if r.action == 'off'}
    overrides = config.policy().get('rule_overrides') or {}
    if isinstance(overrides, dict):
        for rid, ov in overrides.items():
            if isinstance(ov, dict) and ov.get('action') == 'off':
                off.add(rid)
    return off


def _rule_timestamp(r):
    """Best-effort creation/mtime timestamp of a rule's backing file, or None if unavailable."""
    fpath = getattr(r, 'file', '')
    if not fpath:
        return None
    try:
        st = Path(fpath).stat()
    except OSError:
        return None
    ts = st.st_mtime
    birth = getattr(st, 'st_birthtime', 0) or 0
    if birth > 0 and birth < ts:
        ts = birth
    return ts


def zero_hit_rules(days=90, *, catalog=None, hits=None, now=None):
    """Enabled non-builtin rules (global/local/pack/script/domain) older than `days` with zero hits."""
    from . import rules
    if catalog is None:
        catalog = rules.all_rules(domains=rules.active_domains())
    if hits is None:
        hits = rule_hits(days=days)
    now = time.time() if now is None else float(now)
    min_age = max(0.0, float(days)) * 86400
    out = []
    seen = set()
    for r in catalog:
        if r.source == 'builtin' or r.action == 'off':
            continue
        if getattr(r, 'unconfirmed', False) or hasattr(r, 'broken'):
            continue
        if r.id in seen:
            continue
        seen.add(r.id)
        created_ts = _rule_timestamp(r)
        if created_ts is not None and (now - created_ts) < min_age:
            continue
        if hits.get(r.id, 0) == 0:
            out.append({'id': r.id, 'source': r.source, 'action': r.action})
    return out


def digest():
    from . import journal, rules, seats, todo
    since = time.time() - 7 * 86400
    since_s = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(since))
    errs = [x for x in store.read_json(store.path(*ERRORS), {}).get('items', []) if x['at'] >= since_s]
    items = [x for x in inbox()['items'] if x.get('created_unix', 0) >= since]
    catalog = rules.all_rules(domains=rules.active_domains())
    off_rules = _off_rule_ids(catalog)
    blocks = {}
    reminds = {}
    bl = store.path('governance', 'blocks.jsonl')
    if bl.exists():
        for line in bl.read_text(errors='replace').splitlines():
            try:
                b = json.loads(line)
            except ValueError:
                continue
            rule = b.get('rule', '')
            if not rule or b.get('t', '') < since_s or rule in off_rules:
                continue
            action = b.get('action') or 'block'
            if action == 'block':
                blocks[rule] = blocks.get(rule, 0) + 1
            elif action == 'remind':
                reminds[rule] = reminds.get(rule, 0) + 1
    unused = zero_hit_rules(days=90, catalog=catalog)
    landed = [x for x in items if x['status'] == 'closed' and x.get('left', '').split(':')[0] in ('rule', 'norm', 'memory')]
    waiting = [(todo.seat_of_file(f), it) for f in todo.all_files() for it in todo.parse(f) if it.get('waiting')]
    lines = [t('digest.title', date=store.today()),
             t('digest.errors', n=len(errs), landed=sum(1 for x in errs if x['status'] == 'landed')),
             t('digest.landed', n=len(landed)) + ''.join(f"\n  - {x['id']} {x['kind']} → {x['left']}" for x in landed[:15]),
             t('digest.escalations', n=sum(1 for x in items if x['kind'] == 'escalate')),
             t('digest.blocks') + ''.join(f'\n  - {k}: {v}' for k, v in sorted(blocks.items(), key=lambda kv: (-kv[1], kv[0]))[:15]),
             t('digest.reminds') + ''.join(f'\n  - {k}: {v}' for k, v in sorted(reminds.items(), key=lambda kv: (-kv[1], kv[0]))[:15]),
             t('digest.zero-hits', n=len(unused)) + ''.join(
                 f"\n  - {x['id']} ({x['source']}, {x['action']})" for x in unused[:15]),
             t('digest.open', n=len(open_items())),
             t('digest.waiting', n=len(waiting)) + ''.join(f"\n  - {seats.label(seat) if seat else '-'}: {it['title'][:100]}"
                                                          for seat, it in waiting[:15]),
             t('digest.work') + ''.join(f'\n  - {x}' for x in journal.week(since))]
    text = '\n'.join(lines)
    f = store.path('governance', 'digests', f'{store.today()}.md')
    store.write_text(f, text + '\n')
    add('digest', text, dedupe=f'digest:{store.today()}')
    store.commit('digest', 'agent-kit', [f])
    return text


def rotate_blocks():
    """Keep this month's block lines; older months become counts per rule in blocks-summary.json."""
    bl = store.path('governance', 'blocks.jsonl')
    if not bl.exists():
        return
    month = time.strftime('%Y-%m')
    keep, summary = [], store.read_json(store.path('governance', 'blocks-summary.json'), {})
    with store.locked(bl):
        for line in bl.read_text().splitlines():
            try:
                b = json.loads(line)
            except ValueError:
                continue
            if b.get('t', '')[:7] == month:
                keep.append(line)
            else:
                m = summary.setdefault(b.get('t', '')[:7], {})
                m[b['rule']] = m.get(b['rule'], 0) + 1
        store.write_text(bl, '\n'.join(keep) + ('\n' if keep else ''))
    store.write_json(store.path('governance', 'blocks-summary.json'), summary)
