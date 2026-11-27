"""The rule engine: built-in rules, declarative rules from the policy, and the user's rule scripts.

Every rule has an id, the events it watches, an action (block | remind | trial | off), a scope, three
registry fields (can a mistake be undone, what evidence says it happens, how it is detected) and examples
that must block or must pass. The examples are run by the daily self-test, so a rule that silently stops
working is found the next morning.
"""
import importlib.util
import json
import os
import re
import shlex

from . import config, store

ACTIONS = ('block', 'remind', 'trial', 'off')
FIELDS = ('reversible', 'evidence', 'detect')
DECLARATIVE_ON = {'shell': 'before_tool', 'write': 'before_tool', 'reply': 'turn_stop', 'prompt': 'user_turn'}


class Rule:
    def __init__(self, id, on, check, action='block', message='', scope=None, fields=None, examples=None,
                 source='builtin', title=''):
        self.id, self.on, self.check, self.action = id, set(on), check, action
        self.message, self.scope, self.fields = message, scope or {}, fields or {}
        self.examples, self.source, self.title = examples or [], source, title

    def applies(self, ctx):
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

READ_COMMANDS = set('''ls cat head tail grep egrep fgrep rg wc sort uniq cut tr pwd echo printf date which file stat du df
jq tree basename dirname true test [ cd diff cmp column nl less tac realpath readlink ps uname whoami hostname env
type command'''.split())
GIT_READ = {'status', 'log', 'diff', 'show', 'branch', 'rev-parse', 'ls-files', 'blame', 'grep', 'remote', 'describe'}


def words(cmd):
    try:
        return shlex.split(cmd, posix=True)
    except ValueError:
        return cmd.split()


def read_only(cmd, extra=()):
    """True when a shell command only reads: every simple command is on a short list and nothing is
    redirected into a file. Anything it cannot parse counts as not read-only."""
    if '`' in cmd or '$(' in cmd:
        return False
    lex = shlex.shlex(cmd.replace('\n', ' ; '), posix=True, punctuation_chars='();<>|&')
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return False
    simple, commands = [], []
    for i, tok in enumerate(tokens):
        if tok and set(tok) <= set('();<>|&'):
            if '>' in tok:
                target = tokens[i + 1] if i + 1 < len(tokens) else ''
                if target != '/dev/null' and not (tok.endswith('&') and target.isdigit()):
                    return False
            commands.append(simple)
            simple = []
        else:
            simple.append(tok)
    commands.append(simple)
    allowed = READ_COMMANDS | set(extra) | set(config.policy().get('read_commands_extra') or [])
    for w in commands:
        while w and re.fullmatch(r'[A-Za-z_]\w*=\S*', w[0]):
            w = w[1:]
        if not w or w[0] in ('/dev/null', '1', '2'):
            continue
        name = os.path.basename(w[0])
        if name == 'git':
            args = [a for j, a in enumerate(w[1:], 1) if not a.startswith('-') and w[j - 1] not in ('-C', '-c')]
            if not args or args[0] not in GIT_READ:
                return False
        elif name == 'sed':
            if '-n' not in w or any(a.startswith('-i') or a == '--in-place' for a in w):
                return False
        elif name == 'find':
            if any(a in ('-delete', '-exec', '-execdir', '-ok', '-okdir', '-fprint', '-fprintf', '-fls') for a in w):
                return False
        elif name == 'agent-kit':
            if w[1:2] not in (['status'], ['doctor'], ['inbox'], ['seat'], ['rules'], ['help'], ['--help']) or \
                    any(a in ('close', 'admit', 'drop', 'duty', 'governance', 'approve') for a in w[2:3]):
                return False
        elif name not in allowed:
            return False
    return True


def segments(cmd):
    return [s.strip() for s in re.split(r'&&|\|\||;|\n', cmd) if s.strip()]


# ---------------------------------------------------------------- loading rules

def builtin():
    from . import builtin as b
    return list(b.RULES)


def declarative(spec):
    """A policy rule: {"id", "on": shell|write|reply|prompt, "match", "unless", "paths", "action", "message", ...}."""
    on = spec.get('on', 'shell')
    match = re.compile(spec['match'], re.I | re.S) if spec.get('match') else None
    unless = re.compile(spec['unless'], re.I | re.S) if spec.get('unless') else None
    paths = spec.get('paths') or []

    def check(e, ctx):
        if on == 'shell':
            t = e.get('tool') or {}
            if t.get('kind') != 'shell':
                return None
            text = t.get('command', '')
        elif on == 'write':
            t = e.get('tool') or {}
            if t.get('kind') != 'write' and not (t.get('kind') == 'shell' and paths and any(
                    path_glob_in(p, t.get('command', '')) for p in paths) and not read_only(t.get('command', ''))):
                return None
            hits = [p for p in t.get('paths', []) if any(path_matches(p, g) for g in paths)] if paths else t.get('paths', [])
            if t.get('kind') == 'write' and paths and not hits:
                return None
            text = '\n'.join(t.get('paths', [])) + '\n' + t.get('command', '')
        elif on == 'reply':
            text = e.get('reply', '')
        else:
            text = e.get('prompt', '')
        if match and not match.search(text):
            return None
        if unless and unless.search(text):
            return None
        return spec.get('message') or spec['id']

    examples = []
    for expect in ('block', 'pass'):
        for ex in (spec.get('examples') or {}).get(expect, []):
            examples.append((example_event(on, ex), expect))
    scope = {k: spec[k] for k in ('seats', 'except_seats', 'tags', 'except_tags', 'permission', 'min_tier') if k in spec}
    return Rule(spec['id'], [DECLARATIVE_ON.get(on, 'before_tool')], check, spec.get('action', 'block'),
                spec.get('message', ''), scope, spec.get('fields'), examples, 'policy', spec.get('title', ''))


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
    return {'event': 'user_turn', 'prompt': ex}


