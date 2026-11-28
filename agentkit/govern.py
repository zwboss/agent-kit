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
    'crossseat': ['todo'], 'digest': ['relayed'], 'unapproved': ['reason', 'done'],
    'confirm': ['done'], 'reply': ['done', 'memory', 'norm', 'reason'],
}
PROTECTED_KEYS = ('strict', 'strict_scope', 'governance_seat', 'permissions', 'inherit_dir_sessions', 'confirm_new_rules',
                  'features', 'ephemeral_env', 'ephemeral_paths', 'read_commands_extra', 'scope_extra')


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
    store.commit(f'inbox: {iid} {kind}', 'agent-kit', [store.path(*INBOX), store.path(*ERRORS)])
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
    store.commit(f'inbox: close {iid} ({left})', who, [store.path(*INBOX), store.path(*ERRORS)])
    if done.get('seat') and done['kind'] in ('proposal', 'crossseat', 'error', 'escalate', 'reply'):
        from . import seats
        if not seats.is_governance(done['seat']):
            tell(done['seat'], t('seatbox.closed', id=iid, kind=done['kind'], left=left, note=note[:200]), ref=iid)
    return ''


def prune_inbox(days=90, tier0_days=30):
    """Closed items older than `days` go. With no governance seat (tier 0) nobody works through the inbox,
    so open items older than `tier0_days` are closed as expired instead of piling up."""
    from . import seats
    cutoff = time.time() - days * 86400
    stale = time.time() - tier0_days * 86400
    with store.update_json(store.path(*INBOX)) as d:
        if seats.tier() == 0:
            for x in d.get('items', []):
                if x['status'] == 'open' and x.get('created_unix', 0) < stale:
                    x.update(status='closed', left='reason:expired', note='tier 0: nobody governs', closed=store.now())
        d['items'] = [x for x in d.get('items', []) if x['status'] == 'open' or x.get('created_unix', 0) > cutoff]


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
    return seat_home(seat) / 'inbox.json'


def tell(seat, text, ref='', kind='notice'):
    """A line for a seat, shown in its context at its next message (never typed into its window)."""
    from . import activity
    with store.update_json(seatbox(seat)) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        mid = f"{'Q' if kind == 'question' else 'N'}-{d['next']:04d}"
        d['next'] += 1
        d['items'].append(dict(id=mid, kind=kind, text=text[:1500], ref=ref, created=store.now(), created_unix=time.time(),
                               delivered=kind == 'question', answered=False))
    activity.log(seat, 'question' if kind == 'question' else 'notice', text[:300])
    return mid


def ask(seat, text):
    """A question for a seat. A background fork of that seat's latest session answers it (the window itself
    is not disturbed); where the harness cannot fork, the question goes to the user in the weekly digest."""
    from . import fork
    qid = tell(seat, text, kind='question')
    if not fork.start(seat, qid, text):
        with store.update_json(seatbox(seat)) as d:
            for it in d.get('items', []):
                if it['id'] == qid:
                    it['for_user'] = True
    return qid


def deliver(seat, limit=2000):
    """Undelivered notices for a seat, as many as fit in `limit` characters; only those are marked delivered."""
    out, used = [], 0
    p = seatbox(seat)
    if not p.exists():
        return out
    with store.update_json(p) as d:
        for it in d.get('items', []):
            if it.get('delivered'):
                continue
            if out and used + len(it['text']) > limit:
                break
            it['delivered'] = True
            used += len(it['text'])
            out.append(dict(it))
        waiting = [x for x in d.get('items', []) if not x.get('delivered') or (x['kind'] == 'question' and not x.get('answered'))]
        d['items'] = waiting  # what was given is dropped; nothing waiting is ever cut
    return out


def reply(seat, qid, text, by='fork'):
    p = seatbox(seat)
    with store.update_json(p) as d:
        q = next((x for x in d.get('items', []) if x['id'] == qid), None)
        if not q:
            return t('inbox.no-item', id=qid)
        q['answered'] = True
    add('reply', t('seatbox.reply', id=qid, q=q['text'][:300], a=text[:800]), seat, ref=qid)
    from . import activity
    activity.log(seat, 'answer', f'{qid} ({by}): {text[:300]}')
    return ''


def questions_for_user():
    """Questions no fork could answer: [(seat, item)]."""
    from .memory import seat_of_home
    out = []
    root = store.path('seats')
    for d in sorted(root.iterdir()) if root.exists() else []:
        for it in store.read_json(d / 'inbox.json', {}).get('items', []):
            if it.get('kind') == 'question' and it.get('for_user') and not it.get('answered'):
                out.append((seat_of_home(d), it))
    return out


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
            dedupe=f'error:{source}:{key}:{seat}' if key else '')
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


# ------------------------------------------------------------ the user's own words unlock a protected change
#
# This is a guard against slips, not authentication: an agent that wants to can still copy the user's words.
# It makes the agent quote the user, from a message (or an answer to the harness's question tool) of the
# same session within the last 30 minutes, and the quote must say the thing it unlocks.

