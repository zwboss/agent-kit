"""tmux integration for CLI+tmux seats: window creation, mapping, wakeup, and live status badges."""
import functools
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import store

STATUS_COLORS = {
    'running': 'colour46',   # bright green
    'confirm': 'colour226',  # bright yellow
    'done': 'colour51',      # cyan
    'error': 'colour196',    # red
    'paused': 'colour244',   # gray
    'idle': 'colour250',     # light gray
    'unbound': 'colour240',  # dim
}


def in_tmux(env=None):
    env = os.environ if env is None else env
    return bool(env.get('TMUX')) and not env.get('AGENT_KIT_NO_TMUX')


def run_tmux(*args, env=None, timeout=5):
    """Run a tmux command using the active $TMUX socket. Returns CompletedProcess or None on error."""
    env = os.environ if env is None else env
    if not in_tmux(env):
        return None
    tmux_bin = shutil.which('tmux')
    if not tmux_bin:
        return None
    try:
        return subprocess.run(
            [tmux_bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def current_session(env=None):
    p = run_tmux('display-message', '-p', '#{session_name}', env=env)
    return p.stdout.strip() if p and p.returncode == 0 else ''


def current_pane_info(env=None):
    """Return {'session', 'window_id', 'window_index', 'window_name', 'pane_id'} for the active pane."""
    env = os.environ if env is None else env
    pane = env.get('TMUX_PANE', '')
    args = ['display-message', '-p']
    if pane:
        args.extend(['-t', pane])
    args.append('#{session_name}\t#{window_id}\t#{window_index}\t#{window_name}\t#{pane_id}')
    p = run_tmux(*args, env=env)
    if not p or p.returncode != 0 or not p.stdout.strip():
        return {}
    parts = p.stdout.strip().split('\t')
    if len(parts) < 5:
        return {}
    return {
        'session': parts[0],
        'window_id': parts[1],
        'window_index': parts[2],
        'window_name': parts[3],
        'pane_id': parts[4],
    }


def list_windows(env=None):
    """List windows in the current tmux session with agent-kit metadata options."""
    fmt = (
        '#{session_name}\t#{window_index}\t#{window_id}\t#{window_name}\t'
        '#{window_active}\t#{@agent_kit_seat}\t#{@agent_kit_session}\t#{@agent_kit_status}'
    )
    p = run_tmux('list-windows', '-F', fmt, env=env)
    if not p or p.returncode != 0:
        return []
    out = []
    for line in p.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) < 8:
            continue
        out.append({
            'session': parts[0],
            'window_index': parts[1],
            'window_id': parts[2],
            'window_name': parts[3],
            'active': parts[4] == '1',
            'tag_seat': parts[5],
            'tag_session': parts[6],
            'tag_status': parts[7],
        })
    return out


def list_panes(env=None):
    """List panes in the current tmux session."""
    fmt = (
        '#{window_index}\t#{window_id}\t#{window_name}\t#{pane_id}\t'
        '#{pane_pid}\t#{pane_current_command}\t#{pane_current_path}\t#{@agent_kit_seat}\t#{@agent_kit_session}\t#{@agent_kit_org_sidebar}'
    )
    p = run_tmux('list-panes', '-s', '-F', fmt, env=env)
    if not p or p.returncode != 0:
        return []
    out = []
    for line in p.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) < 9:
            continue
        out.append({
            'window_index': parts[0],
            'window_id': parts[1],
            'window_name': parts[2],
            'pane_id': parts[3],
            'pane_pid': parts[4],
            'command': parts[5],
            'cwd': parts[6],
            'tag_seat': parts[7],
            'tag_session': parts[8],
            'is_sidebar': len(parts) >= 10 and parts[9] == '1',
        })
    return out


_BG_IGNORE_PATTERNS = (
    re.compile(r'(?:org_pane[/\\]mcp_server\.mjs|\bmcp_server\b|[/\\]sidecars[/\\])', re.I),
    re.compile(r'(?:language_server|antigravity-ls|cloudcode)', re.I),
    re.compile(r'\bagent-kit\s+(?:hook|org|dispatch\s+--watch-queue)\b', re.I),
    re.compile(r'^ps\s+-axo\b', re.I),
)


@functools.lru_cache(maxsize=64)
def _compile_bg_ignore(patterns_tuple):
    compiled = []
    for pat in patterns_tuple:
        if not isinstance(pat, str) or not pat.strip():
            continue
        try:
            compiled.append(re.compile(pat, re.I))
        except (re.error, OverflowError, RecursionError):
            continue
    return tuple(compiled)


def _bg_ignore_patterns(extra_ignore=None):
    if extra_ignore is None:
        try:
            from . import config
            raw = (config.policy().get('patterns') or {}).get('bg_ignore') or ()
        except Exception:
            raw = ()
    else:
        raw = extra_ignore
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        return _BG_IGNORE_PATTERNS
    raw_strs = []
    extra_compiled = []
    for item in raw:
        if isinstance(item, re.Pattern):
            if item.pattern and item.pattern.strip():
                extra_compiled.append(item)
        elif isinstance(item, str) and item.strip():
            raw_strs.append(item)
    if not raw_strs and not extra_compiled:
        return _BG_IGNORE_PATTERNS
    return _BG_IGNORE_PATTERNS + _compile_bg_ignore(tuple(raw_strs)) + tuple(extra_compiled)
_HARNESS_PROC_NAMES = {'agy', 'claude', 'codex'}
_SHELL_PROC_NAMES = {'sh', 'zsh', 'bash', 'fish', 'dash', 'ksh', 'csh', 'tcsh', 'login', 'tmux'}


def _proc_basename(args):
    tok = (args or '').strip().split(None, 1)[0] if args else ''
    return os.path.basename(tok).lstrip('-').lower()


