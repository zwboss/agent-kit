"""The rule engine: built-in rules, declarative rules from the policy, and the user's rule scripts.

Every rule has an id, the events it watches, an action (block | remind | trial | off), a scope, three
registry fields (can a mistake be undone, what evidence says it happens, how it is detected) and examples
that must block or must pass. The examples are run by the daily self-test, so a rule that silently stops
working is found the next morning.
"""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import re
import signal
import threading
from pathlib import Path

from . import config, redact, shell, store

ACTIONS = ('block', 'remind', 'trial', 'off')
FIELDS = ('reversible', 'evidence', 'detect')
DECLARATIVE_ON = {'shell': ['before_tool'], 'write': ['before_tool'], 'reply': ['turn_stop'], 'prompt': ['user_turn'],
                  'all': ['before_tool', 'user_turn', 'turn_stop']}


class Rule:
    def __init__(self, id, on, check, action='block', message='', scope=None, fields=None, examples=None,
                 source='builtin', title='', norm='', domain=''):
        self.id, self.on, self.check, self.action = id, set(on), check, action
        self.message, self.scope, self.fields = message, scope or {}, fields or {}
        self.examples, self.source, self.title = examples or [], source, title
        self.norm = norm  # a phrase of the norm this rule enforces (norms list shows each norm's real strength)
        self.domain = domain

    def applies(self, ctx):
        if self.domain and (ctx.get('ephemeral') or self.domain != ctx.get('domain')):
            return False
        sc = self.scope
        from . import seats
        seat = ctx.get('seat', '')
        if sc.get('min_tier') and ctx.get('tier', 0) < sc['min_tier']:
            return False
        if sc.get('seats') and not seats.matches(seat, sc['seats']):
            return False
        if sc.get('except_seats') and seats.matches(seat, sc['except_seats']):
            return False
        tags = set(ctx.get('tags') or [])
        if sc.get('tags') and not tags & set(sc['tags']):
            return False
        if sc.get('except_tags') and tags & set(sc['except_tags']):
            return False
        if sc.get('permission') and seats.has_permission(seat, sc['permission']):
            return False
        return True


# ---------------------------------------------------------------- shell helpers shared by rules

words = shell.words


def read_only(cmd, extra=()):
    """shell.read_only plus the commands the policy adds (read_commands_extra)."""
    return shell.read_only(cmd, tuple(extra) + tuple(config.policy().get('read_commands_extra') or []))


# ---------------------------------------------------------------- loading rules

def builtin():
    from . import builtin as b
    rules = [copy.copy(rule) for rule in b.RULES]
    for rule in rules:
        rule.scope = dict(rule.scope)
    return rules


OPERATORS = {
    'regex_match': lambda v, p: re.search(p, v, re.I | re.S) is not None,
    'contains': lambda v, p: p in v,
    'not_contains': lambda v, p: p not in v,
    'equals': lambda v, p: v == p,
    'starts_with': lambda v, p: v.startswith(p),
    'ends_with': lambda v, p: v.endswith(p),
}


def field_value(e, field):
    """A named field of a unified event, for condition rules (the names Hookify uses work too)."""
    t = e.get('tool') or {}
    if field == 'command':
        return t.get('command', '') if t.get('kind') == 'shell' else None
    if field == 'file_path':
        return '\n'.join(t.get('paths', [])) if t.get('kind') == 'write' else None
    if field in ('new_text', 'new_string', 'content'):
        return t.get('text', '') if t.get('kind') == 'write' else None
    if field in ('old_text', 'old_string'):
        return t.get('old', '') if t.get('kind') == 'write' else None
    if field in ('user_prompt', 'prompt'):
        return e.get('prompt') if e.get('event') == 'user_turn' else None
    if field in ('reply', 'transcript'):
        return e.get('reply') if e.get('event') == 'turn_stop' else None
    return None