ACTION_WORDS = {
    'pause': r'暂停|关掉|关闭|停用|先停|\b(?:pause|off|disable|stop)\b',
    'resume': r'恢复|打开|开启|重新启用|\b(?:resume|on|enable)\b',
    'approve': r'批准|同意|允许|可以|通过|没问题|\b(?:approve|allow|yes|ok|okay|go ahead)\b',
    'confirm': r'确认|同意|可以|就这样|生效|\b(?:confirm|yes|ok|okay|agreed)\b',
    'governance': r'治理|\bgovern',
    'grant': r'同意|可以|允许|批准|改|\b(?:yes|ok|allow|approve|change)\b',
}
MIN_QUOTE = 6


NEGATION = r'不要|别|不用|不需要|先不|暂不|不想|不能|\b(?:don\'?t|do not|not|never|no need)\b'


def user_said(quote, seat=None, minutes=30, action=None, session=None):
    """True when `quote` is the user's own words: at least MIN_QUOTE characters, found in a user message or
    question answer of `session` (when known) or of `seat`'s sessions from the last `minutes`, and, with
    `action`, saying that action without negating it ("don't pause" is no consent to pause)."""
    quote = (quote or '').strip().strip('"\'“”')
    if len(quote) < MIN_QUOTE:
        return False
    if action:
        m = re.search(ACTION_WORDS[action], quote, re.I)
        if not m or re.search(NEGATION, quote[max(0, m.start() - 12):m.start()], re.I):
            return False
    fresh = time.time() - minutes * 60
    d = store.state('sessions')
    for f in d.glob('*.json') if d.exists() else []:
        s = store.read_json(f, {})
        if session is not None and s.get('sid') != session:
            continue
        if seat is not None and s.get('seat') != seat:
            continue
        said = [x['text'] for x in s.get('prompts', []) if x.get('t', 0) > fresh]
        said += [s.get('prompt', '')] if s.get('turn_start', 0) > fresh else []
        said += [a['text'] for a in s.get('answers', []) if a.get('t', 0) > fresh]
        if any(quote in x for x in said):
            return True
    return False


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


# ------------------------------------------------------------ new global rules wait for the user (policy confirm_new_rules)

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
    """After a global rule was written: with policy "confirm_new_rules" it runs as a trial until the user
    confirms this exact version (`agent-kit memory confirm <name> --quote "<the user's words>"`)."""
    from . import memory, rules
    if not config.policy().get('confirm_new_rules'):
        return []
    p = Path(path)
    fm, body = memory.parse(p) if p.exists() else (None, '')
    if not memory.triggered(fm) or fm.get('action', 'remind') not in ('block', 'remind'):
        return []
    spec = memory.spec_of(fm, body, p)
    if confirmed(spec['id'], rules.content_digest(spec)):
        return []
    add('confirm', t('confirm.new', name=spec['id']), ref=spec['id'], dedupe=f"confirm:{spec['id']}")
    return [t('confirm.held', name=spec['id'])]


def protected_part(pol):
    out = {k: pol.get(k) for k in PROTECTED_KEYS}
    out['builtin_overrides'] = {k: v for k, v in (pol.get('rule_overrides') or {}).items() if k.startswith('AK-')}
    return out


def guard_policy_write(path, before=None):
    """After policy.json was written: protected parts may change only under a fresh user grant; otherwise
    they are put back from what the file held before this write (else the last committed version). Returns
    feedback lines; a file that does not parse is reported and left for the writer to fix."""
    p = Path(path)
    if p.resolve() != store.path('policy.json').resolve():
        return []
    try:
        new = json.loads(p.read_text())
    except ValueError as exc:
        return [t('policy.bad-json', err=str(exc))]
    old_text = before if before is not None else store.git('show', 'HEAD:policy.json').stdout
    try:
        old = json.loads(old_text) if old_text.strip() else {}
    except ValueError:
        old = {}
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
    from . import seats, todo
    waiting = [(todo.seat_of_file(f), it) for f in todo.all_files() for it in todo.parse(f) if it.get('waiting')]
    asks = questions_for_user()
    lines = [t('digest.title', date=store.today()),
             t('digest.errors', n=len(errs), landed=sum(1 for x in errs if x['status'] == 'landed')),
             t('digest.landed', n=len(landed)) + ''.join(f"\n  - {x['id']} {x['kind']} → {x['left']}" for x in landed[:15]),
             t('digest.escalations', n=sum(1 for x in items if x['kind'] == 'escalate')),
             t('digest.blocks') + ''.join(f'\n  - {k}: {v}' for k, v in sorted(blocks.items(), key=lambda kv: -kv[1])[:15]),
             t('digest.open', n=len(open_items())),
             t('digest.waiting', n=len(waiting)) + ''.join(f"\n  - {seats.label(seat) if seat else '-'}: {it['title'][:100]}"
                                                          for seat, it in waiting[:15]),
             t('digest.questions', n=len(asks)) + ''.join(f"\n  - {seats.label(seat) if seat else '-'} {it['id']}: {it['text'][:160]}"
                                                         for seat, it in asks[:15])]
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
