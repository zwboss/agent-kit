"""Taking over what a machine already runs, in the same `agent-kit init`. The policy's "adopt" section names it
(usually from a profile: `init --profile DIR` copies DIR's policy.json, config.json and rules/ in first):

  "adopt": {
    "hooks":      ["hooks/old-guard.sh"],                    Claude hook commands agent-kit replaces (substring)
    "todos":      ["~/notes/todos.md"],             to-do files with a '## <window>' section per window
    "jobs":       ["launchd:com.example.verify",         scheduled jobs the daily run replaces
                   "systemd:example-verify.timer"],
    "checks":     ["bash ~/bin/live-checks.sh"],         self-checks the daily run executes
    "acceptance": ["python3 ~/profile/test_parity.py"]   must pass right after install, or it is undone
  }

`init --plan` shows all of it before anything is written; `uninstall` puts it back.
"""
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

from . import config, memory, store
from .i18n import t


def spec():
    return config.policy().get('adopt') or {}


def todo_files():
    return [Path(path) for f in spec().get('todos') or [] if (path := config.expanded_path(f))]


# ------------------------------------------------------------------ to-dos

SECTION = re.compile(r'^##\s+(.+?)\s*$')


def sections(path):
    """{section title: [item block]} of a to-do file; an item block is its '- [ ]' line and the indented lines
    under it, verbatim."""
    out, section, block = {}, None, None
    for line in Path(path).read_text(errors='replace').splitlines():
        m = SECTION.match(line)
        if m:
            section, block = m.group(1), None
            continue
        if line.startswith('- [ ] ') and section is not None:
            block = [line]
            out.setdefault(section, []).append(block)
        elif block is not None and line.startswith((' ', '\t')) and line.strip():
            block.append(line)
        else:
            block = None
    return out


def seat_for(section):
    """The registered window a section belongs to; an unknown one goes to governance."""
    from . import seats
    reg = seats.registry(cache_import=False)
    seat = f'name:{section}'
    if seat in reg['seats']:
        return seat, ''
    return (reg['governance'] or seats.governance_of(reg)), section


def todo_plan():
    """[(seat, block, key)] for every adopted to-do file. The key is taken from the item as written in the source
    file, before any section note is added, so a window renamed or dropped since does not make old items new."""
    out = []
    for f in todo_files():
        if not f.exists():
            continue
        for section, blocks in sections(f).items():
            seat, note = seat_for(section)
            for b in blocks:
                key = key_of(b)
                if note:
                    b = [b[0].replace('- [ ] ', f'- [ ] [{note}] ', 1)] + b[1:]
                out.append((seat, b, key))
    return out


def undone(plan):
    """{seat: [titles]} of adopted items that say neither verify, due nor waiting: the to-do check wants one."""
    out = {}
    for seat, block, _ in plan:
        if not any(re.match(r'\s+(verify|due|waiting):', line) for line in block[1:]):
            out.setdefault(seat or '-', []).append(block[0][len('- [ ] '):].strip()[:100])
    return out


def key_of(block):
    import hashlib
    return hashlib.sha1(block[0][len('- [ ] '):].strip().encode()).hexdigest()[:16]


def taken_before():
    """Keys of the items an earlier install took over. An install from before this record existed took every item
    then in the files."""
    cfg = config.config()
    taken = set(cfg.get('todos_adopted') or [])
    if cfg.get('installed') and 'todos_adopted' not in cfg:
        taken |= {k for _, _, k in todo_plan()}
    return taken


def to_adopt():
    """[(seat, block)] this install would write: never an item taken over before (done and deleted since, it
    stays done), nor one already in its window's file by title."""
    from . import todo
    taken, out = taken_before(), []
    for seat, block, key in todo_plan():
        if not seat or key in taken or key_of(block) in taken:  # key_of(block): records written before the fix
            continue
        f = store.path('seats', memory.seat_key(seat), 'todo.md')  # read without creating the window's folder
        if block[0][len('- [ ] '):].strip() in {it['title'] for it in todo.parse(f)}:
            continue
        out.append((seat, block, key))
    return out


