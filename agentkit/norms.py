"""Norms: what to always do or never do. Two levels, the upper one wins: the global norms
(~/.agent-kit/norms.md) and the project's AGENTS.md. Every session reads them in full, so they are short.

The global norms are written once and rendered into each harness's own always-loaded file, inside a
marked block (Claude Code ~/.claude/CLAUDE.md, Codex ~/.codex/AGENTS.md, Antigravity ~/.gemini/GEMINI.md),
so they survive compaction the way native instructions do. Text outside the block is the user's and is
never touched.
"""
import hashlib
import os
import re
from pathlib import Path

from . import config, store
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
        rp = Path(path).expanduser().resolve()
    except OSError:
        return None
    if rp == global_file().resolve():
        return 'global'
    if project_root and rp.parent == Path(project_root).resolve() and rp.name in ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md'):
        return 'project'
    if rp in {p.expanduser().resolve() for p in native_targets().values()}:
        return 'native'
    return None


def problems(path, which):
    p = Path(path)
    try:
        text = p.read_text()
    except OSError:
        return []
    if which == 'native':
        text = BLOCK.sub('', text)
        which = 'project'  # the user's own text outside the block: cleanliness only, no size budget
        cap = None
    else:
        cap = config.budget('global_norms' if which == 'global' else 'project_norms')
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


def render(harnesses=None):
    """Write the global norms into each installed harness's native file, inside the managed block."""
    src = global_file()
    text = src.read_text().strip() if src.exists() else ''
    block = f'{BEGIN}\n{text}\n{END}'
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
            store.write_text(target, new)
            done.append(str(target))
    return done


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


def changes(s, project_root, record_only=False):
    """Norm files changed since this session last saw them: [(path, text)]."""
    seen = s.setdefault('norms_seen', {})
    out = []
    for f in watched(project_root):
        d = digest(f)
        if d and seen.get(str(f)) != d:
            if not record_only and str(f) in seen:
                out.append((f, Path(f).read_text()))
            seen[str(f)] = d
    return out


def session_text(harness, project_root):
    """Norms a session must be given at start because the harness will not load them by itself."""
    parts = []
    g = global_file()
    if g.exists() and g.read_text().strip() and not rendered(harness):
        parts.append(t('norms.global-inject') + '\n' + g.read_text().strip())
    if harness == 'claude' and project_root:
        agents, claude_md = Path(project_root) / 'AGENTS.md', Path(project_root) / 'CLAUDE.md'
        if agents.exists() and not claude_md.exists():
            parts.append(t('norms.project-inject', f=agents) + '\n' + agents.read_text().strip())
    return parts


# ------------------------------------------------------------------ norms are the top layer: what enforces each one

REF = re.compile(r'[（(]\s*(?:规则|rules?)\s*[:：]\s*([A-Za-z0-9_.,\s-]+)[)）]', re.I)
EXTERNAL = re.compile(r'[（(][^()（）]*(?:hook|钩子|代码|code)[^()（）]*(?:检查|拦截|check|enforced)[^()（）]*[)）]', re.I)
ITEM = re.compile(r'^\s*(?:[-*]|\d+\.)\s+(.+)$')
STRENGTH = {'block': 4, 'remind': 3, 'trial': 2, 'off': 1}


def items(path):
    """Norm items (list lines) of a norms file: [(line, text, [rule ids], external)]."""
    try:
        text = BLOCK.sub('', Path(path).read_text())
    except OSError:
        return []
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        m = ITEM.match(line)
        if not m:
            continue
        refs = [x.strip() for r in REF.findall(line) for x in r.split(',') if x.strip()]
        out.append((n, m.group(1).strip(), refs, bool(EXTERNAL.search(line))))
    return out


def coverage(project_root=None, rule_list=None):
    """Each norm item with the strength it actually has: block | remind | trial | external | text | broken."""
    from . import rules as rules_mod
    by_id = {r.id: r for r in (rule_list if rule_list is not None else rules_mod.all_rules())}
    rows = []
    for f in [global_file()] + project_files(project_root):
        for n, text, refs, external in items(f):
            missing = [r for r in refs if r not in by_id]
            live = [by_id[r].action for r in refs if r in by_id]
            if missing:
                force = 'broken'
            elif live:
                force = max(live, key=lambda a: STRENGTH.get(a, 0))
            else:
                force = 'external' if external else 'text'
            rows.append({'file': str(f), 'line': n, 'text': text[:160], 'rules': refs, 'missing': missing, 'force': force})
    return rows
