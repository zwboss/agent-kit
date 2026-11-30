"""Seats: who a session is. A seat is a named session (a name given by the user's launcher) or a project
directory (a git worktree counts as its main repository). A session's seat is fixed the first time it is
seen. The registry (seats.json) holds each seat's duty, tags, scope and optional display name. One seat may
be the governance seat.

Tiers are the user's choice, never inferred from how many directories were opened:
  0 = no governance seat: every session looks after itself (the default);
  1 = the user named a governance seat (`agent-kit seat governance`): it lands norms and global memory and
      reviews; new seats are admitted automatically and reviewed later;
  2 = strict (policy "strict": true): new seats are read-only until admitted.
Ephemeral sessions (workers, snapshots; policy "ephemeral_env" / "ephemeral_paths") get the safety
rules but no seat, no memory and no stop checks.
"""
import fnmatch
import glob
import os
import subprocess
from pathlib import Path

from . import config, onboarding, store

REGISTRY = 'seats.json'


def registry():
    r = store.read_json(store.path(REGISTRY), {})
    r.setdefault('governance', '')
    r.setdefault('seats', {})
    r.setdefault('pending', {})
    # A registry the user already keeps elsewhere ({name: {duty, research|tags, scope, read_scope}}) is read in as named
    # seats, so an existing tool can stay the place where seats are registered (policy "seat_registry_import").
    # For the windows it names it is the truth: a duty or scope changed there applies at once.
    src = config.policy().get('seat_registry_import') or ''
    if src:
        for name, v in store.read_json(config.expand(src), {}).items():
            if isinstance(v, dict):
                tags = list(v.get('tags') or []) + (['research'] if v.get('research') else [])
                seat = r['seats'].setdefault(f'name:{name}', {'since': v.get('since', ''), 'by': 'import'})
                r['pending'].pop(f'name:{name}', None)  # registered there: no longer waiting here
                seat.update(duty=v.get('duty', ''), tags=tags, scope=[str(config.expand(x)) for x in v.get('scope') or []],
                            read_scope=[str(config.expand(x)) for x in v.get('read_scope') or []])
    return r


