"""Antigravity ConversationService RPC client and unified live seat status snapshot.

Talks only to a validated loopback Language Server endpoint (from the current environment or
cached by hooks in state/antigravity-ls.json) with short timeouts, failing open to disk state
when the server is unavailable.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import govern, journal, memory, redact, seats, session, store, todo

LOOPBACK_ADDRESS = re.compile(r'^(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})$', re.I)
UUID_SID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)
SERVICE = '/product.v1.ConversationService/'
LS_CACHE = 'antigravity-ls.json'
ACTIVE_SECS = 5 * 60
MAX_JOURNAL_TURN_SECS = 2 * 60 * 60
TOOL_ERROR_GRACE_SECS = 30
QUESTION_TOOL_NAMES = {'ask_question', 'ask_user', 'AskUserQuestion', 'request_user_input', 'request_user_input_async'}


def _valid_loopback(address):
    if not isinstance(address, str):
        return False
    m = LOOPBACK_ADDRESS.fullmatch(address.strip())
    if not m:
        return False
    port = int(m.group(1))
    return 1 <= port <= 65535


_AGY_CONV_RE = re.compile(
    r'(?:^|\s)--conversation(?:=|\s+)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?=$|\s)',
    re.I,
)
MAX_CACHED_SESSIONS = 64
SESSION_CACHE_TTL_SECS = 7 * 86400


def _pid_alive(pid):
    try:
        p = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _find_host_agy_process(start_pid=None, proc_table=None):
    """Walk parent PIDs upward to find the interactive host `agy` process (excluding `remote-control serve`).

    Returns `(pid_int, host_conversation_id_lower, args_str)`, or `(0, '', '')` when none found.
    """
    from . import tmux as tmux_mod

    if proc_table is None:
        by_pid, _ = tmux_mod._process_table()
    elif isinstance(proc_table, tuple):
        by_pid = proc_table[0]
    else:
        by_pid = proc_table
    if not isinstance(by_pid, dict) or not by_pid:
        return 0, '', ''

    cur = str(os.getppid() if start_pid is None else start_pid).strip()
    visited = set()
    for _ in range(20):
        if not cur or cur in visited or cur == '0':
            break
        visited.add(cur)
        info = by_pid.get(cur)
        if not isinstance(info, dict):
            break
        args = str(info.get('args') or '')
        if tmux_mod.is_agy_tui_command(args):
            m = _AGY_CONV_RE.search(args)
            host_sid = m.group(1).lower() if m else ''
            try:
                return int(cur), host_sid, args
            except ValueError:
                return 0, '', ''
        ppid = str(info.get('ppid') or '').strip()
        if not ppid or ppid == cur or ppid == '1':
            break
        cur = ppid
    return 0, '', ''


def _lookup_session_entry(saved, session_id):
    if not isinstance(saved, dict):
        return None
    sessions = saved.get('sessions')
    if not isinstance(sessions, dict):
        return None
    sid = str(session_id or '').strip()
    if not sid:
        return None
    entry = sessions.get(sid)
    if isinstance(entry, dict):
        return entry
    sid_low = sid.lower()
    for k, v in sessions.items():
        if isinstance(k, str) and k.lower() == sid_low and isinstance(v, dict):
            return v
    return None


def record_ls_env(env=None, *, session_id='', proc_table=None, start_pid=None):
    """Best-effort, file-locked cache of the live Antigravity LS endpoint under gitignored state/ (mode 0600).

    Preserves top-level global fields for Desktop App compatibility while storing per-session
    entries under `sessions[sid] = {address, token, pid, app_data_dir, updated}` with anti-poisoning
    host-PID verification in CLI mode.
    """
    env = os.environ if env is None else env
    address = (env.get('ANTIGRAVITY_LS_ADDRESS') or '').strip()
    token = (env.get('ANTIGRAVITY_CSRF_TOKEN') or '').strip()
    if not (_valid_loopback(address) and token):
        return False
    app_data_dir = (env.get('ANTIGRAVITY_APP_DATA_DIR') or '').strip()
    sid = str(session_id or env.get('ANTIGRAVITY_CONVERSATION_ID') or '').strip()
    now = time.time()

    is_cli = is_antigravity_cli(env=env)
    write_session = False
    host_pid = 0
    host_sid = ''
    if sid and is_cli:
        host_pid, host_sid, _ = _find_host_agy_process(start_pid=start_pid, proc_table=proc_table)
        if host_sid and host_sid.lower() != sid.lower():
            # Cross-window hook running inside another seat's agy host: refuse poisoning sessions[sid].
            return False
        if host_pid > 0:
            write_session = True

    path = store.state(LS_CACHE)
    try:
        # Fast-path skip if unlocked snapshot already matches identically and is fresh (<60s).
        existing = store.read_json(path, {})
        if isinstance(existing, dict):
            top_same = (
                existing.get('address') == address
                and existing.get('token') == token
                and existing.get('app_data_dir') == app_data_dir
                and now - float(existing.get('updated', 0) or 0) < 60
            )
            if top_same:
                if not write_session:
                    return True
                cur_sess = _lookup_session_entry(existing, sid)
                if (isinstance(cur_sess, dict)
                        and cur_sess.get('address') == address
                        and cur_sess.get('token') == token
                        and int(cur_sess.get('pid') or 0) == host_pid
                        and cur_sess.get('app_data_dir') == app_data_dir
                        and now - float(cur_sess.get('updated', 0) or 0) < 60):
                    return True

        with store.update_json(path, default={}, within=store.state()) as data:
            if not isinstance(data, dict):
                return False
            data['address'] = address
            data['token'] = token
            data['app_data_dir'] = app_data_dir
            data['updated'] = now
            sessions = data.get('sessions')
            if not isinstance(sessions, dict):
                sessions = {}
                data['sessions'] = sessions
            if write_session:
                allow = True
                if not host_sid:
                    # Newly launched agy without --conversation: refuse if another session owns the same host_pid+address.
                    for other_sid, other_entry in list(sessions.items()):
                        if (isinstance(other_sid, str) and other_sid.lower() != sid.lower()
                                and isinstance(other_entry, dict)
                                and int(other_entry.get('pid') or 0) == host_pid):
                            if other_entry.get('address') == address:
                                allow = False
                                break
                            sessions.pop(other_sid, None)
                if allow:
                    sessions[sid] = {
                        'address': address,
                        'token': token,
                        'pid': host_pid,
                        'app_data_dir': app_data_dir,
                        'updated': now,
                    }
            # Bound cache growth by dropping very old entries (>7d) and capping count.
            cutoff = now - SESSION_CACHE_TTL_SECS
            for k in list(sessions):
                v = sessions.get(k)
                if not isinstance(v, dict) or float(v.get('updated', 0) or 0) < cutoff:
                    sessions.pop(k, None)
            if len(sessions) > MAX_CACHED_SESSIONS:
                keep = sorted(
                    sessions.items(),
                    key=lambda kv: float((kv[1] or {}).get('updated', 0) or 0),
                )[-MAX_CACHED_SESSIONS:]
                data['sessions'] = dict(keep)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


def _cached_ls_info():
    saved = store.read_json(store.state(LS_CACHE), {})
    if not isinstance(saved, dict):
        return '', '', ''
    s_addr = (saved.get('address') or '').strip()
    s_tok = (saved.get('token') or '').strip()
    s_dir = (saved.get('app_data_dir') or '').strip()
    if _valid_loopback(s_addr) and s_tok:
        return s_addr, s_tok, s_dir
    return '', '', s_dir


def _address_reachable(address, *, timeout=0.5):
    host, port = _split_loopback(address)
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def session_ls_endpoint(session_id, *, env=None, pane_id='', pane_pid='', check_reachable=True,
                        timeout=0.5, pid_alive_fn=None, reachable_fn=None, pane_pids_fn=None,
                        proc_table=None, saved=None):
    """Return `(address, token, entry)` for `session_id` ONLY when verified live & bound to its host agy PID.

    Verifies:
    1. `sessions[session_id]` exists with valid loopback address, token, and positive host `pid`.
    2. `pid` is alive (`os.kill(pid, 0)`).
    3. If `pane_id` or `pane_pid` is provided and tmux process table is queryable, `pid` matches
       a live interactive `agy` PID in that pane (immediately detecting stale cache after restart).
    4. If `check_reachable=True`, TCP loopback connect to `address` succeeds.
    """
    sid = str(session_id or '').strip()
    if not sid:
        return '', '', None
    if saved is None:
        saved = store.read_json(store.state(LS_CACHE), {})
    entry = _lookup_session_entry(saved, sid)
    if not isinstance(entry, dict):
        return '', '', None
    address = (entry.get('address') or '').strip()
    token = (entry.get('token') or '').strip()
    try:
        pid = int(entry.get('pid') or 0)
    except (TypeError, ValueError):
        pid = 0
    if not (_valid_loopback(address) and token and pid > 0):
        return '', '', None
    alive_check = _pid_alive if pid_alive_fn is None else pid_alive_fn
    if not alive_check(pid):
        return '', '', None
    if pane_id or pane_pid:
        from . import tmux as tmux_mod
        if pane_pids_fn is not None:
            live_pids = pane_pids_fn(pane_id, pane_pid=pane_pid, env=env)
        else:
            live_pids = tmux_mod.pane_agy_pids(pane_id, pane_pid=pane_pid, env=env, proc_table=proc_table)
        if live_pids is not None and pid not in live_pids:
            return '', '', None
    if check_reachable:
        reach_check = _address_reachable if reachable_fn is None else reachable_fn
        if not reach_check(address, timeout=timeout):
            return '', '', None
    return address, token, entry


def ls_endpoint(env=None, *, prefer_cache=False):
    """Return (address, token) from env or cached hook state, or ('', '') when unavailable.

    When `prefer_cache=True` (e.g., long-lived detached watch_queue daemon), prefer freshly cached
    state/antigravity-ls.json over potentially stale inherited env variables.
    """
    env = os.environ if env is None else env
    e_addr = (env.get('ANTIGRAVITY_LS_ADDRESS') or '').strip()
    e_tok = (env.get('ANTIGRAVITY_CSRF_TOKEN') or '').strip()
    env_valid = _valid_loopback(e_addr) and bool(e_tok)
    c_addr, c_tok, _ = _cached_ls_info()
    cache_valid = bool(c_addr and c_tok)
    if prefer_cache and cache_valid:
        return c_addr, c_tok
    if env_valid:
        return e_addr, e_tok
    if cache_valid:
        return c_addr, c_tok
    return '', ''


def resolve_agentapi_cmd(env=None):
    """Resolve the native `agentapi` command prefix, avoiding the `ANTIGRAVITY_AGENTAPI_EXE=.../agy` trap.

    Returns an argv prefix list such as `['/path/to/agentapi']` or `['/path/to/agy', 'agentapi']`,
    or None when unavailable (or disabled via AGENT_KIT_DISABLE_AGENTAPI=1).
    """
    env = os.environ if env is None else env
    if str(env.get('AGENT_KIT_DISABLE_AGENTAPI') or '').strip().lower() in ('1', 'true', 'yes'):
        return None
    override = (env.get('AGENT_KIT_AGENTAPI_CMD') or '').strip()
    if override:
        p = store.expand_path(override)
        if p.is_file() and os.access(p, os.X_OK):
            return [str(p)] if p.name == 'agentapi' else [str(p), 'agentapi']
    _, _, cached_dir = _cached_ls_info()
    app_dirs = []
    for cand in (env.get('ANTIGRAVITY_APP_DATA_DIR'), cached_dir, str(Path.home() / '.gemini' / 'antigravity-cli')):
        if cand and cand not in app_dirs:
            app_dirs.append(cand)
    for d in app_dirs:
        wrapper = store.expand_path(d) / 'bin' / 'agentapi'
        if wrapper.is_file() and os.access(wrapper, os.X_OK):
            return [str(wrapper)]
    found = shutil.which('agentapi', path=env.get('PATH'))
    if found:
        return [found]
    for exe_cand in (env.get('ANTIGRAVITY_AGENTAPI_EXE'), shutil.which('agy', path=env.get('PATH')),
                     str(Path.home() / '.local' / 'bin' / 'agy')):
        if not exe_cand:
            continue
        p = store.expand_path(exe_cand)
        if p.is_file() and os.access(p, os.X_OK):
            return [str(p)] if p.name == 'agentapi' else [str(p), 'agentapi']
    return None


_LS_OFFLINE_ERR_RE = re.compile(
    r'connection refused|dial tcp|connect:|no route to host|network is unreachable|timed out|\beof\b|unavailable',
    re.I,
)


def _split_loopback(address):
    addr = str(address or '').strip()
    if not _valid_loopback(addr):
        return '', 0
    if addr.startswith('['):
        host, _, port_s = addr[1:].partition(']:')
    else:
        host, _, port_s = addr.rpartition(':')
    try:
        return host, int(port_s)
    except ValueError:
        return '', 0


def ls_reachable(env=None, *, prefer_cache=False, timeout=0.5, session_id='', pane_id='',
                 pane_pid='', require_session_ls=False):
    """Fast loopback TCP probe checking whether target/candidate LS endpoint is currently accepting connections."""
    env = os.environ if env is None else env
    if session_id:
        s_addr, s_tok, _ = session_ls_endpoint(
            session_id, env=env, pane_id=pane_id, pane_pid=pane_pid,
            check_reachable=True, timeout=timeout,
        )
        if s_addr and s_tok:
            return True
        if require_session_ls:
            return False
    elif require_session_ls:
        return False
    seen = []
    for ep in (ls_endpoint(env=env, prefer_cache=prefer_cache), ls_endpoint(env=env, prefer_cache=not prefer_cache)):
        if ep[0] and ep[1] and ep[0] not in seen:
            seen.append(ep[0])
    for address in seen:
        if _address_reachable(address, timeout=timeout):
            return True
    return False


def send_agentapi_message(conversation_id, content, *, title='agent-kit 派单/回报', env=None,
                          prefer_cache=False, timeout=10.0, require_session_ls=False,
                          pane_id='', pane_pid=''):
    """Deliver a native External Agent message via `agentapi send-message` with per-session LS routing.

    Prefers the verified per-session LS entry in `state/antigravity-ls.json` (`sessions[cid]`).
    In Antigravity CLI when the target has an open tmux window (`require_session_ls=True` or
    `pane_id` under CLI mode) and no verified `sessions[cid]` exists, strictly refuses global/sender
    LS fallback (`reason='no_session_ls'`) so callers degrade cleanly to 1 safe `tmux.send_wakeup`.
    """
    env = os.environ if env is None else env
    cid = str(conversation_id or '').strip()
    body = ' '.join(str(content or '').splitlines()).strip()
    if not cid or not body:
        return {'ok': False, 'reason': 'invalid_args'}
    cmd_prefix = resolve_agentapi_cmd(env=env)
    if not cmd_prefix:
        return {'ok': False, 'reason': 'no_agentapi'}

    s_addr, s_tok, s_entry = session_ls_endpoint(
        cid, env=env, pane_id=pane_id, pane_pid=pane_pid, check_reachable=True,
    )
    seen_ep = []
    used_session_ls = False
    if s_addr and s_tok:
        seen_ep.append((s_addr, s_tok))
        used_session_ls = True
    else:
        forbid_global = bool(require_session_ls or (pane_id and is_antigravity_cli(env=env, check_cache=True)))
        if forbid_global:
            return {
                'ok': False,
                'reason': 'no_session_ls',
                'error': 'target tmux window has no verified per-session LS cache',
            }
        primary = ls_endpoint(env=env, prefer_cache=prefer_cache)
        alternate = ls_endpoint(env=env, prefer_cache=not prefer_cache)
        for ep in (primary, alternate):
            if ep[0] and ep[1] and ep not in seen_ep:
                seen_ep.append(ep)
    if not seen_ep:
        return {'ok': False, 'reason': 'no_ls_endpoint'}

    _, _, cached_dir = _cached_ls_info()
    session_dir = (s_entry.get('app_data_dir') or '').strip() if isinstance(s_entry, dict) else ''
    app_dir = session_dir or cached_dir
    argv = [*cmd_prefix, 'send-message']
    if title:
        argv.append(f'--title={title}')
    argv.extend([cid, body])

    last_err = ''
    for address, token in seen_ep:
        sub_env = dict(env)
        sub_env['ANTIGRAVITY_LS_ADDRESS'] = address
        sub_env['ANTIGRAVITY_CSRF_TOKEN'] = token
        if app_dir and not sub_env.get('ANTIGRAVITY_APP_DATA_DIR'):
            sub_env['ANTIGRAVITY_APP_DATA_DIR'] = app_dir
        try:
            p = subprocess.run(
                argv, env=sub_env, capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
            if p.returncode == 0:
                return {
                    'ok': True,
                    'returncode': 0,
                    'address': address,
                    'session_ls': used_session_ls,
                    'stdout': (p.stdout or '').strip(),
                }
            last_err = (p.stderr or p.stdout or f'exit {p.returncode}').strip()[:200]
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_err = str(exc)[:200]
    if used_session_ls:
        offline = (not _address_reachable(s_addr)) or bool(_LS_OFFLINE_ERR_RE.search(last_err))
    else:
        offline = (not ls_reachable(env=env, prefer_cache=prefer_cache)) or bool(_LS_OFFLINE_ERR_RE.search(last_err))
    return {'ok': False, 'reason': 'ls_offline' if offline else 'agentapi_failed', 'error': last_err}


def _project_conversation(conv):
    if not isinstance(conv, dict):
        return None
    cid = str(conv.get('id') or '').strip()
    if not cid:
        return None
    ann = conv.get('annotations') if isinstance(conv.get('annotations'), dict) else {}
    st = conv.get('state') if isinstance(conv.get('state'), dict) else {}
    return {
        'id': cid,
        'title': redact.clean(str(ann.get('title') or ''), 120),
        'summary': redact.clean(str(st.get('summary') or ''), 160),
        'runState': str(st.get('runState') or ''),
        'updateTime': str(st.get('updateTime') or ''),
    }


def _rpc(method, payload, *, env=None, timeout=1.5, endpoint=None):
    if endpoint is not None:
        address, token = endpoint
    else:
        address, token = ls_endpoint(env)
    if not address or not token:
        return None
    url = f'http://{address}{SERVICE}{method}'
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            'Content-Type': 'application/json',
            'Connect-Protocol-Version': '1',
            'x-antigravity-csrf-token': token,
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode('utf-8', 'replace'))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def _forbid_global_ls_for_session(conversation_id, *, env=None, pane_id='', pane_pid='',
                                  session_state=None, forbid_global=None):
    """Return True when querying the global/sender LS for `conversation_id` is unsafe.

    In Antigravity CLI mode (one LS per tmux window), a target session that has an open tmux
    window (`pane_id`/`pane_pid`) or differs from the caller's `ANTIGRAVITY_CONVERSATION_ID`
    must NOT fall back to the sender/global LS (which may hold a stale `RUN_STATE_RUNNING`
    snapshot). Desktop App single-LS mode and self-queries still allow global LS.
    """
    if forbid_global is not None:
        return bool(forbid_global)
    env = os.environ if env is None else env
    cid = str(conversation_id or '').strip().lower()
    if not cid:
        return False
    if not is_antigravity_cli(env=env, session_state=session_state, check_cache=True):
        return False
    cur_cid = str(env.get('ANTIGRAVITY_CONVERSATION_ID') or '').strip().lower()
    if cur_cid and cur_cid == cid:
        return False
    if pane_id or pane_pid:
        return True
    if cur_cid and cur_cid != cid:
        return True
    return False


def get_conversation(conversation_id, *, env=None, timeout=1.5, pane_id='', pane_pid='',
                     proc_table=None, saved=None, forbid_global=None):
    """Query ConversationService/GetConversation, preferring the session's own verified LS endpoint.

    In Antigravity CLI mode, refuses global/sender LS fallback when the target has an open tmux
    window or differs from the caller's own conversation (unless `forbid_global=False`).
    """
    if not conversation_id:
        return None
    s_addr, s_tok, _ = session_ls_endpoint(
        conversation_id, env=env, pane_id=pane_id, pane_pid=pane_pid,
        check_reachable=False, proc_table=proc_table, saved=saved,
    )
    if s_addr and s_tok:
        data = _rpc(
            'GetConversation', {'conversationId': conversation_id},
            env=env, timeout=timeout, endpoint=(s_addr, s_tok),
        )
        proj = _project_conversation(data)
        if proj:
            return proj
    if _forbid_global_ls_for_session(
        conversation_id, env=env, pane_id=pane_id, pane_pid=pane_pid, forbid_global=forbid_global,
    ):
        return None
    data = _rpc('GetConversation', {'conversationId': conversation_id}, env=env, timeout=timeout)
    return _project_conversation(data)


def list_conversations(bound_ids=(), *, env=None, timeout=1.5, page_size=100, pane_by_sid=None):
    """Query ConversationService/ListConversations and unconditionally override any seat with its own live LS."""
    global_addr, _ = ls_endpoint(env)
    data = _rpc('ListConversations', {'pageSize': page_size, 'includeArchived': False}, env=env, timeout=timeout)
    out = {}
    reachable = isinstance(data, dict)
    if reachable:
        for conv in data.get('conversations') or []:
            proj = _project_conversation(conv)
            if proj:
                out[proj['id']] = proj

    saved = store.read_json(store.state(LS_CACHE), {})
    sessions_map = saved.get('sessions') if isinstance(saved, dict) and isinstance(saved.get('sessions'), dict) else {}
    proc_table = None
    if sessions_map and pane_by_sid:
        from . import tmux as tmux_mod
        proc_table = tmux_mod._process_table()

    for sid in list(dict.fromkeys(bound_ids)):
        if not (sid and UUID_SID.fullmatch(sid)):
            continue
        p_id, p_pid = (pane_by_sid or {}).get(sid, ('', ''))
        s_addr, s_tok, _ = session_ls_endpoint(
            sid, env=env, pane_id=p_id, pane_pid=p_pid,
            check_reachable=False, proc_table=proc_table, saved=saved,
        )
        if s_addr and s_tok:
            if s_addr != global_addr or sid not in out:
                s_data = _rpc(
                    'GetConversation', {'conversationId': sid},
                    env=env, timeout=timeout, endpoint=(s_addr, s_tok),
                )
                proj = _project_conversation(s_data)
                if proj:
                    out[proj['id']] = proj
                    reachable = True
        elif _forbid_global_ls_for_session(sid, env=env, pane_id=p_id, pane_pid=p_pid):
            # CLI window without verified per-session LS: drop potentially stale sender/global runState
            # so callers fall back to the seat's own local session/transcript state.
            out.pop(sid, None)
        elif sid not in out:
            proj = get_conversation(sid, env=env, timeout=timeout, pane_id=p_id, pane_pid=p_pid, saved=saved)
            if proj:
                out[proj['id']] = proj
                reachable = True
    return out, reachable


def is_antigravity_cli(e=None, env=None, *, session_state=None, check_cache=False):
    """Distinguish Antigravity CLI from Desktop App using LS version, app data dir, or transcript path."""
    env = os.environ if env is None else env
    ver = str(env.get('ANTIGRAVITY_LS_VERSION') or '').strip().lower()
    if ver.startswith('cli-'):
        return True
    if ver:
        return False
    app_dir = str(env.get('ANTIGRAVITY_APP_DATA_DIR') or '').strip().lower()
    if 'antigravity-cli' in app_dir:
        return True
    tr = ''
    if isinstance(e, dict):
        tr = str(e.get('transcript') or '')
    if not tr and isinstance(session_state, dict):
        tr = str(session_state.get('transcript') or '')
    if 'antigravity-cli' in tr.lower():
        return True
    if check_cache and not app_dir:
        _, _, cached_dir = _cached_ls_info()
        if 'antigravity-cli' in str(cached_dir or '').lower():
            return True
    return False


def clear_stale_question_in_flight(sid, session_states=None):
    """Self-heal a stuck `question_in_flight` flag on disk and in the in-memory session_states cache."""
    if not sid:
        return False
    cleared = False
    try:
        with session.lock(sid):
            s = session._load_state(sid)
            if s.get('question_in_flight'):
                s['question_in_flight'] = False
                session.save(sid, s)
                cleared = True
    except OSError:
        pass
    if isinstance(session_states, dict) and isinstance(session_states.get(sid), dict):
        if session_states[sid].get('question_in_flight'):
            session_states[sid]['question_in_flight'] = False
            cleared = True
    return cleared


def brain_directories(env=None):
    """Candidate Antigravity brain directories (CLI + Desktop)."""
    env = os.environ if env is None else env
    candidates = []
    app_dir = (env.get('ANTIGRAVITY_APP_DATA_DIR') or '').strip()
    if app_dir:
        candidates.append(Path(app_dir) / 'brain')
    saved = store.read_json(store.state(LS_CACHE), {})
    if isinstance(saved, dict) and saved.get('app_data_dir'):
        candidates.append(Path(saved['app_data_dir']) / 'brain')
    candidates.append(Path.home() / '.gemini' / 'antigravity-cli' / 'brain')
    candidates.append(Path.home() / '.gemini' / 'antigravity' / 'brain')
    out = []
    seen = set()
    for path in candidates:
        key = str(path)
        if key not in seen and path.is_dir():
            seen.add(key)
            out.append(path)
    return out


def _transcript_info(sid, brain_dirs):
    """Inspect the tail of an Antigravity transcript.jsonl for turn/error/ask_question state."""
    for root in brain_dirs:
        p = root / sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        if not p.is_file():
            continue
        try:
            stat = p.stat()
            size = stat.st_size
            with p.open('rb') as fh:
                start = max(0, size - 65536)
                fh.seek(start)
                raw = fh.read().decode('utf-8', 'replace')
        except OSError:
            continue
        lines = raw.splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        turn_ended = False
        waiting_question = False
        turn_origin = 'user'
        has_step = False
        last_step = None
        pending_calls = []
        for line in lines:
            try:
                step = json.loads(line)
            except ValueError:
                continue
            if not isinstance(step, dict):
                continue
            has_step = True
            last_step = step
            stype = str(step.get('type') or '')
            is_ext_msg = (
                stype == 'SYSTEM_MESSAGE'
                and '[Message]' in str(step.get('content') or '')
                and 'PreInvocation hook:' not in str(step.get('content') or '')
            )
            if stype == 'USER_INPUT':
                turn_origin = 'user'
                turn_ended = False
                waiting_question = False
                pending_calls = []
            elif is_ext_msg:
                turn_origin = 'external'
                turn_ended = False
                waiting_question = False
                pending_calls = []
            elif stype == 'PLANNER_RESPONSE':
                raw_calls = step.get('tool_calls')
                if isinstance(raw_calls, str) and raw_calls.strip():
                    try:
                        decoded = json.loads(raw_calls)
                        calls = decoded if isinstance(decoded, list) else [decoded]
                    except ValueError:
                        calls = []
                elif isinstance(raw_calls, list):
                    calls = raw_calls
                elif isinstance(raw_calls, dict):
                    calls = [raw_calls]
                else:
                    calls = []
                pending_calls = calls
                turn_ended = len(calls) == 0
                waiting_question = any(
                    str((c.get('name') or (c.get('function') or {}).get('name') or '') if isinstance(c, dict) else '')
                    in QUESTION_TOOL_NAMES
                    for c in calls
                )
            elif stype == 'GENERIC' and pending_calls:
                pending_calls = pending_calls[1:]
                if not any(
                    str((c.get('name') or (c.get('function') or {}).get('name') or '') if isinstance(c, dict) else '')
                    in QUESTION_TOOL_NAMES
                    for c in pending_calls
                ):
                    waiting_question = False
        model_error = isinstance(last_step, dict) and last_step.get('type') == 'ERROR_MESSAGE'
        tool_error = (isinstance(last_step, dict) and last_step.get('status') == 'ERROR'
                      and last_step.get('type') not in ('PLANNER_RESPONSE', 'USER_INPUT'))
        waiting_question_external = bool(waiting_question and turn_origin == 'external')
        return {
            'path': str(p),
            'mtime': stat.st_mtime,
            'has_step': has_step,
            'turn_ended': turn_ended,
            'waiting_question': waiting_question,
            'waiting_question_external': waiting_question_external,
            'model_error': model_error,
            'tool_error': tool_error,
        }
    return None


def load_session_states():
    """Load saved per-session state files from ~/.agent-kit/state/sessions/."""
    out = {}
    d = store.state('sessions')
    if not d.is_dir():
        return out
    for f in sorted(d.glob('*.json')):
        data = store.read_json(f, {})
        if isinstance(data, dict) and data.get('sid') and not data.get('ephemeral'):
            out[data['sid']] = data
    return out


def seat_session_ids(seat_id, reg, session_states=None):
    """Ordered session IDs belonging to a seat (bound/governance/lead first)."""
    entry = reg['seats'].get(seat_id, {})
    ordered = []

    def add(sids):
        for sid in sids or ():
            if isinstance(sid, str) and sid and sid not in ordered:
                ordered.append(sid)

    if seat_id == seats.governance_of(reg) and seat_id == reg.get('governance'):
        add(reg.get('governance_sessions'))
    if entry.get('leads_domain'):
        add(entry.get('lead_sessions'))
    if seat_id.startswith('name:'):
        add(entry.get('bound_sessions'))
    add(entry.get('sessions'))
    if session_states:
        for sid, st in sorted(session_states.items(), key=lambda kv: -float(kv[1].get('touched', 0))):
            if seats.canonical_seat(st.get('seat', ''), reg) == seat_id:
                add([sid])
    return ordered


def _paused_scope(paused, sids, seat_id, session_states):
    if paused.get('all') is True:
        return 'all'
    projects = set(paused.get('projects') or [])
    paused_sids = set(paused.get('sessions') or [])
    if seat_id.startswith('dir:') and seat_id[4:] in projects:
        return 'project'
    for sid in sids:
        st = session_states.get(sid) or {}
        if st.get('project') in projects:
            return 'project'
        if sid in paused_sids:
            return 'session'
    return ''


def _seat_notices(seat_id):
    p = govern.seatbox(seat_id)
    if not p.exists():
        return []
    data = store.read_json(p, {})
    return [dict(it) for it in (data.get('items') or []) if isinstance(it, dict) and not it.get('delivered')]


def _dispatch_queue():
    data = store.read_json(store.state('dispatch-queue.json'), {})
    items = data.get('items') if isinstance(data, dict) else []
    return [it for it in (items or []) if isinstance(it, dict) and it.get('status') == 'queued']


PANE_CONFIRM_REASONS = ('waiting_trust', 'ui_overlay', 'waiting_user')
QUEUE_REASON_LABELS = {
    'user_typing': '用户输入中',
    'waiting_trust': '待信任确认',
    'ui_overlay': '有弹窗/问卷',
    'waiting_user': '等待用户回复',
    'busy': '执行中排队',
    'active_quiet_wait': '激活窗静默等待',
    'cooldown': '冷却合并中',
}

STATUS_META = {
    'running': {'label': '运行中', 'en': 'running', 'badge': '▶'},
    'confirm': {'label': '待确认', 'en': 'needs confirm', 'badge': '?'},
    'done': {'label': '已完成', 'en': 'done', 'badge': '✓'},
    'error': {'label': '异常', 'en': 'error', 'badge': '!'},
    'paused': {'label': '已暂停', 'en': 'paused', 'badge': '⏸'},
    'idle': {'label': '待命', 'en': 'idle', 'badge': '○'},
    'unbound': {'label': '未绑定', 'en': 'unbound', 'badge': '·'},
}

ROLE_META = {
    'governance': '总控',
    'journal': '巡检',
    'lead': '主管',
    'work': '工作',
    'direct': '直属',
}

FLOW_WINDOW_SECS = 24 * 3600
TRIVIAL_GREETINGS = {'你好', '您好', 'hi', 'hello', 'hey', '嗨', '在吗', '哈喽', '早上好', '晚上好', '测试', 'test'}
_WAKEUP_TRIGGER_RE = re.compile(r'^请查收(?:治理)?收件箱(?:任务)?\s+([NI]-\d+)')


def _is_trivial_greeting(text):
    cleaned = re.sub(r'[\s。！!？?，,、.~～]+', '', str(text or '')).lower()
    return not cleaned or cleaned in TRIVIAL_GREETINGS


def _resolve_trigger_text(prompt, delivered_items):
    m = _WAKEUP_TRIGGER_RE.match(str(prompt or '').strip())
    if not m:
        return ''
    ref_id = m.group(1)
    for item in reversed(delivered_items or ()):
        if item.get('id') == ref_id and item.get('text'):
            return str(item['text']).strip()
    return ''


def _parse_iso_unix(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return 0.0
    raw = ts_str.strip()
    if not raw:
        return 0.0
    try:
        from datetime import datetime
        iso = raw[:-1] + '+00:00' if raw.endswith('Z') else raw
        dt = datetime.fromisoformat(iso)
        return float(dt.timestamp())
    except ValueError:
        try:
            return time.mktime(time.strptime(raw[:19], '%Y-%m-%dT%H:%M:%S'))
        except ValueError:
            return 0.0


def _recent_journal_by_seat(now=None):
    """Read today/yesterday journal turns and map each seat to its latest substantive summary."""
    now = time.time() if now is None else float(now)
    days = [time.strftime('%Y-%m-%d', time.localtime(now - offset * 86400)) for offset in (0, 1)]
    latest = {}
    fallback = {}
    for day in days:
        p = store.state('journal', f'{day}.jsonl')
        if not p.is_file():
            continue
        try:
            lines = p.read_text(encoding='utf-8', errors='replace').splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            seat_id = rec.get('seat') or ''
            if not seat_id:
                continue
            prompt = str(rec.get('prompt') or '').strip()
            reply = str(rec.get('reply') or '').strip()
            writes = rec.get('writes') or []
            candidate = ''
            if prompt and not _is_trivial_greeting(prompt):
                candidate = prompt
            elif reply and not _is_trivial_greeting(reply):
                candidate = reply
            elif writes:
                candidate = '改动: ' + ', '.join(str(w) for w in writes[:3])
            if candidate and seat_id not in latest:
                latest[seat_id] = candidate
            elif (prompt or reply) and seat_id not in fallback:
                fallback[seat_id] = prompt or reply
    return latest, fallback


def seat_live_state(seat_id, reg, *, live_convs=None, session_states=None, paused=None,
                    brain_dirs=None, open_inbox=None, queue_items=None, recent_delivered=None,
                    journal_latest=None, bg_tasks=None, now=None, env=None):
    """Compute unified live status for one seat: running | confirm | done | error | paused | idle | unbound."""
    now = time.time() if now is None else now
    session_states = load_session_states() if session_states is None else session_states
    paused = store.read_json(store.state('paused.json'), {}) if paused is None else paused
    brain_dirs = brain_directories(env) if brain_dirs is None else brain_dirs
    live_convs = {} if live_convs is None else live_convs
    entry = reg['seats'].get(seat_id, {})
    sids = seat_session_ids(seat_id, reg, session_states)
    primary_sid = sids[0] if sids else ''
    primary_conv = live_convs.get(primary_sid)
    for sid in sids:
        conv = live_convs.get(sid)
        if conv and conv.get('runState') == 'RUN_STATE_RUNNING':
            primary_sid = sid
            primary_conv = conv
            break
    st = session_states.get(primary_sid) or {}
    transcript = _transcript_info(primary_sid, brain_dirs) if primary_sid else None

    notices = _seat_notices(seat_id)
    queued = [q for q in (queue_items if queue_items is not None else _dispatch_queue()) if q.get('seat') == seat_id]
    todos = todo.mine(seat_id)
    waiting_todos = [it for it in todos if it.get('waiting')]
    handling_inbox = []
    if open_inbox is not None:
        gov = seats.governance_of(reg)
        rev = seats.reviewer(reg)
        lead_dom = entry.get('leads_domain', '')
        for it in open_inbox:
            h = govern.handler(it, reg)
            if ((h == 'governance' and seat_id == gov)
                    or (h == 'review' and seat_id == (rev or gov))
                    or (lead_dom and h == lead_dom)):
                handling_inbox.append(it)
    confirm_inbox = [it for it in handling_inbox
                     if it.get('blocking') or it.get('kind') in ('confirm', 'unapproved', 'admit', 'admit-review')]
    queued_confirm = [q for q in queued if q.get('reason') in PANE_CONFIRM_REASONS]

    pause_scope = _paused_scope(paused, sids, seat_id, session_states)
    run_state = (primary_conv or {}).get('runState', '')
    waiting_run_state = 'WAITING' in run_state.upper()
    running_live = run_state == 'RUN_STATE_RUNNING'
    j_open = isinstance(st.get('j'), dict) and st['j'].get('start')
    touched = float(st.get('touched') or 0)
    local_active = (
        (transcript and transcript['has_step'] and not transcript['turn_ended'] and now - transcript['mtime'] < ACTIVE_SECS)
        or (not transcript and j_open and touched and now - touched < ACTIVE_SECS
            and now - float(st['j'].get('start') or 0) <= MAX_JOURNAL_TURN_SECS)
    )
    has_error = bool(transcript and (
        transcript['model_error'] or (transcript['tool_error'] and now - transcript['mtime'] >= TOOL_ERROR_GRACE_SECS)
    ))
    live_bg_tasks = list(bg_tasks or ())
    tr_waiting_ext = bool(transcript and transcript.get('waiting_question_external'))
    cli_stuck_ext_q = bool(
        tr_waiting_ext
        and is_antigravity_cli({'transcript': (transcript or {}).get('path', '')}, env=env, session_state=st)
    )
    if cli_stuck_ext_q and st.get('question_in_flight'):
        clear_stale_question_in_flight(primary_sid, session_states=session_states)
    effective_tr_q = bool(transcript and transcript['waiting_question'] and not cli_stuck_ext_q)
    effective_q_in_flight = bool(st.get('question_in_flight') and not cli_stuck_ext_q)
    asked_waiting = bool(
        waiting_run_state
        or effective_tr_q
        or effective_q_in_flight
    )
    has_completed_turn = bool(
        (transcript and transcript['turn_ended'])
        or (primary_conv and primary_conv.get('summary') and run_state == 'RUN_STATE_IDLE')
        or (touched > 0 and not j_open)
    )

    if pause_scope:
        status = 'paused'
    elif has_error:
        status = 'error'
    elif asked_waiting or confirm_inbox or queued_confirm:
        # Running seat that is explicitly waiting on ask_question -> confirm; otherwise active work stays running.
        if running_live and not (waiting_run_state or effective_tr_q or effective_q_in_flight):
            status = 'running'
        else:
            status = 'confirm'
    elif running_live or live_bg_tasks or (not primary_conv and local_active):
        status = 'running'
    elif not sids:
        status = 'unbound'
    elif has_completed_turn:
        status = 'done'
    else:
        status = 'idle'

    meta = STATUS_META[status]
    actionable_notices = [n for n in notices if n.get('kind') == 'dispatch']
    queued_ids = {q.get('item_id') or q.get('notice_id') for q in queued if q.get('item_id') or q.get('notice_id')}
    uncounted_notices = [n for n in actionable_notices if n.get('id') not in queued_ids]
    uncounted_inbox = [it for it in handling_inbox if it.get('id') not in queued_ids]
    pending_count = len(uncounted_notices) + len(queued) + len(uncounted_inbox)
    badge = meta['badge'] + (f'·{pending_count}' if pending_count else '')
    # Pick the most recent substantive task/activity summary instead of getting stuck on a first-turn greeting.
    open_turn_prompt = str((st.get('j') or {}).get('prompt') or '').strip() if j_open else ''
    conv_summary = str((primary_conv or {}).get('summary') or '').strip()
    j_summary = (journal_latest or {}).get(seat_id, '')
    recent_seat_delivered = [m for m in (recent_delivered or ()) if m.get('to') == seat_id]
    summary = ''
    resolved_open = _resolve_trigger_text(open_turn_prompt, recent_seat_delivered)
    resolved_j = _resolve_trigger_text(j_summary, recent_seat_delivered)
    if resolved_open:
        summary = resolved_open
    elif open_turn_prompt and not _is_trivial_greeting(open_turn_prompt):
        summary = open_turn_prompt
    elif live_bg_tasks:
        summary = f"后台任务: {', '.join(live_bg_tasks[:2])}"
    elif status == 'running' and recent_seat_delivered:
        summary = recent_seat_delivered[-1].get('text', '')
    elif actionable_notices:
        summary = f"待处理: {actionable_notices[-1].get('text', '')[:80]}"
    elif resolved_j:
        summary = resolved_j
    elif j_summary:
        summary = j_summary
    elif recent_seat_delivered:
        summary = recent_seat_delivered[-1].get('text', '')
    elif handling_inbox:
        summary = handling_inbox[-1].get('text', '')
    elif conv_summary and not _is_trivial_greeting(conv_summary):
        summary = conv_summary
    elif entry.get('duty'):
        summary = entry.get('duty')
    else:
        summary = conv_summary
    return {
        'status': status,
        'status_label': meta['label'],
        'badge': badge,
        'run_state': run_state or ('LOCAL_ACTIVE' if local_active else 'UNKNOWN'),
        'session_id': primary_sid,
        'session_ids': sids,
        'conversation_title': (primary_conv or {}).get('title', ''),
        'summary': redact.clean(summary, 120),
        'update_time': (primary_conv or {}).get('updateTime', ''),
        'paused_scope': pause_scope,
        'notices': notices,
        'queued_dispatches': queued,
        'todos': todos,
        'waiting_todos': waiting_todos,
        'inbox_handling': handling_inbox,
        'confirm_inbox': confirm_inbox,
        'bg_tasks': live_bg_tasks,
    }


SNAPSHOT_CACHE = 'org-snapshot.json'


def invalidate_org_snapshot():
    """Remove the shared live org snapshot cache so sidebars pick up changes immediately."""
    try:
        store.state(SNAPSHOT_CACHE).unlink()
    except OSError:
        pass


def cached_org_snapshot(*, max_age=2.0, force=False, env=None, include_tmux=True):
    """Return a shared recent org snapshot to keep multi-window sidebars fast and low-CPU."""
    from . import tmux as tmux_mod

    path = store.state(SNAPSHOT_CACHE)
    if not force and max_age > 0 and path.is_file():
        try:
            age = time.time() - path.stat().st_mtime
            if 0 <= age < max_age:
                data = store.read_json(path, {})
                if isinstance(data, dict) and isinstance(data.get('seats'), list):
                    return data, False
        except OSError:
            pass
    snap = collect_org_snapshot(env=env, include_tmux=include_tmux)
    try:
        store.write_json(path, snap, within=store.state())
    except OSError:
        pass
    if include_tmux and snap.get('in_tmux'):
        tmux_mod.sync_status_badges(snap, env=env)
    return snap, True


def attribute_bg_tasks(bg_meta_by_seat, sid_to_seat, *, host_running_by_seat=None, seat_sids=None):
    """Re-attribute pane background tasks across seats using ANTIGRAVITY_CONVERSATION_ID.

    Rules:
    - Task with known registered CID -> assigned to owner seat (even without an open tmux window),
      removed from the shared-LS host window.
    - Task with unregistered external CID -> dropped from the host window.
    - Task with CID=None (e.g. macOS SIP binary without non-SIP ancestor CID):
      * Normal non-shared-LS window -> kept on host seat.
      * Shared-LS host window (holds LS listening port or has foreign CID in tree) -> kept ONLY
        when host itself is RUN_STATE_RUNNING; otherwise dropped to avoid false-positive running state.
    """
    out = {}
    host_running = host_running_by_seat or {}
    seat_sids_map = seat_sids or {}
    sid_lookup = {str(k).lower(): v for k, v in (sid_to_seat or {}).items() if k and v}

    def add_task(seat_id, label):
        if not seat_id or not label or seat_id.startswith('__unmapped__:'):
            return
        lst = out.setdefault(seat_id, [])
        if label not in lst:
            lst.append(label)

    for host_seat, meta in (bg_meta_by_seat or {}).items():
        tasks = (meta or {}).get('tasks') or ()
        if not tasks:
            continue
        host_sids = {str(s).lower() for s in (seat_sids_map.get(host_seat) or ()) if s}
        has_foreign_cid = any(
            t.get('cid') and str(t['cid']).lower() not in host_sids
            for t in tasks
        )
        is_shared_ls_host = bool((meta or {}).get('holds_ls_port') or has_foreign_cid)
        host_is_running = bool(host_running.get(host_seat))
        for task in tasks:
            label = str(task.get('label') or '').strip()
            if not label:
                continue
            cid = str(task.get('cid') or '').strip().lower()
            if cid:
                owner = sid_lookup.get(cid)
                if owner:
                    add_task(owner, label)
                # Unregistered external CID: drop from host window.
                continue
            if not is_shared_ls_host or host_is_running:
                add_task(host_seat, label)
    return out


def collect_org_snapshot(*, env=None, include_tmux=True):
    """Build the complete live org hierarchy, per-seat statuses, tmux mappings, and recent flows."""
    from . import tmux as tmux_mod

    record_ls_env(env)
    reg = seats.registry(cache_import=False)
    gov = seats.governance_of(reg)
    rev = seats.reviewer(reg)
    session_states = load_session_states()
    paused = store.read_json(store.state('paused.json'), {})
    brain_dirs = brain_directories(env)
    all_inbox = govern.inbox().get('items') or []
    open_inbox = [it for it in all_inbox if isinstance(it, dict) and it.get('status') == 'open']
    queue_items = _dispatch_queue()
    now = time.time()
    recent_delivered = govern.recent_delivered_notices(FLOW_WINDOW_SECS, now=now)
    journal_latest, _ = _recent_journal_by_seat(now=now)

    all_sids = []
    seat_sids_map = {}
    sid_to_seat = {}
    for seat_id in sorted(reg['seats']):
        sids = seat_session_ids(seat_id, reg, session_states)
        seat_sids_map[seat_id] = sids
        all_sids.extend(sids)
        for sid in sids:
            sid_low = str(sid).lower()
            if sid_low and sid_low not in sid_to_seat:
                sid_to_seat[sid_low] = seat_id
    if include_tmux:
        tmux_map, bg_meta = tmux_mod.map_seats_to_windows(
            reg, session_states=session_states, env=env, include_bg_meta=True,
        )
    else:
        tmux_map, bg_meta = {}, {}
    in_tmux = tmux_mod.in_tmux(env) if include_tmux else False
    pane_by_sid = {}
    for seat_id, win in tmux_map.items():
        if win and win.get('pane_id'):
            for sid in seat_sids_map.get(seat_id) or ():
                pane_by_sid[sid] = (win.get('pane_id', ''), win.get('pane_pid', ''))
    live_convs, ls_reachable = list_conversations(all_sids, env=env, pane_by_sid=pane_by_sid)

    host_running_by_seat = {
        seat_id: any((live_convs.get(sid) or {}).get('runState') == 'RUN_STATE_RUNNING' for sid in sids)
        for seat_id, sids in seat_sids_map.items()
    }
    attributed_bg = attribute_bg_tasks(
        bg_meta, sid_to_seat, host_running_by_seat=host_running_by_seat, seat_sids=seat_sids_map,
    )
    for seat_id, win in tmux_map.items():
        win['bg_tasks'] = list(attributed_bg.get(seat_id, ()))

    seat_rows = {}
    for seat_id, entry in sorted(reg['seats'].items()):
        role = 'direct'
        domain_id = ''
        if seat_id == gov:
            role = 'governance'
        elif seat_id == rev:
            role = 'journal'
        elif entry.get('leads_domain'):
            role = 'lead'
            domain_id = entry['leads_domain']
        elif entry.get('parent_domain'):
            role = 'work'
            domain_id = entry['parent_domain']
        win = tmux_map.get(seat_id)
        seat_bg = attributed_bg.get(seat_id) or None
        live = seat_live_state(
            seat_id, reg, live_convs=live_convs, session_states=session_states,
            paused=paused, brain_dirs=brain_dirs, open_inbox=open_inbox,
            queue_items=queue_items, recent_delivered=recent_delivered,
            journal_latest=journal_latest, bg_tasks=seat_bg, now=now, env=env,
        )
        display = entry.get('name') or (Path(seat_id[4:]).name if seat_id.startswith('dir:') else seat_id[5:])
        seat_rows[seat_id] = {
            'id': seat_id,
            'name': display,
            'label': seats.label(seat_id, reg['seats']),
            'duty': entry.get('duty', ''),
            'tags': list(entry.get('tags') or []),
            'role': role,
            'role_label': ROLE_META.get(role, role),
            'domain_id': domain_id,
            'parent_domain': entry.get('parent_domain', ''),
            'leads_domain': entry.get('leads_domain', ''),
            'scope': list(entry.get('scope') or []),
            'tmux': win,
            **live,
        }

    # Build ordered hierarchy tree rows: L1 -> journal -> L2 leads (+ L3 children) -> direct work seats.
    ordered = []
    visited = set()

    def push(sid, depth, branch=''):
        if sid in visited or sid not in seat_rows:
            return
        visited.add(sid)
        row = dict(seat_rows[sid], depth=depth, branch=branch)
        ordered.append(row)

    if gov and gov in seat_rows:
        push(gov, 0, '')
    top_children = []
    if rev and rev in seat_rows and rev != gov:
        top_children.append(rev)
    leads = sorted(s for s, r in seat_rows.items() if r['role'] == 'lead')
    directs = sorted(s for s, r in seat_rows.items() if r['role'] == 'direct' and s not in (gov, rev))
    top_children.extend(leads)
    top_children.extend(directs)
    for idx, child_id in enumerate(top_children):
        is_last = idx == len(top_children) - 1
        push(child_id, 1 if gov else 0, ('└─ ' if is_last else '├─ ') if gov else '')
        dom = seat_rows[child_id].get('leads_domain')
        if dom:
            workers = sorted(s for s, r in seat_rows.items() if r.get('parent_domain') == dom)
            prefix = '   ' if is_last else '│  '
            for w_idx, wid in enumerate(workers):
                w_last = w_idx == len(workers) - 1
                push(wid, 2 if gov else 1, prefix + ('└─ ' if w_last else '├─ '))
    for sid in sorted(seat_rows):
        if sid not in visited:
            push(sid, 1 if gov else 0, '└─ ' if gov else '')

    # Unified recent collaboration timeline: pending/queued/running + recently completed (24h).
    cutoff_24h = now - FLOW_WINDOW_SECS
    state_priority = {'queued': 4, 'pending': 3, 'running': 2, 'done': 1}
    flow_map = {}

    def add_flow(item):
        key = (item.get('id', ''), item.get('to', ''))
        prev = flow_map.get(key)
        if prev is None:
            flow_map[key] = item
            return
        prev_prio = state_priority.get(prev.get('state', 'done'), 0)
        new_prio = state_priority.get(item.get('state', 'done'), 0)
        if new_prio > prev_prio or (new_prio == prev_prio and item.get('sort_ts', 0) >= prev.get('sort_ts', 0)):
            flow_map[key] = item

    # 1. Open and recently closed (24h) governance/domain inbox items.
    for it in all_inbox:
        if not isinstance(it, dict):
            continue
        status_it = it.get('status', 'open')
        created_ts = float(it.get('created_unix') or _parse_iso_unix(it.get('created', '')) or 0.0)
        closed_ts = float(it.get('closed_unix') or _parse_iso_unix(it.get('closed', '')) or created_ts)
        if status_it == 'open':
            fl_state = 'pending'
            sort_ts = created_ts
            ts_str = it.get('created', '')
        else:
            if closed_ts < cutoff_24h:
                continue
            fl_state = 'done'
            sort_ts = closed_ts
            ts_str = it.get('closed') or it.get('created', '')
        h = govern.handler(it, reg)
        to_seat = gov if h == 'governance' else (rev or gov) if h == 'review' else (seats.lead_of(h, reg) or gov)
        add_flow({
            'id': it.get('id', ''),
            'kind': it.get('kind', ''),
            'state': fl_state,
            'from': it.get('seat', '') or 'system',
            'to': to_seat or '',
            'text': redact.clean(it.get('text', ''), 120),
            'blocking': bool(it.get('blocking')) and status_it == 'open',
            'created': ts_str,
            'sort_ts': sort_ts,
        })

    # 2. Active undelivered notices and queued dispatches/wakeups.
    for row in ordered:
        for n in row['notices']:
            ts_val = float(n.get('created_unix') or _parse_iso_unix(n.get('created', '')) or 0.0)
            sender = n.get('from') or ('system' if n.get('kind') == 'system' else (gov or 'governance'))
            add_flow({
                'id': n.get('id', ''),
                'kind': n.get('kind', 'notice'),
                'state': 'pending',
                'from': sender,
                'to': row['id'],
                'text': redact.clean(n.get('text', ''), 120),
                'blocking': False,
                'created': n.get('created', ''),
                'sort_ts': ts_val,
            })
        for q in row['queued_dispatches']:
            ts_val = float(q.get('created_unix') or _parse_iso_unix(q.get('created', '')) or 0.0)
            q_id = q.get('notice_id') or q.get('item_id') or q.get('id', '')
            q_kind = 'proposal' if q.get('direction') == 'upstream' else 'dispatch'
            add_flow({
                'id': q_id,
                'kind': q_kind,
                'state': 'queued',
                'from': q.get('source_seat') or gov or 'governance',
                'to': row['id'],
                'text': redact.clean(q.get('trigger', ''), 120),
                'blocking': False,
                'created': q.get('created', ''),
                'sort_ts': ts_val,
            })

    # 3. Recently delivered notices/dispatches (last 24h) from notice-history.json.
    latest_delivered_by_seat = {}
    for m in recent_delivered:
        to_seat = m.get('to', '')
        if to_seat:
            latest_delivered_by_seat[to_seat] = m.get('id', '')
    for m in recent_delivered:
        to_seat = m.get('to', '')
        seat_row = seat_rows.get(to_seat)
        is_active_run = bool(
            seat_row and seat_row.get('status') == 'running'
            and m.get('kind') == 'dispatch'
            and latest_delivered_by_seat.get(to_seat) == m.get('id', '')
        )
        ts_val = float(m.get('delivered_unix') or m.get('created_unix') or _parse_iso_unix(m.get('delivered_at', '')) or 0.0)
        sender = m.get('from') or ('system' if m.get('kind') == 'system' else (gov or 'governance'))
        add_flow({
            'id': m.get('id', ''),
            'kind': m.get('kind', 'notice'),
            'state': 'running' if is_active_run else 'done',
            'from': sender,
            'to': to_seat,
            'text': redact.clean(m.get('text', ''), 120),
            'blocking': False,
            'created': m.get('delivered_at') or m.get('created', ''),
            'sort_ts': ts_val,
        })

    flows = sorted(flow_map.values(), key=lambda x: (x.get('sort_ts', 0.0), x.get('created', '')), reverse=True)

    counts = {k: 0 for k in STATUS_META}
    for row in ordered:
        counts[row['status']] = counts.get(row['status'], 0) + 1
    return {
        'generated_at': store.now(),
        'tier': seats.tier(),
        'governance': gov or None,
        'reviewer': rev or None,
        'ls_reachable': ls_reachable,
        'in_tmux': in_tmux,
        'tmux_session': tmux_mod.current_session(env) if in_tmux else '',
        'counts': counts,
        'seats': ordered,
        'flows': flows[:20],
        'pending_seats': sorted(reg.get('pending', {}).keys()),
    }
