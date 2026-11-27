"""Where the data lives, and how it is written: one lock per file, atomic replace, never a torn write.

Several harnesses and sessions write the same files at once, so every read-modify-write goes through
`update_json` (or `locked`) and every write is a rename of a fully written temporary file.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def home():
    """The data directory: $AGENT_KIT_HOME, else ~/.agent-kit."""
    return Path(os.environ.get('AGENT_KIT_HOME') or Path.home() / '.agent-kit').expanduser()


def path(*parts):
    return home().joinpath(*parts)


def state(*parts):
    """Per-machine runtime state: kept out of git."""
    return home().joinpath('state', *parts)


@contextlib.contextmanager
def locked(name):
    lock_dir = state('locks')
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / (hashlib.sha1(str(name).encode()).hexdigest()[:16] + '.lock'), 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def write_text(p, text):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f'.{p.name}.{os.getpid()}.tmp')
    tmp.write_text(text)
    os.replace(tmp, p)


def read_json(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return {} if default is None else default


def write_json(p, data):
    write_text(p, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + '\n')


@contextlib.contextmanager
def update_json(p, default=None):
    """Read, let the caller change the object in place, write back; all under the file's lock."""
    with locked(p):
        data = read_json(p, default)
        yield data
        write_json(p, data)


def append_line(p, line):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with locked(p), open(p, 'a') as f:
        f.write(line.rstrip('\n') + '\n')


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def today():
    return time.strftime('%Y-%m-%d')


def git(*args, cwd=None):
    return subprocess.run(['git', '-C', str(cwd or home()), *args], capture_output=True, text=True)


def ensure_repo():
    """The data directory is a git repository so every change has history and can be undone."""
    h = home()
    h.mkdir(parents=True, exist_ok=True)
    if not (h / '.git').exists():
        git('init', '-q')
    ignore = h / '.gitignore'
    if not ignore.exists():
        ignore.write_text('state/\n')
    (h / 'global' / 'memory').mkdir(parents=True, exist_ok=True)


def commit(message, who='agent-kit'):
    """Commit everything in the data directory; retried briefly when another writer holds the index."""
    if not (home() / '.git').exists():
        return
    with locked('git-index'):
        git('add', '-A')
        if git('diff', '--cached', '--quiet').returncode == 0:
            return
        for _ in range(5):
            r = git('-c', 'user.name=agent-kit', '-c', 'user.email=agent-kit@localhost', 'commit', '-q',
                    '-m', f'{message} [{who}]')
            if r.returncode == 0 or 'index.lock' not in r.stderr:
                return
            time.sleep(0.4)
