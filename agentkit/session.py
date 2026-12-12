"""Per-session turn state, kept by the core itself so stop-time checks never parse a harness transcript.

One JSON file per session under state/sessions/. A user turn resets the turn fields; tool events add to
them. Notes queued for the agent (reminders, feedback Antigravity could not deliver) wait in `pending`.
"""
import hashlib
import time
from contextlib import contextmanager

from . import store

TURN_FIELDS = dict(turn_start=0.0, prompt='', pushed=False, ci_checked=False, touched_todo=False, touched_durable=False,
                   touched_rule=False, rule_write_snapshots={},
                   ci_pushes={}, ci_status='', ci_run={}, ci_query_failed=False, ci_watch_bg=False,
                   push_started={}, ci_check_started={}, ci_wait_started={},
                   ci_wait_reported=False, ci_failure_reported=False,
                   proposed=False, asked_user=False, question_in_flight=False, external_wakeup_cli=False, did_work=False, background_wait=False, stop_blocked=[],
                   diagram_blocked=[], blocks={}, edits={})


def _file(sid):
    """State files for a session id or a (parent session id, subagent id) pair."""
    if isinstance(sid, tuple):
        sid, agent_id = sid
        key = hashlib.sha1(f'{sid}\0{agent_id}'.encode()).hexdigest()[:20]
        return store.state('sessions', 'agents', f'{key}.json')
    key = hashlib.sha1((sid or 'unknown').encode()).hexdigest()[:20]
    return store.state('sessions', f'{key}.json')


def lock(sid):
    return store.locked(f'session:{sid}')


def _load_state(sid):
    s = store.read_json(_file(sid), {})
    for k, v in TURN_FIELDS.items():
        s.setdefault(k, v if not isinstance(v, (list, dict)) else type(v)())
    s.setdefault('pending', [])
    s.setdefault('seen', {})
    s.setdefault('spawned_subagents', [])
    return s


def follow_rename(s, reg):
    from . import seats
    old = s.get('seat', '')
    new = seats.canonical_seat(old, reg)
    if new == old:
        return
    s['seat'] = new
    if (s.get('j') or {}).get('seat') == old:
        s['j']['seat'] = new
    update_domain(s, *seats.membership(new, s.get('sid', ''), reg))


def follow_binding(s, sid, reg):
    """Refresh cached identity from the registry, including after a binding is removed."""
    from . import seats
    if s.get('ephemeral'):
        return False
    previous = s.get('seat', '')
    was_bound = bool(s.get('seat_binding'))
    target = seats.bound_seat(reg, sid)
    if target:
        s['seat_binding'] = True
    elif was_bound:
        s.pop('seat_binding')
        target = 'dir:' + (s.get('project') or seats.project_root(s.get('cwd')))
    else:
        return False
    s['seat'] = target
    if previous and previous != target:
        for key in ('base_at', 'view', 'seat_status', 'inbox_told', 'continuing'):
            s.pop(key, None)
        s['pending'] = []
        update_domain(s, *seats.membership(target, sid, reg))
    return previous != target or was_bound != bool(s.get('seat_binding'))


def load(sid, *, reg=None):
    from . import seats
    s = _load_state(sid)
    if s.get('sid') and not s.get('ephemeral'):
        reg = seats._load(store.path(seats.REGISTRY), include_effective=False) if reg is None else reg
        follow_rename(s, reg)
        follow_binding(s, s['sid'], reg)
    return s


@contextmanager
def edit_binding(sid):
    """Lock the live state before a registry edit and reconcile it after the registry write."""
    if not sid:
        yield {}
        return
    from . import seats
    with lock(sid):
        s = _load_state(sid)
        yield s
        if s.get('sid') == sid and follow_binding(s, sid, seats.registry()):
            save(sid, s)


def save(sid, s):
    from . import seats
    if not s.get('seat', '').startswith('name:'):
        save_state(sid, s)
        return
    # Publish the first session file atomically with respect to seat renames. The caller holds the session lock.
    path = store.path(seats.REGISTRY)
    with store.locked(path):
        follow_rename(s, seats._load(path, include_effective=False))
        save_state(sid, s)


