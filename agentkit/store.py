"""Where the data lives, and how it is written: one lock per file, atomic replace, never a torn write.

Several harnesses and sessions write the same files at once, so every read-modify-write goes through
`update_json` (or `locked`) and every write is a rename of a fully written temporary file.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def expand_path(p):
    """Expand a leading ~ and keep unresolvable tokens such as '~0.00' literal."""
    text = os.fspath(p)
    try:
        text = os.path.expanduser(text)
    except (ValueError, RuntimeError):
        pass
    return Path(text)


def home():
    """The data directory: $AGENT_KIT_HOME, else ~/.agent-kit."""
    return expand_path(os.environ.get('AGENT_KIT_HOME') or Path.home() / '.agent-kit')


def path(*parts):
    return home().joinpath(*parts)


def state(*parts):
    """Per-machine runtime state: kept out of git."""
    return home().joinpath('state', *parts)


class LockTimeout(RuntimeError):
    pass


@contextlib.contextmanager
def locked(name, timeout=15):
    """An exclusive lock per name. Waits at most `timeout` seconds, then raises LockTimeout (the hook entry
    turns that into fail-open), so a stuck process never hangs every other session."""
    lock_dir = state('locks')
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / (hashlib.sha1(str(name).encode()).hexdigest()[:16] + '.lock'), 'w') as f:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise LockTimeout(str(name))
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def managed_path(p, directory):
    """Check a managed file against its intended directory, including redirects in parent directories."""
    p = Path(os.path.abspath(expand_path(p)))
    root = Path(os.path.abspath(expand_path(directory)))
    home_path = home().absolute()
    real_home = home_path.resolve()
    expected = real_home / root.relative_to(home_path) if root.is_relative_to(home_path) else (
        root if root.is_relative_to(real_home) else root.resolve())
    if root.is_symlink() or root.resolve() != expected or p.is_symlink() or not p.is_relative_to(root) or (
            p.resolve() != expected / p.relative_to(root)):
        raise ValueError(f'unsafe managed path (symlink or outside its store): {p}')
    return p


def write_text(p, text, *, within=None):
    p = Path(p)
    if within is not None:
        p = managed_path(p, within)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f'.{p.name}.', dir=p.parent)
        try:
            with os.fdopen(fd, 'w') as f:
                if p.exists():
                    os.fchmod(f.fileno(), stat.S_IMODE(p.stat().st_mode))
                f.write(text)
            os.replace(tmp, p)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return
    if p.is_symlink():
        p = Path(os.path.realpath(p))  # write the file a link points at; the link itself stays
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f'.{p.name}.{os.getpid()}.tmp')
    tmp.write_text(text)
    os.replace(tmp, p)


def read_json(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return {} if default is None else default


def write_json(p, data, *, within=None):
    write_text(p, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + '\n', within=within)


@contextlib.contextmanager
def update_json(p, default=None, *, within=None):
    """Read, let the caller change the object in place, write back; all under the file's lock."""
    with locked(p):
        if within is not None:
            p = managed_path(p, within)
        data = read_json(p, default)
        yield data
        write_json(p, data, within=within)


def append_line(p, line):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with locked(p), open(p, 'a') as f:
        f.write(line.rstrip('\n') + '\n')


def audit(write, *args, **kwargs):
    """Keep a failed audit write from changing the hook result."""
    try:
        write(*args, **kwargs)
    except OSError as exc:
        try:
            name = getattr(write, '__name__', type(write).__name__)
            append_line(state('hook-errors.log'), f'{now()} audit {name}: {exc}')
        except OSError:
            pass


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def today():
    return time.strftime('%Y-%m-%d')


GIT_SAFE = ('-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false', '-c', 'core.hooksPath=/dev/null',
            '-c', 'user.name=agent-kit', '-c', 'user.email=agent-kit@localhost')


def git(*args, cwd=None, timeout=20):
    """git on the data directory, with the user's signing and hooks switched off (a data commit must never
    wait for a passphrase or run someone's hook) and a time limit."""
    try:
        return subprocess.run(['git', '-C', str(cwd or home()), *GIT_SAFE, *args], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 1, '', str(exc))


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


def rel(p):
    """`p` relative to the data directory, or None when it lies outside."""
    try:
        return str(expand_path(p).resolve().relative_to(home().resolve()))
    except (ValueError, OSError):
        return None


def commit(message, who='agent-kit', paths=()):
    """Commit exactly `paths` (files or directories in the data directory; 'all' for setup only). Other
    sessions may be halfway through their own files, so nothing else is taken along."""
    if not (home() / '.git').exists():
        return
    if paths == 'all':
        names = ['.']
    else:
        names = sorted({r for r in (rel(p) for p in paths) if r and not r.startswith('state')})
        tracked = set(git('ls-files', '--', *names).stdout.splitlines()) if names else set()
        names = [n for n in names if (home() / n).exists() or n in tracked or any(x.startswith(n + '/') for x in tracked)]
    if not names:
        return
    with locked('git-index'):
        added = git('add', '-A', '--', *names)
        if added.returncode != 0:
            audit(append_line, state('hook-errors.log'), f'{now()} git add failed: {added.stderr.strip()[:300]}')
            return
        if git('diff', '--cached', '--quiet', '--', *names).returncode == 0:
            return
        for _ in range(5):
            r = git('commit', '-q', '-m', f'{message} [{who}]', '--', *names)
            if r.returncode == 0 or 'index.lock' not in r.stderr:
                return
            time.sleep(0.4)
