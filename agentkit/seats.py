"""Seats: who a session is. A seat is named by an explicit session binding or a launcher, or identified by
its project directory (a linked worktree counts as its main repository). Launcher and project identities
are cached the first time a session is seen. The registry holds each seat's duty, tags, scope and name.
One seat may be the governance seat.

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
import json
import os
import re
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import config, onboarding, store

REGISTRY = 'seats.json'
REGISTRY_KEYS = {'governance', 'governance_sessions', 'seats', 'pending', 'retired_domains', 'renamed', 'tier0_cleared'}
SEAT_KEYS = {'name', 'duty', 'since', 'by', 'tags', 'scope', 'read_scope', 'sessions', 'leads_domain',
             'lead_sessions', 'bound_sessions', 'parent_domain', 'domain_epoch'}
DOMAIN_ID = re.compile(r'd-[a-z0-9][a-z0-9-]*\Z')
SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
KEEP_PARENT = object()


class RegistryError(ValueError):
    pass


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f'duplicate registry key: {key}')
        out[key] = value
    return out


def _registry_expected():
    cfg = config.config()
    if cfg.get('seat_registry_required') or cfg.get('governance_seat') or cfg.get('domains') or cfg.get('governance'):
        return True
    inbox = store.read_json(store.path('governance', 'inbox.json'), {})
    if any(item.get('origin_domain') or _domain_id(item.get('handler')) or item.get('kind') == 'admit-review'
           for item in inbox.get('items', []) if isinstance(item, dict)):
        return True
    domains = store.path('domains')
    if domains.is_dir() and any(p.is_dir() and _domain_id(p.name) for p in domains.iterdir()):
        return True
    if not store.path('.git').is_dir():
        return False
    last = store.git('log', '-1', '--diff-filter=AM', '--format=%H', '--', REGISTRY, timeout=3).stdout.strip()
    if not last:
        return False
    previous = store.git('show', f'{last}:{REGISTRY}', timeout=3)
    if previous.returncode:
        return False
    data = json.loads(previous.stdout, object_pairs_hook=_unique_pairs)
    if not isinstance(data, dict) or not data or not isinstance(data.get('seats', {}), dict):
        raise ValueError('invalid seat registry in Git history')
    return bool(data.get('governance') or has_domains(data))


def _load(path):
    try:
        try:
            text = path.read_text()
        except FileNotFoundError:
            if path.is_symlink():
                raise ValueError('broken registry symlink')
            if _registry_expected():
                raise ValueError('missing registry for an active governance or domain installation')
            r = {}
        else:
            if not text.strip():
                raise ValueError('empty seat registry')
            r = json.loads(text, object_pairs_hook=_unique_pairs)
            if r == {}:
                raise ValueError('empty seat registry object')
        _validate(r)
        if r and not any(r.get(k) for k in ('seats', 'governance', 'retired_domains', 'tier0_cleared')):
            if _registry_expected():
                raise ValueError('wiped registry for an active governance or domain installation')
    except (OSError, ValueError, RuntimeError) as exc:
        raise RegistryError(f'{path}: {exc}') from exc
    r.setdefault('governance', '')
    r.setdefault('seats', {})
    r.setdefault('pending', {})
    r.setdefault('retired_domains', [])
    return r


def import_source():
    src = config.policy().get('seat_registry_import') or ''
    return (store.home() / config.expand(src)).resolve() if src else None


def _with_imports(raw):
    r = dict(raw, seats={s: dict(v) for s, v in raw['seats'].items()}, pending=dict(raw['pending']))
    # A registry the user already keeps elsewhere ({name: {duty, research|tags, scope, read_scope}}) is read in as named
    # seats, so an existing tool can stay the place where seats are registered (policy "seat_registry_import").
    # For the windows it names it is the truth: a duty or scope changed there applies at once.
    source = import_source()
    if source:
        imported = store.read_json(source, {})
        if not isinstance(imported, dict):
            raise ValueError('seat registry import must be an object')
        for name, v in imported.items():
            key = f'name:{name}'
            if isinstance(v, dict) and canonical_seat(key, raw) == key:
                tags = list(v.get('tags') or []) + (['research'] if v.get('research') else [])
                seat = r['seats'].setdefault(key, {'since': v.get('since', ''), 'by': 'import'})
                if (seat.get('leads_domain') or seat.get('parent_domain')) and 'readonly' in seat.get('tags', []):
                    tags = list(dict.fromkeys([*tags, 'readonly']))
                r['pending'].pop(key, None)  # registered there: no longer waiting here
                seat.update(duty=v.get('duty', ''), tags=tags)
                for field in ('scope', 'read_scope'):
                    if not seat.get('leads_domain') or field not in seat:
                        paths = map(config.expand, v.get(field) or [])
                        seat[field] = [str(p if p.is_absolute() else scope_path(source.parent / p)) for p in paths]
    return r


def registry():
    try:
        r = _with_imports(_load(store.path(REGISTRY)))
        # External scope can change independently. Runtime access still intersects both scopes.
        _validate(r, check_scope=False)
    except RegistryError:
        raise
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        raise RegistryError(f'{store.path(REGISTRY)}: {exc}') from exc
    return r


@contextmanager
def _edit(*touched):
    path = store.path(REGISTRY)
    with store.locked(path):
        raw = _load(path)
        current = _with_imports(raw)
        _validate(current, check_scope=False)
        yield raw, current
        _validate(raw)
        updated = _with_imports(raw)
        _validate(updated, check_scope=False)
        check_changed_scopes(current, updated, touched)
        store.write_json(path, raw)
        required = bool(raw['governance'] or has_domains(raw))
        if required != bool(config.config().get('seat_registry_required')):
            config.set_config(seat_registry_required=required)


def _seat_id(value):
    return isinstance(value, str) and (
        value.startswith('name:') and bool(value[5:].strip()) or
        value.startswith('dir:') and os.path.isabs(value[4:]))


def _domain_id(value):
    return isinstance(value, str) and bool(DOMAIN_ID.fullmatch(value))


def _strings(value):
    return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)


def _validate(r, check_scope=True):
    if not isinstance(r, dict):
        raise ValueError('expected a seat registry object')
    if r.keys() - REGISTRY_KEYS:
        raise ValueError('unknown registry keys: ' + ', '.join(sorted(r.keys() - REGISTRY_KEYS)))
    entries, pending = r.get('seats', {}), r.get('pending', {})
    stored = r.get('governance', '')
    if not isinstance(entries, dict) or not isinstance(pending, dict) or (stored != '' and not _seat_id(stored)):
        raise ValueError('invalid seats, pending, or governance')
    if not _strings(r.get('governance_sessions', [])):
        raise ValueError('invalid governance sessions')
    if 'tier0_cleared' in r and (r['tier0_cleared'] is not True or stored or r.get('governance_sessions')
                                 or 'governance' not in r or 'seats' not in r):
        raise ValueError('invalid Tier 0 clearance marker')
    retired = r.get('retired_domains', [])
    if not isinstance(retired, list) or not all(_domain_id(d) for d in retired):
        raise ValueError('invalid retired domains')
    for seat, entry in list(entries.items()) + list(pending.items()):
        if not _seat_id(seat) or not isinstance(entry, dict):
            raise ValueError(f'invalid seat entry: {seat}')
    if any('bound_sessions' in entry for entry in pending.values()):
        raise ValueError('bound_sessions require a registered named seat')
    renamed = r.get('renamed', {})
    if not isinstance(renamed, dict) or not all(
            _seat_id(old) and _seat_id(new) and old.startswith('name:') and new.startswith('name:')
            for old, new in renamed.items()):
        raise ValueError('invalid seat rename map')
    for old in renamed:
        canonical_seat(old, r)
    g = policy_governance() or stored
    named = named_in_policy()
    leads = {}
    bindings = {}
    for seat, entry in entries.items():
        unknown = entry.keys() - SEAT_KEYS
        if unknown:
            raise ValueError(f'{seat}: unknown seat entry keys: ' + ', '.join(sorted(unknown)))
        for field in ('name', 'duty'):
            if field in entry and not isinstance(entry[field], str):
                raise ValueError(f'{seat}: invalid {field}')
        for field in ('scope', 'read_scope', 'tags', 'sessions', 'lead_sessions'):
            if not _strings(entry.get(field, [])):
                raise ValueError(f'{seat}: invalid {field}')
        if 'bound_sessions' in entry:
            bound = entry['bound_sessions']
            if not seat.startswith('name:') or not _strings(bound) or not all(SESSION_ID.fullmatch(sid) for sid in bound):
                raise ValueError(f'{seat}: invalid bound_sessions')
            for sid in bound:
                if sid in bindings:
                    raise ValueError(f'session {sid} is already bound to {bindings[sid]}')
                if sid in r.get('governance_sessions', []):
                    raise ValueError(f'session {sid} is bound to governance')
                bindings[sid] = seat
        lead, parent = entry.get('leads_domain'), entry.get('parent_domain')
        if 'domain_epoch' in entry and not isinstance(entry['domain_epoch'], str):
            raise ValueError(f'{seat}: invalid domain epoch')
        for field in ('leads_domain', 'parent_domain'):
            if field in entry and not _domain_id(entry[field]):
                raise ValueError(f'{seat}: invalid {field}')
        if seat == g and (lead or parent):
            raise ValueError(f'{seat}: governance must be directly at the top')
        if 'journal' in entry.get('tags', []) and (lead or parent):
            raise ValueError(f'{seat}: journal must be directly under governance')
        if parent and seat in named:
            raise ValueError(f'{seat}: domain children cannot hold global policy permissions')
        if lead:
            if not g or (g not in entries and not policy_governance()):
                raise ValueError('a domain lead needs an active governance seat')
            if parent:
                raise ValueError(f'{seat}: a lead cannot have parent_domain (invalid hierarchy depth or cycle)')
            if lead in leads or lead in retired:
                raise ValueError(f'{seat}: duplicate or retired domain {lead}')
            if seat.startswith('dir:') and len(entry.get('lead_sessions', [])) != 1:
                raise ValueError(f'{seat}: a directory lead needs exactly one bound session')
            leads[lead] = seat
        elif 'lead_sessions' in entry:
            raise ValueError(f'{seat}: lead sessions require a domain')
    conflicts = []
    for seat, entry in entries.items():
        for sid in entry.get('lead_sessions', []):
            if sid in bindings and bindings[sid] != seat:
                raise ValueError(f'session {sid} is bound to directory or lead seat {seat}')
        domain = entry.get('parent_domain')
        if not domain:
            continue
        if domain not in leads:
            raise ValueError(f'{seat}: dangling parent_domain {domain}; no active lead')
        if check_scope:
            conflicts += [f'{seat} {p}' for p in _scope_conflicts(entry, entries[leads[domain]])]
    if conflicts:
        raise ValueError('domain scope exceeds the lead ceiling: ' + ', '.join(conflicts))


def canonical_seat(seat, reg):
    renamed = reg.get('renamed', {})
    seen = set()
    while seat in renamed and seat not in reg.get('seats', {}) and seat not in reg.get('pending', {}):
        if seat in seen:
            raise ValueError(f'cyclic seat rename: {seat}')
        seen.add(seat)
        seat = renamed[seat]
    return seat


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


def bound_seat(reg, sid):
    return next((seat for seat, entry in reg['seats'].items() if sid in entry.get('bound_sessions', [])), '')


def identify(e, s, *, reg=None):
    """Resolve an explicit binding before the cached seat or launcher and directory defaults."""
    from . import session
    if s.get('ephemeral'):
        return ''
    if not s.get('seat') and ephemeral(e):
        s['seat'], s['ephemeral'] = '', True
        s['project'] = project_root(e.get('cwd'))
        return ''
    sid = e.get('session', '')
    if sid:
        session.follow_binding(s, sid, registry() if reg is None else reg)
    if s.get('seat'):
        if not s.get('project'):
            s['project'] = project_root(e.get('cwd'))
        return s['seat']
    name = seat_name(sid)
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
    return governance_of(registry())


def governance_of(reg):
    return policy_governance() or reg['governance']


def has_domains(reg):
    return bool(reg.get('retired_domains') or any(v.get('leads_domain') for v in reg.get('seats', {}).values()))


def is_governance(seat, session_id=None):
    """The governance seat. A named seat is one window by its name; a project directory may hold several
    sessions, so there only the session(s) the user named govern (`session_id` None: cannot tell, e.g. a
    command run outside any harness)."""
    return _is_governance(registry(), seat, session_id)


def _is_governance(reg, seat, session_id):
    g = governance_of(reg)
    if not g or seat != g or not seat.startswith('dir:') or session_id is None:
        return bool(g) and seat == g
    sessions = reg.get('governance_sessions', []) if reg['governance'] == g else []
    return not sessions or session_id in sessions


def lead_domain(seat, session_id='', reg=None):
    reg = registry() if reg is None else reg
    entry = reg['seats'].get(seat, {})
    if seat.startswith('dir:') and session_id not in entry.get('lead_sessions', []):
        return ''
    return entry.get('leads_domain', '')


def domain(seat, session_id='', reg=None):
    reg = registry() if reg is None else reg
    return reg['seats'].get(seat, {}).get('parent_domain', '') or lead_domain(seat, session_id, reg)


def membership(seat, session_id='', reg=None):
    reg = registry() if reg is None else reg
    domain_id = domain(seat, session_id, reg)
    return domain_id, reg['seats'].get(seat, {}).get('domain_epoch', '') if domain_id else ''


def lead_of(domain_id, reg=None):
    reg = registry() if reg is None else reg
    return next((s for s, v in reg['seats'].items() if v.get('leads_domain') == domain_id), '')


def reviewer(reg=None):
    reg = registry() if reg is None else reg
    g = governance_of(reg)
    if not g:
        return ''
    # Legacy registries may contain several tags. The first eligible seat is the only reviewer.
    return next((s for s, v in sorted(reg['seats'].items()) if s != g and 'journal' in v.get('tags', [])), '')


def direct_work_seats(reg):
    reserved = named_in_policy() | {governance_of(reg)}
    return {seat for seat, entry in reg['seats'].items() if seat not in reserved
            and not entry.get('parent_domain') and not entry.get('leads_domain') and 'journal' not in entry.get('tags', [])}


def authorize(seat, sid, action, target=None, *, reg=None):
    """Check a live actor against the registry. History targets carry their recorded domain."""
    reg = registry() if reg is None else reg
    l1 = _is_governance(reg, seat, sid)
    lead = lead_domain(seat, sid, reg)
    review = bool(seat) and seat == reviewer(reg)
    tier0 = not governance_of(reg) and not strict()
    if action == 'hierarchy':
        return l1
    if action == 'govern':
        return l1 or tier0
    if action == 'review':
        return review
    if action == 'domain_write':
        return l1 or bool(lead and lead == target)
    if action == 'domain_read':
        return l1 or bool(target and domain(seat, sid, reg) == target)
    if action == 'try_rules':
        if l1 or tier0:
            return True
        target_seat, target_session = target
        own = domain(seat, sid, reg)
        return bool(own and domain(target_seat, target_session, reg) == own and (lead or seat == target_seat))
    if action == 'history':
        other, recorded, epoch = target
        if l1 or review:
            return True
        if lead:
            entry = reg['seats'].get(other, {})
            return (recorded, epoch) == (lead, entry.get('domain_epoch', '')) and (
                other == seat or entry.get('parent_domain') == lead)
        return bool(seat) and seat == other and not (
            seat.startswith('dir:') and reg['seats'].get(seat, {}).get('leads_domain') and recorded)
    if action == 'history_target':
        return l1 or review or (bool(seat) and (seat == target or
                bool(lead and reg['seats'].get(target, {}).get('parent_domain') == lead)))
    if action == 'todo_read':
        return l1 or bool(seat and (seat == target or lead and reg['seats'].get(target, {}).get('parent_domain') == lead))
    if action in ('admit_child', 'manage_child', 'tell', 'assign'):
        if l1 or tier0:
            return True
        entry = reg['seats'].get(target)
        return bool(lead and target not in named_in_policy() and target != governance_of(reg)
                    and (entry is None and action == 'admit_child' or
                         entry is not None and entry.get('parent_domain') == lead))
    if action in ('inbox_handle', 'inbox_read', 'inbox_escalate', 'inbox_queue'):
        handler = target['handler']
        mine = bool(lead and handler == lead)
        if action == 'inbox_escalate':
            return mine
        handles = l1 or (review and handler == 'review') or mine or tier0
        if action == 'inbox_queue':
            return mine or (review and handler == 'review') or (
                l1 and (handler == 'governance' or handler == 'review' and not reviewer(reg)))
        if action == 'inbox_read':
            origin = target.get('origin_domain', '')
            own_domain = domain(seat, sid, reg)
            return handles or (bool(seat) and target.get('seat') == seat and
                               (not (lead or origin and reg['seats'].get(seat, {}).get('leads_domain'))
                                or origin == own_domain))
        return handles
    if action == 'memory_review':
        return review or l1 or tier0
    raise ValueError(f'unknown seat action: {action}')


def authorize_actor(actor, action, target=None, *, reg=None):
    """Internal callers omit the actor. User-facing entry points pass their seat and session."""
    return actor is None or authorize(*actor, action, target, reg=reg)


def _require(actor, action, target=None, *, reg=None):
    if not authorize_actor(actor, action, target, reg=reg):
        raise ValueError('seat authority denied: ' + action)


def strict():
    return bool(config.policy().get('strict'))


def tier0_blockers():
    return [key for key, pinned in (('governance_seat', policy_governance()), ('strict', strict())) if pinned]


def tier():
    if strict():
        return 2
    return 1 if governance() else 0


def strict_applies(seat):
    """Strict tier covers every seat, or only named ones (policy "strict_scope": "named"), so sessions a
    user opens ad hoc in a terminal keep working while the long-running named windows are governed."""
    return strict() and not (config.policy().get('strict_scope') == 'named' and seat.startswith('dir:'))


def registered(seat, session_id=''):
    return _registered(registry(), seat, session_id)


def _registered(reg, seat, session_id):
    if _is_governance(reg, seat, session_id or None) or seat in named_in_policy():
        return True
    if strict() and not strict_applies(seat):
        return True
    entry = reg['seats'].get(seat)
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


def scope_path(path):
    """Map a real path in a linked worktree to the equivalent path in the main worktree."""
    p = config.expand(path).resolve()
    ancestor = next((d for d in (p, *p.parents) if d.is_dir()), p.parent)
    if not any((d / '.git').exists() for d in (ancestor, *ancestor.parents)):
        return p
    tree = worktree_root(str(ancestor))
    if tree:
        return (Path(project_root(tree)) / p.relative_to(tree)).resolve()
    return p


def _inside(path, root):
    return path == root or root in path.parents


def _business_path(p):
    import tempfile
    home = store.home().resolve()
    if _inside(p, home) or _inside(home, p) or _inside(p, Path('/dev')):
        return False
    temps = {Path(x).resolve() for x in (tempfile.gettempdir(), '/tmp', '/var/tmp')}
    scratch = {config.expand(x).resolve() for x in (config.policy().get('scope_temp') or []) +
               (config.policy().get('scope_extra') or []) if x}
    return not any(_inside(x, p) or (x not in temps and _inside(p, x)) for x in temps | scratch)


def _scope_conflicts(child, lead):
    roots = [scope_path(p) for p in lead.get('scope', [])]
    ceiling = bool(roots or 'readonly' in lead.get('tags', []))
    writes = child.get('scope', [])
    reads = child.get('read_scope', [])
    read_roots = roots + [scope_path(p) for p in lead.get('read_scope', [])]
    return [p for paths, allowed in ((writes, roots), (reads, read_roots)) for p in paths
            if not _business_path(scope_path(p)) or ceiling and not any(_inside(scope_path(p), r) for r in allowed)]


def check_changed_scopes(before, after, touched):
    """An external scope conflict only blocks mutations that touch its scope or domain membership."""
    def scope_fields(entry):
        return (entry.get('scope'), entry.get('read_scope'), 'readonly' in entry.get('tags', []),
                entry.get('parent_domain'), entry.get('leads_domain'))

    old, new = before['seats'], after['seats']
    changed = {seat for seat, entry in new.items() if scope_fields(entry) != scope_fields(old.get(seat, {}))}
    conflicts = []
    for seat, entry in new.items():
        parent = entry.get('parent_domain')
        if not parent:
            continue
        lead = lead_of(parent, after)
        if seat in touched or seat in changed or lead in changed:
            conflicts.extend(f'{seat} {p}' for p in _scope_conflicts(entry, new[lead]))
    if conflicts:
        raise ValueError('domain scope exceeds the lead ceiling: ' + ', '.join(conflicts))


def _intersect(left, right):
    return list(dict.fromkeys(str(b if _inside(b, a) else a)
                              for a in map(scope_path, left) for b in map(scope_path, right)
                              if _inside(a, b) or _inside(b, a)))


def effective_scope(seat, reg=None):
    """Writable roots (None means unchecked), read roots and whether paths use worktree mapping."""
    reg = registry() if reg is None else reg
    child = reg['seats'].get(seat, {})
    writes, reads = child.get('scope', []), child.get('read_scope', [])
    readonly = 'readonly' in child.get('tags', [])
    lead = reg['seats'].get(lead_of(child['parent_domain'], reg), {}) if child.get('parent_domain') else {}
    ceiling = lead.get('scope', [])
    if 'readonly' in lead.get('tags', []):
        readonly = True
    if ceiling:
        writes = _intersect(writes or ceiling, ceiling)
    if ceiling or 'readonly' in lead.get('tags', []):
        reads = _intersect(reads, ceiling + lead.get('read_scope', []))
    if lead:
        effective = [p for p in writes if _business_path(scope_path(p))]
        writes = effective if writes or ceiling else None
        reads = [p for p in reads if _business_path(scope_path(p))]
    else:
        writes = writes or None
    return ([] if readonly else writes), reads, bool(lead)


def _parent(ref, reg):
    if ref in ('', 'governance', governance_of(reg)):
        return ''
    entry = reg['seats'].get(ref, {})
    if not entry.get('leads_domain'):
        raise ValueError(f'{ref} is not an active domain lead')
    return entry['leads_domain']


def _set_parent(entry, parent, reg):
    if entry.get('leads_domain'):
        raise ValueError('a lead cannot be moved under another seat')
    if parent != entry.get('parent_domain', ''):
        entry['domain_epoch'] = uuid.uuid4().hex
    if parent:
        lead = reg['seats'][lead_of(parent, reg)]
        for field, roots in (('scope', lead.get('scope', [])),
                             ('read_scope', lead.get('scope', []) + lead.get('read_scope', []))):
            paths = entry.get(field, [])
            if paths and (lead.get('scope') or 'readonly' in lead.get('tags', [])):
                # A disjoint writable override expires on reassignment, so the destination scope is inherited.
                entry[field] = _intersect(paths, roots)
        entry['parent_domain'] = parent
    else:
        entry.pop('parent_domain', None)


def admit(seat, duty_text='', tags_=None, by='governance', session_id='', scope_=None, read_scope_=None, name=None,
          *, actor=None, lead=False, parent=KEEP_PARENT, replace='', adopt=()):
    from . import session
    if adopt and not lead:
        raise ValueError('--adopt requires --lead')
    explicit = session_id if seat.startswith('name:') else ''
    if explicit and not SESSION_ID.fullmatch(explicit):
        raise ValueError('--session requires a valid session ID')
    with session.edit_binding(explicit) as state, _edit(seat) as (r, current):
        adopt = tuple(dict.fromkeys(canonical_seat(child, current) for child in adopt))
        existing = current['seats'].get(seat)
        if lead or replace:
            _require(actor, 'hierarchy', reg=current)
            if parent is not KEEP_PARENT:
                raise ValueError('--lead and --parent are mutually exclusive')
        else:
            action = 'admit_child' if existing is None else 'manage_child'
            _require(actor, action, seat, reg=current)
        actor_domain = lead_domain(*actor, reg=current) if actor else ''
        if actor_domain:
            if existing and any(v is not None for v in (tags_, scope_, read_scope_)):
                raise ValueError('domain leads cannot change the tags or scope of existing children')
            if set(tags_ or ()) & {'lead', 'journal'}:
                raise ValueError('domain leads cannot grant lead or journal tags')
        pending = (current['pending'].get(seat) or {}).get('session', '')
        bound = session_id or pending
        entry = r['seats'].setdefault(seat, {})
        if lead and existing and existing.get('parent_domain'):
            raise ValueError('move this child directly under governance before appointing it as a lead')
        entry.update(duty=duty_text or entry.get('duty', ''), tags=list(tags_ if tags_ is not None else entry.get('tags', [])),
                     since=entry.get('since', store.today()), by=by)
        if name is not None:
            entry['name'] = name
        if scope_ is not None:
            entry['scope'] = [str(scope_path(x)) for x in scope_ if x]
        if read_scope_ is not None:
            entry['read_scope'] = [str(scope_path(x)) for x in read_scope_ if x]
        if lead and seat.startswith('dir:'):
            original = entry.get('lead_sessions', [])
            candidates = set(directory_sessions(seat)) | set(entry.get('sessions', []))
            if pending:
                candidates.add(pending)
            if session_id and session_id not in candidates:
                raise ValueError('--session must identify a known session of the directory lead')
            if not session_id and not original and len(candidates) != 1:
                raise ValueError('appointing a directory lead requires one known session; specify --session')
            bound = session_id or (original[0] if original else next(iter(candidates)))
            if original and original != [bound]:
                entry['domain_epoch'] = uuid.uuid4().hex
            entry['lead_sessions'] = [bound]
        if bound:
            entry.setdefault('sessions', [])
            if bound not in entry['sessions']:
                entry['sessions'].append(bound)
        if lead:
            if not governance_of(current):
                raise ValueError('a domain lead needs an active governance seat')
            domain_id = entry.get('leads_domain')
            if replace:
                old = r['seats'].get(replace, {})
                if replace == seat or domain_id or not old.get('leads_domain'):
                    raise ValueError('replace requires a different active lead and a seat that does not already lead')
                domain_id = old.pop('leads_domain')
                old.pop('lead_sessions', None)
            slug = re.sub(r'[^a-z0-9]+', '-', seat.partition(':')[2].lower()).strip('-')[-32:].strip('-')
            if not entry.get('leads_domain'):
                entry['domain_epoch'] = uuid.uuid4().hex
            entry['leads_domain'] = domain_id or f'd-{slug or "domain"}-{uuid.uuid4().hex}'
            if adopt:
                updated = _with_imports(r)
                eligible = direct_work_seats(current) - {seat}
                for child in adopt:
                    if child not in eligible:
                        raise ValueError(f'cannot adopt {child}: expected an existing direct work seat')
                    conflicts = _scope_conflicts(current['seats'][child], updated['seats'][seat])
                    if conflicts:
                        raise ValueError(f'cannot adopt {child}: domain scope exceeds the lead ceiling: '
                                         + ', '.join(conflicts))
                    _set_parent(r['seats'].setdefault(child, {}), entry['leads_domain'], updated)
        elif parent is not KEEP_PARENT or actor_domain and existing is None:
            new_parent = actor_domain if parent is KEEP_PARENT else _parent(parent, current)
            if actor_domain and new_parent != actor_domain:
                raise ValueError('a domain lead may admit children only in its own domain')
            if existing and new_parent != existing.get('parent_domain', ''):
                raise ValueError('use seat move to change an existing seat’s parent')
            if new_parent:
                _require(actor, 'admit_child' if actor_domain else 'hierarchy', seat, reg=current)
                entry['parent_domain'] = new_parent
                if not existing:
                    entry['domain_epoch'] = uuid.uuid4().hex
        if explicit:
            _bind_session(entry, seat, explicit, state, actor, current)
        if not pending or not lead or pending == bound:
            r['pending'].pop(seat, None)
    if adopt:
        session.update_seats({seat, *adopt})
    store.commit(f'seats: admit {label(seat)}', by, [store.path(REGISTRY)])


def _bind_session(entry, seat, sid, state, actor, reg):
    owner = bound_seat(reg, sid)
    if owner and owner != seat:
        raise ValueError(f'session {sid} is already bound to {owner}')
    for other, info in reg['seats'].items():
        if other != seat and sid in info.get('lead_sessions', []):
            raise ValueError(f'session {sid} is bound to lead seat {other}')
    if state.get('ephemeral'):
        raise ValueError('cannot bind an ephemeral session')
    source = canonical_seat(state.get('seat', ''), reg)
    if source and source != seat and _is_governance(reg, source, sid):
        raise ValueError(f'session {sid} is bound to governance')
    if actor is not None and not _is_governance(reg, *actor):
        lead = lead_domain(*actor, reg=reg)
        if not lead or entry.get('parent_domain') != lead or source not in ('', seat):
            raise ValueError('only governance can bind a session across seats; domain leads can bind their own children')
    if not owner:
        entry.setdefault('bound_sessions', []).append(sid)


def directory_sessions(seat):
    d = store.state('sessions')
    rows = [store.read_json(f, {}) for f in d.glob('*.json')]
    return [s['sid'] for s in rows if s.get('seat') == seat and s.get('sid')]


def move(seat, parent, *, actor=None):
    from . import session
    with _edit(seat) as (r, current):
        _require(actor, 'hierarchy', reg=current)
        if seat not in current['seats'] or seat == governance_of(current):
            raise ValueError(f'{seat} is not a movable work seat')
        entry = r['seats'].setdefault(seat, {})
        _set_parent(entry, _parent(parent, current), current)
    session.update_seats({seat})
    store.commit(f'seats: move {label(seat)}', 'governance', [store.path(REGISTRY)])


def _retire_leads(raw, current, leads):
    domains = {raw['seats'][seat].pop('leads_domain') for seat in leads}
    for seat in leads:
        entry = raw['seats'][seat]
        entry.pop('lead_sessions', None)
        entry['domain_epoch'] = uuid.uuid4().hex
    children = set()
    for seat, entry in raw['seats'].items():
        if entry.get('parent_domain') in domains:
            _set_parent(entry, '', current)
            children.add(seat)
    raw['retired_domains'].extend(sorted(domains))
    return children | set(leads)


def downgrade(lead=None, *, clear=False, actor=None):
    """Retire one or all active domains, optionally returning to Tier 0 in the same registry write."""
    from . import govern, session
    with _edit() as (raw, current):
        if clear:
            blockers = tier0_blockers()
            if blockers:
                raise ValueError(tier0_blocker_message(blockers))
        _require(actor, 'hierarchy', reg=current)
        active = [seat for seat, entry in current['seats'].items() if entry.get('leads_domain')]
        if lead is not None:
            if lead not in active:
                raise ValueError(f'{lead} is not an active domain lead')
            active = [lead]
        affected = _retire_leads(raw, current, active)
        if clear:
            raw.update(governance='', governance_sessions=[], tier0_cleared=True)
    # Retired domains route to governance immediately, even before their stored handlers are updated.
    inbox_paths = govern.reassign_retired_domains(raw['retired_domains'])
    if affected:
        session.update_seats(affected)
    message = 'clear governance' if clear else f'demote {lead}' if lead else 'flatten domains'
    store.commit(f'seats: {message}', 'governance', [store.path(REGISTRY), *inbox_paths])


def tier0_blocker_message(blockers):
    from .i18n import t
    return t('setup.clear-blocked', keys=', '.join(blockers))


def drop(seat, reassign=KEEP_PARENT, *, actor=None):
    from . import session
    children = []
    with _edit() as (r, current):
        entry = current['seats'].get(seat, {})
        domain_id = entry.get('leads_domain')
        _require(actor, 'hierarchy' if domain_id or reassign is not KEEP_PARENT else 'govern', reg=current)
        display = label(seat, current['seats'])
        if seat == policy_governance():
            raise ValueError('replace the governance seat in policy first')
        if domain_id:
            children = [s for s, v in r['seats'].items() if v.get('parent_domain') == domain_id]
            if children and reassign is KEEP_PARENT:
                raise ValueError('lead has children; use --reassign or move them first: ' + ', '.join(children))
            if reassign is not KEEP_PARENT:
                parent = _parent(reassign, current)
                if parent == domain_id:
                    raise ValueError('cannot reassign children to the lead being dropped')
                for child in children:
                    _set_parent(r['seats'][child], parent, current)
            r['retired_domains'].append(domain_id)
        r['seats'].pop(seat, None)
        if r.get('governance') == seat:
            r['governance'] = ''
            r.pop('governance_sessions', None)
    for sid in entry.get('bound_sessions', []):
        with session.edit_binding(sid):
            pass
    if domain_id:
        session.update_seats({seat, *children})
    store.commit(f'seats: drop {display}', 'governance', [store.path(REGISTRY)])


def rename(old, new, *, actor=None):
    """A window gets another name: its registry entry, its folder (memory, to-dos, notices), its sessions, the
    inbox and mistake records, the policy's governance seat and permissions, the background log and the journal
    move with it. Returns what still names the old one outside agent-kit (the imported registry), for the caller
    to change. Refused when the new name is taken."""
    import json as _json
    import shutil
    from . import memory, session
    if not (old.startswith('name:') and new.startswith('name:')) or old == new:
        raise ValueError('rename takes two window names')
    home = store.path('seats', memory.seat_key(new))
    with _edit(new) as (r, reg):
        _require(actor, 'hierarchy', reg=reg)
        own_data = home.exists() and {p.name for p in home.iterdir()} - {'seat.json'}
        imported = reg['seats'].get(new, {}).get('by') == 'import'
        if own_data or (new in reg['seats'] and not imported):
            raise ValueError(f'{label(new, reg["seats"])} is already a window')
        for part in ('seats', 'pending'):
            if old in r.setdefault(part, {}):
                entry = r[part].pop(old)
                r[part].setdefault(new, entry)
        if old in reg['seats'] and new not in r['seats']:
            r['seats'][new] = reg['seats'][old]
        renamed = r.setdefault('renamed', {})
        renamed.pop(new, None)
        renamed[old] = new
        if r.get('governance') == old:
            r['governance'] = new
    src = store.path('seats', memory.seat_key(old))
    dst = store.path('seats', memory.seat_key(new))
    if src.exists():
        if dst.exists():
            shutil.rmtree(dst)  # only its seat.json, created by a lookup of the new name
        src.rename(dst)
    store.write_json(dst / 'seat.json', {'seat': new})
    session.update_seats({old}, renamed=new)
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
    src_reg = import_source()
    left = []
    if src_reg and old[5:] in store.read_json(src_reg, {}):
        left.append(str(src_reg))
    return left


def set_governance(seat, by='user', session_id='', name=None, *, actor=None, bootstrap=False):
    """The user selects the governance seat (tier 1 from now on). For a project directory, the session that
    asked is recorded: another window opened in the same project is a work window."""
    with _edit() as (r, current):
        if bootstrap and (governance_of(current) or strict()):
            raise ValueError('no registered seat for this harness session')
        if governance_of(current):
            _require(actor, 'hierarchy', reg=current)
        if policy_governance() and policy_governance() != seat:
            raise ValueError('policy.governance_seat takes precedence; replace it in policy')
        r['governance'] = seat
        r.pop('tier0_cleared', None)
        r['governance_sessions'] = [session_id] if seat.startswith('dir:') and session_id else []
        entry = r.setdefault('seats', {}).setdefault(seat, {'duty': '', 'tags': [], 'since': store.today(), 'by': by})
        if name is not None:
            entry['name'] = name
        r.setdefault('pending', {}).pop(seat, None)
    store.commit(f'seats: governance is {label(seat)}', by, [store.path(REGISTRY)])
    onboarding.set_status('done')


def on_session_start(seat, session_id, asked=''):
    """Returns 'governance' | 'known' | 'admitted' | 'pending'."""
    reg = registry()
    seat = canonical_seat(seat, reg)
    if _is_governance(reg, seat, session_id):
        return 'governance'
    if seat in named_in_policy() or _registered(reg, seat, session_id) and seat in reg['seats']:
        return 'known'
    with _edit() as (r, current):
        seat = canonical_seat(seat, r)
        if _is_governance(current, seat, session_id):
            return 'governance'
        if seat in named_in_policy() or _registered(current, seat, session_id) and seat in current['seats']:
            return 'known'
        if strict_applies(seat):
            r.setdefault('pending', {})[seat] = {'since': store.now(), 'asked': asked, 'session': session_id}
            return 'pending'
        entry = r['seats'].setdefault(seat, {'duty': '', 'tags': [], 'since': store.today(), 'by': 'auto'})
        if session_id and session_id not in entry.setdefault('sessions', []):
            entry['sessions'].append(session_id)
    store.commit(f'seats: admit {label(seat)}', 'auto', [store.path(REGISTRY)])
    return 'admitted'


def matches(seat, patterns):
    """True when the seat's name (or project directory) matches one of the glob patterns."""
    key = seat.partition(':')[2]
    return any(fnmatch.fnmatch(key, p) or fnmatch.fnmatch(Path(key).name, p) for p in patterns or [])
