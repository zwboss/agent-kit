"""Memory: facts from working together, one file per fact, a global store and one store per project.

A note is Markdown with frontmatter:
    ---
    name: short-slug            (equals the file name)
    description: one line       (shown in the index; keep it short)
    metadata:
      type: user | decision | project | reference
    verify: <command>           \\
    expires: YYYY-MM-DD          | at least one: what makes this note wrong
    source: <who decided, when>  |
    evidence: <path>            /
    topic: optional-topic       (decisions on the same topic are compared)
    ---
Rules never live in memory: a line that reads like a rule goes to the norms. MEMORY.md is generated.
"""
import hashlib
import json
import re
from pathlib import Path

from . import config, store
from .i18n import t

TYPES = ('user', 'decision', 'project', 'reference')
STALE_KEYS = ('verify', 'expires', 'source', 'evidence')
APPEND = re.compile(r'已改为|改为了|之前是|此前的规则|已被取代|已推翻|superseded|replaces the earlier|previously|no longer applies|'
                    r'was changed to', re.I)
TODO = re.compile(r'^\s*[-*\s]*\**\s*(Next|TODO|下一步|待办)\**\s*[:：]|\bnext steps?\b|\bTODO\b|待处理|尚未完成', re.I)
DIRECTIVE = re.compile(r'不要|不能|禁止|必须|一律|务必|绝不|\b[Nn]ever\b|\b[Aa]lways\b|\b[Mm]ust\b')
SECRET = re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}\b|'
                    r'\bsk-[A-Za-z0-9_-]{20,}\b|\bxox[abprs]-[A-Za-z0-9-]{10,}\b')
MENTION = re.compile(r'`([^`\s]{3,120})`|(?<![\w`])((?:~|/)[\w.@+-]+(?:/[\w.@+-]+)+)')


def global_dir():
    return store.path('global', 'memory')


def project_key(root):
    root = str(Path(root).resolve())
    return f'{Path(root).name}-{hashlib.sha1(root.encode()).hexdigest()[:6]}'


def project_home(root):
    d = store.path('projects', project_key(root))
    meta = d / 'project.json'
    if not meta.exists():
        store.write_json(meta, {'root': str(Path(root).resolve())})
    return d


def project_dir(root):
    return project_home(root) / 'memory'


def stores(project_root=None):
    out = [global_dir()]
    if project_root:
        out.append(project_dir(project_root))
    return out


def parse(p):
    text = Path(p).read_text(errors='replace')
    m = re.match(r'---\n(.*?)\n---\n?', text, re.S)
    if not m:
        return None, text
    fm = {}
    for line in m.group(1).splitlines():
        k = re.match(r'\s*([A-Za-z_]+):\s*(.*)$', line)
        if k and k.group(2).strip():
            fm[k.group(1)] = k.group(2).strip().strip('"').replace('\\"', '"')
    return fm, text[m.end():]


def notes(d):
    d = Path(d)
    return sorted(p for p in d.glob('*.md') if p.name != 'MEMORY.md') if d.exists() else []


def index(d):
    d = Path(d)
    rows = []
    for p in notes(d):
        fm, _ = parse(p)
        if fm and fm.get('name'):
            rows.append(f"- [{fm['name']}]({p.name}) — {fm.get('description', '')}")
    text = '\n'.join(rows) + ('\n' if rows else '')
    target = d / 'MEMORY.md'
    if d.exists() and (not target.exists() or target.read_text() != text):
        store.write_text(target, text)
        return True
    return False


def lint(d):
    errors, warnings = [], []
    d = Path(d)
    max_notes, max_desc, max_note = config.budget('memory_notes'), config.budget('memory_description'), config.budget('memory_note')
    ns = notes(d)
    if max_notes and len(ns) > max_notes:
        errors.append(t('memory.too-many', n=len(ns), cap=max_notes, dir=d))
    names = {}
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
        if fm.get('type') == 'feedback':
            errors.append(t('memory.rule-type', f=p.name))
        elif fm.get('type') and fm['type'] not in TYPES:
            errors.append(t('memory.bad-type', f=p.name, type=fm['type'], types=', '.join(TYPES)))
        if not any(fm.get(k) for k in STALE_KEYS):
            errors.append(t('memory.no-stale', f=p.name))
        if fm.get('expires') and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', fm['expires']):
            errors.append(t('memory.bad-date', f=p.name))
        if max_desc and len(fm.get('description', '')) > max_desc:
            errors.append(t('memory.long-desc', f=p.name, n=len(fm['description']), cap=max_desc))
        size = len(p.read_text(errors='replace'))
        if max_note and size > max_note:
            errors.append(t('memory.too-big', f=p.name, n=size, cap=max_note))
        if SECRET.search(body):
            errors.append(t('memory.secret', f=p.name))
        for m in APPEND.finditer(body):
            warnings.append(t('memory.append', f=p.name, line=body[:m.start()].count('\n') + 1, word=m.group(0)))
        for n, line in enumerate(body.splitlines(), 1):
            m = TODO.search(line)
            if m:
                warnings.append(t('memory.todo', f=p.name, line=n, word=m.group(0).strip()))
            if fm.get('type') != 'decision' and DIRECTIVE.search(line):
                warnings.append(t('memory.directive', f=p.name, line=n, word=DIRECTIVE.search(line).group(0)))
        names[p.stem] = body
    idx = d / 'MEMORY.md'
    if idx.exists():
        text = idx.read_text()
        for p in ns:
            if p.stem in names and (parse(p)[0] or {}).get('name') and f']({p.name})' not in text:
                errors.append(t('memory.not-indexed', f=p.name))
    return errors, warnings


