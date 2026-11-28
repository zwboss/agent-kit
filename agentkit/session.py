"""Per-session turn state, kept by the core itself so stop-time checks never parse a harness transcript.

One JSON file per session under state/sessions/. A user turn resets the turn fields; tool events add to
them. Notes queued for the agent (reminders, feedback Antigravity could not deliver) wait in `pending`.
"""
import hashlib
import time

from . import store

TURN_FIELDS = dict(turn_start=0.0, prompt='', pushed=False, ci_checked=False, touched_todo=False, touched_durable=False,
                   proposed=False, stop_blocked=[], blocks={}, edits={}, signals=[], tools=0)


def _file(sid):
    key = hashlib.sha1((sid or 'unknown').encode()).hexdigest()[:20]
    return store.state('sessions', f'{key}.json')


def load(sid):
    s = store.read_json(_file(sid), {})
    for k, v in TURN_FIELDS.items():
        s.setdefault(k, v if not isinstance(v, (list, dict)) else type(v)())
    s.setdefault('pending', [])
    s.setdefault('seen', {})
    return s


def save(sid, s):
    s['touched'] = time.time()
    store.write_json(_file(sid), s)


def new_turn(s, prompt):
    for k, v in TURN_FIELDS.items():
        s[k] = v if not isinstance(v, (list, dict)) else type(v)()
    s['turn_start'] = time.time()
    s['prompt'] = prompt or ''
    if prompt:  # the user's words of the last half hour, for quotes (`agent-kit off --quote ...`)
        s['prompts'] = [x for x in s.get('prompts', []) if x['t'] > time.time() - 1800][-19:] + \
            [{'t': time.time(), 'text': prompt[:2000]}]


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
        s.setdefault('answers', []).append({'t': time.time(), 'text': text[:2000]})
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
    for f in d.glob('*.json') if d.exists() else []:
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass
