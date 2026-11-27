"""The governance inbox, the error ledger, user grants and the weekly digest.

Code writes the inbox when something needs judgment; the governance seat works through it. Closing an item
requires naming what it left behind (a registered seat, a rule with tests, a norm or memory change, a
to-do, or a written reason), so nothing is closed by forgetting it.
"""
import json
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import config, store
from .i18n import t

INBOX = ('governance', 'inbox.json')
ERRORS = ('governance', 'errors.json')
BLOCKING = ('admit', 'selfcheck')
LEAVES = {
    'admit': ['seat'], 'admit-review': ['seat'],
    'proposal': ['memory', 'norm', 'skill', 'reason'],
    'error': ['memory', 'norm', 'reason'],
    'escalate': ['memory', 'norm', 'reason'],
    'daily-review': ['done'], 'selfcheck': ['memory', 'fix', 'retire', 'todo', 'reason'],
    'misblock': ['memory', 'reason'], 'crossseat': ['todo'], 'digest': ['relayed'], 'unapproved': ['reason', 'done'],
    'confirm': ['done'], 'reply': ['done', 'memory', 'norm', 'reason'],
}
PROTECTED_KEYS = ('strict', 'governance_seat', 'permissions', 'inherit_dir_sessions')


# ------------------------------------------------------------ inbox

def inbox():
    d = store.read_json(store.path(*INBOX), {})
    d.setdefault('next', 1)
    d.setdefault('items', [])
    return d


def add(kind, text, seat='', project='', ref='', dedupe=''):
    """New inbox item; with `dedupe`, an open item with the same key is reused instead."""
    with store.update_json(store.path(*INBOX)) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        if dedupe:
            for it in d['items']:
                if it['status'] == 'open' and it.get('dedupe') == dedupe:
                    it['count'] = it.get('count', 1) + 1
                    it['text'] = text[:1500]
                    return it['id']
        iid = f"I-{d['next']:04d}"
        d['next'] += 1
        d['items'].append(dict(id=iid, kind=kind, text=text[:1500], seat=seat, project=project, ref=ref, dedupe=dedupe,
                               created=store.now(), created_unix=time.time(), status='open', blocking=kind in BLOCKING))
    store.commit(f'inbox: {iid} {kind}')
    if kind in BLOCKING or kind == 'daily-review':
        notify(t('inbox.notify', id=iid, kind=kind, text=text[:200]))
    return iid


def open_items():
    return [it for it in inbox()['items'] if it['status'] == 'open']


def check_left(item, left, note):
    """Is what the closer names as left behind real? Returns an error message or ''."""
    kind, _, ref = left.partition(':')
    if kind not in LEAVES.get(item['kind'], ['reason']):
        return t('inbox.bad-left', kind=item['kind'], allowed=', '.join(LEAVES.get(item['kind'], ['reason'])))
    created = item.get('created_unix', 0)
    if kind == 'seat':
        from . import seats
        return '' if ref in seats.registry()['seats'] else t('inbox.no-seat', ref=ref)
    if kind in ('norm', 'memory', 'skill', 'fix'):
        p = Path(ref).expanduser()
        if not p.exists():
            return t('inbox.no-file', ref=ref)
        return '' if p.stat().st_mtime >= created - 5 else t('inbox.unchanged', ref=ref)
    if kind == 'todo':
        f, _, text = ref.partition('#')
        try:
            return '' if text and text in Path(f).expanduser().read_text() else t('inbox.no-todo', ref=ref)
        except OSError:
            return t('inbox.no-todo', ref=ref)
    if len(note.strip()) < 10:
        return t('inbox.need-note')
    return ''


