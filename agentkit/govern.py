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
    'proposal': ['rule', 'norm', 'memory', 'skill', 'reason'],
    'error': ['rule', 'norm', 'memory', 'reason'],
    'escalate': ['rule', 'norm', 'reason'],
    'memory-daily': ['done'], 'selfcheck': ['rule', 'fix', 'retire', 'todo', 'reason'],
    'misblock': ['rule', 'reason'], 'crossseat': ['todo'], 'digest': ['relayed'], 'unapproved': ['reason', 'done'],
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
    if kind in BLOCKING or kind == 'memory-daily':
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
    if kind == 'rule':
        from . import rules
        r = next((x for x in rules.all_rules() if x.id == ref), None)
        if not r:
            return t('inbox.no-rule', ref=ref)
        if r.source == 'policy' and rules.missing_fields({'fields': r.fields}):
            return t('inbox.rule-fields', ref=ref)
        if not any(expect == 'block' for _, expect in r.examples) and r.source != 'builtin':
            return t('inbox.rule-examples', ref=ref)
        return ''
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
    store.commit(f'inbox: close {iid} ({left})', who)
    return ''


def prune_inbox(days=90):
    cutoff = time.time() - days * 86400
    with store.update_json(store.path(*INBOX)) as d:
        d['items'] = [x for x in d.get('items', []) if x['status'] == 'open' or x.get('created_unix', 0) > cutoff]


def notify(text):
    """Push a line to the governance seat when the user's environment can (policy notify_command)."""
    cmd = config.policy().get('notify_command') or ''
    if not cmd:
        return
    from . import seats
    g = seats.governance().partition(':')[2]
    try:
        subprocess.run(cmd.replace('{seat}', shlex.quote(g)).replace('{text}', shlex.quote(text)), shell=True,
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
                if kind == 'rule' and not it.get('key'):
                    it['key'] = ref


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
    from . import rules
    out = []
    for spec in pol.get('rules', []):
        if not spec.get('id'):
            out.append(t('policy.no-id'))
            continue
        miss = rules.missing_fields(spec)
        if miss:
            out.append(t('policy.fields', id=spec['id'], missing=', '.join(miss)))
        if spec.get('action', 'block') != 'off' and not (spec.get('examples') or {}).get('block'):
            out.append(t('policy.examples', id=spec['id']))
        for k in ('match', 'unless'):
            if spec.get(k):
                try:
                    re.compile(spec[k])
                except re.error as exc:
                    out.append(t('policy.regex', id=spec['id'], err=str(exc)))
    if not out:
        fails = [f for f in rules.self_test() if f[0] in {s.get('id') for s in pol.get('rules', [])}]
        out += [t('policy.example-fails', id=r, expect=e, ex=ex) for r, e, ex in fails]
    return out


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
