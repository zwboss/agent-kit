"""To-dos: one file per seat (~/.agent-kit/seats/<seat>/todo.md), written by that seat.

    - [ ] what to do (one line, short)
      verify: <command>        how to tell it is done: a read-only command,
      open-if: <output>        whose output while the item is still open is this,
      due: YYYY-MM-DD          or the expected completion date,
      waiting: user            or: it waits for the user's decision
      after: <dependency>      what comes before this item or what non-user dependency it waits for

Done items are deleted, not ticked; history stays in git. Work for another seat goes through governance
(`agent-kit propose --kind crossseat`), which writes it into that seat's file and tells the seat. The daily
run requires approval of each exact command (`agent-kit todo approve`) by default. Users can opt into
automatic approval of a restricted set of read-only checks.
"""
import hashlib
import os
import re
import subprocess
import time
from datetime import date
from pathlib import Path

from . import config, shell, store
from .i18n import t

ITEM = re.compile(r'^- \[ \] (.+)$')
FIELD = re.compile(r'^\s+(verify|open-if|due|waiting|after):\s*(.*)$')


def file_of(seat, *, create=True):
    from .memory import seat_home, seat_key
    home = seat_home(seat) if create else store.path('seats', seat_key(seat))
    return home / 'todo.md'


def is_todo_file(path):
    try:
        rp = store.expand_path(path).resolve()
        rel = rp.relative_to(store.home().resolve())
    except (ValueError, OSError):
        return False
    return rp.name == 'todo.md' and rel.parts[:1] == ('seats',)


def parse(path):
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    return parse_lines(path, lines)


def parse_lines(path, lines, start=1):
    items, cur = [], None
    for n, line in enumerate(lines, start):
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


def parse_due(value):
    """Return a calendar date for a canonical YYYY-MM-DD field, or None."""
    try:
        due = date.fromisoformat(value)
    except ValueError:
        return None
    return due if due.isoformat() == value else None


def item_problems(it, name, today, cap_chars):
    errors = []
    line = it['line']
    if cap_chars and len(it['title']) > cap_chars:
        errors.append(t('todo.long', f=name, line=line, n=len(it['title']), cap=cap_chars))
    if not (it.get('verify') or 'due' in it or it.get('waiting')):
        errors.append(t('todo.no-done-when', f=name, line=line))
    if 'due' in it:
        due = parse_due(it['due'])
        if due is None:
            errors.append(t('todo.bad-date', f=name, line=line))
        elif (due - today).days > 2 and not (it.get('waiting') or it.get('after')):
            errors.append(t('todo.late-no-dep', f=name, line=line, due=it['due']))
    if it.get('verify') and not shell.is_command(it['verify']):
        errors.append(t('todo.verify-not-command', f=name, line=line))
    return errors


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
    items = parse_lines(path, raw)
    today = date.fromisoformat(store.today())
    for it in items:
        errors.extend(item_problems(it, name, today, cap_chars))
    if cap_items and len(items) > cap_items:
        errors.append(t('todo.too-many', f=name, n=len(items), cap=cap_items))
    return errors


def mine(seat):
    f = file_of(seat, create=False)
    return parse(store.managed_path(f, f.parent))


def self_todo_title_hash(title):
    return hashlib.sha1(str(title or '').strip().encode('utf-8')).hexdigest()[:12]


def eligible_self_todos(seat, *, today=None):
    """Return eligible local todo items for idle self-relay, sorted by priority.

    Strict filter (pure file parse, never executes `verify` commands):
    - no `waiting`, no `after`, no `verify`
    - either no `due` field, or a valid canonical `due <= today`
    Priority: due items (earliest due first, then file order), followed by plain items (file order).
    """
    if not seat:
        return []
    f = file_of(seat, create=False)
    if not f.is_file():
        return []
    today_date = date.fromisoformat(today or store.today())
    due_items = []
    plain_items = []
    for it in parse(store.managed_path(f, f.parent)):
        if it.get('waiting') or it.get('after') or it.get('verify'):
            continue
        if 'due' in it:
            d = parse_due(it['due'])
            if d is None or d > today_date:
                continue
            due_items.append((d, it.get('line', 0), it))
        else:
            plain_items.append((it.get('line', 0), it))
    due_items.sort(key=lambda x: (x[0], x[1]))
    plain_items.sort(key=lambda x: x[0])
    return [x[2] for x in due_items] + [x[1] for x in plain_items]


def next_self_todo(seat, *, today=None):
    """Return the single highest-priority eligible local todo item, or None."""
    items = eligible_self_todos(seat, today=today)
    return items[0] if items else None


