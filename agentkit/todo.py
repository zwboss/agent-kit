"""To-dos: one file per seat (~/.agent-kit/seats/<seat>/todo.md), written by that seat.

    - [ ] what to do (one line, short)
      verify: <command>        how to tell it is done: a read-only command,
      open-if: <output>        whose output while the item is still open is this,
      due: YYYY-MM-DD          or a date,
      waiting: user            or: it waits for the user's decision

Done items are deleted, not ticked; history stays in git. Work for another seat goes through governance
(`agent-kit propose --kind crossseat`), which writes it into that seat's file and tells the seat. The daily
run executes a verify command only after the user approved that exact command (`agent-kit todo approve`):
nothing runs unattended because it looks harmless.
"""
import hashlib
import re
import subprocess
import time
from pathlib import Path

from . import config, shell, store
from .i18n import t

ITEM = re.compile(r'^- \[ \] (.+)$')
FIELD = re.compile(r'^\s+(verify|open-if|due|waiting):\s*(.*)$')


def file_of(seat, *, create=True):
    from .memory import seat_home, seat_key
    home = seat_home(seat) if create else store.path('seats', seat_key(seat))
    return home / 'todo.md'


def is_todo_file(path):
    try:
        rp = Path(path).expanduser().resolve()
        rel = rp.relative_to(store.home().resolve())
    except (ValueError, OSError):
        return False
    return rp.name == 'todo.md' and rel.parts[:1] == ('seats',)


def parse(path):
    items, cur = [], None
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    for n, line in enumerate(lines, 1):
        m = ITEM.match(line)
        if m:
            cur = {'title': m.group(1).strip(), 'line': n, 'file': str(path)}
            items.append(cur)
            continue
        f = FIELD.match(line)
        if f and cur is not None:
            cur[f.group(1).replace('-', '_')] = f.group(2).strip()
        elif line.strip() and not line.startswith(' '):
            cur = None
    return items


def lint(path):
    errors = []
    cap_items, cap_chars = config.budget('todo_items'), config.budget('todo_item')
    name = f'{Path(path).parent.name}/todo.md'
    try:
        raw = Path(path).read_text().splitlines()
    except OSError:
        raw = []
    for n, line in enumerate(raw, 1):
        if re.match(r'^- \[[xX]\]', line):
            errors.append(t('todo.ticked', f=name, line=n))
        elif re.match(r'^[-*] (?!\[ \] )', line):
            errors.append(t('todo.bad-item', f=name, line=n))
    items = parse(path)
    for it in items:
        if cap_chars and len(it['title']) > cap_chars:
            errors.append(t('todo.long', f=name, line=it['line'], n=len(it['title']), cap=cap_chars))
        if not (it.get('verify') or it.get('due') or it.get('waiting')):
            errors.append(t('todo.no-done-when', f=name, line=it['line']))
        if it.get('due') and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', it['due']):
            errors.append(t('todo.bad-date', f=name, line=it['line']))
        if it.get('verify') and not shell.is_command(it['verify']):
            errors.append(t('todo.verify-not-command', f=name, line=it['line']))
    if cap_items and len(items) > cap_items:
        errors.append(t('todo.too-many', f=name, n=len(items), cap=cap_items))
    return errors


def mine(seat):
    f = file_of(seat, create=False)
    return parse(store.managed_path(f, f.parent))


def add(seat, title, done_when):
    """Append an item to a seat's file (governance, for cross-seat work). done_when: 'verify: ...' etc."""
    f = file_of(seat)
    store.managed_path(f, f.parent)
    with store.locked(f):
        text = f.read_text() if f.exists() else ''
        store.write_text(f, text.rstrip('\n') + ('\n' if text.strip() else '') + f'- [ ] {title}\n  {done_when}\n',
                         within=f.parent)
    store.commit(f'todo: {f.parent.name} (added by governance)', 'governance', [f])


def approved(cmd):
    """The user approved this exact command for the daily run."""
    digest = hashlib.sha1(cmd.strip().encode()).hexdigest()
    return digest in (config.config().get('approved_commands') or [])


def approve(cmd):
    digest = hashlib.sha1(cmd.strip().encode()).hexdigest()
    with store.update_json(store.path('config.json')) as c:
        c.setdefault('approved_commands', [])
        if digest not in c['approved_commands']:
            c['approved_commands'].append(digest)


