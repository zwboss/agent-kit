"""Memory, in two layers under the norms (CLAUDE.md, highest):

- Global memory (~/.agent-kit/global/memory/): curated by the governance seat, true for every seat. An
  entry may carry a trigger (`when`) and a strength (`action`: remind | block) — these are the rules.
- Seat memory (~/.agent-kit/seats/<seat>/memory/): each seat's own facts, written by that seat. Plain
  facts only; anything that should hold everywhere is promoted to global memory by governance.

An entry is Markdown with frontmatter:
    ---
    name: short-slug                 (equals the file name)
    description: one line            (shown in the index)
    metadata:
      type: user | fact | decision | reference | rule   (project = fact, feedback = decision)
    verify: <command> | expires: YYYY-MM-DD | source: <who, when> | evidence: <path>   (what makes it wrong)
    when:                            (global only: when it should appear)
      event: shell | write | reply | prompt | all
      pattern: <regex>               (and/or match, unless, paths, conditions: [{field, operator, pattern}])
    action: remind | block           (global only; default remind when `when` is set)
    fields: {reversible, evidence, detect}            (required with an action)
    examples: {"block": [...], "pass": [...]}         (required with an action; run daily)
    ---
    The fact, or what the agent is told when the entry fires. A decision also says why and how to apply it.
    Long material goes in a folder next to the entry (<name>/...), the entry stays short.
MEMORY.md is generated: entries without a trigger. Entries with a trigger appear when it fires. Global
memory's index is also rendered into each harness's native instructions file, next to the norms.
"""
import hashlib
import os
import re
from pathlib import Path

from . import config, front, redact, store, shell
from .i18n import t

TYPES = ('user', 'fact', 'decision', 'reference', 'rule')
ALIASES = {'project': 'fact', 'feedback': 'decision'}
STALE_KEYS = ('verify', 'expires', 'source', 'evidence')
APPEND = re.compile(r'已改为|改为了|之前是|此前的规则|已被取代|已推翻|superseded|replaces the earlier|previously|no longer applies|'
                    r'was changed to', re.I)
TODO = re.compile(r'^\s*[-*\s]*\**\s*(Next|TODO|下一步|待办)\**\s*[:：]|\bnext steps?\b|(?-i:\bTODO\b)|待处理|尚未完成|'
                  r'完成后删|待用户确认后|(?<!模)拟落地|(?<!not )\bdelete after\b|\bremove once done\b', re.I)
CODE = re.compile(r'`[^`]*`')
DIRECTIVE = re.compile(r'不要|不能|禁止|必须|一律|务必|绝不|\b[Nn]ever\b|\b[Aa]lways\b|\b[Mm]ust\b')
MENTION = re.compile(r'`([^`\s]{3,120})`|(?<![\w`~%])(~/[\w.@+-]+(?:/[\w.@+-]+)*/?|/[\w.@+-]+(?:/[\w.@+-]+)+/?)')
HOME_PREFIXES = ('~/', '~' + os.sep)
FILE_SUFFIX = re.compile(r'\.(?=\w*[a-z])(?:\w{1,5}|sqlite3)$', re.ASCII | re.I)
NUMBER_OR_VERSION = re.compile(r'v?\d+(?:\.\d+)+[a-z0-9_-]*', re.ASCII | re.I)
ACTIONS = ('remind', 'block', 'trial', 'off')
WHY = re.compile(r'为什么|原因|因为|\bwhy\b|\bbecause\b|\breason', re.I)
HOW = re.compile(r'怎么用|如何应用|怎么做|适用|\bhow to apply\b|\bapply\b|\bwhen\b|遇到', re.I)


# ------------------------------------------------------------------ where

def global_dir():
    return store.path('global', 'memory')


def domain_home(domain_id):
    from .seats import DOMAIN_ID
    if not DOMAIN_ID.fullmatch(domain_id):
        raise ValueError(f'invalid domain: {domain_id}')
    return store.path('domains', domain_id)


def domain_dir(domain_id):
    return domain_home(domain_id) / 'memory'


def domain_norms_file(domain_id):
    return domain_home(domain_id) / 'norms.md'


