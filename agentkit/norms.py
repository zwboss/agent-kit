"""Norms: what to always do or never do. Two levels, the upper one wins: the global norms
(~/.agent-kit/norms.md) and the project's AGENTS.md. Every session reads them in full, so they are short.

The global norms, and the index of global memory below them, are written once and rendered into each
harness's own always-loaded file, inside a marked block (Claude Code ~/.claude/CLAUDE.md, Codex
~/.codex/AGENTS.md, Antigravity ~/.gemini/GEMINI.md), so they come back after compaction the way native
instructions do. Text outside the block is the user's and is never touched.

Norms carry no rule ids. A rule names the norm it enforces (its `norm` field: a phrase of that norm), and
`agent-kit norms list` shows each norm with the strength it really has.
"""
import hashlib
import os
import re
from pathlib import Path

from . import config, i18n, store, wildcards
from .i18n import t

BEGIN = '<!-- agent-kit:begin — generated from ~/.agent-kit/norms.md; edit that file, not this block -->'
END = '<!-- agent-kit:end -->'
BLOCK = re.compile(re.escape(BEGIN.split(' —')[0]) + r'.*?' + re.escape(END), re.S)
HISTORY = re.compile(r'已改为|之前是|原来是|此前|曾经|后来|上次|这次|当时|\bused to\b|\bpreviously\b|\bwas changed\b|\bno longer\b|'
                     r'\bthis time\b|\blast time\b', re.I)
DATE = re.compile(r'20\d\d-\d\d-\d\d|(?<![\d.])1[0-2]-[0-3]\d(?![\d.])|\d{1,2} ?月 ?\d{1,2} ?日')
HASH = re.compile(r'(?<![\w/.-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w/.-])')


def global_file():
    return store.path('norms.md')