def declarative(spec):
    """A policy rule: {"id", "on": shell|write|reply|prompt|all, "match", "unless", "paths", "conditions",
    "action", "message", ...}. "conditions" is a list of {field, operator, pattern} that must all hold."""
    on = spec.get('on', 'shell')
    match = re.compile(spec['match'], re.I | re.S) if spec.get('match') else None
    unless = re.compile(spec['unless'], re.I | re.S) if spec.get('unless') else None
    paths = spec.get('paths') or []
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise ValueError('when.paths must be a list of path patterns')
    conditions = spec.get('conditions') or []

    def text_for(e):
        t = e.get('tool') or {}
        if on == 'shell':
            if t.get('kind') != 'shell':
                return None
            command = t.get('command', '')
            if paths and not any(shell_path_matches(p, g) for c, here in shell.walk(command, e.get('cwd', ''))
                                 if not c.remote
                                 for p in shell.touched_paths(c, here) + shell.mentioned_paths(c, here)
                                 for g in paths):
                return None
            return command
        if on == 'write':
            if t.get('kind') == 'shell':
                if not paths or not shell_writes_to(t.get('command', ''), paths, e.get('cwd', '')):
                    return None
                return t.get('command', '')
            if t.get('kind') != 'write':
                return None
            hits = [p for p in t.get('paths', []) if any(path_matches(p, g) for g in paths)] if paths else t.get('paths', [])
            if paths and not hits:
                return None
            return '\n'.join(t.get('paths', [])) + '\n' + t.get('text', '')
        if on == 'reply':
            return e.get('reply', '') if e.get('event') == 'turn_stop' else None
        if on == 'prompt':
            return e.get('prompt', '') if e.get('event') == 'user_turn' else None
        return ''  # 'all': only the conditions decide

    def check(e, ctx):
        text = text_for(e)
        if text is None:
            return None
        if match and not match.search(text):
            return None
        if unless and unless.search(text):
            return None
        for c in conditions:
            v = field_value(e, c.get('field', ''))
            op = OPERATORS.get(c.get('operator', 'regex_match'))
            if v is None or op is None or not op(v, str(c.get('pattern', ''))):
                return None
        if on == 'all' and not conditions and not match:
            return None
        return spec.get('message') or spec['id']

    examples = []
    for expect in ('block', 'pass'):
        for ex in (spec.get('examples') or {}).get(expect, []):
            examples.append((example_event(on, ex), expect))
    scope = {k: spec[k] for k in ('seats', 'except_seats', 'tags', 'except_tags', 'permission', 'min_tier') if k in spec}
    action = spec.get('action', 'remind')
    return Rule(spec['id'], DECLARATIVE_ON.get(on, ['before_tool']), check, action,
                spec.get('message', ''), scope, spec.get('fields'), examples, 'policy', spec.get('title', ''),
                spec.get('norm', ''))


def example_event(on, ex):
    """Examples are strings (a command, a path, a reply, a prompt) or full event dicts."""
    if isinstance(ex, dict):
        return ex
    from .adapters import tool
    if on == 'shell':
        return {'event': 'before_tool', 'tool': tool('Bash', 'shell', command=ex)}
    if on == 'write':
        return {'event': 'before_tool', 'tool': tool('Write', 'write', paths=[ex])}
    if on == 'reply':
        return {'event': 'turn_stop', 'reply': ex}
    if on == 'all':
        return {'event': 'before_tool', 'tool': tool('Bash', 'shell', command=ex)}
    return {'event': 'user_turn', 'prompt': ex}


def path_matches(p, pattern):
    import fnmatch
    p = str(config.expand(p))
    if pattern.startswith('re:'):
        return re.search(pattern[3:], p) is not None
    pat = config.expanded_path(pattern)
    return bool(pat) and fnmatch.fnmatch(p, str(Path(pat)))


def shell_path_matches(path, pattern):
    if path_matches(path, pattern):
        return True
    if any(path_matches(shell.absolute(p), pattern) for p in shell.glob_paths(path)):
        return True
    return not pattern.startswith('re:') and any(c in path for c in '*?[') and path_matches(pattern, path)