def domain_of(path):
    """The canonical domain store containing this path, even if it has yet to be created."""
    from .seats import DOMAIN_ID
    try:
        parts = store.expand_path(path).resolve().relative_to(store.home().resolve() / 'domains').parts
    except (OSError, ValueError):
        return ''
    return parts[0] if parts and DOMAIN_ID.fullmatch(parts[0]) else ''


def seat_key(seat):
    kind, _, key = seat.partition(':')
    if kind == 'name':
        slug = re.sub(r'[^\w-]+', '-', key).strip('-') or 'seat'
        return f'{slug}-{hashlib.sha1(key.encode()).hexdigest()[:4]}'
    root = str(Path(key).resolve()) if key else ''
    return f'{Path(root).name or "root"}-{hashlib.sha1(root.encode()).hexdigest()[:6]}'


def seat_home(seat):
    d = store.path('seats', seat_key(seat))
    meta = d / 'seat.json'
    if not meta.exists():
        store.write_json(meta, {'seat': seat}, within=d)
    return d


def seat_dir(seat):
    d = seat_home(seat) / 'memory'
    store.managed_path(d, d)
    d.mkdir(parents=True, exist_ok=True)
    return d


def seat_of_home(d):
    meta = store.read_json(Path(d) / 'seat.json', {})
    seat = meta.get('seat') if isinstance(meta, dict) else None
    return seat if isinstance(seat, str) else ''


def stores(seat=None, domain=''):
    return [global_dir()] + ([domain_dir(domain)] if domain else []) + ([seat_dir(seat)] if seat else [])


def all_stores():
    out = [global_dir()]
    root = store.path('seats')
    if root.exists():
        out += sorted(p / 'memory' for p in root.iterdir() if (p / 'memory').is_dir())
    return out


def domain_stores():
    """Existing domain memory directories safe to inspect and index."""
    from .seats import DOMAIN_ID
    root = store.path('domains')
    if root.is_symlink() or not root.is_dir():
        return []
    out = []
    for p in sorted(root.iterdir()):
        d = p / 'memory'
        if DOMAIN_ID.fullmatch(p.name) and not p.is_symlink() and not d.is_symlink() and d.is_dir() \
                and not (d / 'MEMORY.md').is_symlink():
            out.append(d)
    return out


def verify_context(d):
    """Return the execution seat and the source shown for approval. Domains have no seat working directory."""
    if is_global(d):
        return '', ''
    domain = domain_memory(d)
    if domain:
        return '', f'domain:{domain}'
    seat = seat_of_home(Path(d).parent)
    return seat, seat or Path(d).parent.name


def owner(path):
    """'global' for global memory, the seat id for a seat's memory or to-dos, '' otherwise."""
    try:
        rp = store.expand_path(path).resolve()
        rel = rp.relative_to(store.home().resolve())
    except (ValueError, OSError):
        return ''
    parts = rel.parts
    if parts[:2] == ('global', 'memory'):
        return 'global'
    if len(parts) >= 2 and parts[0] == 'seats':
        return seat_of_home(store.home() / 'seats' / parts[1]) or f'seat-dir:{parts[1]}'
    if len(parts) >= 2 and parts[0] == 'domains':
        return domain_of(rp)
    return ''


def store_of(path):
    """The memory store a written path belongs to, or None."""
    rp = store.expand_path(path)
    try:
        rp = rp.resolve()
        rp.relative_to(store.home().resolve())
    except (ValueError, OSError):
        return None
    if rp.suffix == '.md' and rp.parent.name == 'memory' and rp.name != 'MEMORY.md':
        return rp.parent
    return None


def is_global(d):
    try:
        return Path(d).resolve() == global_dir().resolve()
    except OSError:
        return False


# ------------------------------------------------------------------ read

def parse(p):
    """(flat frontmatter or None, body). Flat: metadata.* lifted to the top (type, source, ...)."""
    raw, body = front.parse(Path(p).read_text(errors='replace'))
    return (front.flat(raw) if raw is not None else None), body


def parse_raw(p):
    return front.parse(Path(p).read_text(errors='replace'))