def close(iid, left, note='', who='governance'):
    with store.update_json(store.path(*INBOX)) as d:
        it = next((x for x in d.get('items', []) if x['id'] == iid), None)
        if not it:
            return t('inbox.no-item', id=iid)
        if it['status'] != 'open':
            return t('inbox.closed-already', id=iid)
        err = check_left(it, left, note)
        if err:
            return err
        it.update(status='closed', left=left, note=note, closed=store.now(), by=who)
        if it.get('ref', '').startswith('E-'):
            land_error(it['ref'], left)
        done = dict(it)
    store.commit(f'inbox: close {iid} ({left})', who)
    if done.get('seat') and done['kind'] in ('proposal', 'crossseat', 'error', 'escalate', 'reply'):
        from . import seats
        if not seats.is_governance(done['seat']):
            tell(done['seat'], t('seatbox.closed', id=iid, kind=done['kind'], left=left, note=note[:200]), ref=iid)
    return ''


def prune_inbox(days=90):
    cutoff = time.time() - days * 86400
    with store.update_json(store.path(*INBOX)) as d:
        d['items'] = [x for x in d.get('items', []) if x['status'] == 'open' or x.get('created_unix', 0) > cutoff]


def notify(text):
    """Push a line to the governance seat when the user's environment can (policy notify_command)."""
    from . import seats
    push(seats.governance(), text)


# ------------------------------------------------------------ messages between governance and a seat

def seatbox(seat):
    from .memory import seat_home
    return seat_home(seat) / 'inbox.json'


def tell(seat, text, ref='', kind='notice'):
    """A line for a seat, shown at its next message (and pushed when the environment can)."""
    with store.update_json(seatbox(seat)) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        mid = f"{'Q' if kind == 'question' else 'N'}-{d['next']:04d}"
        d['next'] += 1
        d['items'].append(dict(id=mid, kind=kind, text=text[:1500], ref=ref, created=store.now(), delivered=False, answered=False))
    push(seat, text)
    return mid


def ask(seat, text):
    return tell(seat, text, kind='question')


def deliver(seat):
    """Undelivered messages for a seat; marks them delivered."""
    out = []
    p = seatbox(seat)
    if not p.exists():
        return out
    with store.update_json(p) as d:
        for it in d.get('items', []):
            if not it.get('delivered'):
                it['delivered'] = True
                out.append(dict(it))
        d['items'] = [x for x in d.get('items', []) if not x.get('delivered') or
                      (x['kind'] == 'question' and not x.get('answered'))][-50:]
    return out


def reply(seat, qid, text):
    p = seatbox(seat)
    with store.update_json(p) as d:
        q = next((x for x in d.get('items', []) if x['id'] == qid), None)
        if not q:
            return t('inbox.no-item', id=qid)
        q['answered'] = True
    add('reply', t('seatbox.reply', id=qid, q=q['text'][:300], a=text[:800]), seat, ref=qid)
    return ''