def store_of(path):
    """The memory store a path belongs to, or None."""
    try:
        rp = Path(path).expanduser().resolve()
        rp.relative_to(store.home().resolve())
    except (ValueError, OSError):
        return None
    if rp.suffix == '.md' and rp.parent.name == 'memory' and rp.name != 'MEMORY.md':
        return rp.parent
    return None


def after_write(path, who):
    """Index, check and commit after a note was written. Returns the problems the writer must fix."""
    d = store_of(path)
    if d is None:
        return []
    index(d)
    errors, warnings = lint(d)
    store.commit(f'memory: {Path(path).name}', who)
    name = Path(path).name
    problems = errors + [w for w in warnings if w.startswith(name)]
    problems += superseded(Path(path))
    return problems


def superseded(p):
    """Decisions on the same topic: the newer one should replace the older, not sit beside it."""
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


def index_text(project_root, budget_chars):
    """The index lines a session starts with: global, then this project's."""
    parts = []
    for label, d in (('global', global_dir()), ('project', project_dir(project_root) if project_root else None)):
        if d is None:
            continue
        idx = d / 'MEMORY.md'
        if not idx.exists() and notes(d):
            index(d)
        if idx.exists() and idx.read_text().strip():
            parts.append(t(f'memory.index-{label}', dir=d) + '\n' + idx.read_text().strip())
    text = '\n'.join(parts)
    if budget_chars and len(text) > budget_chars:
        text = text[:budget_chars].rsplit('\n', 1)[0] + '\n' + t('memory.index-cut')
    return text


def mentions(d):
    """note file -> set of paths/commands it mentions, cached by the store's modification time."""
    d = Path(d)
    cache = store.state('recall', hashlib.sha1(str(d).encode()).hexdigest()[:12] + '.json')
    stamp = max((p.stat().st_mtime for p in notes(d)), default=0)
    c = store.read_json(cache, {})
    if c.get('stamp') == stamp:
        return c.get('map', {})
    out = {}
    for p in notes(d):
        fm, body = parse(p)
        found = set()
        for a, b in MENTION.findall(body):
            m = (a or b).rstrip('.,;:)')
            if '/' in m or re.search(r'\.\w{1,5}$', m):
                found.add(m)
        if found:
            out[p.name] = {'mentions': sorted(found), 'name': (fm or {}).get('name', p.stem),
                           'description': (fm or {}).get('description', '')}
    store.write_json(cache, {'stamp': stamp, 'map': out})
    return out


def recall(tool_event, project_root):
    """Notes that mention a path or command the tool call touches: [(store, note, name, description)]."""
    tl = tool_event or {}
    hay = [str(Path(p).expanduser()) for p in tl.get('paths', [])] + [tl.get('command', '')]
    hits = []
    for d in stores(project_root):
        for f, info in mentions(d).items():
            for m in info['mentions']:
                mm = str(Path(m).expanduser()) if m.startswith('~') else m
                if any(h and (h.endswith(mm) or (len(mm) > 6 and mm in h)) for h in hay):
                    hits.append((str(d), f, info['name'], info['description']))
                    break
    return hits


def expired(d):
    out = []
    for p in notes(d):
        fm, _ = parse(p)
        if fm and fm.get('expires') and fm['expires'] < store.today():
            out.append((p, fm['expires']))
    return out


def verify_commands(d):
    out = []
    for p in notes(d):
        fm, _ = parse(p)
        if fm and fm.get('verify'):
            out.append((p, fm['verify']))
    return out


def all_stores():
    out = [global_dir()]
    root = store.path('projects')
    if root.exists():
        out += sorted(p / 'memory' for p in root.iterdir() if (p / 'memory').exists())
    return out


def write_note(d, name, description, type_, body, **fields):
    """Used by the importer and the CLI: write one note in the house format."""
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    lines = ['---', f'name: {name}', f'description: {json.dumps(description, ensure_ascii=False)}', 'metadata:', f'  type: {type_}']
    lines += [f'{k}: {v}' for k, v in fields.items() if v]
    store.write_text(d / f'{name}.md', '\n'.join(lines) + '\n---\n\n' + body.strip() + '\n')
    return d / f'{name}.md'