def notes(d):
    d = Path(d)
    lexical = Path(os.path.abspath(d))
    domain_root = store.path('domains').absolute()
    in_domain = lexical.is_relative_to(domain_root)
    if in_domain:
        expected = store.home().resolve() / 'domains' / lexical.relative_to(domain_root)
        if d.resolve() != expected or not domain_of(d):
            return []
    return sorted(p for p in d.glob('*.md') if p.name != 'MEMORY.md' and
                  (not in_domain or not p.is_symlink()))


def triggered(fm):
    return bool(fm and (fm.get('when') or fm.get('action')))


def index_content(d):
    rows, later = [], 0
    for p in notes(d):
        fm, _ = parse(p)
        if not fm or not fm.get('name') or redact.SECRET.search(p.read_text(errors='replace')):
            continue  # an entry that looks like it holds a secret stays out of the index (and the native files)
        if triggered(fm):
            later += 1
            continue
        rows.append(f"- [{fm['name']}]({p.name}) — {fm.get('description', '')}")
    if later:
        rows.append(t('memory.triggered-count', n=later))
    return '\n'.join(rows) + ('\n' if rows else '')


def index(d):
    d = Path(d)
    target = store.managed_path(d / 'MEMORY.md', d)
    text = index_content(d)
    if d.exists() and (
            not target.exists() or target.read_text() != text):
        store.write_text(target, text, within=d)
        return True
    return False


# ------------------------------------------------------------------ check

def lint(d):
    from . import todo
    strict_verify = config.policy().get(config.STRICT_READONLY_MEMORY_VERIFY) is True
    errors, warnings = [], []
    d = Path(d)
    glob = is_global(d)
    rules_allowed = glob or bool(domain_memory(d))
    max_notes, max_desc, max_note = config.budget('memory_notes'), config.budget('memory_description'), config.budget('memory_note')
    ns = notes(d)
    plain = [p for p in ns if not triggered(parse(p)[0])]
    if max_notes and len(plain) > max_notes:
        errors.append(t('memory.too-many', n=len(plain), cap=max_notes, dir=d))
    for p in ns:
        fm, body = parse(p)
        if fm is None:
            errors.append(t('memory.no-frontmatter', f=p.name))
            continue
        for key in ('name', 'description', 'type'):
            if not fm.get(key):
                errors.append(t('memory.missing', f=p.name, key=key))
        if fm.get('name') and fm['name'] != p.stem:
            errors.append(t('memory.name-mismatch', f=p.name, name=fm['name']))
        typ = fm.get('type', '')
        if isinstance(typ, str):
            typ = ALIASES.get(typ, typ)
        if not isinstance(typ, str) or (typ and typ not in TYPES):
            errors.append(t('memory.bad-type', f=p.name, type=typ, types=', '.join(TYPES)))
        fields = fm.get('fields')
        if not any(fm.get(k) for k in STALE_KEYS) and not (isinstance(fields, dict) and fields.get('evidence')):
            errors.append(t('memory.no-stale', f=p.name))
        if fm.get('expires') and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(fm['expires'])):
            errors.append(t('memory.bad-date', f=p.name))
        cmd = fm.get('verify')
        if 'verify' in fm and (not isinstance(cmd, str) or (cmd and not shell.is_command(cmd))):
            errors.append(t('memory.verify-not-command', f=p.name))
        elif strict_verify and cmd:
            issue = todo.readonly_verify_issue(cmd)
            if issue:
                errors.append(f'{p.name} — {issue}')
        if max_desc and len(str(fm.get('description', ''))) > max_desc:
            errors.append(t('memory.long-desc', f=p.name, n=len(str(fm['description'])), cap=max_desc))
        size = len(p.read_text(errors='replace'))
        if max_note and size > max_note:
            errors.append(t('memory.too-big', f=p.name, n=size, cap=max_note))
        if redact.SECRET.search(p.read_text(errors='replace')):
            errors.append(t('memory.secret', f=p.name))
        if triggered(fm) or typ == 'rule':
            if not rules_allowed:
                errors.append(t('memory.trigger-not-global', f=p.name))
            else:
                errors += rule_problems(p, fm)
        for m in APPEND.finditer(body):
            warnings.append(t('memory.append', f=p.name, line=body[:m.start()].count('\n') + 1, word=m.group(0)))
        for n, line in enumerate(body.splitlines(), 1):
            m = TODO.search(CODE.sub(' ', line))  # identifiers in `code` are names, not to-dos
            if m:
                warnings.append(t('memory.todo', f=p.name, line=n, word=m.group(0).strip()))
            if not glob and typ != 'decision' and DIRECTIVE.search(line):
                warnings.append(t('memory.directive', f=p.name, line=n, word=DIRECTIVE.search(line).group(0)))
        if typ == 'decision' and not triggered(fm) and not (WHY.search(body) and HOW.search(body)):
            warnings.append(t('memory.why-how', f=p.name))
    idx = d / 'MEMORY.md'
    if idx.exists():
        text = idx.read_text()
        for p in ns:
            fm = parse(p)[0] or {}
            if fm.get('name') and not triggered(fm) and f']({p.name})' not in text:
                errors.append(t('memory.not-indexed', f=p.name))
    return errors, warnings