def save_state(sid, s):
    s['touched'] = time.time()
    store.write_json(_file(sid), s)


def update_seats(affected, *, renamed=None):
    """Update existing sessions under the same lock as the hook's load, handle and save."""
    from . import seats
    for f in store.state('sessions').glob('*.json'):
        saved = store.read_json(f, {})
        sid = saved.get('sid')
        if not sid or saved.get('seat') not in affected:
            continue
        with lock(sid):
            s = _load_state(sid)
            if s.get('seat') not in affected:
                continue
            if renamed:
                old = s['seat']
                s['seat'] = renamed
                if (s.get('j') or {}).get('seat') == old:
                    s['j']['seat'] = renamed
            update_domain(s, *seats.membership(s['seat'], sid))
            save(sid, s)


def new_turn(s, prompt):
    for k, v in TURN_FIELDS.items():
        s[k] = v if not isinstance(v, (list, dict)) else type(v)()
    s['turn_start'] = time.time()
    remember_prompt(s, prompt)


def remember_prompt(s, prompt):
    s['prompt'] = prompt or ''
    if prompt:  # the user's words of the last half hour, for quotes (`agent-kit off --quote ...`)
        now = time.time()
        s['prompts'] = [x for x in s.get('prompts', []) if x['t'] > now - 1800][-19:] + \
            [{'t': now, 'text': prompt, 'full': True}]


def update_domain(s, domain, epoch, *, new=False):
    """Keep transcript provenance and retire context snapshots when the seat changes domain."""
    old = s.get('domain', '')
    if 'transcript_domain' not in s:
        s['transcript_domain'] = domain if new else ''
        s['transcript_epoch'] = epoch if new else ''
    if (s['transcript_domain'], s['transcript_epoch']) != (domain, epoch):
        s['transcript_mixed'] = True
    if (old, s.get('domain_epoch', '')) != (domain, epoch):
        if old:
            from . import memory
            root = str(memory.domain_home(old))
            s['seen'] = {key: value for key, value in s['seen'].items() if not key.startswith(f'recall:{root}/')}
            s['pending'] = [line for line in s['pending'] if root not in line and f'[{old}:' not in line]
            s.get('view', {}).get('domains', {}).pop(old, None)
            s.get('norms_seen', {}).pop(old, None)
            s.get('norms_partial', {}).pop(old, None)
        s.pop('inbox_told', None)
        s['domain_index_pending'] = bool(domain)
    s.update(domain=domain, domain_epoch=epoch)


class Delivery:
    """Add complete parts to a hook response and report which parts were included."""

    def __init__(self, budget):
        self.remaining = budget
        self.parts = []

    def add(self, text, on_accept=None):
        if not text:
            return False
        size = len(text) + bool(self.parts)
        if size > self.remaining:
            return False
        self.parts.append(text)
        self.remaining -= size
        if on_accept:
            on_accept()
        return True

    def extend(self, parts):
        for part in parts:
            self.add(part)


def remember_answers(s, response):
    """The user's answers to the harness's question tool: they count as the user's words (agent-kit grants
    and confirmations look for them like for the user's messages)."""
    found = []

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            found.append(v)
    if isinstance(response, dict):
        walk(response.get('answers', response.get('result', '')))
        walk(response.get('annotations', {}))
    elif isinstance(response, str):
        found.append(response)
    text = ' | '.join(x for x in found if x.strip())
    if text:
        s.setdefault('answers', []).append({'t': time.time(), 'text': text, 'full': True})
        s['answers'] = s['answers'][-20:]


def queue(s, text):
    if text and text not in s['pending']:
        s['pending'].append(text)


def take(s):
    out, s['pending'] = s['pending'], []
    return out


def once(s, key):
    """True the first time `key` is seen in this session."""
    if key in s['seen']:
        return False
    s['seen'][key] = time.time()
    return True


def prune(days=14):
    cutoff = time.time() - days * 86400
    d = store.state('sessions')
    for directory in (d, d / 'agents'):
        for f in directory.glob('*.json'):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