def project_root(cwd):
    """The git repository a directory belongs to (a linked worktree maps to its main repository), else the
    directory itself."""
    cwd = cwd or os.getcwd()
    try:
        p = subprocess.run(['git', '-C', cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir', '--show-toplevel'],
                           capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL)
        lines = p.stdout.split('\n')
        if p.returncode == 0 and len(lines) >= 2 and lines[1].strip():
            common = Path(lines[0].strip())
            if common.name == '.git':
                return str(common.parent.resolve())
            return str(Path(lines[1].strip()).resolve())
        p = subprocess.run(['git', '-C', cwd, 'rev-parse', '--show-toplevel'], capture_output=True, text=True, timeout=3,
                           stdin=subprocess.DEVNULL)  # git older than 2.31
        if p.returncode == 0 and p.stdout.strip():
            return str(Path(p.stdout.strip()).resolve())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return str(Path(cwd).expanduser().resolve())


def worktree_root(cwd):
    """The working tree a directory is in (a linked worktree's own root), or ''."""
    if not cwd:
        return ''
    try:
        p = subprocess.run(['git', '-C', cwd, 'rev-parse', '--show-toplevel'], capture_output=True, text=True, timeout=3,
                           stdin=subprocess.DEVNULL)
        return str(Path(p.stdout.strip()).resolve()) if p.returncode == 0 and p.stdout.strip() else ''
    except (OSError, subprocess.TimeoutExpired):
        return ''


def seat_name(session_id):
    """A launcher names a session either by writing its session id to <name>.id (policy
    "seat_session_files", a glob) or by exporting a variable (policy "seat_name_env")."""
    pol = config.policy()
    pattern = pol.get('seat_session_files') or ''
    if pattern and session_id:
        for f in glob.glob(str(config.expand(pattern))):
            try:
                if Path(f).read_text().strip() == session_id:
                    return Path(f).stem
            except OSError:
                continue
    for var in pol.get('seat_name_env') or []:
        if os.environ.get(var):
            return os.environ[var]
    return ''


def ephemeral(e):
    """A session that is not a seat: a worker another tool started, or a snapshot directory. Recognised by an environment variable (policy "ephemeral_env") or its directory ("ephemeral_paths")."""
    pol = config.policy()
    if any(os.environ.get(v) for v in pol.get('ephemeral_env') or ['AGENT_KIT_EPHEMERAL']):
        return True
    cwd = str(Path(e.get('cwd') or os.getcwd()).expanduser())
    return any(fnmatch.fnmatch(cwd, str(config.expand(g))) for g in pol.get('ephemeral_paths') or [])


def identify(e, s):
    """Seat id of the session behind event `e` ('name:<n>' or 'dir:<project root>'). Fixed for the session the
    first time it is seen, so `cd` into another repository does not make a new seat."""
    if s.get('seat'):
        return s['seat']
    if ephemeral(e):
        s['seat'], s['ephemeral'] = '', True
        s['project'] = project_root(e.get('cwd'))
        return ''
    name = seat_name(e.get('session', ''))
    root = project_root(e.get('cwd'))
    s['project'] = root
    s['seat'] = f'name:{name}' if name else f'dir:{root}'
    return s['seat']


def label(seat, entries=None):
    kind, _, key = seat.partition(':')
    if entries is None:
        entries = registry()['seats']
    name = entries.get(seat, {}).get('name')
    if name:
        return f'{name} ({key})' if name != key else name
    return key if kind == 'name' else f'{Path(key).name} ({key})'


def policy_governance():
    g = config.policy().get('governance_seat') or ''
    return f'name:{g}' if g and ':' not in g else g


def governance():
    return policy_governance() or registry()['governance']


def is_governance(seat, session_id=None):
    """The governance seat. A named seat is one window by its name; a project directory may hold several
    sessions, so there only the session(s) the user named govern (`session_id` None: cannot tell, e.g. a
    command run outside any harness)."""
    g = governance()
    if not g or seat != g or not seat.startswith('dir:') or session_id is None:
        return bool(g) and seat == g
    sessions = registry().get('governance_sessions') or []
    return not sessions or session_id in sessions


def strict():
    return bool(config.policy().get('strict'))


def tier():
    if strict():
        return 2
    return 1 if governance() else 0


def strict_applies(seat):
    """Strict tier covers every seat, or only named ones (policy "strict_scope": "named"), so sessions a
    user opens ad hoc in a terminal keep working while the long-running named windows are governed."""
    return strict() and not (config.policy().get('strict_scope') == 'named' and seat.startswith('dir:'))


def registered(seat, session_id=''):
    if is_governance(seat, session_id or None) or seat in named_in_policy():
        return True
    if strict() and not strict_applies(seat):
        return True
    entry = registry()['seats'].get(seat)
    if not entry:
        return False
    if strict() and seat.startswith('dir:') and not config.policy().get('inherit_dir_sessions', True):
        return session_id in entry.get('sessions', [])
    return True


def named_in_policy():
    """Seats the policy names (governance, permission holders): a damaged registry cannot lock them out."""
    names = set()
    for holders in (config.policy().get('permissions') or {}).values():
        names.update(f'name:{h}' for h in holders)
    g = policy_governance()
    if g:
        names.add(g)
    return names


def has_permission(seat, perm):
    holders = (config.policy().get('permissions') or {}).get(perm, [])
    return seat.startswith('name:') and seat[5:] in holders


def tags(seat):
    return registry()['seats'].get(seat, {}).get('tags', [])


def duty(seat):
    return registry()['seats'].get(seat, {}).get('duty', '')


def scope(seat):
    """Directories a seat writes in (set when it is registered; empty = no scope check; a seat that writes
    nowhere has the tag `readonly`)."""
    return list(registry()['seats'].get(seat, {}).get('scope') or [])


def read_scope(seat):
    """Directories outside its scope a seat takes inputs from: a program may be pointed at a path there, nothing
    may be written there."""
    return list(registry()['seats'].get(seat, {}).get('read_scope') or [])


def admit(seat, duty_text='', tags_=None, by='governance', session_id='', scope_=None, read_scope_=None, name=None):
    with store.update_json(store.path(REGISTRY)) as r:
        r.setdefault('seats', {})
        r.setdefault('pending', {})
        entry = r['seats'].setdefault(seat, {})
        entry.update(duty=duty_text or entry.get('duty', ''), tags=list(tags_ if tags_ is not None else entry.get('tags', [])),
                     since=entry.get('since', store.today()), by=by)
        if name is not None:
            entry['name'] = name
        if scope_ is not None:
            entry['scope'] = [str(config.expand(x)) for x in scope_ if x]
        if read_scope_ is not None:
            entry['read_scope'] = [str(config.expand(x)) for x in read_scope_ if x]
        if session_id:
            entry.setdefault('sessions', [])
            if session_id not in entry['sessions']:
                entry['sessions'].append(session_id)
        r['pending'].pop(seat, None)
    store.commit(f'seats: admit {label(seat)}', by, [store.path(REGISTRY)])


def drop(seat):
    display = label(seat)
    with store.update_json(store.path(REGISTRY)) as r:
        r.setdefault('seats', {}).pop(seat, None)
        if r.get('governance') == seat:
            r['governance'] = ''
    store.commit(f'seats: drop {display}', 'governance', [store.path(REGISTRY)])


def rename(old, new):
    """A window gets another name: its registry entry, its folder (memory, to-dos, notices), its sessions, the
    inbox and mistake records, the policy's governance seat and permissions, the background log and the journal
    move with it. Returns what still names the old one outside agent-kit (the imported registry), for the caller
    to change. Refused when the new name is taken."""
    import json as _json
    import shutil
    from . import memory
    if not (old.startswith('name:') and new.startswith('name:')) or old == new:
        raise ValueError('rename takes two window names')
    reg = registry()
    home = store.path('seats', memory.seat_key(new))
    own_data = home.exists() and {p.name for p in home.iterdir()} - {'seat.json'}
    imported = reg['seats'].get(new, {}).get('by') == 'import'  # the imported registry was changed first: fine
    if own_data or (new in reg['seats'] and not imported):
        raise ValueError(f'{label(new)} is already a window')
    with store.update_json(store.path(REGISTRY)) as r:
        for part in ('seats', 'pending'):
            if old in r.setdefault(part, {}):
                entry = r[part].pop(old)
                r[part].setdefault(new, entry)
        if r.get('governance') == old:
            r['governance'] = new
    src = store.path('seats', memory.seat_key(old))
    dst = store.path('seats', memory.seat_key(new))
    if src.exists():
        if dst.exists():
            shutil.rmtree(dst)  # only its seat.json, created by a lookup of the new name
        src.rename(dst)
    store.write_json(dst / 'seat.json', {'seat': new})
    for f in store.state('sessions').glob('*.json') if store.state('sessions').exists() else []:
        s = store.read_json(f, {})
        if s.get('seat') == old:
            s['seat'] = new
            if (s.get('j') or {}).get('seat') == old:
                s['j']['seat'] = new
            store.write_json(f, s)
    for parts in (('governance', 'inbox.json'), ('governance', 'errors.json')):
        p = store.path(*parts)
        if p.exists():
            with store.update_json(p) as d:
                for it in d.get('items', []):
                    if it.get('seat') == old:
                        it['seat'] = new
                    if it.get('ref') == old:
                        it['ref'] = new
    pol = store.path('policy.json')
    if pol.exists():
        with store.update_json(pol) as d:
            short_old, short_new = old[5:], new[5:]
            if d.get('governance_seat') in (old, short_old):
                d['governance_seat'] = short_new if d['governance_seat'] == short_old else new
            for k, who in (d.get('permissions') or {}).items():
                if isinstance(who, list):
                    d['permissions'][k] = [short_new if w == short_old else new if w == old else w for w in who]
    logs = [store.state('activity.jsonl')] + sorted(store.state('journal').glob('*.jsonl') if store.state('journal').exists() else [])
    for f in logs:
        if not f.exists():
            continue
        with store.locked(f):
            lines = []
            for line in f.read_text(errors='replace').splitlines():
                try:
                    row = _json.loads(line)
                except ValueError:
                    lines.append(line)
                    continue
                if row.get('seat') == old:
                    row['seat'] = new
                lines.append(_json.dumps(row, ensure_ascii=False))
            store.write_text(f, '\n'.join(lines) + ('\n' if lines else ''))
    store.commit(f'seats: {label(old, reg["seats"])} is now {label(new)}', 'governance', [store.path(REGISTRY), store.path('seats'),
                                                                          store.path('governance'), pol])
    src_reg = config.policy().get('seat_registry_import') or ''
    left = []
    if src_reg and old[5:] in store.read_json(config.expand(src_reg), {}):
        left.append(str(config.expand(src_reg)))
    return left


def set_governance(seat, by='user', session_id='', name=None):
    """The user selects the governance seat (tier 1 from now on). For a project directory, the session that
    asked is recorded: another window opened in the same project is a work window."""
    with store.update_json(store.path(REGISTRY)) as r:
        r['governance'] = seat
        r['governance_sessions'] = [session_id] if seat.startswith('dir:') and session_id else []
        entry = r.setdefault('seats', {}).setdefault(seat, {'duty': '', 'tags': [], 'since': store.today(), 'by': by})
        if name is not None:
            entry['name'] = name
        r.setdefault('pending', {}).pop(seat, None)
    store.commit(f'seats: governance is {label(seat)}', by, [store.path(REGISTRY)])
    onboarding.set_status('done')


def on_session_start(seat, session_id, asked=''):
    """Returns 'governance' | 'known' | 'admitted' | 'pending'."""
    if seat == governance():
        return 'governance'
    if seat in named_in_policy():
        return 'known'
    if seat in registry()['seats'] and registered(seat, session_id):
        return 'known'
    if strict_applies(seat):
        with store.update_json(store.path(REGISTRY)) as r:
            r.setdefault('pending', {})[seat] = {'since': store.now(), 'asked': asked, 'session': session_id}
        return 'pending'
    admit(seat, '', [], by='auto', session_id=session_id)
    return 'admitted'


def matches(seat, patterns):
    """True when the seat's name (or project directory) matches one of the glob patterns."""
    key = seat.partition(':')[2]
    return any(fnmatch.fnmatch(key, p) or fnmatch.fnmatch(Path(key).name, p) for p in patterns or [])