def split_todos():
    """Write each item to adopt into its window's to-do file. Verify commands are not approved here: the daily
    check lists them for the user to approve once. Returns ({seat: count written}, {seat: [titles written
    without a done-when]})."""
    from . import todo
    written = {}
    todo_ = to_adopt()
    for seat, block, _ in todo_:
        f = todo.file_of(seat)
        old = f.read_text() if f.exists() else ''
        store.write_text(f, old.rstrip('\n') + ('\n' if old.strip() else '') + '\n'.join(block) + '\n')
        written[seat] = written.get(seat, 0) + 1
    config.set_config(todos_adopted=sorted(taken_before() | {k for _, _, k in todo_plan()}))
    return written, undone(todo_)


# ------------------------------------------------------------------ scheduled jobs

def _uid():
    return str(os.getuid())


def job_file(job):
    kind, _, name = job.partition(':')
    if kind == 'launchd':
        return Path.home() / 'Library' / 'LaunchAgents' / f'{name}.plist'
    return None


def stop_jobs(dry=False):
    """Stop the jobs the daily run replaces; uninstall starts them again. A launchd plist is set aside so it does
    not load at the next login."""
    out, stopped = [], list(config.config().get('jobs_stopped') or [])
    for job in spec().get('jobs') or []:
        kind, _, name = job.partition(':')
        if job in stopped:
            continue
        if dry:
            out.append(t('adopt.job-would-stop', job=job))
            continue
        if kind == 'launchd' and platform.system() == 'Darwin':
            plist = job_file(job)
            subprocess.run(['launchctl', 'bootout', f'gui/{_uid()}/{name}'], capture_output=True)
            if plist.exists():
                plist.rename(plist.with_name(plist.name + '.agent-kit-off'))
        elif kind == 'systemd' and shutil.which('systemctl'):
            subprocess.run(['systemctl', '--user', 'disable', '--now', name], capture_output=True)
        else:
            out.append('!! ' + t('adopt.job-unknown', job=job))
            continue
        stopped.append(job)
        out.append(t('adopt.job-stopped', job=job))
    if not dry:
        config.set_config(jobs_stopped=stopped)
    return out


def restore_jobs():
    out = []
    for job in config.config().get('jobs_stopped') or []:
        kind, _, name = job.partition(':')
        if kind == 'launchd':
            plist = job_file(job)
            off = plist.with_name(plist.name + '.agent-kit-off')
            if off.exists() and not plist.exists():
                off.rename(plist)
            subprocess.run(['launchctl', 'bootstrap', f'gui/{_uid()}', str(plist)], capture_output=True)
        elif kind == 'systemd':
            subprocess.run(['systemctl', '--user', 'enable', '--now', name], capture_output=True)
        out.append(t('adopt.job-restored', job=job))
    config.set_config(jobs_stopped=[])
    return out


# ------------------------------------------------------------------ checks and acceptance

def run(cmd, timeout=900):
    """(exit code, the whole output)."""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           cwd=str(Path.home()))
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, '(timeout)'


def checks():
    """[(command, exit code, output tail)] of the adopted self-checks (the daily run)."""
    return [(c, *run(c)) for c in spec().get('checks') or []]


def acceptance():
    return [(c, code, out[-600:]) for c in spec().get('acceptance') or [] for code, out in [run(c)]]


def failing_lines(output, limit=20):
    """The lines of a check's output that do not say OK (a self-check prints one line per check)."""
    lines = [x for x in output.splitlines() if x.strip() and not re.match(r'\s*(OK|ok|PASS|pass)\b', x)]
    return lines[:limit]


# ------------------------------------------------------------------ preview

def preview(settings):
    """What adoption will do, for `init --plan`."""
    from collections import Counter
    pats = spec().get('hooks') or []
    hooks = [f"{ev}: {h.get('command', '')}" for ev, entries in (settings.get('hooks') or {}).items()
             for e in entries for h in e.get('hooks', []) if any(p in h.get('command', '') for p in pats)]
    plan = to_adopt()
    per = Counter(seat for seat, _, _ in plan)
    stopped = config.config().get('jobs_stopped') or []
    return {'replace_hooks': hooks, 'todos': {k or '-': v for k, v in per.items()},
            'todos_without_done_when': undone(plan),
            'stop_jobs': [j for j in spec().get('jobs') or [] if j not in stopped], 'daily_checks': spec().get('checks') or [],
            'acceptance': spec().get('acceptance') or []}