def _is_shell_wrapper(args):
    parts = (args or '').strip().split(None, 2)
    if not parts:
        return False
    base = os.path.basename(parts[0]).lstrip('-').lower()
    if base not in _SHELL_PROC_NAMES:
        return False
    return len(parts) == 1 or parts[1] in ('-c', '-lc', '-ic')


def _is_bare_shell(args):
    parts = (args or '').strip().split()
    if not parts:
        return True
    base = os.path.basename(parts[0]).lstrip('-').lower()
    if base not in _SHELL_PROC_NAMES:
        return False
    return not any(tok in ('-c', '-lc', '-ic') for tok in parts[1:])


def _summarize_bg_task(args):
    text = ' '.join((args or '').split()).strip()
    if not text:
        return ''
    # Strip leading interpreter path for readability (e.g. /opt/.../Python /path/to/codex_task.py wait ...)
    parts = text.split()
    if len(parts) >= 2 and os.path.basename(parts[0]).lower().startswith('python'):
        script = os.path.basename(parts[1])
        rest = ' '.join(parts[2:])
        text = f'{script} {rest}'.strip()
    elif len(parts) >= 3 and _proc_basename(parts[0]) in _SHELL_PROC_NAMES and parts[1] in ('-c', '-lc', '-ic'):
        text = ' '.join(parts[2:]).strip()
    else:
        parts[0] = os.path.basename(parts[0])
        text = ' '.join(parts)
    if len(text) > 72:
        text = text[:69] + '…'
    return text


def _process_table():
    """Return ({pid: {'pid','ppid','stat','args'}}, {ppid: [child_pid, ...]}) filtering zombies."""
    try:
        p = subprocess.run(['ps', '-axo', 'pid=,ppid=,stat=,args='], capture_output=True, text=True, timeout=3,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return {}, {}
    by_pid = {}
    by_ppid = {}
    for line in p.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        pid, ppid, stat_s, args = parts
        if 'Z' in stat_s.upper():
            continue
        by_pid[pid] = {'pid': pid, 'ppid': ppid, 'stat': stat_s, 'args': args}
        by_ppid.setdefault(ppid, []).append(pid)
    return by_pid, by_ppid


_ENV_CID_RE = re.compile(
    r'(?:^|[\s\x00])ANTIGRAVITY_CONVERSATION_ID=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?=$|[\s\x00])',
    re.I,
)
_CID_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)
_PS_PID_LINE_RE = re.compile(r'^\s*(\d+)\s+(.*)$')