def push(seat, text):
    """Push to a running seat through the user's notify_command, when there is one."""
    cmd = config.policy().get('notify_command') or ''
    if not cmd or not seat.startswith('name:'):
        return
    try:
        subprocess.run(cmd.replace('{seat}', shlex.quote(seat[5:])).replace('{text}', shlex.quote(text[:300])), shell=True,
                       timeout=15, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


# ------------------------------------------------------------ errors

def record_error(source, seat, project, said='', context='', key=''):
    """A mistake signal. Returns the error id. Repeats of a landed mistake open an escalation."""
    with store.update_json(store.path(*ERRORS)) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        if key:
            for it in d['items']:
                if it.get('key') == key and it.get('seat') == seat and it['at'][:10] == store.today() and it['status'] == 'open':
                    it['count'] = it.get('count', 1) + 1
                    return it['id']
        eid = f"E-{d['next']:04d}"
        d['next'] += 1
        landed = [it for it in d['items'] if key and it.get('key') == key and it['status'] == 'landed']
        d['items'].append(dict(id=eid, source=source, seat=seat, project=project, key=key, said=said[:600],
                               context=context[:800], at=store.now(), status='open', count=1))
    if landed:
        add('escalate', t('error.escalate', key=key, n=len(landed) + 1, layer=landed[-1].get('landed_as', '')),
            seat, project, ref=eid, dedupe=f'escalate:{key}')
    else:
        add('error', t('error.new', source=source, said=said[:300] or context[:300]), seat, project, ref=eid,
            dedupe=f'error:{source}:{key}' if key else '')
    return eid


def land_error(eid, left):
    with store.update_json(store.path(*ERRORS)) as d:
        for it in d.get('items', []):
            if it['id'] == eid:
                kind, _, ref = left.partition(':')
                it['status'] = 'closed' if kind == 'reason' else 'landed'
                it['landed_as'] = left
                if kind == 'memory' and not it.get('key'):
                    it['key'] = Path(ref).stem


def classify(eid, key):
    """Give a mistake its kind (normally the id of the rule that covers it). Returns repeat count."""
    with store.update_json(store.path(*ERRORS)) as d:
        items = d.get('items', [])
        it = next((x for x in items if x['id'] == eid), None)
        if not it:
            return -1
        it['key'] = key
        repeats = [x for x in items if x is not it and x.get('key') == key and x['status'] == 'landed']
    if repeats:
        add('escalate', t('error.escalate', key=key, n=len(repeats) + 1, layer=repeats[-1].get('landed_as', '')),
            it['seat'], it['project'], ref=eid, dedupe=f'escalate:{key}')
    return len(repeats)


def prune_errors():
    days = config.budget('errors_days') or 90
    cutoff = time.strftime('%Y-%m-%d', time.localtime(time.time() - days * 86400))
    with store.update_json(store.path(*ERRORS)) as d:
        d['items'] = [x for x in d.get('items', []) if x['status'] == 'open' or x['at'][:10] >= cutoff]


# ------------------------------------------------------------ grants: the user's own words unlock a protected change

def grant(quote):
    """Allowed only when the quote appears in a governance session's user message from the last 30 minutes."""
    from . import seats
    quote = quote.strip()
    if len(quote) < 4:
        return t('grant.short')
    gov = seats.governance()
    fresh = time.time() - 1800
    for f in store.state('sessions').glob('*.json') if store.state('sessions').exists() else []:
        s = store.read_json(f, {})
        if s.get('seat') == gov and s.get('turn_start', 0) > fresh and quote in s.get('prompt', ''):
            store.write_json(store.state('grant.json'), {'until': time.time() + 1800, 'quote': quote})
            return ''
    return t('grant.not-found')


def granted():
    g = store.read_json(store.state('grant.json'), {})
    return g.get('until', 0) > time.time()


def hold_new_rule(path):
    """With policy "confirm_new_rules", a new global rule waits for the user: it runs as a trial (records
    what it would have done) until `agent-kit memory confirm <name> --quote "<the user's words>"`.
    A rule whose `confirmed:` quotes a recent user message is taken as confirmed already."""
    from . import front, memory
    if not config.policy().get('confirm_new_rules'):
        return []
    p = Path(path)
    if not p.exists():
        return []
    raw, body = front.parse(p.read_text())
    fm = front.flat(raw or {})
    if not memory.triggered(fm) or fm.get('pending') or fm.get('action', 'remind') not in ('block', 'remind'):
        return []
    rel = p.resolve().relative_to(store.home().resolve())
    existed = store.git('cat-file', '-e', f'HEAD:{rel}').returncode == 0
    if existed and fm.get('confirmed'):
        return []
    quote = str(fm.get('confirmed', ''))
    if quote and user_said(quote.split(':', 1)[-1].strip(' "')):
        return []
    raw['pending'] = True
    store.write_text(p, '---\n' + front.dump(raw) + '\n---\n' + body)
    store.commit(f'memory: {p.name} waits for the user', 'agent-kit')
    add('confirm', t('confirm.new', name=fm.get('name', p.stem)), dedupe='confirm')
    return [t('confirm.held', name=fm.get('name', p.stem))]


def user_said(quote, seat=None, minutes=30):
    """The quote appears in a user message of the last `minutes` (of `seat` when given)."""
    quote = (quote or '').strip()
    if len(quote) < 4:
        return False
    fresh = time.time() - minutes * 60
    d = store.state('sessions')
    for f in d.glob('*.json') if d.exists() else []:
        s = store.read_json(f, {})
        if s.get('turn_start', 0) > fresh and quote in s.get('prompt', '') and (seat is None or s.get('seat') == seat):
            return True
    return False


def protected_part(pol):
    out = {k: pol.get(k) for k in PROTECTED_KEYS}
    out['builtin_overrides'] = {k: v for k, v in (pol.get('rule_overrides') or {}).items() if k.startswith('AK-')}
    return out


def guard_policy_write(path):
    """After policy.json was written: protected parts may change only under a fresh user grant; otherwise
    they are put back from the last committed version. Returns feedback lines."""
    p = Path(path)
    if p.resolve() != store.path('policy.json').resolve():
        return []
    try:
        new = json.loads(p.read_text())
    except ValueError as exc:
        return [t('policy.bad-json', err=str(exc))]
    old_text = store.git('show', 'HEAD:policy.json').stdout
    old = json.loads(old_text) if old_text.strip() else {}
    if protected_part(new) == protected_part(old) or granted():
        return policy_problems(new)
    for k in PROTECTED_KEYS:
        if k in old:
            new[k] = old[k]
        else:
            new.pop(k, None)
    ov = {k: v for k, v in (new.get('rule_overrides') or {}).items() if not k.startswith('AK-')}
    ov.update(protected_part(old)['builtin_overrides'])
    if ov:
        new['rule_overrides'] = ov
    else:
        new.pop('rule_overrides', None)
    store.write_json(p, new)
    return [t('policy.protected')] + policy_problems(new)


def policy_problems(pol):
    """policy.json holds settings only; rules live in global memory."""
    return [t('policy.rules-moved')] if pol.get('rules') else []


# ------------------------------------------------------------ weekly digest

def digest():
    since = time.time() - 7 * 86400
    since_s = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(since))
    errs = [x for x in store.read_json(store.path(*ERRORS), {}).get('items', []) if x['at'] >= since_s]
    items = [x for x in inbox()['items'] if x.get('created_unix', 0) >= since]
    blocks = {}
    bl = store.path('governance', 'blocks.jsonl')
    if bl.exists():
        for line in bl.read_text().splitlines():
            try:
                b = json.loads(line)
            except ValueError:
                continue
            if b.get('t', '') >= since_s:
                blocks[b['rule']] = blocks.get(b['rule'], 0) + 1
    landed = [x for x in items if x['status'] == 'closed' and x.get('left', '').split(':')[0] in ('rule', 'norm', 'memory')]
    from . import todo
    waiting = [it for f in todo.all_files() for it in todo.parse(f) if it.get('waiting')]
    lines = [t('digest.title', date=store.today()),
             t('digest.errors', n=len(errs), landed=sum(1 for x in errs if x['status'] == 'landed')),
             t('digest.landed', n=len(landed)) + ''.join(f"\n  - {x['id']} {x['kind']} → {x['left']}" for x in landed[:15]),
             t('digest.escalations', n=sum(1 for x in items if x['kind'] == 'escalate')),
             t('digest.blocks') + ''.join(f'\n  - {k}: {v}' for k, v in sorted(blocks.items(), key=lambda kv: -kv[1])[:15]),
             t('digest.open', n=len(open_items())),
             t('digest.waiting', n=len(waiting)) + ''.join(f"\n  - {it['section']}: {it['title'][:100]}" for it in waiting[:15])]
    text = '\n'.join(lines)
    store.write_text(store.path('governance', 'digests', f'{store.today()}.md'), text + '\n')
    add('digest', text, dedupe=f'digest:{store.today()}')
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