def path_matches(p, pattern):
    import fnmatch
    p = str(config.expand(p))
    pat = str(config.expand(pattern))
    return fnmatch.fnmatch(p, pat) or (pattern.startswith('re:') and re.search(pattern[3:], p) is not None)


def path_glob_in(pattern, cmd):
    """A path pattern mentioned in a shell command (its fixed prefix, before any wildcard)."""
    fixed = re.split(r'[*?\[]', pattern)[0]
    return bool(fixed) and (fixed in cmd or str(config.expand(fixed)) in cmd)


def scripts():
    """Rules written as Python by the user: ~/.agent-kit/rules/*.py, each with RULES = [dict(...)] whose
    'check' is a function (event, ctx) -> message or None."""
    out = []
    d = config.user_rules_dir()
    for f in sorted(d.glob('*.py')) if d.exists() else []:
        try:
            spec = importlib.util.spec_from_file_location(f'agentkit_user_{f.stem}', f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception as exc:  # a broken user script must not take every hook down
            out.append(Rule(f'script:{f.name}', ['before_tool'], _broken(f.name, exc), 'remind', source=f'script:{f.name}'))
            continue
        for r in getattr(mod, 'RULES', []):
            out.append(Rule(r['id'], r.get('on', ['before_tool']), r['check'], r.get('action', 'block'), r.get('message', ''),
                            r.get('scope'), r.get('fields'), r.get('examples'), f'script:{f.name}', r.get('title', '')))
    return out


def _broken(name, exc):
    def check(e, ctx):
        return f'rule script {name} failed to load: {exc}'
    return check


def all_rules():
    pol = config.policy()
    rules = builtin() + [declarative(s) for s in pol.get('rules', []) if s.get('id')] + scripts()
    overrides = pol.get('rule_overrides') or {}
    for r in rules:
        o = overrides.get(r.id) or {}
        if o.get('action') in ACTIONS:
            r.action = o['action']
        for k in ('seats', 'except_seats', 'tags', 'except_tags', 'permission', 'min_tier'):
            if k in o:
                r.scope[k] = o[k]
    return rules


def missing_fields(spec):
    return [k for k in FIELDS if not str((spec.get('fields') or {}).get(k, '')).strip()]


# ---------------------------------------------------------------- running rules

def run(e, ctx, rules=None):
    """Apply the rules for this event. Returns (blocks, reminders, trials) as lists of (rule, message)."""
    blocks, reminders, trials = [], [], []
    for r in rules if rules is not None else all_rules():
        if e.get('event') not in r.on or r.action == 'off' or not r.applies(ctx):
            continue
        try:
            msg = r.check(e, ctx)
        except Exception as exc:  # fail open, and say so
            msg = None
            reminders.append((r.id, f'rule {r.id} crashed: {exc}'))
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


def self_test(rules=None):
    """Run every enabled rule's examples. Returns a list of failures: (rule, expected, example)."""
    from . import builtin as b
    dynamic = b.dynamic_examples()
    failures = []
    for r in rules if rules is not None else all_rules():
        if r.action == 'off':
            continue
        for ev, expect in dynamic.get(r.id, r.examples):
            e = dict(ev)
            e.setdefault('harness', 'claude')
            e.setdefault('session', 'self-test')
            e.setdefault('cwd', str(store.home()))
            ctx = {'seat': e.get('seat', 'name:self-test'), 'tier': e.get('tier', 0), 'tags': e.get('tags', []),
                   'governance': e.get('governance', True), 'registered': e.get('registered', True),
                   'project': e.get('project', ''), 'state': e.get('state', {}), 'self_test': True}
            try:
                got = r.check(e, ctx)
            except Exception as exc:
                got = None
                failures.append((r.id, expect, f'crashed: {exc}'))
                continue
            if bool(got) != (expect == 'block'):
                failures.append((r.id, expect, json.dumps(ev, ensure_ascii=False)[:200]))
    return failures


def log_block(e, ctx, rule, action, msg):
    t = e.get('tool') or {}
    detail = t.get('command') or ' '.join(t.get('paths', [])) or (e.get('reply') or e.get('prompt') or '')[:200]
    store.append_line(store.path('governance', 'blocks.jsonl'), json.dumps({
        't': store.now(), 'rule': rule, 'action': action, 'seat': ctx.get('seat', ''), 'harness': e.get('harness', ''),
        'event': e.get('event'), 'detail': detail[:300]}, ensure_ascii=False))


def coverage(rule, harness):
    """How a rule takes effect on a harness: block, next-step (Antigravity after a write), remind, text."""
    if rule.action != 'block':
        return rule.action
    if harness == 'antigravity' and rule.on == {'after_tool'}:
        return 'next-step'
    if harness == 'antigravity' and 'turn_stop' in rule.on:
        return 'block (reply read from transcript)'
    return 'block'