def rule_problems(p, fm):
    """A declarative rule needs a trigger, registry fields, and examples."""
    out = []
    when = fm.get('when') or {}
    from .rules import declarative_event, extra_regexes
    out.extend(f'{p.name}: {key}: expected {expected}' for key, expected in config.rule_field_problems(fm)
               if key != 'action')
    if not isinstance(when, dict) or not (when.get('pattern') or when.get('match') or when.get('conditions')
                                         or when.get('paths') or fm.get('check')):
        out.append(t('memory.rule-no-when', f=p.name))
    if isinstance(when, dict) and when.get('paths') and (
            not isinstance(when['paths'], list) or not all(isinstance(p, str) for p in when['paths'])):
        out.append(f'{p.name}: when.paths must be a list of path patterns')
    if isinstance(when, dict):
        try:
            declarative_event(when.get('event', 'shell'))
        except ValueError as exc:
            out.append(f'{p.name}: {exc}')
        patterns = [(str(when[k]), re.I | re.S) for k in ('pattern', 'match', 'unless') if when.get(k)]
        patterns.extend(extra_regexes(when.get('paths'), when.get('conditions')))
        for pattern, flags in patterns:
            try:
                re.compile(pattern, flags)
            except re.error as exc:
                out.append(t('memory.rule-regex', f=p.name, err=str(exc)))
    action = fm.get('action', 'remind')
    if action not in ACTIONS:
        out.append(t('memory.rule-action', f=p.name, action=action))
    fields = fm.get('fields') or {}
    if not isinstance(fields, dict):
        fields = {}
    miss = [k for k in ('reversible', 'evidence', 'detect') if not str(fields.get(k, '')).strip()]
    if miss and action in ('block', 'remind'):
        out.append(t('memory.rule-fields', f=p.name, missing=', '.join(miss)))
    examples = fm.get('examples') or {}
    if action in ('block', 'remind') and (not isinstance(examples, dict) or not examples.get('block')):
        out.append(t('memory.rule-examples', f=p.name))
    return out


def after_write(path):
    """Index and check a store after one of its entries was written. Returns (errors, notes, ok): errors must be
    fixed now; notes (warnings, similar or superseded entries) are told without stopping the agent. `ok` is
    False when the entry itself has an error (a secret, a bad header...), and then it is not committed."""
    d = store_of(path)
    if d is None:
        return [], False
    index(d)
    errors, warnings = lint(d)
    name = Path(path).name
    files = {q.name for q in notes(d)}
    mine = [x for x in errors if x.startswith((name + ':', name + '：', name + ' ')) or f' {name}:' in x]
    store_wide = [x for x in errors if not any(f in x for f in files)]  # too many entries, an index out of date...
    problems = mine + store_wide
    notes_ = [w for w in warnings if w.startswith(name)]
    p = Path(path)
    if p.exists():
        notes_ += similar(p)
        if not mine and (is_global(d) or rule_domain(p)) and triggered(parse(p)[0]):
            from . import rules
            domain = rule_domain(p)
            fails = rules.self_test(only={rule_key(p.stem, domain)}, domains=(domain,) if domain else ())
            problems += [t('memory.rule-example-fails', f=name, expect=e, ex=ex) for _, e, ex in fails]
            mark_health(p, bool(fails))
            mine += fails
    return problems, notes_ + superseded(p), not mine and not store_wide