def read_pid_conversation_ids(pids):
    """Batch-extract ONLY `ANTIGRAVITY_CONVERSATION_ID` UUIDs for `pids` and discard raw env immediately.

    Privacy contract: never stores, logs, caches, or returns `ANTIGRAVITY_CSRF_TOKEN` or any raw environment text.
    Returns `{pid_str: uuid_lowercase}`.
    """
    pid_list = list(dict.fromkeys(str(p).strip() for p in (pids or ()) if str(p).strip().isdigit()))
    if not pid_list:
        return {}
    out = {}
    if sys.platform.startswith('linux'):
        prefix = b'ANTIGRAVITY_CONVERSATION_ID='
        for pid in pid_list:
            try:
                raw = Path(f'/proc/{pid}/environ').read_bytes()
            except OSError:
                continue
            for entry in raw.split(b'\x00'):
                if entry.startswith(prefix):
                    val = entry[len(prefix):].decode('ascii', 'ignore').strip()
                    if _CID_UUID_RE.fullmatch(val):
                        out[pid] = val.lower()
                    break
            del raw
        return out
    try:
        p = subprocess.run(
            ['ps', 'eww', '-o', 'pid=', '-o', 'command=', '-p', ','.join(pid_list)],
            capture_output=True,
            text=True,
            timeout=3,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return out
    if p.returncode != 0 or not p.stdout:
        return out
    for line in p.stdout.splitlines():
        m = _PS_PID_LINE_RE.match(line)
        if not m:
            continue
        pid = m.group(1)
        cm = _ENV_CID_RE.search(m.group(2))
        if cm:
            out[pid] = cm.group(1).lower()
    return out


def ls_listener_pids(port):
    """Return set of PID strings listening on loopback TCP `port` (best effort, empty set on error)."""
    try:
        port_num = int(port or 0)
    except (TypeError, ValueError):
        return set()
    if not (1 <= port_num <= 65535):
        return set()
    try:
        p = subprocess.run(
            ['lsof', '-nP', f'-iTCP:{port_num}', '-sTCP:LISTEN', '-Fp'],
            capture_output=True,
            text=True,
            timeout=2,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if p.returncode != 0 or not p.stdout:
        return set()
    return {line[1:].strip() for line in p.stdout.splitlines() if line.startswith('p') and line[1:].strip().isdigit()}


def _pane_tree_pids(pane_pid, proc_by_ppid):
    if not pane_pid:
        return set()
    visited = set()
    queue = [str(pane_pid)]
    while queue:
        pid = queue.pop(0)
        if pid in visited:
            continue
        visited.add(pid)
        for cpid in proc_by_ppid.get(pid, ()):
            if cpid not in visited:
                queue.append(cpid)
    return visited


def extract_bg_tasks(pane_pid, proc_by_pid, proc_by_ppid, *, include_meta=False, read_cids=None, extra_ignore=None):
    """Extract live non-infra background tasks running under a tmux pane's harness PID.

    Filters out zombies (stat containing Z), persistent MCP/sidecar servers (org_pane/mcp_server.mjs),
    language_server, bare shells, and the harness binary itself. When `include_meta=True`, batches
    `ANTIGRAVITY_CONVERSATION_ID` extraction for candidate PIDs and their non-infra ancestor wrappers
    (0 extra syscalls when no candidates exist) and returns `[{'pid', 'label', 'cid'}]`.
    """
    if not pane_pid or not proc_by_pid:
        return []
    pane_pid = str(pane_pid)
    root_pid = pane_pid
    pane_info = proc_by_pid.get(pane_pid)
    if pane_info and _proc_basename(pane_info.get('args', '')) not in _HARNESS_PROC_NAMES:
        # Locate direct harness child (e.g. zsh -> agy / claude / codex) if pane root is a login shell.
        for cpid in proc_by_ppid.get(pane_pid, ()):
            cinfo = proc_by_pid.get(cpid)
            if cinfo and _proc_basename(cinfo.get('args', '')) in _HARNESS_PROC_NAMES:
                root_pid = cpid
                break

    ignore_patterns = _bg_ignore_patterns(extra_ignore)

    def is_ignored(args, stat_s=''):
        if 'Z' in (stat_s or '').upper():
            return True
        base = _proc_basename(args)
        if base in _HARNESS_PROC_NAMES or _is_bare_shell(args):
            return True
        return any(pat.search(args or '') for pat in ignore_patterns)

    # Collect descendant tree under root_pid, preferring real leaf/child tasks over `zsh -c` wrappers.
    visited = {root_pid}
    queue = list(proc_by_ppid.get(root_pid, ()))
    descendants = []
    while queue:
        pid = queue.pop(0)
        if pid in visited:
            continue
        visited.add(pid)
        info = proc_by_pid.get(pid)
        if not info:
            continue
        stat_s = info.get('stat', '')
        args = info.get('args', '')
        if 'Z' in stat_s.upper():
            continue
        if any(pat.search(args) for pat in ignore_patterns):
            continue  # skip infra and configured ignored subtrees
        descendants.append(info)
        for cpid in proc_by_ppid.get(pid, ()):
            if cpid not in visited:
                queue.append(cpid)

    live_pids = {d['pid'] for d in descendants}
    candidates = []
    for info in descendants:
        pid = info['pid']
        args = info.get('args', '')
        if is_ignored(args, info.get('stat', '')):
            continue
        # If this is a shell wrapper (`zsh -c ...`) that has an active non-ignored child, show the child instead.
        if _is_shell_wrapper(args):
            has_real_child = any(
                cpid in live_pids and not is_ignored(proc_by_pid[cpid].get('args', ''), proc_by_pid[cpid].get('stat', ''))
                for cpid in proc_by_ppid.get(pid, ())
            )
            if has_real_child:
                continue
        label = _summarize_bg_task(args)
        if label:
            candidates.append((pid, label))
    if not candidates:
        return []
    if not include_meta:
        tasks = []
        seen = set()
        for _, label in candidates:
            if label not in seen:
                seen.add(label)
                tasks.append(label)
        return tasks

    # Batch-query CIDs for all candidates + their non-infra ancestors strictly below root_pid.
    query_pids = []
    seen_q = set()
    for pid, _ in candidates:
        cur = pid
        while cur and cur != root_pid and cur in live_pids:
            if cur not in seen_q:
                seen_q.add(cur)
                query_pids.append(cur)
            cur = proc_by_pid.get(cur, {}).get('ppid', '')
    reader = read_pid_conversation_ids if read_cids is None else read_cids
    raw_cids = reader(query_pids) or {}
    cid_map = {}
    for k, v in raw_cids.items():
        val = str(v or '').strip()
        if _CID_UUID_RE.fullmatch(val):
            cid_map[str(k)] = val.lower()

    records = []
    for pid, label in candidates:
        cid = cid_map.get(pid)
        if not cid:
            anc = proc_by_pid.get(pid, {}).get('ppid', '')
            while anc and anc != root_pid and anc in live_pids:
                if cid_map.get(anc):
                    cid = cid_map[anc]
                    break
                anc = proc_by_pid.get(anc, {}).get('ppid', '')
        records.append({'pid': pid, 'label': label, 'cid': cid or None})
    return records


_CONV_FLAG_RE = re.compile(
    r'(?:--conversation|--resume|-r)(?:=|\s+)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b',
    re.I,
)


def _pane_tree_cmds(pane_pid, proc_by_pid, proc_by_ppid):
    if not pane_pid or not proc_by_pid:
        return []
    pane_pid = str(pane_pid)
    cmds = []
    visited = set()
    queue = [pane_pid]
    while queue:
        pid = queue.pop(0)
        if pid in visited:
            continue
        visited.add(pid)
        info = proc_by_pid.get(pid)
        if info and info.get('args'):
            cmds.append(info['args'])
        for cpid in proc_by_ppid.get(pid, ()):
            if cpid not in visited:
                queue.append(cpid)
    return cmds


def _pane_conversation_ids(pane_pid, proc_by_pid, proc_by_ppid):
    found = set()
    for cmd in _pane_tree_cmds(pane_pid, proc_by_pid, proc_by_ppid):
        for m in _CONV_FLAG_RE.finditer(cmd):
            found.add(m.group(1).lower())
    return found


def verify_pane_session(pane_id, session_id, *, harness='', env=None, proc_table=None):
    """Verify whether `pane_id` actually belongs to `session_id` (prevents shared-LS TMUX_PANE pollution).

    Returns (matched_bool, window_id_str, foreign_bool):
      - `foreign_bool=True` means `pane_id` is actively running a DIFFERENT conversation UUID.
      - For Antigravity UUID sessions, requires positive verification (process tree contains `session_id`
        or window `@agent_kit_session == session_id`) before accepting the pane.
    """
    if not pane_id or not in_tmux(env):
        return False, '', False
    p = run_tmux(
        'display-message', '-p', '-t', pane_id,
        '#{window_id}\t#{pane_pid}\t#{@agent_kit_session}',
        env=env,
    )
    if not p or p.returncode != 0 or not p.stdout.strip():
        return False, '', False
    parts = p.stdout.strip().split('\t')
    win_id = parts[0].strip() if len(parts) >= 1 else ''
    pane_pid = parts[1].strip() if len(parts) >= 2 else ''
    tag_sid = parts[2].strip() if len(parts) >= 3 else ''

    sid = str(session_id or '').strip()
    sid_low = sid.lower()
    by_pid, by_ppid = _process_table() if proc_table is None else proc_table
    cmds = _pane_tree_cmds(pane_pid, by_pid, by_ppid)
    conv_ids = _pane_conversation_ids(pane_pid, by_pid, by_ppid)

    if sid and any(sid in cmd for cmd in cmds):
        return True, win_id, False
    if sid and conv_ids and sid_low not in conv_ids:
        return False, '', True
    if tag_sid:
        if sid and tag_sid == sid:
            return True, win_id, False
        if sid and tag_sid != sid:
            return False, '', True
    if harness == 'antigravity' and sid:
        return False, '', False
    return bool(win_id), win_id, False


_AGY_SUBCOMMANDS = {'remote-control', 'agentapi', 'auth', 'login', 'logout', 'version', 'help'}


def is_agy_tui_command(args):
    """Return True if `args` is an interactive `agy` TUI/LS host (excluding `remote-control serve` and subcommands)."""
    text = str(args or '').strip()
    if not text:
        return False
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    if not tokens:
        return False
    base = os.path.basename(tokens[0]).lstrip('-').lower()
    if base not in ('agy', 'agy.exe'):
        return False
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == '--':
            i += 1
            break
        if tok.startswith('-'):
            if tok in ('--conversation', '--csrf_token', '--csrf-token', '--model', '--cwd', '--dir', '-C'):
                i += 2
                continue
            i += 1
            continue
        if tok.lower() in _AGY_SUBCOMMANDS:
            return False
        i += 1
    return True


def pane_agy_pids(pane_id, *, pane_pid='', env=None, proc_table=None):
    """Return set of live interactive `agy` PIDs (ints) inside `pane_id`, or None if pane cannot be queried."""
    pid_str = str(pane_pid or '').strip()
    if not pid_str:
        if not pane_id or not in_tmux(env):
            return None
        p = run_tmux(
            'display-message', '-p', '-t', pane_id,
            '#{window_id}\t#{pane_pid}\t#{@agent_kit_session}',
            env=env,
        )
        if not p or p.returncode != 0 or not p.stdout.strip():
            return None
        parts = p.stdout.strip().split('\t')
        pid_str = parts[1].strip() if len(parts) >= 2 else ''
        if not pid_str or not pid_str.isdigit():
            return None
    by_pid, by_ppid = _process_table() if proc_table is None else proc_table
    if not by_pid:
        return None
    found = set()
    for pid in _pane_tree_pids(pid_str, by_ppid):
        info = by_pid.get(pid)
        if info and is_agy_tui_command(info.get('args', '')):
            try:
                found.add(int(pid))
            except ValueError:
                pass
    return found


def _window_entry(win, pane, bg_tasks=None):
    return {
        'session': win['session'],
        'session_id': win.get('tag_session', ''),
        'window_index': win['window_index'],
        'window_id': win['window_id'],
        'window_name': win['window_name'],
        'active': win['active'],
        'pane_id': pane['pane_id'] if pane else '',
        'pane_pid': pane.get('pane_pid', '') if pane else '',
        'command': pane['command'] if pane else '',
        'bg_tasks': list(bg_tasks or ()),
    }


def map_seats_to_windows(reg, *, session_states=None, env=None, include_bg_meta=False,
                         read_cids=None, ls_pids_fn=None):
    """Map registered seat IDs to open tmux windows in the current session."""
    if not in_tmux(env):
        return ({}, {}) if include_bg_meta else {}
    windows = list_windows(env=env)
    if not windows:
        return ({}, {}) if include_bg_meta else {}
    panes = [p for p in list_panes(env=env) if not p.get('is_sidebar')]
    pane_by_win = {}
    pane_by_id = {}
    for pane in panes:
        pane_by_win.setdefault(pane['window_id'], pane)
        pane_by_id[pane['pane_id']] = pane
    win_by_id = {w['window_id']: w for w in windows}
    by_pid, by_ppid = _process_table()

    # Collect primary (explicitly bound) and fallback (historical) session IDs per seat.
    from . import antigravity_api, seats as seats_mod
    primary_sids_by_seat = {}
    all_sids_by_seat = {}
    gov = seats_mod.governance_of(reg)
    for seat_id, entry in reg['seats'].items():
        primary = []
        if seat_id == gov and seat_id == reg.get('governance'):
            primary.extend(reg.get('governance_sessions') or ())
        if entry.get('leads_domain'):
            primary.extend(entry.get('lead_sessions') or ())
        if seat_id.startswith('name:'):
            primary.extend(entry.get('bound_sessions') or ())
        primary_sids_by_seat[seat_id] = list(dict.fromkeys(s for s in primary if isinstance(s, str) and s))
        all_sids_by_seat[seat_id] = antigravity_api.seat_session_ids(seat_id, reg, session_states)

    mapped = {}
    bg_meta = {}
    pane_pids_by_seat = {}
    used_windows = set()

    def claim(seat_id, win):
        if not win or win['window_id'] in used_windows:
            return False
        used_windows.add(win['window_id'])
        pane = pane_by_win.get(win['window_id'])
        pane_pid = pane.get('pane_pid', '') if pane else ''
        if include_bg_meta:
            recs = extract_bg_tasks(pane_pid, by_pid, by_ppid, include_meta=True, read_cids=read_cids) if pane_pid else []
            labels = list(dict.fromkeys(r['label'] for r in recs if r.get('label')))
            bg_meta[seat_id] = {'tasks': recs, 'holds_ls_port': False}
            if pane_pid:
                pane_pids_by_seat[seat_id] = pane_pid
            mapped[seat_id] = _window_entry(win, pane, bg_tasks=labels)
        else:
            bg = extract_bg_tasks(pane_pid, by_pid, by_ppid) if pane_pid else []
            mapped[seat_id] = _window_entry(win, pane, bg_tasks=bg)
        return True

    def match_by_sids(sid_map):
        for seat_id in sorted(reg['seats']):
            if seat_id in mapped:
                continue
            sids = set(sid_map.get(seat_id) or ())
            if not sids:
                continue
            for win in windows:
                if win['window_id'] in used_windows:
                    continue
                if win['tag_session'] in sids and claim(seat_id, win):
                    break
                pane = pane_by_win.get(win['window_id'])
                if not pane:
                    continue
                pane_pid = pane['pane_pid']
                cmds = [by_pid.get(pane_pid, {}).get('args', '')] + [
                    by_pid.get(cpid, {}).get('args', '') for cpid in by_ppid.get(pane_pid, ())
                ]
                if any(sid in cmd for cmd in cmds for sid in sids):
                    if claim(seat_id, win):
                        break

    def match_by_hook_state(sid_map):
        if not session_states:
            return
        for seat_id in sorted(reg['seats']):
            if seat_id in mapped:
                continue
            sids_low = {s.lower() for s in (sid_map.get(seat_id) or ()) if isinstance(s, str)}
            for sid in sid_map.get(seat_id) or ():
                st = session_states.get(sid) or {}
                wid = st.get('tmux_window_id', '')
                if not wid and st.get('tmux_pane') in pane_by_id:
                    wid = pane_by_id[st['tmux_pane']]['window_id']
                if wid not in win_by_id:
                    continue
                pane = pane_by_win.get(wid)
                if pane and pane.get('pane_pid') and sids_low:
                    conv_ids = _pane_conversation_ids(pane['pane_pid'], by_pid, by_ppid)
                    if conv_ids and not (conv_ids & sids_low):
                        continue
                if claim(seat_id, win_by_id[wid]):
                    break

    # Pass 1: explicit @agent_kit_seat window tag.
    for seat_id in sorted(reg['seats']):
        for win in windows:
            if win['tag_seat'] == seat_id and claim(seat_id, win):
                break

    # Pass 2: explicit @agent_kit_session tag or process args matching primary bound sessions.
    match_by_sids(primary_sids_by_seat)

    # Pass 3: hook-recorded tmux_window_id / tmux_pane for primary bound sessions.
    match_by_hook_state(primary_sids_by_seat)

    # Pass 4: exact tmux window name match against display name or slug.
    for seat_id in sorted(reg['seats']):
        if seat_id in mapped:
            continue
        entry = reg['seats'][seat_id]
        candidates = set()
        if entry.get('name'):
            candidates.add(entry['name'])
        if seat_id.startswith('name:'):
            candidates.add(seat_id[5:])
        elif seat_id.startswith('dir:'):
            candidates.add(Path(seat_id[4:]).name)
        for win in windows:
            if win['window_id'] in used_windows:
                continue
            if win['window_name'] in candidates and claim(seat_id, win):
                break

    # Pass 5: fallback to historical session IDs (only if window name did not match).
    match_by_sids(all_sids_by_seat)
    match_by_hook_state(all_sids_by_seat)

    if not include_bg_meta:
        return mapped

    # Only probe LS listening port when at least one mapped pane has an unknown-CID task.
    needs_ls_check = any(
        t.get('cid') is None
        for meta in bg_meta.values()
        for t in (meta.get('tasks') or ())
    )
    if needs_ls_check:
        addr, _ = antigravity_api.ls_endpoint(env=env)
        _, ls_port = antigravity_api._split_loopback(addr)
        ls_pids = (ls_listener_pids if ls_pids_fn is None else ls_pids_fn)(ls_port) if ls_port else set()
        if ls_pids:
            for seat_id, pane_pid in pane_pids_by_seat.items():
                if _pane_tree_pids(pane_pid, by_ppid) & ls_pids:
                    bg_meta[seat_id]['holds_ls_port'] = True

    # Also harvest CID-tagged tasks from any unmapped non-sidebar panes (e.g. ad-hoc LS host window).
    for win in windows:
        if win['window_id'] in used_windows:
            continue
        pane = pane_by_win.get(win['window_id'])
        pane_pid = pane.get('pane_pid', '') if pane else ''
        if not pane_pid:
            continue
        recs = extract_bg_tasks(pane_pid, by_pid, by_ppid, include_meta=True, read_cids=read_cids)
        cid_only = [r for r in recs if r.get('cid')]
        if cid_only:
            bg_meta[f'__unmapped__:{win["window_id"]}'] = {'tasks': cid_only, 'holds_ls_port': True}

    return mapped, bg_meta


def find_seat_window(seat_id, reg, *, session_states=None, env=None):
    return map_seats_to_windows(reg, session_states=session_states, env=env).get(seat_id)


def launch_command(seat_id, *, session_id='', harness='', prompt='', env=None):
    """Build the interactive shell command to launch a seat inside a tmux pane."""
    env = os.environ if env is None else env
    slug = seat_id.partition(':')[2]
    resolved_harness = (harness or '').strip().lower()
    if not resolved_harness:
        if session_id or env.get('ANTIGRAVITY_AGENT') or shutil.which('agy'):
            resolved_harness = 'antigravity'
        else:
            resolved_harness = 'claude'
    if resolved_harness == 'antigravity':
        agy = shutil.which('agy') or env.get('ANTIGRAVITY_AGENTAPI_EXE') or 'agy'
        parts = [shlex.quote(agy)]
        if session_id:
            parts.extend(['--conversation', shlex.quote(session_id)])
        if prompt:
            parts.extend(['-i', shlex.quote(prompt)])
        return ' '.join(parts)
    quoted_slug = shlex.quote(slug)
    if quoted_slug == slug:
        quoted_slug = f'"{slug}"'
    cmd = f'AGENT_KIT_SEAT={quoted_slug} {shlex.quote(resolved_harness)}'
    if prompt:
        cmd += f' {shlex.quote(prompt)}'
    return cmd


def tag_window(window_id, seat_id, session_id='', *, env=None):
    """Attach @agent_kit_seat / @agent_kit_session options and disable automatic-rename."""
    if not window_id:
        return
    run_tmux('set-window-option', '-t', window_id, 'automatic-rename', 'off', env=env)
    run_tmux('set-window-option', '-t', window_id, '@agent_kit_seat', seat_id, env=env)
    if session_id:
        run_tmux('set-window-option', '-t', window_id, '@agent_kit_session', session_id, env=env)


def open_seat_window(seat_id, reg, *, session_id='', cwd='', harness='', prompt='', focus=False, env=None):
    """Ensure a named tmux window exists for `seat_id` and starts the harness inside an interactive shell."""
    env = os.environ if env is None else env
    if not in_tmux(env):
        return {'ok': False, 'error': 'not inside tmux'}
    entry = reg['seats'].get(seat_id, {})
    existing = find_seat_window(seat_id, reg, env=env)
    if existing:
        tag_window(existing['window_id'], seat_id, session_id, env=env)
        if focus:
            run_tmux('select-window', '-t', existing['window_id'], env=env)
        return {
            'ok': True,
            'action': 'existing',
            'window_id': existing['window_id'],
            'window_index': existing['window_index'],
            'window_name': existing['window_name'],
            'pane_id': existing['pane_id'],
        }
    window_name = entry.get('name') or (Path(seat_id[4:]).name if seat_id.startswith('dir:') else seat_id[5:])
    work_dir = cwd
    if not work_dir:
        for candidate in entry.get('scope') or ():
            if os.path.isdir(candidate):
                work_dir = candidate
                break
    if not work_dir and seat_id.startswith('dir:') and os.path.isdir(seat_id[4:]):
        work_dir = seat_id[4:]
    if not work_dir or not os.path.isdir(work_dir):
        work_dir = os.getcwd()
    args = ['new-window', '-P', '-F', '#{window_id}\t#{window_index}\t#{pane_id}', '-n', window_name, '-c', work_dir]
    if not focus:
        args.insert(1, '-d')
    p = run_tmux(*args, env=env)
    if not p or p.returncode != 0 or not p.stdout.strip():
        return {'ok': False, 'error': (p.stderr.strip() if p else 'tmux new-window failed') or 'tmux new-window failed'}
    parts = p.stdout.strip().splitlines()[0].split('\t')
    if len(parts) < 3:
        return {'ok': False, 'error': f'unexpected tmux output: {p.stdout.strip()}'}
    win_id, win_idx, pane_id = parts[:3]
    tag_window(win_id, seat_id, session_id, env=env)
    cmd = launch_command(seat_id, session_id=session_id, harness=harness, prompt=prompt, env=env)
    run_tmux('send-keys', '-t', pane_id, '-l', '--', cmd, env=env)
    run_tmux('send-keys', '-t', pane_id, 'Enter', env=env)
    return {
        'ok': True,
        'action': 'created',
        'window_id': win_id,
        'window_index': win_idx,
        'window_name': window_name,
        'pane_id': pane_id,
        'command': cmd,
    }


def select_or_open_seat(seat_id, reg, *, session_id='', cwd='', harness='', prompt='', env=None):
    """Switch directly to the seat's tmux window (focusing its main harness pane), or launch and focus it."""
    res = open_seat_window(
        seat_id, reg, session_id=session_id, cwd=cwd, harness=harness, prompt=prompt, focus=True, env=env
    )
    if res.get('ok') and res.get('pane_id'):
        run_tmux('select-pane', '-t', res['pane_id'], env=env)
    return res


_ANSI_ESCAPE_RE = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07]*\x07|\([A-Za-z])')
_HORIZONTAL_RULE_RE = re.compile(r'^\s*[─━═\-]{12,}\s*$')
_PROMPT_LINE_RE = re.compile(r'^\s*[>›❯](.*)$')
_ATTACHMENT_RE = re.compile(
    r'(?:📎|\b(?:media|file|files|image|images)\s+attached\b|\[(?:Image|File|Media|Audio|Video)\s*#\d+\])',
    re.I,
)
_PLACEHOLDER_RE = re.compile(
    r'^(?:'
    r'(?:accept-edits|auto|plan)\s+mode\s*:.*|'
    r'(?:ask\s+anything|type\s+(?:your\s+)?(?:a\s+)?message|send\s+a\s+message|message\s+\S+)[.…]*'
    r')$',
    re.I,
)
_TRUST_PATTERNS = (
    re.compile(r'do\s+you\s+trust\s+the\s+files\s+in\s+this\s+folder', re.I),
    re.compile(r'trust\s+this\s+(?:workspace|directory|folder|project)', re.I),
    re.compile(r'yes,\s*(?:i\s+trust|proceed|grant\s+permission|allow)', re.I),
    re.compile(r'\b(?:allow\s+once|allow\s+always|grant\s+permission\s+for)\b', re.I),
    re.compile(r'waiting\s+for\s+(?:user\s+)?(?:confirmation|approval|permission)', re.I),
    re.compile(r'do\s+you\s+want\s+to\s+(?:proceed|allow|run|trust)\b', re.I),
)
_OVERLAY_PATTERNS = (
    re.compile(r"how['’]s\s+the\s+cli\s+experience\s+so\s+far\?", re.I),
    re.compile(r'help\s+us\s+improve\s*:', re.I),
    re.compile(r'\b1[:.)]\s*bad\b.*\b2[:.)]\s*fine\b', re.I | re.S),
    re.compile(r'(?:press\s+)?esc\s+to\s+(?:dismiss|close)', re.I),
    re.compile(r'use\s+(?:arrow|↑/↓)\s+keys\s+to\s+(?:navigate|select)', re.I),
    re.compile(r'enter\s+to\s+(?:select|confirm)\b', re.I),
    re.compile(r'\b(?:select|choose)\s+an\s+option\b', re.I),
)
_TUI_FOOTER_RE = re.compile(
    r'(?:\?\s+for\s+shortcuts|\b(?:accept-edits|auto|plan)\s*·|ctrl\+o\s+to\s+expand|\besc\s+to\s+cancel\b)',
    re.I,
)


def inspect_pane_input(captured_text, *, tail_lines=25):
    """Inspect the bottom lines of a captured tmux pane and classify its input readiness.

    Returns one of:
      - 'ready': input box is visible and empty (safe to send a wakeup trigger)
      - 'user_typing': user has unsent single/multi-line draft text or staged media attachments
      - 'waiting_trust': workspace trust or tool permission prompt is waiting for user approval
      - 'ui_overlay': feedback survey, modal menu, or overlay has replaced the normal input box
    """
    if not captured_text:
        return 'ready'
    cleaned = _ANSI_ESCAPE_RE.sub('', str(captured_text))
    raw_lines = cleaned.splitlines()
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    if not raw_lines:
        return 'ready'
    lines = raw_lines[-max(15, int(tail_lines or 25)):]

    # Locate a live prompt box enclosed between paired horizontal rules (───), scanning bottom-up.
    # No artificial min_top cutoff so long multi-line drafts (15+ lines) still match their top rule.
    sep_idxs = [i for i, ln in enumerate(lines) if _HORIZONTAL_RULE_RE.match(ln)]
    if len(sep_idxs) >= 2:
        prompt_box = None
        for k in range(len(sep_idxs) - 2, -1, -1):
            t_idx, b_idx = sep_idxs[k], sep_idxs[k + 1]
            b_lines = [ln for ln in lines[t_idx + 1:b_idx] if ln.strip()]
            if b_lines and _PROMPT_LINE_RE.match(b_lines[0]):
                prompt_box = (t_idx, b_idx, b_lines)
                break
        if prompt_box is not None:
            top_idx, bot_idx, box_lines = prompt_box
            # Scan trust/overlay ONLY in the footer strictly below bot_idx (never on user draft or chat history).
            footer = '\n'.join(lines[bot_idx + 1:])
            for pat in _TRUST_PATTERNS:
                if pat.search(footer):
                    return 'waiting_trust'
            for pat in _OVERLAY_PATTERNS:
                if pat.search(footer):
                    return 'ui_overlay'
            above = '\n'.join(lines[max(0, top_idx - 3):top_idx])
            box_text = '\n'.join(box_lines)
            if _ATTACHMENT_RE.search(above) or _ATTACHMENT_RE.search(box_text):
                return 'user_typing'
            m = _PROMPT_LINE_RE.match(box_lines[0])
            first_rest = m.group(1).strip() if m else ''
            extra_lines = [ln.strip() for ln in box_lines[1:] if ln.strip()]
            if extra_lines:
                return 'user_typing'
            if first_rest and not _PLACEHOLDER_RE.match(first_rest):
                return 'user_typing'
            return 'ready'

        # Paired rules exist, yet none encloses a prompt box: inspect only the bottom active region.
        active_lines = lines[sep_idxs[-2] + 1:]
        if not any(ln.strip() for ln in active_lines):
            active_lines = lines[-10:]
        active_zone = '\n'.join(active_lines[-10:])
        for pat in _TRUST_PATTERNS:
            if pat.search(active_zone):
                return 'waiting_trust'
        return 'ui_overlay'

    # Fewer than 2 horizontal rules: narrow non-history scan to lines after the last rule (or bottom 8-10 lines).
    if sep_idxs and any(ln.strip() for ln in lines[sep_idxs[-1] + 1:]):
        zone_lines = lines[sep_idxs[-1] + 1:][-10:]
    else:
        zone_lines = lines[-10:]
    active_zone = '\n'.join(zone_lines)

    # Check if the bottom-most non-footer line is already a live prompt (so quoted chat text above won't misfire).
    non_empty = [ln for ln in zone_lines if ln.strip()]
    for ln in reversed(non_empty[-6:]):
        if _TUI_FOOTER_RE.search(ln):
            continue
        m = _PROMPT_LINE_RE.match(ln)
        if m:
            rest = m.group(1).strip()
            if _ATTACHMENT_RE.search(ln) or (rest and not _PLACEHOLDER_RE.match(rest)):
                return 'user_typing'
            return 'ready'
        break

    for pat in _TRUST_PATTERNS:
        if pat.search(active_zone):
            return 'waiting_trust'
    for pat in _OVERLAY_PATTERNS:
        if pat.search(active_zone):
            return 'ui_overlay'
    if _TUI_FOOTER_RE.search(active_zone):
        return 'ui_overlay'
    return 'ready'


def capture_pane_bottom(pane_id, *, lines=25, env=None):
    """Capture the bottom `lines` of `pane_id` with wrapped lines joined (`capture-pane -p -J`)."""
    if not pane_id or not in_tmux(env):
        return None
    p = run_tmux('capture-pane', '-p', '-J', '-t', pane_id, '-S', f'-{max(15, int(lines or 25))}', env=env)
    if not p or p.returncode != 0:
        return None
    return p.stdout


def check_pane_input(pane_id, *, lines=25, env=None):
    """Live pane input-readiness check; fail-safe to 'ui_overlay' when capture-pane fails."""
    captured = capture_pane_bottom(pane_id, lines=lines, env=env)
    if captured is None:
        return 'ui_overlay'
    return inspect_pane_input(captured, tail_lines=lines)


def focused_window_client_activity(window_id, *, session_name='', env=None):
    """Return max(client_activity) across tmux clients currently focused on `window_id` (in `session_name`),
    or None if no attached client is viewing that window (detached or viewing another window).

    Uses `tmux list-clients` strictly (never `window_activity`, which reflects pane output noise).
    """
    if not window_id or not in_tmux(env):
        return None
    p = run_tmux('list-clients', '-F', '#{client_session}\t#{window_id}\t#{client_activity}', env=env)
    if not p or p.returncode != 0 or not p.stdout.strip():
        return None
    activities = []
    for line in p.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) < 3:
            continue
        c_sess, c_win, c_act = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if c_win != window_id:
            continue
        if session_name and c_sess and c_sess != session_name:
            continue
        try:
            activities.append(float(c_act))
        except ValueError:
            continue
    return max(activities) if activities else None