def list_id(cmds):
    """The id of a pending list as shown to the user: an approval names it, so a command added since is not in it."""
    return hashlib.sha1('\n'.join(sorted(cmds)).encode()).hexdigest()[:8]


def revoke(cmd):
    digest = hashlib.sha1(cmd.strip().encode()).hexdigest()
    with store.update_json(store.path('config.json')) as c:
        had = digest in (c.get('approved_commands') or [])
        c['approved_commands'] = [x for x in c.get('approved_commands') or [] if x != digest]
    return had


def pending():
    """Verify commands not approved yet, read from the to-do files and memory as they are now (no daily run
    needed before an approval)."""
    from . import memory
    out = []
    for f in all_files():
        for it in parse(f):
            if it.get('verify') and shell.is_command(it['verify']) and not approved(it['verify']) and it['verify'] not in out:
                out.append(it['verify'])
    for d in memory.all_stores():
        for _, cmd in memory.verify_commands(d):
            if not approved(cmd) and cmd not in out:
                out.append(cmd)
    return out


def all_files():
    root = store.path('seats')
    return sorted(p / 'todo.md' for p in root.iterdir() if (p / 'todo.md').exists()) if root.exists() else []


def seat_of_file(f):
    from .memory import seat_of_home
    return seat_of_home(Path(f).parent)


def workdir(seat):
    """Where a seat's verify commands run: its project, else where its latest session worked."""
    if seat.startswith('dir:') and Path(seat[4:]).is_dir():
        return seat[4:]
    from .transcripts import sessions_of
    s = (sessions_of(seat, 1) or [{}])[0]
    return s.get('cwd') if s.get('cwd') and Path(s['cwd']).is_dir() else None


def run_verify(cmd, seat):
    """(exit code, trimmed stdout) of an approved verify command, run in the seat's directory."""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60, cwd=workdir(seat) if seat else None,
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout.strip() or p.stderr.strip()[-200:]
    except subprocess.TimeoutExpired:
        return -1, '(timeout)'


def check_all(seats=None):
    """Daily: run verify commands, flag due dates and stale items. Returns result rows."""
    seen_file = store.state('todo-seen.json')
    seen = store.read_json(seen_file, {})
    stale_days = config.budget('todo_stale_days') or 7
    rows = []
    targets = ((seat_of_file(f), f) for f in all_files()) if seats is None else (
        (seat, file_of(seat, create=False)) for seat in seats)
    for seat, f in targets:
        if not f.exists():
            continue
        store.managed_path(f, f.parent)
        for it in parse(f):
            key = hashlib.sha1(f"{f}|{it['title']}".encode()).hexdigest()[:16]
            first = seen.setdefault(key, time.time())
            base = dict(file=str(f), seat=seat, title=it['title'][:120])
            if it.get('verify') and not shell.is_command(it['verify']):
                rows.append(dict(base, state='invalid', output=it['verify'][:200]))  # a sentence: never run
            elif it.get('verify'):
                if not approved(it['verify']):
                    rows.append(dict(base, state='unapproved', output=it['verify'][:200], cmd=it['verify']))
                    continue
                code, out = run_verify(it['verify'], seat)
                state = 'error' if code != 0 else 'open' if out == it.get('open_if', '') else 'changed'
                rows.append(dict(base, state=state, output=out[-200:]))
            elif it.get('due'):
                rows.append(dict(base, state='due' if it['due'] <= store.today() else 'open', output=it['due']))
            elif not it.get('waiting') and time.time() - first > stale_days * 86400:
                rows.append(dict(base, state='stale', output=''))
    store.write_json(seen_file, seen)
    return rows


def reassign(seat_from, seat_to):
    """Move a dropped seat's open items into another seat's file."""
    src, dst = file_of(seat_from), file_of(seat_to)
    if not src.exists() or not src.read_text().strip():
        return
    moved = src.read_text().strip()
    text = dst.read_text() if dst.exists() else ''
    store.write_text(dst, text.rstrip('\n') + ('\n' if text.strip() else '') + moved + '\n')
    store.write_text(src, '')
    store.commit(f'todo: items of {src.parent.name} go to {dst.parent.name}', 'governance', [src, dst])