def add(seat, title, done_when):
    """Append an item to a seat's file with one to-do field per line in done_when."""
    f = file_of(seat, create=False)
    store.managed_path(f, f.parent)
    fields = [f'  {line}' for line in done_when.splitlines()]
    with store.locked(f):
        text = f.read_text().rstrip('\n') if f.exists() else ''
        prefix = text + '\n' if text else ''
        start = len(prefix.splitlines()) + 1
        name = f'{f.parent.name}/todo.md'
        if not title.strip() or title.splitlines() != [title]:
            raise ValueError(t('todo.bad-item', f=name, line=start))
        seen = set()
        for line_number, line in enumerate(fields, start + 1):
            match = FIELD.fullmatch(line)
            if not match:
                raise ValueError(t('todo.bad-field', f=name, line=line_number))
            field = match.group(1)
            if field in seen:
                raise ValueError(t('todo.duplicate-field', f=name, line=line_number, field=field))
            seen.add(field)
        lines = [f'- [ ] {title}', *fields]
        item = parse_lines(f, lines, start)[0]
        problems = item_problems(item, name, date.fromisoformat(store.today()), config.budget('todo_item'))
        if problems:
            raise ValueError('\n'.join(problems))
        file_of(seat)  # record the seat only once the item can be written
        store.write_text(f, prefix + '\n'.join(lines) + '\n', within=f.parent)
    store.commit(f'todo: {f.parent.name} (added by governance)', 'governance', [f])


def _command_digest(cmd):
    return hashlib.sha1(cmd.strip().encode()).hexdigest()


def approval_source(cmd):
    """Prefer explicit approval even when the command also qualifies for automatic approval."""
    digest = _command_digest(cmd)
    settings = config.config()
    if digest in (settings.get('approved_commands') or []):
        return 'manual'
    if digest in (settings.get('revoked_commands') or []):
        return ''
    if config.policy().get(config.AUTO_APPROVE_READONLY_VERIFY) is True and shell.safe_readonly_verify(cmd):
        return 'auto_readonly'
    return ''


def approved(cmd):
    return bool(approval_source(cmd))


def readonly_verify_issue(cmd):
    """Explain an out-of-policy check unless the user approved this exact command."""
    diag = shell.explain_verify_rejection(cmd)
    if diag and approval_source(cmd) != 'manual':
        return f"verify [{diag['code']}] {diag['detail']} — {diag['risk']} {diag['suggestion']}"
    return ''


def approve(cmd):
    digest = _command_digest(cmd)
    with store.update_json(store.path('config.json')) as c:
        if digest in (c.get('revoked_commands') or []):
            c['revoked_commands'] = [x for x in c['revoked_commands'] if x != digest]
        c.setdefault('approved_commands', [])
        if digest not in c['approved_commands']:
            c['approved_commands'].append(digest)


def list_id(cmds):
    """The id of a pending list as shown to the user: an approval names it, so a command added since is not in it."""
    return hashlib.sha1('\n'.join(sorted(cmds)).encode()).hexdigest()[:8]


def revoke(cmd):
    """Keep a revoked read-only check pending even if automatic approval is enabled later."""
    digest = _command_digest(cmd)
    auto = config.policy().get(config.AUTO_APPROVE_READONLY_VERIFY) is True
    with store.update_json(store.path('config.json')) as c:
        had_manual = digest in (c.get('approved_commands') or [])
        if had_manual:
            c['approved_commands'] = [x for x in c['approved_commands'] if x != digest]
        revoked = c.get('revoked_commands') or []
        if (auto or had_manual) and digest not in revoked and shell.safe_readonly_verify(cmd.strip()):
            c['revoked_commands'] = [*revoked, digest]
            return True
    return had_manual


def pending():
    """Verify commands not approved yet, read from the to-do files and memory as they are now (no daily run
    needed before an approval)."""
    from . import memory
    out = []
    for f in all_files():
        for it in parse(f):
            if it.get('verify') and shell.is_command(it['verify']) and not approved(it['verify']) and it['verify'] not in out:
                out.append(it['verify'])
    for d in memory.all_stores() + memory.domain_stores():
        for _, cmd in memory.verify_commands(d):
            # Quoted memory fields can retain padding stripped by the to-do parser.
            normalized = cmd.strip(' \t')
            if not approved(cmd) and normalized not in out:
                out.append(normalized)
    return out


def pending_items():
    """Keep each source for display, even when several entries share one approval."""
    from . import memory
    out = []
    for f in all_files():
        seat = seat_of_file(f) or f.parent.name
        for it in parse(f):
            if it.get('verify') and shell.is_command(it['verify']) and not approved(it['verify']):
                out.append(dict(cmd=it['verify'], seat=seat, source='todo', title=it['title']))
    for d in memory.all_stores() + memory.domain_stores():
        _, seat = memory.verify_context(d)
        for p, cmd in memory.verify_commands(d):
            # Quoted memory fields can retain padding stripped by the to-do parser.
            normalized = cmd.strip(' \t')
            if not approved(cmd):
                out.append(dict(cmd=normalized, seat=seat, source='memory', title=p.name))
    return out