def mark_health(p, failing):
    """Tie a self-test result to the exact rule version and store."""
    from . import rules
    spec = read_rule(p)
    rules.record_health({spec['id']: (rules.content_digest(spec), failing)})


def words_of(text):
    return {w for w in re.findall(r'[a-z0-9]{3,}|[一-鿿]{2,}', str(text).lower())}


def similar(p):
    """A new entry close to an existing one (in its own store or in global memory): update that one instead."""
    if store.git('ls-files', '--error-unmatch', '--', store.rel(p) or str(p)).returncode == 0:
        return []  # not new
    fm = parse(p)[0] or {}
    mine = words_of(f"{fm.get('name', p.stem)} {fm.get('description', '')}".replace('-', ' '))
    if len(mine) < 2:
        return []
    out = []
    me = p.resolve()
    for d in {p.parent.resolve(), global_dir().resolve()}:
        for q in notes(d):
            if q.resolve() == me:
                continue
            f2 = parse(q)[0] or {}
            theirs = words_of(f"{f2.get('name', q.stem)} {f2.get('description', '')}".replace('-', ' '))
            if theirs and len(mine & theirs) / len(mine | theirs) >= 0.5:
                out.append(t('memory.similar', f=p.name, other=q))
    return out[:2]


def superseded(p):
    if not p.exists():
        return []
    fm, _ = parse(p)
    if not fm or fm.get('type') != 'decision' or not fm.get('topic'):
        return []
    out = []
    for q in notes(p.parent):
        if q != p:
            f2, _ = parse(q)
            if f2 and f2.get('topic') == fm['topic'] and f2.get('type') == 'decision':
                out.append(t('memory.same-topic', f=p.name, other=q.name, topic=fm['topic']))
    return out


# ------------------------------------------------------------------ use