def fixed_part(pattern):
    """The longest literal piece of a path pattern (`**/raw/**` -> `/raw/`), for finding it in a command."""
    path = pattern if pattern.startswith('re:') else config.expanded_path(pattern)
    pieces = [x for x in re.split(r'[*?\[\]]+', path) if x]
    return max(pieces, key=len) if pieces else ''


def shell_writes_to(cmd, patterns, cwd=''):
    """A simple command that is not read-only names a path matching one of the patterns."""
    for c, here in shell.walk(cmd, cwd):
        if c.remote or shell.simple_read_only(c, tuple(config.policy().get('read_commands_extra') or [])):
            continue
        named = shell.touched_paths(c, here)
        for g in patterns:
            frag = fixed_part(g)
            if any(shell_path_matches(p, g) for p in named) or (c.opaque and len(frag) >= 3 and frag in c.raw):
                return True
    return False


def scripts():
    """Rules written as Python by the user: ~/.agent-kit/rules/*.py, each with RULES = [dict(...)] whose
    'check' is a function (event, ctx) -> message or None."""
    out = []
    d = config.user_rules_dir()
    for f in sorted(d.glob('*.py')) if d.exists() else []:
        try:
            store.managed_path(f, d)
            spec = importlib.util.spec_from_file_location(f'agentkit_user_{f.stem}', f)
            mod = importlib.util.module_from_spec(spec)
            with time_limit(3), contextlib.redirect_stdout(io.StringIO()):
                exec(compile(f.read_bytes(), str(f), 'exec'), mod.__dict__)
        except Exception as exc:  # a broken user script must not take every hook down
            out.append(broken_rule(f'script:{f.name}', f'script:{f.name}', exc))
            continue
        for r in getattr(mod, 'RULES', []):
            try:
                out.append(Rule(r['id'], r.get('on', ['before_tool']), r['check'], r.get('action', 'block'), r.get('message', ''),
                                r.get('scope'), r.get('fields'), r.get('examples'), f'script:{f.name}', r.get('title', ''),
                                r.get('norm', '')))
            except Exception as exc:
                rid = r.get('id', '?') if isinstance(r, dict) else '?'
                out.append(Rule(f'script:{f.name}:{rid}', ['before_tool'], _broken(f'{f.name} ({rid})', exc), 'remind',
                                source=f'script:{f.name}'))
    return out


def _broken(name, exc):
    from .i18n import t

    def check(e, ctx):
        return t('rule.broken', name=name, err=str(exc)[:200])
    return check


def broken_rule(rid, source, exc):
    """A rule that could not be built becomes one reminder; every other rule keeps working."""
    return Rule(rid, ['before_tool', 'user_turn'], _broken(rid, exc), 'remind', source=source)


EVENT_ALIASES = {'bash': 'shell', 'file': 'write', 'stop': 'reply', 'user_prompt': 'prompt'}


def from_entry(spec, source):
    spec = dict(spec)
    spec['on'] = EVENT_ALIASES.get(spec.get('on', 'shell'), spec.get('on', 'shell'))
    r = declarative(spec)
    r.source = source
    r.file = spec.get('file', '')
    r.domain = spec.get('domain', '')
    return r


def pack_rules():
    """Rules shipped in the enabled packs: policy/packs/<pack>/*.md, same format as global memory."""
    from . import memory
    out = []
    for name in config.policy().get('packs') or []:
        d = config.PACKS / name
        for p in memory.notes(d):
            try:
                raw, body = memory.parse_raw(p)
                if raw is not None and memory.triggered(memory.front.flat(raw)):
                    out.append(from_entry(memory.spec_of(memory.front.flat(raw), body, p), f'pack:{name}'))
            except Exception as exc:
                out.append(broken_rule(p.stem, f'pack:{name}', exc))
    return out