def send_wakeup(pane_id, trigger, *, delay=0.15, env=None):
    """Send a short single-line trigger to an idle interactive TUI pane and press Enter."""
    if not pane_id or not trigger:
        return False
    clean = ' '.join(str(trigger).splitlines()).strip()
    if not clean:
        return False
    p1 = run_tmux('send-keys', '-t', pane_id, '-l', '--', clean, env=env)
    if not p1 or p1.returncode != 0:
        return False
    if delay > 0:
        time.sleep(delay)
    p2 = run_tmux('send-keys', '-t', pane_id, 'Enter', env=env)
    return bool(p2 and p2.returncode == 0)


def set_window_status(window_id, status, badge, *, seat_id='', session_id='', env=None):
    """Fast single-window badge update for hook events (no process scan or RPC)."""
    if not window_id or not in_tmux(env):
        return False
    color = STATUS_COLORS.get(status, 'colour250')
    if seat_id:
        tag_window(window_id, seat_id, session_id, env=env)
    run_tmux('set-window-option', '-t', window_id, '@agent_kit_status', status, env=env)
    run_tmux('set-window-option', '-t', window_id, '@agent_kit_badge', badge, env=env)
    run_tmux('set-window-option', '-t', window_id, '@agent_kit_color', color, env=env)
    return True


