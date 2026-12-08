"""Antigravity ConversationService RPC client and unified live seat status snapshot.

Talks only to a validated loopback Language Server endpoint (from the current environment or
cached by hooks in state/antigravity-ls.json) with short timeouts, failing open to disk state
when the server is unavailable.
"""
import json
import os
import re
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


def record_ls_env(env=None):
    """Best-effort cache of the live Antigravity LS endpoint under gitignored state/ (mode 0600)."""
    env = os.environ if env is None else env
    address = (env.get('ANTIGRAVITY_LS_ADDRESS') or '').strip()
    token = (env.get('ANTIGRAVITY_CSRF_TOKEN') or '').strip()
    if not (_valid_loopback(address) and token):
        return False
    payload = {
        'address': address,
        'token': token,
        'app_data_dir': (env.get('ANTIGRAVITY_APP_DATA_DIR') or '').strip(),
        'updated': time.time(),
    }
    path = store.state(LS_CACHE)
    try:
        existing = store.read_json(path, {})
        if (isinstance(existing, dict) and existing.get('address') == payload['address']
                and existing.get('token') == payload['token']
                and existing.get('app_data_dir') == payload['app_data_dir']
                and time.time() - float(existing.get('updated', 0)) < 60):
            return True
        store.write_json(path, payload, within=store.state())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


def ls_endpoint(env=None):
    """Return (address, token) from env or cached hook state, or ('', '') when unavailable."""
    env = os.environ if env is None else env
    address = (env.get('ANTIGRAVITY_LS_ADDRESS') or '').strip()
    token = (env.get('ANTIGRAVITY_CSRF_TOKEN') or '').strip()
    if _valid_loopback(address) and token:
        return address, token
    saved = store.read_json(store.state(LS_CACHE), {})
    if isinstance(saved, dict):
        s_addr = (saved.get('address') or '').strip()
        s_tok = (saved.get('token') or '').strip()
        if _valid_loopback(s_addr) and s_tok:
            return s_addr, s_tok
    return '', ''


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


def _rpc(method, payload, *, env=None, timeout=1.5):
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


def get_conversation(conversation_id, *, env=None, timeout=1.5):
    """Query ConversationService/GetConversation for a single conversation ID."""
    if not conversation_id:
        return None
    data = _rpc('GetConversation', {'conversationId': conversation_id}, env=env, timeout=timeout)
    return _project_conversation(data)


def list_conversations(bound_ids=(), *, env=None, timeout=1.5, page_size=100):
    """Query ConversationService/ListConversations and fill any missing bound IDs via GetConversation."""
    data = _rpc('ListConversations', {'pageSize': page_size, 'includeArchived': False}, env=env, timeout=timeout)
    out = {}
    reachable = isinstance(data, dict)
    if reachable:
        for conv in data.get('conversations') or []:
            proj = _project_conversation(conv)
            if proj:
                out[proj['id']] = proj
    for sid in list(dict.fromkeys(bound_ids)):
        if sid and sid not in out and UUID_SID.fullmatch(sid):
            proj = get_conversation(sid, env=env, timeout=timeout)
            if proj:
                out[proj['id']] = proj
                reachable = True
    return out, reachable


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
            if stype == 'USER_INPUT':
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
        return {
            'mtime': stat.st_mtime,
            'has_step': has_step,
            'turn_ended': turn_ended,
            'waiting_question': waiting_question,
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


def seat_live_state(seat_id, reg, *, live_convs=None, session_states=None, paused=None,
                    brain_dirs=None, open_inbox=None, queue_items=None, now=None):
    """Compute unified live status for one seat: running | confirm | done | error | paused | idle | unbound."""
    now = time.time() if now is None else now
    session_states = load_session_states() if session_states is None else session_states
    paused = store.read_json(store.state('paused.json'), {}) if paused is None else paused
    brain_dirs = brain_directories() if brain_dirs is None else brain_dirs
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
    confirm_inbox = [it for it in handling_inbox if it.get('blocking') or it.get('kind') in ('confirm', 'unapproved')]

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
    asked_waiting = bool(
        waiting_run_state
        or (transcript and transcript['waiting_question'])
        or (st.get('asked_user') and not running_live)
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
    elif asked_waiting or waiting_todos or confirm_inbox:
        # Running seat that is explicitly waiting on ask_question -> confirm; otherwise active work stays running.
        if running_live and not (waiting_run_state or (transcript and transcript['waiting_question'])):
            status = 'running'
        else:
            status = 'confirm'
    elif running_live or (not primary_conv and local_active):
        status = 'running'
    elif not sids:
        status = 'unbound'
    elif has_completed_turn:
        status = 'done'
    else:
        status = 'idle'

    meta = STATUS_META[status]
    pending_count = len(notices) + len(queued)
    badge = meta['badge'] + (f'·{pending_count}' if pending_count else '')
    summary = (primary_conv or {}).get('summary') or ''
    if not summary and notices:
        summary = f"待处理: {notices[-1].get('text', '')[:80]}"
    if not summary:
        summary = entry.get('duty') or ''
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
    open_inbox = govern.open_items()
    queue_items = _dispatch_queue()

    all_sids = []
    for seat_id in reg['seats']:
        all_sids.extend(seat_session_ids(seat_id, reg, session_states))
    live_convs, ls_reachable = list_conversations(all_sids, env=env)
    tmux_map = tmux_mod.map_seats_to_windows(reg, session_states=session_states, env=env) if include_tmux else {}
    in_tmux = tmux_mod.in_tmux(env) if include_tmux else False

    now = time.time()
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
        live = seat_live_state(
            seat_id, reg, live_convs=live_convs, session_states=session_states,
            paused=paused, brain_dirs=brain_dirs, open_inbox=open_inbox,
            queue_items=queue_items, now=now,
        )
        win = tmux_map.get(seat_id)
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

    # Recent collaboration flows (open inbox + undelivered notices + queued dispatches).
    flows = []
    for it in open_inbox[-15:]:
        h = govern.handler(it, reg)
        to_seat = gov if h == 'governance' else (rev or gov) if h == 'review' else (seats.lead_of(h, reg) or gov)
        flows.append({
            'id': it.get('id', ''),
            'kind': it.get('kind', ''),
            'from': it.get('seat', '') or 'system',
            'to': to_seat or '',
            'text': redact.clean(it.get('text', ''), 120),
            'blocking': bool(it.get('blocking')),
            'created': it.get('created', ''),
        })
    for row in ordered:
        for n in row['notices']:
            flows.append({
                'id': n.get('id', ''),
                'kind': n.get('kind', 'notice'),
                'from': gov or 'governance',
                'to': row['id'],
                'text': redact.clean(n.get('text', ''), 120),
                'blocking': False,
                'created': n.get('created', ''),
            })
        for q in row['queued_dispatches']:
            flows.append({
                'id': q.get('notice_id') or q.get('id', ''),
                'kind': 'dispatch-queued',
                'from': gov or 'governance',
                'to': row['id'],
                'text': redact.clean(q.get('trigger', ''), 120),
                'blocking': False,
                'created': q.get('created', ''),
            })
    flows.sort(key=lambda x: x.get('created', ''), reverse=True)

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