def format_unapproved_summary(entries, *, pending_id=None, preview=False):
    """Group source entries for review. The confirmation names the distinct normalized commands."""
    from . import seats
    groups, commands = {}, set()
    registry = seats.registry()['seats']
    for entry in entries:
        cmd = entry.get('cmd') or entry['output']
        commands.add(cmd.strip(' \t'))
        seat = entry.get('seat') or ''
        scope = 'seat' if seat or entry.get('source') == 'todo' else 'global'
        diag = shell.explain_verify_rejection(cmd)
        code = diag['code'] if diag else 'readonly_pending_approval'
        shown = entry.get('output', cmd) if preview else cmd
        _, items = groups.setdefault((scope, seat, code), (diag, []))
        items.append((entry.get('title'), shown))
    lines = []
    for (scope, seat, code), (diag, items) in groups.items():
        label = t('verify.global')
        if scope == 'seat':
            label = seats.label(seat, registry) if ':' in seat and not seat.startswith('domain:') else seat
            if label == t('verify.global'):
                label = t('verify.seat', seat=label)
        lines.append(t('verify.group', seat=label, code=code, n=len(items)))
        lines.append(diag['risk'] if diag else t('verify.readonly_pending_approval.risk'))
        lines.append(diag['suggestion'] if diag else t('verify.readonly_pending_approval.suggestion'))
        for title, cmd in items:
            if title:
                lines.append(f'  {title}')
            first, *rest = re.split(r'\r\n?|\n', cmd)
            lines.append(f'  - {first}')
            lines.extend(f'    | {line}' for line in rest)
        lines.append('')
    if preview:
        lines.append(t('verify.preview'))
    if not pending_id:
        lines.append(t('verify.inspect'))
    elif commands and not preview:
        lines.append(t('verify.confirm', id=pending_id, n=len(commands)))
    return '\n'.join(lines)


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


def _verify_env():
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    # Git diff can still refresh a stat-only change independently of optional locks.
    # Git reads parameters from -c after the numbered settings, so append to both.
    params = env.get('GIT_CONFIG_PARAMETERS', '')
    override = "'diff.autoRefreshIndex'='false'"
    env['GIT_CONFIG_PARAMETERS'] = f'{params} {override}' if params else override
    try:
        index = int(env.get('GIT_CONFIG_COUNT') or '0')
    except ValueError:
        index = -1  # let Git report malformed settings without breaking other checks
    if index >= 0:
        env['GIT_CONFIG_COUNT'] = str(index + 1)
        env[f'GIT_CONFIG_KEY_{index}'] = 'diff.autoRefreshIndex'
        env[f'GIT_CONFIG_VALUE_{index}'] = 'false'
    return env


def run_verify(cmd, seat):
    """(exit code, trimmed stdout) of an approved verify command, run in the seat's directory."""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, errors='replace', timeout=60,
                           cwd=workdir(seat) if seat else None, stdin=subprocess.DEVNULL,
                           env=_verify_env())
        return p.returncode, p.stdout.strip() or p.stderr.strip()[-200:]
    except subprocess.TimeoutExpired:
        return -1, '(timeout)'
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return -1, str(exc)[-200:]


def check_all(seats=None):
    """Daily: run verify commands, flag due dates and stale items. Returns result rows."""
    seen_file = store.state('todo-seen.json')
    seen = store.read_json(seen_file, {})
    stale_days = config.budget('todo_stale_days') or 7
    today = date.fromisoformat(store.today())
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
            base = dict(file=str(f), seat=seat, source='todo', title=it['title'][:120], waiting=bool(it.get('waiting')))
            due = parse_due(it['due']) if 'due' in it else None
            if 'due' in it and due is None:
                message = t('todo.bad-date', f=f'{f.parent.name}/todo.md', line=it['line'])
                rows.append(dict(base, state='invalid', output=message))
            elif it.get('verify') and not shell.is_command(it['verify']):
                rows.append(dict(base, state='invalid', output=it['verify'][:200]))  # a sentence: never run
            elif it.get('verify'):
                source = approval_source(it['verify'])
                if not source:
                    rows.append(dict(base, seat=seat or f.parent.name, state='unapproved',
                                     output=it['verify'][:200], cmd=it['verify']))
                    continue
                code, out = run_verify(it['verify'], seat)
                state = 'error' if code != 0 else 'open' if out == it.get('open_if', '') else 'changed'
                rows.append(dict(base, state=state, output=out[-200:], approval=source, cmd=it['verify'], code=code))
            elif due is not None:
                rows.append(dict(base, state='due' if due <= today else 'open', output=it['due']))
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