def project_files(root):
    if not root:
        return []
    return [Path(root) / n for n in ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md') if (Path(root) / n).exists()]


def native_targets():
    codex_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    return {'claude': Path.home() / '.claude' / 'CLAUDE.md', 'codex': codex_home / 'AGENTS.md',
            'antigravity': Path.home() / '.gemini' / 'GEMINI.md'}


def kind(path, project_root=None):
    """'global' | 'project' | 'native' | None"""
    try:
        rp = store.expand_path(path).resolve()
    except OSError:
        return None
    if rp == global_file().resolve():
        return 'global'
    from . import memory
    domain = memory.domain_of(rp)
    if domain and rp == store.home().resolve() / 'domains' / domain / 'norms.md':
        return 'domain'
    if project_root and rp.parent == Path(project_root).resolve() and rp.name in ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md'):
        return 'project'
    if rp in {store.expand_path(p).resolve() for p in native_targets().values()}:
        return 'native'
    return None


def fixed(p):
    """Norm files whose text is fixed elsewhere (policy "norms_fixed", globs; a project file under a contract,
    say): nobody here can shorten or clean them, so they are not checked."""
    p = store.expand_path(p)
    names = {str(p), os.path.realpath(p)}  # whichever way the path is written
    globs = [str(Path(pattern)) for g in config.policy().get('norms_fixed') or []
             if (pattern := config.expanded_path(g))]
    return any(wildcards.matches(n, g) or wildcards.matches(n, os.path.realpath(g)) for n in names for g in globs)


def problems(path, which):
    p = Path(path)
    try:
        text = p.read_text()
    except OSError:
        return []
    if which != 'global' and fixed(p):
        return []
    if which == 'native':
        text = BLOCK.sub('', text)
        which = 'project'  # the user's own text outside the block: cleanliness only, no size budget
        cap = None
    else:
        cap = config.budget(f'{which}_norms')
        if which == 'domain':
            cap = cap or 1000
    out = []
    if cap and len(text) > cap:
        out.append(t('norms.too-big', f=p.name, n=len(text), cap=cap))
    if not config.policy().get('norms_clean_check', True):
        return out
    line_cap = config.budget('norm_line') or 340
    for n, line in enumerate(text.splitlines(), 1):
        bare = re.sub(r'`[^`]*`|"[^"]*"|“[^”]*”', ' ', line)
        if len(line) > line_cap:
            out.append(t('norms.long-line', f=p.name, line=n, n=len(line)))
        for rx, key in ((DATE, 'norms.date'), (HASH, 'norms.hash'), (HISTORY, 'norms.history')):
            m = rx.search(bare)
            if m:
                out.append(t(key, f=p.name, line=n, word=m.group(0)))
    return out


def block_text():
    from . import memory
    src = global_file()
    text = src.read_text().strip() if src.exists() else ''
    if config.feature('memory'):
        idx = memory.global_dir() / 'MEMORY.md'
        rows = idx.read_text().strip() if idx.exists() else ''
        if rows:
            text += '\n\n' + t('norms.global-memory', dir=memory.global_dir()) + '\n' + rows
    return f'{BEGIN}\n{text}\n{END}'


def render(harnesses=None):
    """Write the global norms and the global memory index into each installed harness's native file,
    inside the managed block."""
    block = block_text()
    done = []
    for name, target in native_targets().items():
        if harnesses is not None and name not in harnesses:
            continue
        try:
            old = target.read_text() if target.exists() else ''
        except OSError:
            continue
        new = BLOCK.sub(lambda _: block, old) if BLOCK.search(old) else (block + ('\n\n' + old if old.strip() else '\n'))
        if new != old:
            store.write_text(target, new, within=target.parent)
            done.append(str(target))
    return done


def stale(harnesses):
    """Native copies whose block differs from what norms.md and global memory would render now."""
    block = block_text()
    out = []
    for name in harnesses or []:
        target = native_targets().get(name)
        try:
            m = BLOCK.search(target.read_text()) if target and target.exists() else None
        except OSError:
            continue
        if m and m.group(0) != block:
            out.append(name)
    return out


def rendered(harness):
    target = native_targets().get(harness)
    try:
        return bool(target and BLOCK.search(target.read_text()))
    except OSError:
        return False


def digest(p):
    try:
        return hashlib.sha256(Path(p).read_bytes()).hexdigest()
    except OSError:
        return ''


def watched(project_root):
    return [global_file()] + project_files(project_root)


def key(p):
    return os.path.realpath(p)


def changes(s, project_root, record_only=False, deliver=None):
    """Norm files changed (or created) since this session last saw them: [(path, text)]. A file this
    session wrote itself is already recorded (hook.saw_own_write)."""
    seen = s.setdefault('norms_seen', {})
    started = s.get('norms_started', False)
    out = []
    for f in watched(project_root):
        d = digest(f)
        k = key(f)
        if d and seen.get(k) != d:
            if not record_only and (k in seen or started):
                text = Path(f).read_text()
                if deliver is not None and not deliver(f, text):
                    continue
                out.append((f, text))
            seen[k] = d
    s['norms_started'] = True
    return out


def session_text(harness, project_root):
    """Norms a session must be given at start because the harness will not load them by itself."""
    return [part for _, part in session_parts(harness, project_root) if part]


def session_parts(harness, project_root):
    """A None body means the harness already loads the norm."""
    parts = []
    g = global_file()
    if g.exists() and g.read_text().strip():
        parts.append((g, None if rendered(harness) else t('norms.global-inject') + '\n' + g.read_text().strip()))
    if project_root:
        files = project_files(project_root)
        loaded = [f for f in files if f.name in NATIVE_PROJECT.get(harness, ())]
        seen = {f.read_text().strip() for f in loaded}
        for f in files:
            if f in loaded:
                parts.append((f, None))
                continue
            text = f.read_text().strip()
            if not text:
                continue
            if text in seen or re.fullmatch(r'@\S+\.md', text):
                parts.append((f, None))
                continue  # the same text, or only a pointer to a file the harness loads
            seen.add(text)
            parts.append((f, t('norms.project-inject', f=f) + '\n' + text))
    return parts


NATIVE_PROJECT = {'claude': ('CLAUDE.md',), 'codex': ('AGENTS.md',), 'antigravity': ('GEMINI.md', 'AGENTS.md')}


# ------------------------------------------------------------------ norms are the top layer: what enforces each one

EXTERNAL = re.compile(r'[（(][^()（）]*(?:hook|钩子|代码|code)[^()（）]*(?:检查|拦截|check|enforced)[^()（）]*[)）]', re.I)
ITEM = re.compile(r'^\s*(?:[-*]|\d+\.)\s+(.+)$')
STRENGTH = {'block': 4, 'remind': 3, 'trial': 2, 'off': 1}


def items(path):
    """Norm items of a norms file: list lines and plain paragraph lines (not headings, comments or the
    generated block): [(line, text, external)]."""
    try:
        text = BLOCK.sub('', Path(path).read_text())
    except OSError:
        return []
    text = re.sub(r'<!--.*?-->', lambda m: '\n' * m.group(0).count('\n'), text, flags=re.S)
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith(('#', '>', '|', '```')):
            continue
        m = ITEM.match(line)
        body = (m.group(1) if m else line).strip()
        out.append((n, body, bool(EXTERNAL.search(line))))
    return out


def phrase(rule):
    return t(rule.norm) if rule.norm in i18n.M else rule.norm


def phrases(rule):
    """Match norms written in any language, even after the display language changes."""
    if not rule.norm:
        return ()
    if rule.norm in i18n.M:
        return tuple(p for p in i18n.M[rule.norm] if isinstance(p, str) and p)
    return (rule.norm,)


def squash(text):
    return re.sub(r'[\s`*_，,。.；;：:“”"\'（）()]+', '', text).lower()


def _flat_phrases(rule):
    return [s for s in (squash(p) for p in phrases(rule)) if s]


def orphans(project_root=None, rule_list=None):
    """Rules (not the built-in ones) whose `norm` names a norm that is not there any more."""
    from . import rules as rules_mod
    texts = [squash(text) for f in [global_file()] + project_files(project_root) for _, text, _ in items(f)]
    rs = rule_list if rule_list is not None else rules_mod.all_rules()
    return [r for r in rs if r.norm and r.source != 'builtin'
            and not any(p in text for p in _flat_phrases(r) for text in texts)]


def coverage(project_root=None, rule_list=None):
    """Each norm item with the strength it actually has: block | remind | trial | external | text."""
    from . import rules as rules_mod
    rs = rule_list if rule_list is not None else rules_mod.all_rules()
    patterns = [(r, _flat_phrases(r)) for r in rs if r.norm and r.action != 'off']
    rows = []
    for f in [global_file()] + project_files(project_root):
        for n, text, external in items(f):
            flat = squash(text)
            live = [r for r, options in patterns if any(p in flat for p in options)]
            if live:
                force = max((r.action for r in live), key=lambda a: STRENGTH.get(a, 0))
            else:
                force = 'external' if external else 'text'
            rows.append({'file': str(f), 'line': n, 'text': text[:160], 'rules': [r.id for r in live], 'force': force})
    return rows
