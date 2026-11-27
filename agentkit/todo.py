"""To-dos: one file for the whole machine (global/todo.md) and one per project, sections per seat.

    ## <seat>
    - [ ] what to do (one line, short)
      verify: <command>        how to tell it is done: a read-only command,
      open-if: <output>        whose output while the item is still open is this,
      due: YYYY-MM-DD          or a date,
      waiting: user            or: it waits for the user's decision

Done items are deleted, not ticked; history stays in git. The daily run executes only read-only or
user-approved verify commands and tells the owning seat what changed.
"""
import hashlib
import re
import subprocess
import time
from pathlib import Path

from . import config, store
from .i18n import t

ITEM = re.compile(r'^- \[ \] (.+)$')
FIELD = re.compile(r'^\s+(verify|open-if|due|waiting):\s*(.*)$')


def global_file():
    return store.path('global', 'todo.md')


def project_file(root):
    from .memory import project_home
    return project_home(root) / 'todo.md'


def files(project_root=None):
    out = [global_file()]
    if project_root:
        out.append(project_file(project_root))
    return out


def is_todo_file(path):
    try:
        rp = Path(path).expanduser().resolve()
        rp.relative_to(store.home().resolve())
    except (ValueError, OSError):
        return False
    return rp.name == 'todo.md'


def section_of(seat):
    kind, _, key = seat.partition(':')
    return key if kind == 'name' else Path(key).name


def parse(path):
    items, section, cur = [], None, None
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    for n, line in enumerate(lines, 1):
        if line.startswith('## '):
            section, cur = line[3:].strip(), None
            continue
        m = ITEM.match(line)
        if m:
            cur = {'section': section, 'title': m.group(1).strip(), 'line': n, 'file': str(path)}
            items.append(cur)
            continue
        f = FIELD.match(line)
        if f and cur is not None:
            cur[f.group(1).replace('-', '_')] = f.group(2).strip()
        elif line.strip() and not line.startswith(' ') and cur is not None:
            cur = None
    return items


def known_sections():
    from . import seats
    reg = seats.registry()
    names = {section_of(s) for s in reg['seats']} | {section_of(s) for s in seats.named_in_policy()}
    if reg.get('governance'):
        names.add(section_of(reg['governance']))
    return names


def lint(path):
    errors = []
    cap_items, cap_chars = config.budget('todo_items'), config.budget('todo_item')
    sections = known_sections()
    count = {}
    try:
        raw = Path(path).read_text().splitlines()
    except OSError:
        raw = []
    for n, line in enumerate(raw, 1):
        if re.match(r'^- \[[xX]\]', line):
            errors.append(t('todo.ticked', f=Path(path).name, line=n))
        elif re.match(r'^[-*] (?!\[ \] )', line):
            errors.append(t('todo.bad-item', f=Path(path).name, line=n))
    for it in parse(path):
        name = Path(path).name
        if it['section'] is None:
            errors.append(t('todo.no-section', f=name, line=it['line']))
        elif sections and it['section'] not in sections:
            errors.append(t('todo.unknown-section', f=name, line=it['line'], section=it['section']))
        count[it['section']] = count.get(it['section'], 0) + 1
        if cap_chars and len(it['title']) > cap_chars:
            errors.append(t('todo.long', f=name, line=it['line'], n=len(it['title']), cap=cap_chars))
        if not (it.get('verify') or it.get('due') or it.get('waiting')):
            errors.append(t('todo.no-done-when', f=name, line=it['line']))
        if it.get('due') and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', it['due']):
            errors.append(t('todo.bad-date', f=name, line=it['line']))
    for sec, k in count.items():
        if cap_items and sec and k > cap_items:
            errors.append(t('todo.too-many', f=Path(path).name, section=sec, n=k, cap=cap_items))
    return errors


def after_write(path, who):
    if not is_todo_file(path):
        return []
    problems = lint(path)
    store.commit(f'todo: {Path(path).parent.name}/{Path(path).name}', who)
    return problems


def mine(seat, project_root):
    sec = section_of(seat)
    return [it for f in files(project_root) for it in parse(f) if it['section'] == sec]


def approved(cmd):
    from .rules import read_only
    digest = hashlib.sha1(cmd.strip().encode()).hexdigest()
    return read_only(cmd) or digest in (config.config().get('approved_commands') or [])


def approve(cmd):
    digest = hashlib.sha1(cmd.strip().encode()).hexdigest()
    with store.update_json(store.path('config.json')) as c:
        c.setdefault('approved_commands', [])
        if digest not in c['approved_commands']:
            c['approved_commands'].append(digest)


def all_files():
    out = [global_file()]
    root = store.path('projects')
    if root.exists():
        out += sorted(p / 'todo.md' for p in root.iterdir() if (p / 'todo.md').exists())
    return out


def check_all():
    """Daily: run verify commands, flag due dates and stale items. Returns result rows."""
    seen_file = store.state('todo-seen.json')
    seen = store.read_json(seen_file, {})
    stale_days = config.budget('todo_stale_days') or 7
    rows = []
    for f in all_files():
        for it in parse(f):
            key = hashlib.sha1(f"{f}|{it['section']}|{it['title']}".encode()).hexdigest()[:16]
            first = seen.setdefault(key, time.time())
            base = dict(file=str(f), section=it['section'], title=it['title'][:120])
            if it.get('verify'):
                if not approved(it['verify']):
                    rows.append(dict(base, state='unapproved', output=it['verify'][:200]))
                    continue
                try:
                    p = subprocess.run(it['verify'], shell=True, capture_output=True, text=True, timeout=60)
                    out = p.stdout.strip()
                except subprocess.TimeoutExpired:
                    out = '(timeout)'
                state = 'open' if out == it.get('open_if', '') else 'changed'
                rows.append(dict(base, state=state, output=out[-200:]))
            elif it.get('due'):
                rows.append(dict(base, state='due' if it['due'] <= store.today() else 'open', output=it['due']))
            elif not it.get('waiting') and time.time() - first > stale_days * 86400:
                rows.append(dict(base, state='stale', output=''))
    store.write_json(seen_file, seen)
    return rows


def reassign(section_from, section_to, project_root=None):
    """Move a dropped seat's open items under another section (the governance seat's)."""
    for f in files(project_root) if project_root else all_files():
        if not f.exists():
            continue
        lines = f.read_text().splitlines()
        out, moved, inside = [], [], False
        for line in lines:
            if line.startswith('## '):
                inside = line[3:].strip() == section_from
                if inside:
                    continue
            if inside:
                moved.append(line)
            else:
                out.append(line)
        if moved:
            if f'## {section_to}' not in out:
                out += ['', f'## {section_to}']
            i = out.index(f'## {section_to}') + 1
            out[i:i] = [x for x in moved if x.strip()]
            store.write_text(f, '\n'.join(out) + '\n')
    store.commit(f'todo: items of {section_from} go to {section_to}')