def content_digest(spec):
    """What a confirmation is bound to: the trigger, the action, the message and whom the rule applies to."""
    if spec.get('domain'):
        return hashlib.sha256((spec['id'] + '\0' + spec['text']).encode()).hexdigest()
    keep = {k: spec.get(k) for k in ('on', 'match', 'unless', 'paths', 'conditions', 'action', 'message', 'seats',
                                     'except_seats', 'tags', 'except_tags', 'permission', 'min_tier')}
    return hashlib.sha1(json.dumps(keep, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def global_rule_list():
    from . import memory
    return memory_rules(memory.global_rules(), 'global')


def memory_rules(specs, source):
    """Load each entry and apply its confirmation and health state."""
    from . import govern
    out = []
    confirm = config.policy().get('confirm_new_rules')
    overrides = config.policy().get('rule_overrides') or {}
    health = store.read_json(store.state('rule-health.json'), {})
    for spec in specs:
        domain = spec.get('domain', '')
        disabled = domain and (overrides.get(spec['id']) or {}).get('action') == 'off'
        try:
            if spec.get('broken'):
                raise ValueError(spec['broken'])
            r = from_entry(spec, source)
        except Exception as exc:
            r = broken_rule(spec.get('id', '?'), source, exc)
            r.domain = domain
            r.broken = str(exc)
            if disabled:
                r.action = 'off'
            out.append(r)
            continue
        r.digest = digest = content_digest(spec)
        if disabled:
            r.action = 'off'
        if confirm and r.action in ('block', 'remind') and not govern.confirmed(r.id, digest):
            r.action, r.unconfirmed = 'trial', True
        if domain and r.action != 'off':
            r.failures = [(r.id, 'valid rule', problem) for problem in spec.get('problems', [])]
            r.failures += example_failures(r, r.examples)
            if r.failures:
                r.action, r.failing = 'trial', True
        if r.action in ('block', 'remind', 'trial') and (health.get(r.id) == digest or getattr(r, 'failures', [])):
            r.action, r.failing = 'trial', True  # fails its own examples: recorded, changes nothing, until fixed
        out.append(r)
    return out


def active_domains(reg=None):
    from . import seats
    reg = seats.registry() if reg is None else reg
    return [entry['leads_domain'] for entry in reg['seats'].values() if entry.get('leads_domain')]


def visible_domains(actor, reg=None):
    from . import seats
    reg = seats.registry() if reg is None else reg
    if seats.authorize_actor(actor, 'hierarchy', reg=reg):
        return active_domains(reg)
    domain = seats.domain(*actor, reg=reg)
    return [domain] if domain else []


def all_rules(*, domains=(), executable=True):
    """Built-in rules, the rules in global memory, the enabled packs, and the user's rule scripts."""
    pol = config.policy()
    rules = builtin()
    for part in (global_rule_list, pack_rules, scripts) if executable else (global_rule_list, pack_rules):
        try:
            rules += part()
        except Exception as exc:
            rules.append(broken_rule(part.__name__, 'agent-kit', exc))
    overrides = pol.get('rule_overrides') or {}
    for r in rules:
        o = overrides.get(r.id) or {}
        if o.get('action') in ACTIONS and not getattr(r, 'unconfirmed', False):
            r.action = o['action']
        for k in ('seats', 'except_seats', 'tags', 'except_tags', 'permission', 'min_tier'):
            if k in o:
                r.scope[k] = o[k]
    from . import memory
    for domain in domains:
        rules += memory_rules(memory.rule_specs(memory.domain_dir(domain), domain), f'domain:{domain}')
    return rules


def missing_fields(spec):
    return [k for k in FIELDS if not str((spec.get('fields') or {}).get(k, '')).strip()]


# ---------------------------------------------------------------- running rules

@contextlib.contextmanager
def time_limit(seconds):
    """Raise TimeoutError when the block runs longer than `seconds` (main thread only; elsewhere no limit)."""
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, 'setitimer'):
        yield
        return

    def fire(*_):
        raise TimeoutError(f'took longer than {seconds}s')
    old = signal.signal(signal.SIGALRM, fire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def call(r, e, ctx):
    """One rule's check. Rules that are not built in run under a time limit (a pattern that backtracks for
    ever must not stall every hook), and a user script cannot print into the harness reply."""
    if r.source == 'builtin':
        return r.check(e, ctx)
    with time_limit(2), contextlib.redirect_stdout(io.StringIO()):
        return r.check(e, ctx)


def run(e, ctx, rules=None):
    """Apply the rules for this event. Returns (blocks, reminders, trials) as lists of (rule, message)."""
    blocks, reminders, trials = [], [], []
    domain = ctx.get('domain')
    for r in rules if rules is not None else all_rules(domains=(domain,) if domain and not ctx.get('ephemeral') else ()):
        try:
            if e.get('event') not in r.on or r.action == 'off' or not r.applies(ctx):
                continue
            msg = call(r, e, ctx)
        except Exception as exc:  # fail open, and say so
            from .i18n import t
            msg = None
            reminders.append((r.id, t('rule.crashed', id=r.id, err=str(exc)[:200])))
        if not msg:
            continue
        msg = msg if isinstance(msg, str) else (r.message or r.id)
        if r.action == 'block':
            blocks.append((r.id, msg))
        elif r.action == 'remind':
            reminders.append((r.id, msg))
        else:
            trials.append((r.id, msg))
    return blocks, reminders, trials


def self_test(rules=None, only=None, *, domains=None):
    """Run every enabled rule's examples (or only the rules named in `only`). Returns the failures:
    (rule, expected, example)."""
    from . import builtin as b
    dynamic = b.dynamic_examples()
    failures = []
    for r in rules if rules is not None else all_rules(domains=active_domains() if domains is None else domains):
        if r.action == 'off' or (only is not None and r.id not in only):
            continue
        if r.domain and getattr(r, 'broken', ''):
            failures.append((r.id, 'valid rule', r.broken))
        elif hasattr(r, 'failures'):
            failures += r.failures
        else:
            failures += example_failures(r, dynamic.get(r.id, r.examples))
    return failures


def example_failures(rule, examples):
    failures = []
    for ev, expect in examples:
        e = dict(ev)
        e.setdefault('harness', 'claude')
        e.setdefault('session', 'self-test')
        e.setdefault('cwd', str(store.home()))
        ctx = {'seat': e.get('seat', 'name:self-test'), 'tier': e.get('tier', 0), 'tags': e.get('tags', []),
               'governance': e.get('governance', True), 'registered': e.get('registered', True),
               'project': e.get('project', ''), 'state': e.get('state', {}), 'self_test': True,
               'domain': rule.domain}
        try:
            got = call(rule, e, ctx)
        except Exception as exc:
            failures.append((rule.id, expect, f'crashed: {exc}'))
            continue
        if bool(got) != (expect == 'block'):
            failures.append((rule.id, expect, json.dumps(ev, ensure_ascii=False)[:200]))
    return failures


def record_health(results):
    if not results:
        return
    with store.update_json(store.state('rule-health.json')) as health:
        for rule_id, (digest, failing) in results.items():
            if failing:
                health[rule_id] = digest
            else:
                health.pop(rule_id, None)


def record_domain_health(catalog, failures, allowed):
    failed = {rule_id for rule_id, _, _ in failures}
    record_health({r.id: (r.digest, r.id in failed) for r in catalog if r.domain and r.action != 'off'
                   and hasattr(r, 'digest') and allowed(r.domain)})


def log_block(e, ctx, rule, action, msg):
    t = e.get('tool') or {}
    detail = t.get('command') or ' '.join(t.get('paths', [])) or (e.get('reply') or e.get('prompt') or '')[:200]
    store.append_line(store.path('governance', 'blocks.jsonl'), json.dumps({
        't': store.now(), 'rule': rule, 'action': action, 'seat': ctx.get('seat', ''), 'harness': e.get('harness', ''),
        'event': e.get('event'), 'detail': redact.clean(detail, 300)}, ensure_ascii=False))  # kept in git


def coverage(rule, harness):
    """How a rule takes effect on a harness: block, next-step (Antigravity after a write), remind, text."""
    if rule.action != 'block':
        return rule.action
    if harness == 'antigravity' and rule.on == {'after_tool'}:
        return 'next-step'
    if harness == 'antigravity' and 'turn_stop' in rule.on:
        return 'block (reply read from transcript)'
    return 'block'