def index_text(seat, budget_chars, with_global=True, domain=''):
    parts = []
    for label, d in (('global', global_dir() if with_global else None), ('domain', domain_dir(domain) if domain else None),
                     ('seat', seat_dir(seat) if seat else None)):
        if d is None:
            continue
        idx = d / 'MEMORY.md'
        if label == 'domain':
            body = index_content(d).strip()
        else:
            if stale(d):
                index(d)
            body = idx.read_text().strip() if idx.exists() else ''
        if body:
            parts.append((t(f'memory.index-{label}', dir=d), body.splitlines()))
    if not parts:
        return ''
    # Reserve space for each store before spending any extra on long indexes.
    remaining = max(0, budget_chars - len(parts) + 1)
    allocations = [0] * len(parts)
    sizes = [len('\n'.join([header, *body])) for header, body in parts]
    for n, i in enumerate(sorted(range(len(parts)), key=sizes.__getitem__)):
        allocations[i] = min(sizes[i], remaining // (len(parts) - n))
        remaining -= allocations[i]
    out = []
    for (header, lines), cap in zip(parts, allocations):
        if len(header) > cap:
            continue
        picked, used = [header], len(header)
        for line in lines:
            if used + 1 + len(line) > cap:
                marker = t('memory.index-cut')
                if used + 1 + len(marker) <= cap:
                    picked.append(marker)
                break
            picked.append(line)
            used += len(line) + 1
        out.append('\n'.join(picked))
    return '\n'.join(out)


def stale(d):
    """The index is missing or older than an entry (an entry written or removed outside any hook)."""
    idx = Path(d) / 'MEMORY.md'
    ns = notes(d)
    if not idx.exists():
        return bool(ns)
    try:
        t = idx.stat().st_mtime
        return Path(d).stat().st_mtime > t or any(p.stat().st_mtime > t for p in ns)
    except OSError:
        return True


def names(d):
    return sorted(p.stem for p in notes(d))


RECALL_VERSION = 4  # rebuild entries that lost a directory's trailing slash


def mentions(d):
    d = Path(d)
    cache = store.state('recall', hashlib.sha1(str(d).encode()).hexdigest()[:12] + '.json')
    stamp = [RECALL_VERSION] + [[p.name, p.stat().st_mtime] for p in notes(d)]  # a new matching rule redoes the map
    c = store.read_json(cache, {})
    if c.get('stamp') == stamp:
        return c.get('map', {})
    out = {}
    for p in notes(d):
        fm, body = parse(p)
        if triggered(fm):
            continue
        found = set()
        for a, b in MENTION.findall(body):
            m = (a or b).rstrip('.,;:)')
            if m.endswith(('/', os.sep)) or NUMBER_OR_VERSION.fullmatch(m):
                continue
            if m.startswith('~') and not m.startswith(HOME_PREFIXES):
                continue
            if FILE_SUFFIX.search(m) or m.rsplit('/', 1)[-1] == '.bashrc':
                found.add(m)
        if found:
            out[p.name] = {'mentions': sorted(found), 'name': (fm or {}).get('name', p.stem),
                           'description': (fm or {}).get('description', '')}
    store.write_json(cache, {'stamp': stamp, 'map': out})
    return out


def _mention_matches(m, hay):
    if not m.startswith('~'):
        return any(h and (h.endswith(m) or (len(m) > 6 and m in h)) for h in hay)
    if not m.startswith(HOME_PREFIXES) or m.endswith(('/', os.sep)):
        return False
    # Shell commands retain ~/ while tool paths are expanded. Neither spelling matches a backup or child.
    expanded = str(store.expand_path(m))
    pattern = rf'(?<![\w/])(?:{re.escape(m)}|{re.escape(expanded)})(?![\w/.-])'
    return any(re.search(pattern, h) for h in hay if h and (m in h or expanded in h))


def recall(tool_event, seat, domain=''):
    """Plain entries that mention a path or command the tool call touches: [(store, file, name, description)]."""
    if not config.feature('memory'):
        return []
    tl = tool_event or {}
    hay = [str(store.expand_path(p)) for p in tl.get('paths', [])] + [tl.get('command', '')]
    hits = []
    for d in stores(seat, domain):
        for f, info in mentions(d).items():
            if any(_mention_matches(m, hay) for m in info['mentions']):
                hits.append((str(d), f, info['name'], info['description']))
    return hits


def mark_used(path):
    with store.update_json(store.state('memory-used.json')) as u:
        u[str(Path(path).resolve())] = store.now()


def last_used(path):
    return store.read_json(store.state('memory-used.json'), {}).get(str(Path(path).resolve()), '')


def expired(d):
    out = []
    for p in notes(d):
        fm, _ = parse(p)
        if fm and fm.get('expires') and str(fm['expires']) < store.today():
            out.append((p, str(fm['expires'])))
    return out


def verify_commands(d):
    """(entry, command) for the entries whose verify is a command line; a sentence there is a lint error and is
    never listed for approval nor run."""
    return [(p, fm['verify']) for p in notes(d) for fm in [parse(p)[0]]
            if fm and isinstance(fm.get('verify'), str) and fm['verify'] and shell.is_command(fm['verify'])]


def global_rules():
    return rule_specs(global_dir())


def rule_domain(p):
    """Only files in a domain's own memory directory can define its declarative rules."""
    return domain_memory(store.expand_path(p).resolve().parent)


def domain_memory(directory):
    domain = domain_of(directory)
    expected = store.home().resolve() / 'domains' / domain / 'memory'
    return domain if domain and store.expand_path(directory).resolve() == expected else ''


def rule_key(name, domain=''):
    return f'{domain}:{name}' if domain else name


def read_rule(p):
    p = Path(p)
    text = p.read_text(errors='replace')
    raw, body = front.parse(text)
    fm = front.flat(raw) if raw is not None else None
    if not triggered(fm):
        return None
    spec = spec_of(fm, body, p)
    domain = rule_domain(p)
    if domain:
        if spec['id'] != p.stem:
            raise ValueError('a domain rule name must match its file name')
        if redact.SECRET.search(text):
            raise ValueError('the rule entry looks like it contains a secret')
        spec.update(id=rule_key(p.stem, domain), domain=domain, text=text, problems=rule_problems(p, fm))
    return spec


def rule_specs(directory, domain='', *, managed=False):
    """Read each rule independently so a malformed entry does not affect its neighbors."""
    out = []
    for p in notes(directory):
        try:
            spec = read_rule(store.managed_path(p, directory) if managed else p)
            if spec is not None:
                out.append(spec)
        except Exception as exc:  # one entry that cannot be read never takes the others down
            out.append({'id': rule_key(p.stem, domain), 'domain': domain, 'broken': str(exc), 'file': str(p)})
    return out


def spec_of(fm, body, p):
    when = fm.get('when', {})
    if not isinstance(when, dict):
        raise ValueError(f'when must be a map, not {type(when).__name__}')
    for key in ('pattern', 'match', 'unless'):
        if key in when and not isinstance(when[key], str):
            raise ValueError(f'when.{key}: expected str')
    spec = {'id': fm.get('name') or Path(p).stem, 'on': when.get('event', 'shell'), 'match': when.get('pattern') or when.get('match', ''),
            'unless': when.get('unless', ''), 'paths': when.get('paths', []), 'conditions': when.get('conditions', []),
            'action': fm.get('action', 'remind'), 'message': body.strip(), 'fields': fm.get('fields', {}),
            'examples': fm.get('examples', {}), 'norm': fm.get('norm', ''), 'file': str(p)}
    for k in config.RULE_SCOPE:
        if k in fm:
            spec[k] = fm[k]
    return spec


def safe(name):
    """An entry name as a single file name, never a path."""
    return re.sub(r'[^\w-]+', '-', str(name or '')).strip('-.') or 'note'


def write_note(d, name, description, type_, body, **fields):
    d = Path(d)
    data = {'name': name, 'description': description, 'metadata': {'type': type_}}
    data.update({k: v for k, v in fields.items() if v})
    p = d / f'{name}.md'
    store.write_text(p, '---\n' + front.dump(data) + '\n---\n\n' + body.strip() + '\n', within=d)
    return p


def promote(path):
    """Move a seat's entry into global memory. Returns the new path."""
    src = store.expand_path(path)
    dst = global_dir() / src.name
    store.managed_path(src, src.parent)
    if src.suffix != '.md' or src.name == 'MEMORY.md' or not (
            src.parent.resolve() in {d.resolve() for d in all_stores()} or rule_domain(src)):
        raise ValueError('promote requires a note from a managed memory store')
    store.managed_path(dst, global_dir())
    for directory in (src.parent, global_dir()):
        store.managed_path(directory / 'MEMORY.md', directory)
    folder, folder_dst = src.with_suffix(''), dst.with_suffix('')
    store.managed_path(folder, src.parent)
    store.managed_path(folder_dst, global_dir())
    if dst.exists() or (folder.is_dir() and folder_dst.exists()):
        raise FileExistsError(str(dst))
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.replace(dst)
    if folder.is_dir():
        folder.replace(folder_dst)  # the entry's attachments go with it
    index(src.parent)
    index(dst.parent)
    from . import config, norms
    if config.feature('norms'):
        norms.render(config.config().get('harnesses') or [])
    return dst


def summary(d):
    """One row per entry, for listing and the daily review."""
    rows = []
    for p in notes(d):
        fm, body = parse(p)
        fm = fm or {}
        rows.append({'file': str(p), 'name': fm.get('name', p.stem), 'type': fm.get('type', ''),
                     'description': fm.get('description', ''), 'action': fm.get('action', 'remind') if triggered(fm) else '',
                     'expires': str(fm.get('expires', '')),
                     'verify': fm.get('verify', ''), 'source': fm.get('source', ''), 'size': len(p.read_text(errors='replace')),
                     'last_used': last_used(p)})
    return rows