def sync_status_badges(snapshot, *, env=None):
    """Write live @agent_kit_seat / @agent_kit_status / @agent_kit_badge options to mapped tmux windows."""
    if not in_tmux(env):
        return 0
    count = 0
    for row in snapshot.get('seats') or ():
        win = row.get('tmux')
        if not win or not win.get('window_id'):
            continue
        if set_window_status(
            win['window_id'],
            row.get('status', 'idle'),
            row.get('badge', ''),
            seat_id=row['id'],
            session_id=row.get('session_id', ''),
            env=env,
        ):
            count += 1
    return count


def install_tmux_ui(*, env=None):
    """Configure tmux status bar badges, prefix+g popup shortcut, and clickable status-right button."""
    if not in_tmux(env):
        return False, 'not inside tmux'
    ak = str(store.REPO / 'bin' / 'agent-kit')
    popup_cmd = f'{shlex.quote(ak)} org --tui --close-on-select'
    # Avoid unescaped commas inside #{?cond,true,false} and keep legibility on any status-style theme.
    win_fmt = '#I:#W#{?@agent_kit_badge, #{@agent_kit_badge},}#{?window_flags,#{window_flags}, }'
    run_tmux('set-option', '-g', 'mouse', 'on', env=env)
    run_tmux('set-option', '-gw', 'window-status-format', win_fmt, env=env)
    run_tmux('set-option', '-gw', 'window-status-current-format', win_fmt, env=env)
    run_tmux(
        'bind-key', 'g',
        'display-popup', '-E', '-w', '85%', '-h', '80%', '-T', ' agent-kit 协作图 ',
        popup_cmd,
        env=env,
    )
    run_tmux(
        'bind-key', 'G',
        'run-shell', '-b', f'{shlex.quote(ak)} org --sidebar',
        env=env,
    )
    # Place clickable [协作图] chip at the rightmost end of status-right so narrow clients never clip it.
    cur = run_tmux('show-option', '-gqv', 'status-right', env=env)
    right = cur.stdout.strip() if cur and cur.returncode == 0 else ''
    old_prefix = '#[bg=colour24,fg=colour255,bold] [协作图] #[default]'
    if old_prefix in right:
        right = right.replace(old_prefix, '').strip()
    chip = '#[bg=colour24,fg=colour255,bold] [协作图] #[pop-default]'
    if '[协作图]' not in right:
        base = right or '%H:%M %d-%b-%y'
        new_right = f'{base} {chip}'
        run_tmux('set-option', '-g', 'status-right-length', '80', env=env)
        run_tmux('set-option', '-g', 'status-right', new_right, env=env)
    run_tmux(
        'bind-key', '-T', 'root', 'MouseDown1StatusRight',
        'display-popup', '-E', '-w', '85%', '-h', '80%', '-T', ' agent-kit 协作图 ',
        popup_cmd,
        env=env,
    )
    return True, 'ok'
