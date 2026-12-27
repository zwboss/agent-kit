"""Two-tier bidirectional cross-seat dispatch with state-aware wakeup and anti-ping-pong guardrails."""
import fcntl
import os
import subprocess
import sys
import time
import uuid

from . import activity, antigravity_api, config, govern, seats, store, tmux, todo
from .i18n import t

QUEUE_FILE = 'dispatch-queue.json'
GUARD_FILE = 'dispatch-guard.json'
SELF_TODO_GUARD_FILE = 'self-todo-guard.json'
EXTERNAL_WAKEUP_FILE = 'external-wakeups.json'
WATCHER_LOCK = 'dispatch-watcher.lock'
DEFAULT_TRIGGER = '请查收收件箱任务 {id} 并按要求执行'
DEFAULT_UPSTREAM_TRIGGER = '请查收治理收件箱 {id} 并处理'
SELF_TODO_PREFIX = '【空闲待办接力】'
DEFAULT_MAX_HOPS = 3
DEFAULT_COOLDOWN_SECONDS = 30.0
DEFAULT_DEBOUNCE_SECONDS = 5.0
MAX_DEBOUNCE_WINDOW_SECONDS = 10.0
DEFAULT_ACTIVE_QUIET_SECONDS = 25.0
DEFAULT_SELF_TODO_IDLE_SECONDS = 60.0
DEFAULT_SELF_TODO_MAX_CONSECUTIVE = 3
MAX_GUARD_ENTRIES = 200


def max_hops():
    val = config.policy().get('dispatch_max_hops', DEFAULT_MAX_HOPS)
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        return DEFAULT_MAX_HOPS
    return val


def cooldown_seconds():
    val = config.policy().get('dispatch_cooldown_seconds', DEFAULT_COOLDOWN_SECONDS)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
        return DEFAULT_COOLDOWN_SECONDS
    return float(val)


def active_quiet_seconds():
    val = config.policy().get('dispatch_active_quiet_seconds', DEFAULT_ACTIVE_QUIET_SECONDS)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
        return DEFAULT_ACTIVE_QUIET_SECONDS
    return float(val)


def self_todo_idle_seconds():
    val = config.policy().get('self_todo_idle_seconds', DEFAULT_SELF_TODO_IDLE_SECONDS)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
        return DEFAULT_SELF_TODO_IDLE_SECONDS
    return float(val)


def self_todo_max_consecutive():
    val = config.policy().get('self_todo_max_consecutive', DEFAULT_SELF_TODO_MAX_CONSECUTIVE)
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        return DEFAULT_SELF_TODO_MAX_CONSECUTIVE
    return val


def self_todo_excluded(seat):
    if not seat:
        return True
    pol = config.policy()
    excluded = pol.get('self_todo_except_seats') or pol.get('self_todo_exclude_seats') or ()
    if not isinstance(excluded, (list, tuple, set)):
        return False
    slug = seat.partition(':')[2] if ':' in seat else seat
    return any(isinstance(x, str) and x.strip() in (seat, slug) for x in excluded)


def format_self_todo_trigger(title):
    clean = ' '.join(str(title or '').splitlines()).strip()[:160]
    return (
        f'{SELF_TODO_PREFIX}请处理本窗口待办：{clean}'
        '（只读调研可甩 research 子代理，独立代码改动可用 branch 隔离，'
        '同工作区或运维治理事项直接在主线程推进，完成后由主窗复核并勾销 todo.md）'
    )


def self_todo_guard_key(seat, title, *, today=None):
    day = today or store.today()
    th = todo.self_todo_title_hash(title)
    return f'self-todo:{day}:{seat}:{th}'


def _read_self_todo_guard():
    data = store.read_json(store.state(SELF_TODO_GUARD_FILE), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault('triggered', {})
    data.setdefault('consecutive', {})
    return data


def _record_self_todo_wakeup(seat, guard_key, title, *, now=None):
    now = time.time() if now is None else float(now)
    cutoff = now - 7 * 86400
    path = store.state(SELF_TODO_GUARD_FILE)
    with store.update_json(path, within=store.state()) as g:
        trig = g.setdefault('triggered', {})
        for k in list(trig):
            if isinstance(trig.get(k), dict) and float(trig[k].get('at', 0)) < cutoff:
                trig.pop(k, None)
        trig[guard_key] = {'at': now, 'seat': seat, 'title': str(title or '')[:160]}
        streak = g.setdefault('consecutive', {})
        streak[seat] = int(streak.get(seat) or 0) + 1


def reset_self_todo_streak(seat):
    if not seat:
        return
    path = store.state(SELF_TODO_GUARD_FILE)
    if not path.exists():
        return
    with store.update_json(path, within=store.state()) as g:
        streak = g.get('consecutive')
        if isinstance(streak, dict) and seat in streak:
            streak[seat] = 0


def cancel_self_todo(seat, *, reason='interrupted_by_turn', reset_streak=False):
    """Cancel any queued `self_todo` wakeup for `seat` and optionally reset consecutive streak."""
    cancelled = 0
    path = store.state(QUEUE_FILE)
    if seat and path.exists():
        with store.update_json(path, within=store.state()) as d:
            for it in d.get('items') or ():
                if (isinstance(it, dict) and it.get('status') == 'queued'
                        and it.get('seat') == seat and it.get('direction') == 'self_todo'):
                    it['status'] = 'cancelled'
                    it['closed'] = store.now()
                    it['note'] = reason
                    cancelled += 1
    if reset_streak and seat:
        reset_self_todo_streak(seat)
    return cancelled


def _read_queue():
    data = store.read_json(store.state(QUEUE_FILE), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault('next', 1)
    data.setdefault('items', [])
    return data


def _read_guard():
    data = store.read_json(store.state(GUARD_FILE), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault('woken_items', {})
    data.setdefault('chains', {})
    data.setdefault('item_chains', {})
    data.setdefault('pair_last_wake', {})
    return data


def _prune_mapping(mapping, limit=MAX_GUARD_ENTRIES, *, key_fn=None):
    if len(mapping) <= limit:
        return
    ordered = sorted(mapping.items(), key=key_fn or (lambda kv: float(kv[1]) if isinstance(kv[1], (int, float)) else 0.0))
    for k, _ in ordered[:-limit]:
        mapping.pop(k, None)


def _pair_key(source_seat, target_seat):
    return f'{source_seat or "*"}->{target_seat or "*"}'


def _resolve_chain(guard, item_id, reply_to='', explicit_chain=''):
    chains = guard.setdefault('item_chains', {})
    if explicit_chain:
        chain_id = explicit_chain
    elif reply_to:
        chain_id = chains.get(reply_to) or reply_to
    else:
        chain_id = chains.get(item_id) or item_id
    if item_id:
        chains[item_id] = chain_id
    return chain_id


def _chain_hops(guard, chain_id):
    info = (guard.get('chains') or {}).get(chain_id)
    if isinstance(info, dict):
        return int(info.get('hops') or 0)
    return 0


def _cooldown_remaining(guard, source_seat, target_seat, now, reg=None):
    cd = cooldown_seconds()
    if cd <= 0:
        return 0.0, 0.0
    pairs = guard.get('pair_last_wake') or {}
    sources, targets = {source_seat}, {target_seat}
    for old in (reg or {}).get('renamed', {}):
        current = seats.canonical_seat(old, reg)
        if current == source_seat:
            sources.add(old)
        if current == target_seat:
            targets.add(old)
    last_at = max(float(pairs.get(_pair_key(src, dst)) or 0.0) for src in sources for dst in targets)
    if last_at <= 0:
        return 0.0, 0.0
    until = last_at + cd
    rem = until - now
    return (rem, until) if rem > 0 else (0.0, 0.0)


def _record_wakeup(item_ids, *, source_seat='', item_sources=None, target_seat='', chain_ids=None, now=None):
    now = time.time() if now is None else float(now)
    path = store.state(GUARD_FILE)
    chain_ids = chain_ids or {}
    item_sources = item_sources or {}
    with store.update_json(path, within=store.state()) as g:
        woken = g.setdefault('woken_items', {})
        chains = g.setdefault('chains', {})
        item_chains = g.setdefault('item_chains', {})
        pairs = g.setdefault('pair_last_wake', {})
        bumped = set()
        for iid in item_ids:
            if not iid:
                continue
            sender = item_sources.get(iid, source_seat)
            pairs[_pair_key(sender, target_seat)] = now
            cid = chain_ids.get(iid) or item_chains.get(iid) or iid
            item_chains[iid] = cid
            if cid not in bumped:
                info = chains.get(cid)
                hops = (int(info.get('hops') or 0) if isinstance(info, dict) else 0) + 1
                chains[cid] = {'hops': hops, 'updated': now}
                bumped.add(cid)
            else:
                hops = int((chains.get(cid) or {}).get('hops') or 1)
            woken[iid] = {
                'at': now,
                'chain_id': cid,
                'hop': hops,
                'from': sender,
                'to': target_seat or '',
            }
        _prune_mapping(woken, key_fn=lambda kv: float((kv[1] or {}).get('at', 0)) if isinstance(kv[1], dict) else 0.0)
        _prune_mapping(chains, key_fn=lambda kv: float((kv[1] or {}).get('updated', 0)) if isinstance(kv[1], dict) else 0.0)
        _prune_mapping(pairs)
        if len(item_chains) > MAX_GUARD_ENTRIES * 2:
            keep = list(item_chains.items())[-(MAX_GUARD_ENTRIES * 2):]
            g['item_chains'] = dict(keep)


def _register_chain(item_id, *, reply_to='', chain_id=''):
    path = store.state(GUARD_FILE)
    with store.update_json(path, within=store.state()) as g:
        resolved = _resolve_chain(g, item_id, reply_to=reply_to, explicit_chain=chain_id)
        return resolved, _chain_hops(g, resolved), dict(g)


def record_external_wakeup(session_id, trigger, *, ref='', kind='', now=None, nonce=''):
    """Record a pending native `agentapi send-message` wakeup for `session_id` BEFORE sending so
    hook.py recognizes the incoming `PreInvocation` (invocationNum=0 with stale lastUserInput).

    Returns the unique `nonce` string written (used by `clear_external_wakeup` on send failure).
    """
    sid = str(session_id or '').strip()
    if not sid:
        return ''
    now = time.time() if now is None else float(now)
    tok = str(nonce or '') or f'{now:.6f}:{os.getpid()}:{uuid.uuid4().hex[:8]}'
    path = store.state(EXTERNAL_WAKEUP_FILE)
    try:
        with store.update_json(path, within=store.state()) as d:
            items = d.setdefault('items', {})
            cutoff = now - 300.0
            for k in list(items):
                if float((items.get(k) or {}).get('at', 0)) < cutoff:
                    items.pop(k, None)
            entry = {'at': now, 'nonce': tok, 'trigger': str(trigger or '')[:240], 'ref': str(ref or '')}
            if kind:
                entry['kind'] = str(kind)
            items[sid] = entry
        return tok
    except OSError:
        return ''


def clear_external_wakeup(session_id, nonce):
    """Roll back a pending external wakeup marker ONLY if its nonce still matches (never clobbering newer wakeups)."""
    sid = str(session_id or '').strip()
    tok = str(nonce or '').strip()
    if not (sid and tok):
        return False
    path = store.state(EXTERNAL_WAKEUP_FILE)
    if not path.exists():
        return False
    removed = False
    try:
        with store.update_json(path, within=store.state()) as d:
            items = d.get('items')
            if isinstance(items, dict):
                entry = items.get(sid)
                if isinstance(entry, dict) and entry.get('nonce') == tok:
                    items.pop(sid, None)
                    removed = True
    except OSError:
        return False
    return removed


def consume_external_wakeup(session_id, *, max_age=180.0, now=None):
    """Consume and return a recent external wakeup marker for `session_id`, or None."""
    sid = str(session_id or '').strip()
    if not sid:
        return None
    path = store.state(EXTERNAL_WAKEUP_FILE)
    if not path.exists():
        return None
    now = time.time() if now is None else float(now)
    found = None
    try:
        with store.update_json(path, within=store.state()) as d:
            items = d.get('items')
            if isinstance(items, dict) and sid in items:
                entry = items.pop(sid, None)
                if isinstance(entry, dict) and now - float(entry.get('at', 0)) <= max_age:
                    found = entry
    except OSError:
        return None
    return found


def _is_cli_target(sid, session_states, *, win=None, env=None):
    """Return True if the target Antigravity session runs in CLI mode (where each window has its own LS)."""
    st = (session_states or {}).get(sid) or {}
    if antigravity_api.is_antigravity_cli(env=env, session_state=st, check_cache=True):
        return True
    if win:
        cmd = str(win.get('command') or '').strip().lower()
        if cmd in ('agy', 'agy.exe'):
            return True
        if win.get('pane_id') or win.get('pane_pid'):
            live_agy = tmux.pane_agy_pids(win.get('pane_id', ''), pane_pid=win.get('pane_pid', ''), env=env)
            if live_agy:
                return True
    return False


def _can_use_agentapi(sid, session_states, *, env=None, prefer_cache=False, win=None, require_session_ls=False):
    """Return True if `sid` is an Antigravity UUID session with native `agentapi` + appropriate LS available."""
    if not sid or not antigravity_api.UUID_SID.fullmatch(str(sid)):
        return False
    st = (session_states or {}).get(sid) or {}
    harness = str(st.get('harness') or '').strip().lower()
    if harness and harness != 'antigravity':
        return False
    if not antigravity_api.resolve_agentapi_cmd(env=env):
        return False
    pane_id = win.get('pane_id', '') if isinstance(win, dict) else ''
    pane_pid = win.get('pane_pid', '') if isinstance(win, dict) else ''
    s_addr, s_tok, _ = antigravity_api.session_ls_endpoint(
        sid, env=env, pane_id=pane_id, pane_pid=pane_pid, check_reachable=True,
    )
    if s_addr and s_tok:
        return True
    if require_session_ls:
        return False
    addr, tok = antigravity_api.ls_endpoint(env=env, prefer_cache=prefer_cache)
    return bool(addr and tok)


def _wakeup_title(direction='', group=None):
    if group:
        dirs = {x.get('direction') or ('upstream' if x.get('item_id') else 'downstream') for x in group}
        if dirs == {'upstream'}:
            return 'agent-kit 回报'
        if dirs == {'downstream'}:
            return 'agent-kit 派单'
        return 'agent-kit 派单/回报'
    if direction == 'self_todo':
        return 'agent-kit 待办接力'
    if direction == 'upstream':
        return 'agent-kit 回报'
    if direction == 'downstream':
        return 'agent-kit 派单'
    return 'agent-kit 派单/回报'


def _log_guard_warning(seat, text):
    try:
        activity.log(seat or '', 'dispatch-guard', text[:300])
    except Exception:
        pass


def _canonicalize_queued(items, reg):
    for it in items:
        if it.get('status') == 'queued':
            for field in ('seat', 'source_seat'):
                if it.get(field):
                    it[field] = seats.canonical_seat(it[field], reg)


def queue_items(status='queued'):
    items = _read_queue().get('items') or []
    rows = [dict(it) for it in items if isinstance(it, dict) and (status is None or it.get('status') == status)]
    if rows and status in (None, 'queued'):
        _canonicalize_queued(rows, seats.registry(cache_import=False))
    return rows


def queued_for(seat):
    return [it for it in queue_items('queued') if it.get('seat') == seat]


def _notice_still_pending(seat, notice_id, reg=None):
    """True if pending, False if delivered, None if still in the inbox but expired."""
    p = govern.seatbox(seat)
    if not p.exists():
        return False
    data = store.read_json(p, {})
    for it in data.get('items') or []:
        if isinstance(it, dict) and it.get('id') == notice_id and not it.get('delivered'):
            if govern.notice_valid(it, seats.registry() if reg is None else reg, seat):
                return True
            return None
    return False


def _inbox_item(item_id):
    if not item_id:
        return None
    for it in govern.inbox().get('items') or []:
        if isinstance(it, dict) and it.get('id') == item_id:
            return it
    return None


def _push_blocking_once(entry):
    """Both enqueue and drain check the notification flag under the queue lock."""
    if entry.get('notify_pushed') or not entry.get('item_id'):
        return
    item = _inbox_item(entry['item_id'])
    if item and item.get('status') == 'open' and item.get('kind') in govern.BLOCKING:
        govern.push(entry['seat'], t('inbox.notify', id=entry['item_id'], kind=item['kind'],
                                     text=item.get('text', '')[:200]), background=True)
        entry['notify_pushed'] = True


def _item_key(entry):
    return entry.get('item_id') or entry.get('notice_id') or ''


def enqueue(seat, notice_id, trigger, *, session_id='', reason='busy', direction='downstream',
            item_id='', source_seat='', chain_id='', not_before=0.0, guard_key='',
            todo_title='', todo_hash='', wait_for_answer=False, debounce_now=None):
    """Return the queue ID, plus the aligned deadline when debouncing upstream items."""
    path = store.state(QUEUE_FILE)
    key = item_id or notice_id
    dedupe_key = key or guard_key
    woken_key = guard_key or key

    def finish(items, entry):
        # Align under the enqueue lock so a concurrent drain cannot split a burst.
        if debounce_now is None:
            return entry['id']
        batch = [x for x in items if x.get('status') == 'queued' and x.get('direction') == 'upstream'
                 and x.get('seat') == seat and x.get('source_seat') == source_seat
                 and x.get('reason') == reason and x.get('debounce_start') is not None
                 and float(x.get('not_before') or 0.0) > debounce_now
                 and float(x['debounce_start']) + MAX_DEBOUNCE_WINDOW_SECONDS > debounce_now]
        if batch:
            latest = max(float(x['not_before']) for x in batch)
            first = min(float(x['debounce_start']) for x in batch)
            aligned = max(debounce_now, min(max(latest, not_before), first + MAX_DEBOUNCE_WINDOW_SECONDS))
            for x in batch:
                x['not_before'] = aligned
        return entry['id'], entry['not_before']

    with store.update_json(path, within=store.state()) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        # Self-todo cap: at most 1 queued self_todo per seat (updates in place without inbox spam).
        if direction == 'self_todo':
            for existing in d['items']:
                if (isinstance(existing, dict) and existing.get('status') == 'queued'
                        and existing.get('seat') == seat and existing.get('direction') == 'self_todo'):
                    existing['session'] = session_id or existing.get('session', '')
                    existing['trigger'] = trigger
                    existing['reason'] = reason or existing.get('reason', 'self_todo_idle')
                    existing['guard_key'] = guard_key
                    existing['todo_title'] = todo_title
                    existing['todo_hash'] = todo_hash
                    existing['not_before'] = float(not_before or 0.0)
                    return existing['id']
        # Guardrail (a): do not duplicate a queued wakeup for the same item/notice/guard_key.
        if dedupe_key:
            for existing in d['items']:
                if not isinstance(existing, dict) or existing.get('status') != 'queued':
                    continue
                ex_key = _item_key(existing) or existing.get('guard_key', '')
                if ex_key == dedupe_key or (guard_key and existing.get('guard_key') == guard_key):
                    if debounce_now is not None:
                        if (existing.get('debounce_start') is None or existing.get('reason') != reason
                                or float(existing.get('not_before') or 0.0) <= debounce_now):
                            existing['debounce_start'] = float(debounce_now)
                            existing['not_before'] = float(not_before)
                        if chain_id:
                            existing['chain_id'] = chain_id
                    if reason:
                        existing['reason'] = reason
                    if guard_key:
                        existing['guard_key'] = guard_key
                    if wait_for_answer:
                        existing['wait_for_answer'] = True
                    if not_before and float(existing.get('not_before') or 0.0) < not_before:
                        existing['not_before'] = float(not_before)
                    return finish(d['items'], existing)
        qid = f"Q-{d['next']:04d}"
        d['next'] += 1
        entry = {
            'id': qid,
            'seat': seat,
            'source_seat': source_seat or '',
            'direction': direction,
            'session': session_id,
            'notice_id': notice_id,
            'item_id': item_id,
            'chain_id': chain_id or dedupe_key,
            'trigger': trigger,
            'reason': reason,
            'not_before': float(not_before or 0.0),
            'status': 'queued',
            'attempts': 0,
            'created': store.now(),
            'created_unix': time.time() if debounce_now is None else debounce_now,
        }
        if debounce_now is not None:
            entry['debounce_start'] = float(debounce_now)
        if woken_key and woken_key != key:
            entry['guard_key'] = woken_key
        if wait_for_answer:
            entry['wait_for_answer'] = True
        if todo_title:
            entry['todo_title'] = todo_title
        if todo_hash:
            entry['todo_hash'] = todo_hash
        d['items'].append(entry)
        # Prune old completed entries (> 50).
        done = [it for it in d['items'] if it.get('status') != 'queued']
        queued = [it for it in d['items'] if it.get('status') == 'queued']
        d['items'] = done[-50:] + queued
        return finish(queued, entry)


def _seat_run_state(seat, reg, *, session_states=None, env=None):
    """Determine (session_id, run_state, busy_bool, waiting_user_bool)."""
    sid, rs, busy, waiting, _ = _seat_run_state_detail(seat, reg, session_states=session_states, env=env)
    return sid, rs, busy, waiting


def _seat_run_state_detail(seat, reg, *, session_states=None, env=None, win=None):
    """Determine (session_id, run_state, busy_bool, waiting_user_bool, conv_dict)."""
    env = os.environ if env is None else env
    session_states = antigravity_api.load_session_states() if session_states is None else session_states
    sids = antigravity_api.seat_session_ids(seat, reg, session_states)
    if seats.isolated_dir_sessions(seat):
        sids = [s for s in sids if seats.session_registered(reg, seat, s)]
        win_sid = (win.get('session_id') or win.get('sid') or win.get('tag_session')) if win else ''
        if not sids or (win_sid and not seats.session_registered(reg, seat, win_sid)):
            return '', 'UNKNOWN', False, False, None
    sid = sids[0] if sids else ''
    pane_id = win.get('pane_id', '') if isinstance(win, dict) else ''
    pane_pid = win.get('pane_pid', '') if isinstance(win, dict) else ''
    cur_cid = str(env.get('ANTIGRAVITY_CONVERSATION_ID') or '').strip().lower()
    is_self = bool(sid and cur_cid and cur_cid == sid.lower())
    is_cli = bool(sid and _is_cli_target(sid, session_states, win=win, env=env))
    forbid_global = bool(is_cli and not is_self and (win or cur_cid or env.get('AGENT_KIT_DISPATCH_WATCHER')))
    conv = (
        antigravity_api.get_conversation(
            sid, env=env, pane_id=pane_id, pane_pid=pane_pid, forbid_global=forbid_global,
        )
        if sid else None
    )
    if conv:
        rs = conv.get('runState') or ''
        upper = rs.upper()
        if 'WAITING' in upper:
            return sid, rs, True, True, conv
        if rs == 'RUN_STATE_RUNNING':
            return sid, rs, True, False, conv
        if rs == 'RUN_STATE_IDLE':
            return sid, rs, False, False, conv
    # Fallback when LS is unreachable or skipped (CLI window without verified per-session LS):
    # check local session journal / transcript state (never self-blocking on queued pane reasons).
    live = antigravity_api.seat_live_state(
        seat, reg, live_convs={}, session_states=session_states,
        brain_dirs=antigravity_api.brain_directories(env),
        open_inbox=[], queue_items=[], env=env,
    )
    if live['status'] == 'running':
        return sid, live['run_state'], True, False, conv
    if live['status'] == 'confirm':
        return sid, live['run_state'], True, True, conv
    return sid, (conv or {}).get('runState') or 'RUN_STATE_IDLE', False, False, conv


def _seat_last_turn_end(sid, session_states, *, conv=None):
    """Latest Unix timestamp when the seat's previous turn finished (session state + LS updateTime)."""
    st = (session_states or {}).get(sid) or {}
    candidates = []
    if isinstance(st.get('last_turn_end'), (int, float)) and st['last_turn_end'] > 0:
        candidates.append(float(st['last_turn_end']))
    elif isinstance(st.get('touched'), (int, float)) and st['touched'] > 0:
        j = st.get('j')
        if not (isinstance(j, dict) and j.get('start')):
            candidates.append(float(st['touched']))
    if isinstance(conv, dict) and conv.get('updateTime'):
        parsed = antigravity_api._parse_iso_unix(conv.get('updateTime'))
        if parsed > 0:
            candidates.append(parsed)
    return max(candidates) if candidates else 0.0


QUESTION_STALE_PROBE_SECONDS = 10.0


def _is_cli_stuck_external_question(sid, session_states, *, env=None):
    if not sid:
        return False
    st = (session_states or {}).get(sid) or {}
    tr = antigravity_api._transcript_info(sid, antigravity_api.brain_directories(env))
    if not tr or not tr.get('waiting_question_external'):
        return False
    return antigravity_api.is_antigravity_cli({'transcript': tr.get('path', '')}, env=env, session_state=st)


def _maybe_heal_question_in_flight(sid, session_states, *, env=None, win=None, run_state='',
                                   blocked_seconds=0.0, allow_pane_probe=False):
    """Self-heal stuck question_in_flight ONLY when proven headless external CLI hang or pane confirmed ready.

    Never blind-clears on RUN_STATE_IDLE alone because real foreground ask_question modals also report RUN_STATE_IDLE.
    Returns (healed_bool, probed_pane_bool).
    """
    st = (session_states or {}).get(sid) or {}
    if not st.get('question_in_flight'):
        return False, False
    if _is_cli_stuck_external_question(sid, session_states, env=env):
        antigravity_api.clear_stale_question_in_flight(sid, session_states=session_states)
        return True, False
    if (allow_pane_probe and blocked_seconds >= QUESTION_STALE_PROBE_SECONDS
            and run_state in ('RUN_STATE_IDLE', 'UNKNOWN', 'LOCAL_ACTIVE') and win and win.get('pane_id')):
        pane_state = tmux.check_pane_input(win['pane_id'], env=env)
        if pane_state == 'ready':
            antigravity_api.clear_stale_question_in_flight(sid, session_states=session_states)
            return True, True
        return False, True
    return False, False


def _check_active_window_guard(sid, win, session_states, *, conv=None, env=None, now=None):
    """Layer 2: active human-focused window quiet guard & unanswered question guard.

    Background windows (window_active == 0) and detached windows (no client focused on this window)
    bypass this guard and follow Layer 1 rules directly.
    For human-focused active windows:
      - Blocks with 'waiting_user' when `question_in_flight` is still pending on the session
        (self-heals headless CLI external-wakeup stuck ask_question immediately).
      - Enforces `now - max(max_client_activity, last_turn_end_time) >= quiet_s` (default 25s),
        blocking with ('active_quiet_wait', anchor + quiet_s) until the quiet period elapses.
    """
    now = time.time() if now is None else float(now)
    if not win or not win.get('active'):
        return '', 0.0
    max_client_act = tmux.focused_window_client_activity(
        win.get('window_id', ''), session_name=win.get('session', ''), env=env
    )
    if max_client_act is None:
        return '', 0.0
    st = (session_states or {}).get(sid) or {}
    if st.get('question_in_flight'):
        healed, _ = _maybe_heal_question_in_flight(sid, session_states, env=env)
        if not healed:
            return 'waiting_user', 0.0
    quiet_s = active_quiet_seconds()
    if quiet_s <= 0:
        return '', 0.0
    last_turn_end = _seat_last_turn_end(sid, session_states, conv=conv)
    anchor = max(max_client_act, last_turn_end)
    if now - anchor < quiet_s:
        return 'active_quiet_wait', anchor + quiet_s
    return '', 0.0


def _attempt_wakeup(*, target_seat, item_id, notice_id, trigger, direction, source_seat, chain_id,
                    text='', auto_open=False, cwd='', harness='', env=None, start_watcher=True, now=None,
                    guard_key='', inject_running=False):
    """Shared state-aware wakeup engine with single-shot, max-hops, and same-pair cooldown guardrails."""
    env = os.environ if env is None else env
    now = time.time() if now is None else float(now)
    reg = seats.registry(cache_import=False)
    key = item_id or notice_id
    woken_key = guard_key or key
    guard = _read_guard()
    limit = max_hops()
    hops = _chain_hops(guard, chain_id)

    base = {
        'notice_id': notice_id,
        'item_id': item_id,
        'seat': target_seat,
        'source_seat': source_seat,
        'direction': direction,
        'chain_id': chain_id,
        'hops': hops,
        'max_hops': limit,
        'run_state': '',
        'window': '',
        'queue_id': '',
        'reason': '',
        'cooldown_remaining': 0.0,
    }

    # Guardrail (a): each item / notice may trigger at most ONE wakeup.
    if woken_key and woken_key in (guard.get('woken_items') or {}):
        base['action'] = 'already-woken'
        return base

    # Guardrail (b): chain hop cap forces degradation to passive inbox/seatbox + warning log.
    if hops >= limit:
        _log_guard_warning(
            source_seat or target_seat,
            f'max_hops ({limit}) reached on chain {chain_id} for {key} ({source_seat} -> {target_seat}); degraded to passive',
        )
        base['action'] = 'degraded-max-hops'
        return base

    session_states = antigravity_api.load_session_states()
    in_tm = tmux.in_tmux(env)
    win = tmux.find_seat_window(target_seat, reg, session_states=session_states, env=env) if in_tm else None
    sid, run_state, busy, waiting_user, conv = _seat_run_state_detail(
        target_seat, reg, session_states=session_states, env=env, win=win,
    )
    base['run_state'] = run_state
    if not sid and seats.isolated_dir_sessions(target_seat):
        base['action'] = 'no-window'
        return base
    require_session_ls = bool(win and _is_cli_target(sid, session_states, win=win, env=env))
    use_agentapi = _can_use_agentapi(
        sid, session_states, env=env, prefer_cache=False, win=win, require_session_ls=require_session_ls,
    )
    question_pending = bool(((session_states or {}).get(sid) or {}).get('question_in_flight'))
    injecting = bool(inject_running and busy and not waiting_user and not question_pending and use_agentapi)
    if not win and not use_agentapi and not (inject_running and (busy or waiting_user or question_pending)):
        if in_tm and auto_open and sid:
            rem, until = _cooldown_remaining(guard, source_seat, target_seat, now, reg)
            if rem > 0:
                qid = enqueue(
                    target_seat, notice_id, trigger, session_id=sid, reason='cooldown',
                    wait_for_answer=inject_running,
                    direction=direction, item_id=item_id, source_seat=source_seat,
                    chain_id=chain_id, not_before=until, guard_key=guard_key,
                )
                if start_watcher:
                    ensure_watcher(env=env)
                base.update(action='cooldown', queue_id=qid, cooldown_remaining=round(rem, 1))
                return base
            init_prompt = trigger if (not text or len(text) > 280) else f'{trigger}：{text}'
            opened = tmux.open_seat_window(
                target_seat, reg, session_id=sid, cwd=cwd, harness=harness, prompt=init_prompt, focus=False, env=env
            )
            if opened.get('ok'):
                _record_wakeup([woken_key], source_seat=source_seat, target_seat=target_seat,
                               chain_ids={woken_key: chain_id}, now=now)
                _best_effort_sync(env)
                base.update(action='launched', window=opened.get('window_name', ''), hops=hops + 1)
                return base
        base['action'] = 'no-window'
        return base

    base['window'] = win['window_name'] if win else ''

    rem, until = _cooldown_remaining(guard, source_seat, target_seat, now, reg)
    if (busy or waiting_user or (inject_running and question_pending)) and not injecting:
        reason = 'waiting_user' if (waiting_user or (inject_running and question_pending)) else 'busy'
        qid = enqueue(
            target_seat, notice_id, trigger, session_id=sid,
            reason=reason, wait_for_answer=inject_running,
            direction=direction, item_id=item_id, source_seat=source_seat,
            chain_id=chain_id, not_before=until if rem > 0 else 0.0, guard_key=guard_key,
        )
        if start_watcher:
            ensure_watcher(env=env)
        _best_effort_sync(env)
        base.update(action='queued', queue_id=qid, reason=reason)
        return base

    if win and not injecting:
        quiet_reason, quiet_until = _check_active_window_guard(
            sid, win, session_states, conv=conv, env=env, now=now
        )
        if quiet_reason:
            nb = max(quiet_until, until if rem > 0 else 0.0)
            qid = enqueue(
                target_seat, notice_id, trigger, session_id=sid,
                reason=quiet_reason, wait_for_answer=inject_running,
                direction=direction, item_id=item_id, source_seat=source_seat,
                chain_id=chain_id, not_before=nb, guard_key=guard_key,
            )
            if start_watcher:
                ensure_watcher(env=env)
            _best_effort_sync(env)
            base.update(action='queued', queue_id=qid, reason=quiet_reason)
            return base

    if not use_agentapi:
        pane_state = tmux.check_pane_input(win['pane_id'], env=env)
        if pane_state != 'ready':
            qid = enqueue(
                target_seat, notice_id, trigger, session_id=sid,
                reason=pane_state, wait_for_answer=inject_running,
                direction=direction, item_id=item_id, source_seat=source_seat,
                chain_id=chain_id, not_before=until if rem > 0 else 0.0, guard_key=guard_key,
            )
            if start_watcher:
                ensure_watcher(env=env)
            _best_effort_sync(env)
            base.update(action='queued', queue_id=qid, reason=pane_state)
            return base

    # Guardrail (c): same-pair cooldown coalesces rapid wakeups into a single delayed queue drain.
    if rem > 0:
        qid = enqueue(
            target_seat, notice_id, trigger, session_id=sid, reason='cooldown',
            wait_for_answer=inject_running,
            direction=direction, item_id=item_id, source_seat=source_seat,
            chain_id=chain_id, not_before=until, guard_key=guard_key,
        )
        if start_watcher:
            ensure_watcher(env=env)
        _best_effort_sync(env)
        base.update(action='cooldown', queue_id=qid, reason='cooldown', cooldown_remaining=round(rem, 1))
        return base

    woken = False
    transport = ''
    agentapi_res = None
    if use_agentapi:
        pane_id = win.get('pane_id', '') if isinstance(win, dict) else ''
        pane_pid = win.get('pane_pid', '') if isinstance(win, dict) else ''
        # A mid-turn message must leave the current turn's wakeup marker untouched.
        if not injecting:
            wakeup_nonce = record_external_wakeup(sid, trigger, ref=key, now=now)
        agentapi_res = antigravity_api.send_agentapi_message(
            sid, trigger, title=_wakeup_title(direction), env=env, prefer_cache=False,
            require_session_ls=require_session_ls, pane_id=pane_id, pane_pid=pane_pid,
        )
        if agentapi_res.get('ok'):
            woken = True
            transport = 'agentapi'
        elif not injecting:
            clear_external_wakeup(sid, wakeup_nonce)
        if not woken and win and not injecting:
            pane_state = tmux.check_pane_input(win['pane_id'], env=env)
            if pane_state != 'ready':
                qid = enqueue(
                    target_seat, notice_id, trigger, session_id=sid,
                    reason=pane_state, wait_for_answer=inject_running,
                    direction=direction, item_id=item_id, source_seat=source_seat,
                    chain_id=chain_id, not_before=until if rem > 0 else 0.0, guard_key=guard_key,
                )
                if start_watcher:
                    ensure_watcher(env=env)
                _best_effort_sync(env)
                base.update(action='queued', queue_id=qid, reason=pane_state)
                return base
            woken = tmux.send_wakeup(win['pane_id'], trigger, env=env)
            transport = 'tmux' if woken else ''
    elif win:
        woken = tmux.send_wakeup(win['pane_id'], trigger, env=env)
        transport = 'tmux' if woken else ''

    if woken:
        _record_wakeup([woken_key], source_seat=source_seat, target_seat=target_seat,
                       chain_ids={woken_key: chain_id}, now=now)
        _best_effort_sync(env)
        base.update(action='woken', transport=transport, hops=hops + 1)
        if injecting:
            base['injected'] = True
        return base

    # LS offline anti-spin protection: when LS is offline/unreachable and there is no fallback tmux
    # window, degrade cleanly to the on-disk inbox/notice instead of spawning an idle watch_queue daemon.
    if use_agentapi and not win:
        err_reason = (agentapi_res or {}).get('reason', '')
        if err_reason in ('no_ls_endpoint', 'no_agentapi', 'ls_offline') or not antigravity_api.ls_reachable(env=env, prefer_cache=False):
            base.update(action='ls-offline', reason=err_reason or 'ls_offline')
            return base

    qid = enqueue(
        target_seat, notice_id, trigger, session_id=sid, reason='send_failed',
        wait_for_answer=inject_running,
        direction=direction, item_id=item_id, source_seat=source_seat,
        chain_id=chain_id, guard_key=guard_key,
    )
    if start_watcher:
        ensure_watcher(env=env)
    base.update(action='queued', queue_id=qid)
    return base


def _peer_launch_cwd(seat, reg):
    """Use only target-owned directories, never a path relative to the sender."""
    for path in reg['seats'].get(seat, {}).get('scope') or ():
        if isinstance(path, str) and os.path.isabs(path) and os.path.isdir(path):
            return path
    states = antigravity_api.load_session_states()
    for sid in antigravity_api.seat_session_ids(seat, reg, states):
        state = states.get(sid, {})
        for key in ('project', 'cwd'):
            path = state.get(key)
            if isinstance(path, str) and os.path.isabs(path) and os.path.isdir(path):
                return path
    return ''


def dispatch(seat, text, *, actor=None, trigger='', auto_open=True, cwd=None, harness=None, env=None,
             start_watcher=True, reply_to='', chain_id='', kind='dispatch', now=None, source_seat=None,
             inject_running=False):
    """Write a task to the seat's inbox and wake it if idle.

    Busy seats queue by default. With inject_running, agentapi may deliver the trigger
    during the current turn if no user response is pending.
    """
    if kind == 'closed':
        return {
            'notice_id': '',
            'item_id': '',
            'seat': seat,
            'direction': 'downstream',
            'action': 'blocked-close-receipt',
            'run_state': '',
            'window': '',
            'queue_id': '',
        }
    # Only internal notifications can supply a sender instead of the calling seat.
    if actor is not None:
        reg = seats.registry()
        if not seats.authorize_actor(actor, 'manage_child', seat, reg=reg):
            if cwd is not None or harness is not None:
                raise ValueError('seat authority denied: dispatch launch override')
            if auto_open and not seat.startswith('dir:'):
                cwd = _peer_launch_cwd(seat, reg)
                auto_open = bool(cwd)
        source_seat = actor[0]
    elif source_seat is None:
        source_seat = seats.governance() or 'system'
    else:
        source_seat = str(source_seat)
    mid = govern.tell(seat, text, ref=reply_to, actor=actor, kind='dispatch', sender=source_seat)
    resolved_chain, _, _ = _register_chain(mid, reply_to=reply_to, chain_id=chain_id)
    short_trigger = (trigger or DEFAULT_TRIGGER.format(id=mid)).strip()
    return _attempt_wakeup(
        target_seat=seat,
        item_id='',
        notice_id=mid,
        trigger=short_trigger,
        direction='downstream',
        source_seat=source_seat,
        chain_id=resolved_chain,
        text=text,
        auto_open=auto_open,
        cwd=cwd or '',
        harness=harness or '',
        env=env,
        start_watcher=start_watcher,
        now=now,
        inject_running=inject_running,
    )


def resolve_upstream_seat(item, reg=None):
    """Resolve the legitimate upstream handler seat for a governance inbox item."""
    reg = seats.registry(cache_import=False) if reg is None else reg
    route = govern.handler(item, reg)
    gov = seats.governance_of(reg)
    if route == 'review':
        return seats.reviewer(reg) or gov
    if route == 'governance':
        return gov
    return seats.lead_of(route, reg) or gov


def has_multi_window_upstream(item_id, *, source_seat='', env=None):
    """Return True if a live multi-window wakeup path exists for the upstream handler of `item_id`.

    Used by default auto-wakeup in `cmd_propose` so headless / non-tmux unit tests never probe host processes:
    - True inside an active tmux session (`tmux.in_tmux(env)`), or
    - True outside tmux only when `AGENT_KIT_NO_TMUX` is unset, `agentapi` is available, and the target
      upstream seat has a reachable per-session LS or a configured, reachable Desktop LS.
    """
    env = os.environ if env is None else env
    if tmux.in_tmux(env):
        return True
    if env.get('AGENT_KIT_NO_TMUX'):
        return False
    item = _inbox_item(item_id)
    if not item or item.get('status') != 'open':
        return False
    reg = seats.registry(cache_import=False)
    target = resolve_upstream_seat(item, reg)
    sender = source_seat or item.get('seat', '')
    if not target or target == sender:
        return False
    if not antigravity_api.resolve_agentapi_cmd(env=env):
        return False
    session_states = antigravity_api.load_session_states()
    desktop = False
    for sid in antigravity_api.seat_session_ids(target, reg, session_states):
        if not antigravity_api.UUID_SID.fullmatch(str(sid)):
            continue
        addr, tok, _ = antigravity_api.session_ls_endpoint(sid, env=env, check_reachable=True)
        if addr and tok:
            return True
        harness = str(session_states.get(sid, {}).get('harness') or '').strip().lower()
        if harness in ('', 'antigravity') and not _is_cli_target(sid, session_states, env=env):
            desktop = True
    if desktop:
        addr, tok = antigravity_api.ls_endpoint(env=env, prefer_cache=True)
        return bool(addr and tok and antigravity_api.ls_reachable(env=env, prefer_cache=True))
    return False


def enqueue_upstream_debounced(item_id, *, source_seat='system:admit', delay_seconds=DEFAULT_DEBOUNCE_SECONDS,
                               reason='admit_debounce', trigger='', guard_key='', env=None,
                               start_watcher=True, now=None):
    """Queue a bounded burst of upstream notifications without attempting synchronous delivery."""
    item = _inbox_item(item_id)
    result = dict(item_id=item_id, seat='', source_seat=source_seat, direction='upstream')
    if not item or item.get('status') != 'open':
        return dict(result, action='already-closed')
    reg = seats.registry(cache_import=False)
    target = resolve_upstream_seat(item, reg)
    result['seat'] = target or ''
    if not target or target == source_seat:
        return dict(result, action='no-window')
    if target == item.get('seat', ''):
        # A directory can contain both the bound governance session and an unadmitted worker.
        bound = reg.get('governance_sessions') if target == reg.get('governance') else None
        if (item.get('kind') not in ('admit', 'admit-review') or not item.get('session')
                or not bound or item['session'] in bound):
            return dict(result, action='no-window')
    woken_key = guard_key or item_id
    if woken_key in (_read_guard().get('woken_items') or {}):
        return dict(result, action='already-woken')
    reply_to = item.get('reply_to', '')
    chain_id, _, _ = _register_chain(item_id, reply_to=reply_to, chain_id='' if reply_to else guard_key)
    now = time.time() if now is None else float(now)
    desired_not_before = now + max(0.0, float(delay_seconds))
    qid, aligned = enqueue(
        target, '', (trigger or DEFAULT_UPSTREAM_TRIGGER.format(id=item_id)).strip(),
        direction='upstream', item_id=item_id, source_seat=source_seat, reason=reason,
        chain_id=chain_id, not_before=desired_not_before, guard_key=woken_key, debounce_now=now,
    )
    if start_watcher:
        started = False
        if has_multi_window_upstream(item_id, source_seat=source_seat, env=env):
            started = bool(ensure_watcher(env=env))
        if not started and item.get('kind') in govern.BLOCKING:
            with store.update_json(store.state(QUEUE_FILE), within=store.state()) as d:
                for entry in d.get('items') or []:
                    if entry.get('id') == qid and entry.get('status') == 'queued':
                        _push_blocking_once(entry)
                        break
    return dict(result, action='queued', queue_id=qid, not_before=aligned)


def wake_upstream(item_id, *, source_seat='', reply_to='', chain_id='', trigger='',
                  auto_open=False, cwd='', harness='', env=None, start_watcher=True, now=None,
                  guard_key=''):
    """State-aware upstream wakeup for a governance/domain inbox item `I-xxxx`."""
    item = _inbox_item(item_id)
    if not item or item.get('status') != 'open':
        return {
            'notice_id': '',
            'item_id': item_id,
            'seat': '',
            'source_seat': source_seat,
            'direction': 'upstream',
            'action': 'already-closed',
            'run_state': '',
            'window': '',
            'queue_id': '',
        }
    reg = seats.registry(cache_import=False)
    target = resolve_upstream_seat(item, reg)
    sender = source_seat or item.get('seat', '')
    if not target or target == sender:
        return {
            'notice_id': '',
            'item_id': item_id,
            'seat': target or '',
            'source_seat': sender,
            'direction': 'upstream',
            'action': 'no-window',
            'run_state': '',
            'window': '',
            'queue_id': '',
        }
    link = reply_to or item.get('reply_to', '')
    resolved_chain, _, _ = _register_chain(item_id, reply_to=link, chain_id=chain_id)
    short_trigger = (trigger or DEFAULT_UPSTREAM_TRIGGER.format(id=item_id)).strip()
    return _attempt_wakeup(
        target_seat=target,
        item_id=item_id,
        notice_id='',
        trigger=short_trigger,
        direction='upstream',
        source_seat=sender,
        chain_id=resolved_chain,
        text='',
        auto_open=auto_open,
        cwd=cwd,
        harness=harness,
        env=env,
        start_watcher=start_watcher,
        now=now,
        guard_key=guard_key,
    )


def _format_merged_trigger(group):
    if len(group) == 1:
        return group[0].get('trigger') or DEFAULT_TRIGGER.format(id=_item_key(group[0]))
    notices = [x['notice_id'] for x in group if x.get('notice_id')]
    inboxes = [x['item_id'] for x in group if x.get('item_id')]
    if notices and inboxes:
        return f"请查收收件箱任务 {', '.join(notices)} 与治理收件 {', '.join(inboxes)} 并处理"
    if inboxes:
        return f"请查收治理收件箱 {', '.join(inboxes)} 并处理"
    return f"请查收收件箱任务 {', '.join(notices)} 并按要求执行"


def schedule_self_todo(seat, *, session_id='', env=None, start_watcher=True, now=None, today=None):
    """Schedule an idle self-relay wakeup for the highest-priority eligible local todo of `seat`."""
    env = os.environ if env is None else env
    now = time.time() if now is None else float(now)
    idle_s = self_todo_idle_seconds()
    if idle_s <= 0 or not config.feature('todo'):
        return {'seat': seat or '', 'action': 'disabled'}
    if not seat or self_todo_excluded(seat):
        return {'seat': seat or '', 'action': 'excluded'}
    # External queued wakeup takes strict precedence over self_todo.
    if any(q.get('direction') != 'self_todo' for q in queued_for(seat)):
        cancel_self_todo(seat, reason='yielded_to_external', reset_streak=False)
        return {'seat': seat, 'action': 'yielded'}
    sguard = _read_self_todo_guard()
    if int((sguard.get('consecutive') or {}).get(seat) or 0) >= self_todo_max_consecutive():
        return {'seat': seat, 'action': 'max-consecutive'}
    reg = seats.registry(cache_import=False)
    session_states = antigravity_api.load_session_states()
    sids = antigravity_api.seat_session_ids(seat, reg, session_states)
    sid = session_id if (session_id and antigravity_api.UUID_SID.fullmatch(str(session_id))) else (sids[0] if sids else '')
    if not _can_use_agentapi(sid, session_states, env=env, prefer_cache=True):
        return {'seat': seat, 'action': 'no-agentapi'}
    day = today or store.today()
    triggered = sguard.get('triggered') or {}
    chosen = None
    chosen_key = ''
    for it in todo.eligible_self_todos(seat, today=day):
        gkey = self_todo_guard_key(seat, it['title'], today=day)
        if gkey not in triggered:
            chosen = it
            chosen_key = gkey
            break
    if not chosen:
        cancel_self_todo(seat, reason='no_eligible_todo', reset_streak=False)
        return {'seat': seat, 'action': 'no-eligible-todo'}
    trigger = format_self_todo_trigger(chosen['title'])
    th = todo.self_todo_title_hash(chosen['title'])
    not_before = now + idle_s
    qid = enqueue(
        seat, '', trigger, session_id=sid, reason='self_todo_idle', direction='self_todo',
        item_id='', source_seat='self', chain_id=chosen_key, not_before=not_before,
        guard_key=chosen_key, todo_title=chosen['title'], todo_hash=th,
    )
    if start_watcher:
        ensure_watcher(env=env)
    return {'seat': seat, 'action': 'queued', 'queue_id': qid, 'guard_key': chosen_key,
            'title': chosen['title'], 'not_before': not_before}


def _live_bg_tasks_for_seats(target_seats, reg, session_states, *, env=None, live_convs=None):
    """Check attributed live bg_tasks for `target_seats` using CID-aware attribution."""
    if not target_seats or not tmux.in_tmux(env):
        return {}
    try:
        _, bg_meta = tmux.map_seats_to_windows(reg, session_states=session_states, env=env, include_bg_meta=True)
    except Exception:
        return {}
    if not bg_meta:
        return {}
    seat_sids_map = {}
    sid_to_seat = {}
    for seat_id in sorted(reg.get('seats') or {}):
        sids = antigravity_api.seat_session_ids(seat_id, reg, session_states)
        seat_sids_map[seat_id] = sids
        for sid in sids:
            sl = str(sid).lower()
            if sl and sl not in sid_to_seat:
                sid_to_seat[sl] = seat_id
    live_convs = live_convs or {}
    host_running = {
        seat_id: any((live_convs.get(sid) or {}).get('runState') == 'RUN_STATE_RUNNING' for sid in sids)
        for seat_id, sids in seat_sids_map.items()
    }
    return antigravity_api.attribute_bg_tasks(
        bg_meta, sid_to_seat, host_running_by_seat=host_running, seat_sids=seat_sids_map,
    )


def _applicant_window(win, excluded_sids, session_states, env):
    sid = win.get('session_id') or win.get('sid')
    if sid:
        return sid in excluded_sids
    fallback_dirs = set()
    for applicant in excluded_sids:
        state = session_states.get(applicant) or {}
        if state.get('tmux_pane') and win.get('pane_id'):
            if state['tmux_pane'] == win['pane_id']:
                return True
        elif state.get('tmux_window_id') and win.get('window_id'):
            if state['tmux_window_id'] == win['window_id']:
                return True
        elif state.get('cwd'):
            fallback_dirs.add(state['cwd'])
    # A mapped tmux window can omit both the session tag and the pane's cwd.
    if win.get('cwd') or not win.get('pane_id'):
        return win.get('cwd') in fallback_dirs
    for pane in tmux.list_panes(env=env):
        if pane.get('pane_id') == win['pane_id']:
            if pane.get('tag_session'):
                return pane['tag_session'] in excluded_sids
            return pane.get('cwd') in fallback_dirs
    return False


def _degrade_if_capped(it, guard, limit, events):
    key = _item_key(it)
    chain_id = it.get('chain_id') or (guard.get('item_chains') or {}).get(key) or key
    if _chain_hops(guard, chain_id) < limit:
        return False
    it.update(status='degraded', closed=store.now(), note=f'max_hops({limit}) exceeded')
    _log_guard_warning(
        it.get('source_seat') or it['seat'],
        f'max_hops ({limit}) reached on chain {chain_id} for {key}; degraded queued wakeup to passive',
    )
    direction = it.get('direction') or ('upstream' if it.get('item_id') else 'downstream')
    events.append({'seat': it['seat'], 'notice_id': it.get('notice_id', ''), 'item_id': it.get('item_id', ''),
                   'direction': direction, 'chain_id': chain_id, 'action': 'degraded-max-hops'})
    return True


def drain_queue(*, seat=None, env=None, now=None):
    """Attempt to wake any queued seats that have become idle and passed cooldown; cancel handled items."""
    env = os.environ if env is None else env
    now = time.time() if now is None else float(now)
    path = store.state(QUEUE_FILE)
    if not path.exists():
        return []
    reg = seats.registry(cache_import=False)
    if seat:
        seat = seats.canonical_seat(seat, reg)
    session_states = antigravity_api.load_session_states()
    limit = max_hops()
    self_limit = self_todo_max_consecutive()
    self_idle_enabled = self_todo_idle_seconds() > 0 and config.feature('todo')
    events = []
    with store.update_json(path, within=store.state()) as d:
        guard = _read_guard()
        self_guard = _read_self_todo_guard()
        items = [it for it in d.get('items') or [] if isinstance(it, dict) and it.get('status') == 'queued']
        _canonicalize_queued(items, reg)
        external_queued_seats = {
            it.get('seat', '') for it in items if it.get('direction') != 'self_todo'
        }
        by_seat = {}
        applicants = {}
        self_by_seat = {}
        for it in items:
            target = it.get('seat', '')
            if seat and target != seat:
                continue
            key = _item_key(it)
            woken_key = it.get('guard_key') or key
            direction = it.get('direction') or ('upstream' if it.get('item_id') else 'downstream')
            if direction == 'self_todo':
                # Never mix self_todo with external wakeups: yield & cancel immediately.
                if target in external_queued_seats:
                    it['status'] = 'cancelled'
                    it['closed'] = store.now()
                    it['note'] = 'yielded to external wakeup'
                    events.append({'seat': target, 'direction': 'self_todo', 'guard_key': woken_key,
                                   'action': 'cancelled-yielded'})
                    continue
                if not self_idle_enabled or self_todo_excluded(target):
                    it['status'] = 'cancelled'
                    it['closed'] = store.now()
                    it['note'] = 'self_todo disabled'
                    events.append({'seat': target, 'direction': 'self_todo', 'guard_key': woken_key,
                                   'action': 'cancelled-disabled'})
                    continue
                if woken_key and woken_key in (self_guard.get('triggered') or {}):
                    it['status'] = 'already-woken'
                    it['closed'] = store.now()
                    it['note'] = 'already triggered today'
                    events.append({'seat': target, 'direction': 'self_todo', 'guard_key': woken_key,
                                   'action': 'already-woken'})
                    continue
                if int((self_guard.get('consecutive') or {}).get(target) or 0) >= self_limit:
                    it['status'] = 'degraded'
                    it['closed'] = store.now()
                    it['note'] = f'max consecutive self_todo ({self_limit}) reached'
                    events.append({'seat': target, 'direction': 'self_todo', 'guard_key': woken_key,
                                   'action': 'degraded-max-consecutive'})
                    continue
                not_before = float(it.get('not_before') or 0.0)
                if not_before > now and it.get('reason') != 'active_quiet_wait':
                    continue
                # Re-verify live todo.parse() right before sending; cancel as stale if removed/changed.
                eligible_now = todo.eligible_self_todos(target)
                want_hash = it.get('todo_hash') or (todo.self_todo_title_hash(it.get('todo_title', '')) if it.get('todo_title') else '')
                still_valid = any(todo.self_todo_title_hash(x['title']) == want_hash for x in eligible_now) if want_hash else bool(eligible_now)
                if not still_valid:
                    it['status'] = 'stale'
                    it['closed'] = store.now()
                    it['note'] = 'todo removed or no longer eligible'
                    events.append({'seat': target, 'direction': 'self_todo', 'guard_key': woken_key,
                                   'action': 'stale'})
                    continue
                self_by_seat[target] = it
                continue
            if woken_key and woken_key in (guard.get('woken_items') or {}):
                it['status'] = 'already-woken'
                it['closed'] = store.now()
                it['note'] = 'already woken once'
                events.append({'seat': target, 'notice_id': it.get('notice_id', ''), 'item_id': it.get('item_id', ''),
                               'direction': direction, 'action': 'already-woken'})
                continue
            if direction == 'upstream' and it.get('item_id'):
                item = _inbox_item(it['item_id'])
                if not item or item.get('status') != 'open':
                    it['status'] = 'closed'
                    it['closed'] = store.now()
                    it['note'] = 'already closed'
                    events.append({'seat': target, 'notice_id': '', 'item_id': it['item_id'],
                                   'direction': direction, 'action': 'already-closed'})
                    continue
                if (item.get('kind') in ('admit', 'admit-review') and item.get('seat') == target
                        and item.get('session')):
                    applicants[it['item_id']] = item['session']
            elif it.get('notice_id'):
                pending = _notice_still_pending(target, it['notice_id'], reg)
                if not pending:
                    expired = pending is None
                    it['status'] = 'stale' if expired else 'delivered'
                    it['closed'] = store.now()
                    it['note'] = 'recipient membership changed' if expired else 'already delivered'
                    events.append({'seat': target, 'notice_id': it['notice_id'], 'item_id': '',
                                   'direction': direction, 'action': 'expired' if expired else 'already-delivered'})
                    continue
            if _degrade_if_capped(it, guard, limit, events):
                continue
            not_before = float(it.get('not_before') or 0.0)
            if not_before > now and it.get('reason') != 'active_quiet_wait':
                continue
            rem, until = _cooldown_remaining(guard, it.get('source_seat', ''), target, now, reg)
            if rem > 0:
                it['reason'] = 'cooldown'
                it['not_before'] = until
                continue
            by_seat.setdefault(target, []).append(it)

        reason_changed = False
        in_tm = bool(by_seat or self_by_seat) and tmux.in_tmux(env)
        for target, group in by_seat.items():
            # An earlier target in this drain may have spent the last hop on a shared chain.
            group = [it for it in group if not _degrade_if_capped(it, guard, limit, events)]
            if not group:
                continue
            excluded_sids = {applicants[x['item_id']] for x in group if x.get('item_id') in applicants}
            win = tmux.find_seat_window(target, reg, session_states=session_states, env=env) if in_tm else None
            if win and excluded_sids and _applicant_window(win, excluded_sids, session_states, env):
                win = None
            sid, run_state, busy, waiting_user, conv = _seat_run_state_detail(
                target, reg, session_states=session_states, env=env, win=win,
            )
            if not sid and seats.isolated_dir_sessions(target):
                win = None
            require_session_ls = bool(win and _is_cli_target(sid, session_states, win=win, env=env))
            use_agentapi = _can_use_agentapi(
                sid, session_states, env=env, prefer_cache=True, win=win, require_session_ls=require_session_ls,
            )
            if sid in excluded_sids:
                sid, use_agentapi, win = '', False, None
            if not use_agentapi and (not win or not win.get('pane_id')):
                for x in group:
                    _push_blocking_once(x)
                continue
            if (waiting_user and win
                    and ((session_states or {}).get(sid) or {}).get('question_in_flight')):
                waits = [float(x['waiting_user_since']) for x in group if x.get('waiting_user_since')]
                oldest_wait = min(waits) if waits else now
                last_probe = max(float(x.get('pane_probe_at') or 0.0) for x in group)
                can_probe = (now - oldest_wait >= QUESTION_STALE_PROBE_SECONDS) and (now - last_probe >= QUESTION_STALE_PROBE_SECONDS)
                healed, probed = _maybe_heal_question_in_flight(
                    sid, session_states, env=env, win=win, run_state=run_state,
                    blocked_seconds=now - oldest_wait, allow_pane_probe=can_probe,
                )
                if probed:
                    for x in group:
                        x['pane_probe_at'] = now
                if healed:
                    busy = False
                    waiting_user = False
            if busy or waiting_user:
                question_pending = bool(((session_states or {}).get(sid) or {}).get('question_in_flight'))
                for x in group:
                    waiting = waiting_user or (x.get('wait_for_answer') and question_pending)
                    new_reason = 'waiting_user' if waiting else 'busy'
                    if new_reason == 'waiting_user' and not x.get('waiting_user_since'):
                        x['waiting_user_since'] = now
                    if x.get('reason') != new_reason:
                        x['reason'] = new_reason
                        reason_changed = True
                continue
            if win:
                quiet_reason, quiet_until = _check_active_window_guard(
                    sid, win, session_states, conv=conv, env=env, now=now
                )
                if quiet_reason == 'waiting_user' and ((session_states or {}).get(sid) or {}).get('question_in_flight'):
                    waits = [float(x['waiting_user_since']) for x in group if x.get('waiting_user_since')]
                    oldest_wait = min(waits) if waits else now
                    last_probe = max(float(x.get('pane_probe_at') or 0.0) for x in group)
                    can_probe = (now - oldest_wait >= QUESTION_STALE_PROBE_SECONDS) and (now - last_probe >= QUESTION_STALE_PROBE_SECONDS)
                    healed, probed = _maybe_heal_question_in_flight(
                        sid, session_states, env=env, win=win, run_state=run_state,
                        blocked_seconds=now - oldest_wait, allow_pane_probe=can_probe,
                    )
                    if probed:
                        for x in group:
                            x['pane_probe_at'] = now
                    if healed:
                        quiet_reason, quiet_until = _check_active_window_guard(
                            sid, win, session_states, conv=conv, env=env, now=now
                        )
                if quiet_reason:
                    for x in group:
                        if quiet_reason == 'waiting_user' and not x.get('waiting_user_since'):
                            x['waiting_user_since'] = now
                        if x.get('reason') != quiet_reason:
                            x['reason'] = quiet_reason
                            reason_changed = True
                        if quiet_until and float(x.get('not_before') or 0.0) != quiet_until:
                            x['not_before'] = quiet_until
                    continue
            # An immediate watcher retry must respect pending questions even on unfocused seats.
            if ((session_states or {}).get(sid) or {}).get('question_in_flight'):
                group = [x for x in group if not x.get('wait_for_answer')]
                if not group:
                    continue
            trigger = _format_merged_trigger(group)
            ok = False
            sent = None
            if use_agentapi:
                pane_id = win.get('pane_id', '') if isinstance(win, dict) else ''
                pane_pid = win.get('pane_pid', '') if isinstance(win, dict) else ''
                wakeup_nonce = record_external_wakeup(sid, trigger, ref=_item_key(group[0]), now=now)
                sent = antigravity_api.send_agentapi_message(
                    sid, trigger, title=_wakeup_title(group=group), env=env, prefer_cache=True,
                    require_session_ls=require_session_ls, pane_id=pane_id, pane_pid=pane_pid,
                )
                if sent.get('ok'):
                    ok = True
                else:
                    clear_external_wakeup(sid, wakeup_nonce)
                if not ok and win and win.get('pane_id'):
                    pane_state = tmux.check_pane_input(win['pane_id'], env=env)
                    if pane_state != 'ready':
                        for x in group:
                            if x.get('reason') != pane_state:
                                x['reason'] = pane_state
                                reason_changed = True
                        continue
                    ok = tmux.send_wakeup(win['pane_id'], trigger, env=env)
            elif win and win.get('pane_id'):
                pane_state = tmux.check_pane_input(win['pane_id'], env=env)
                if pane_state != 'ready':
                    for x in group:
                        if x.get('reason') != pane_state:
                            x['reason'] = pane_state
                            reason_changed = True
                    continue
                ok = tmux.send_wakeup(win['pane_id'], trigger, env=env)
            if not ok and use_agentapi and not win:
                err_reason = (sent or {}).get('reason', '')
                if err_reason in ('no_ls_endpoint', 'no_agentapi', 'ls_offline') or not antigravity_api.ls_reachable(env=env, prefer_cache=True):
                    for x in group:
                        x['attempts'] = int(x.get('attempts') or 0) + 1
                        x['status'] = 'degraded'
                        x['reason'] = 'ls_offline'
                        x['closed'] = store.now()
                        x['note'] = 'ls offline without tmux fallback'
                    events.append({
                        'seat': target,
                        'notice_id': ', '.join(x['notice_id'] for x in group if x.get('notice_id')),
                        'item_id': ', '.join(x['item_id'] for x in group if x.get('item_id')),
                        'action': 'ls-offline',
                        'reason': 'ls_offline',
                    })
                    continue
            woken_keys = []
            chain_map = {}
            sources = {}
            for x in group:
                x['attempts'] = int(x.get('attempts') or 0) + 1
                if ok:
                    x['status'] = 'woken'
                    x['closed'] = store.now()
                    k = x.get('guard_key') or _item_key(x)
                    if k:
                        woken_keys.append(k)
                        key = _item_key(x)
                        chain_map[k] = x.get('chain_id') or guard['item_chains'].get(key) or key or k
                        sources[k] = x.get('source_seat', '')
            if ok:
                _record_wakeup(
                    woken_keys,
                    item_sources=sources,
                    target_seat=target,
                    chain_ids=chain_map,
                    now=now,
                )
                guard = _read_guard()
                ids = ', '.join(woken_keys)
                events.append({
                    'seat': target,
                    'notice_id': ', '.join(x['notice_id'] for x in group if x.get('notice_id')),
                    'item_id': ', '.join(x['item_id'] for x in group if x.get('item_id')),
                    'ids': ids,
                    'action': 'woken',
                    'run_state': run_state,
                })
        # Drain self_todo separately (NEVER mixed with external messages, NEVER falls back to tmux send_wakeup).
        if self_by_seat:
            live_convs_cache = {}
            self_details = {}
            self_wins = {}
            for target in self_by_seat:
                win = tmux.find_seat_window(target, reg, session_states=session_states, env=env) if in_tm else None
                self_wins[target] = win
                sid, run_state, busy, waiting_user, conv = _seat_run_state_detail(
                    target, reg, session_states=session_states, env=env, win=win,
                )
                self_details[target] = (sid, run_state, busy, waiting_user, conv)
                if sid and isinstance(conv, dict):
                    live_convs_cache[sid] = conv
            bg_by_seat = _live_bg_tasks_for_seats(
                list(self_by_seat), reg, session_states, env=env, live_convs=live_convs_cache,
            )
            for target, it in self_by_seat.items():
                sid, run_state, busy, waiting_user, conv = self_details[target]
                win = self_wins.get(target)
                pane_id = win.get('pane_id', '') if isinstance(win, dict) else ''
                pane_pid = win.get('pane_pid', '') if isinstance(win, dict) else ''
                require_session_ls = bool(win and _is_cli_target(sid, session_states, win=win, env=env))
                use_agentapi = _can_use_agentapi(
                    sid, session_states, env=env, prefer_cache=True, win=win, require_session_ls=require_session_ls,
                )
                if not use_agentapi or not antigravity_api.ls_reachable(
                    env=env, prefer_cache=True, session_id=sid, pane_id=pane_id, pane_pid=pane_pid,
                    require_session_ls=require_session_ls,
                ):
                    it['attempts'] = int(it.get('attempts') or 0) + 1
                    it['status'] = 'degraded'
                    it['reason'] = 'no_session_ls' if (require_session_ls and not use_agentapi) else 'ls_offline'
                    it['closed'] = store.now()
                    it['note'] = 'agentapi/ls unavailable for self_todo (no tmux fallback)'
                    events.append({'seat': target, 'direction': 'self_todo',
                                   'guard_key': it.get('guard_key', ''), 'action': 'degraded-ls-offline'})
                    continue
                st = (session_states or {}).get(sid) or {}
                if st.get('question_in_flight'):
                    wait_since = float(it['waiting_user_since']) if it.get('waiting_user_since') else now
                    last_probe = float(it.get('pane_probe_at') or 0.0)
                    can_probe = (now - wait_since >= QUESTION_STALE_PROBE_SECONDS) and (now - last_probe >= QUESTION_STALE_PROBE_SECONDS)
                    healed, probed = _maybe_heal_question_in_flight(
                        sid, session_states, env=env, win=win, run_state=run_state,
                        blocked_seconds=now - wait_since, allow_pane_probe=can_probe,
                    )
                    if probed:
                        it['pane_probe_at'] = now
                    if healed and waiting_user:
                        busy = False
                        waiting_user = False
                if busy or waiting_user or st.get('question_in_flight') or st.get('background_wait'):
                    new_reason = (
                        'waiting_user' if (waiting_user or st.get('question_in_flight'))
                        else ('background_wait' if st.get('background_wait') else 'busy')
                    )
                    if new_reason == 'waiting_user' and not it.get('waiting_user_since'):
                        it['waiting_user_since'] = now
                    if it.get('reason') != new_reason:
                        it['reason'] = new_reason
                        reason_changed = True
                    continue
                if bg_by_seat.get(target):
                    if it.get('reason') != 'bg_tasks':
                        it['reason'] = 'bg_tasks'
                        reason_changed = True
                    continue
                if win:
                    quiet_reason, quiet_until = _check_active_window_guard(
                        sid, win, session_states, conv=conv, env=env, now=now,
                    )
                    if quiet_reason:
                        if it.get('reason') != quiet_reason:
                            it['reason'] = quiet_reason
                            reason_changed = True
                        if quiet_until and float(it.get('not_before') or 0.0) != quiet_until:
                            it['not_before'] = quiet_until
                        continue
                gkey = it.get('guard_key', '')
                wakeup_nonce = record_external_wakeup(sid, it['trigger'], ref=gkey, kind='self_todo', now=now)
                sent = antigravity_api.send_agentapi_message(
                    sid, it['trigger'], title=_wakeup_title('self_todo'), env=env, prefer_cache=True,
                    require_session_ls=require_session_ls, pane_id=pane_id, pane_pid=pane_pid,
                )
                it['attempts'] = int(it.get('attempts') or 0) + 1
                if sent.get('ok'):
                    it['status'] = 'woken'
                    it['closed'] = store.now()
                    _record_self_todo_wakeup(target, gkey, it.get('todo_title', ''), now=now)
                    self_guard = _read_self_todo_guard()
                    events.append({
                        'seat': target,
                        'direction': 'self_todo',
                        'guard_key': gkey,
                        'action': 'woken',
                        'transport': 'agentapi',
                        'run_state': run_state,
                    })
                else:
                    clear_external_wakeup(sid, wakeup_nonce)
                    # Strict no-tmux-fallback for self_todo: mark degraded and stop.
                    it['status'] = 'degraded'
                    it['reason'] = sent.get('reason') or 'agentapi_failed'
                    it['closed'] = store.now()
                    it['note'] = 'agentapi failed for self_todo (no tmux fallback)'
                    events.append({
                        'seat': target,
                        'direction': 'self_todo',
                        'guard_key': it.get('guard_key', ''),
                        'action': 'degraded-agentapi-failed',
                        'reason': it['reason'],
                    })
    if reason_changed or any(e['action'] != 'expired' for e in events):
        _best_effort_sync(env)
    return events


def ensure_watcher(*, env=None):
    """Spawn a single detached background queue watcher if not already running."""
    env = os.environ if env is None else env
    if not tmux.in_tmux(env) and not antigravity_api.resolve_agentapi_cmd(env=env):
        return False
    lock_path = store.state(WATCHER_LOCK)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fh = lock_path.open('a+')
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return True  # already running
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()
    except OSError:
        return False
    from . import cli
    child_env = dict(env)
    child_env['AGENT_KIT_DISPATCH_WATCHER'] = '1'
    for key in (*cli.SESSION_ENV, 'AGENT_KIT_SEAT'):
        child_env.pop(key, None)
    watcher = ('import sys\nsys.path.insert(0, sys.argv[1])\n'
               'from agentkit import dispatch\nsys.exit(dispatch.watch_queue())')
    try:
        subprocess.Popen(
            [sys.executable, '-I', '-c', watcher, str(store.REPO)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )
        return True
    except OSError:
        return False


def watch_queue(*, poll_interval=3.0, max_seconds=3600, env=None):
    """Single-instance polling loop that drains queued dispatches when busy seats go idle."""
    env = os.environ if env is None else env
    lock_path = store.state(WATCHER_LOCK)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+') as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        deadline = time.time() + max_seconds
        try:
            while time.time() < deadline:
                queued = queue_items('queued')
                if not queued:
                    break
                drain_queue(env=env)
                queued = queue_items('queued')
                if not queued:
                    break
                now = time.time()
                future = [float(x.get('not_before') or 0.0) - now for x in queued if float(x.get('not_before') or 0.0) > now]
                sleep_s = min(poll_interval, max(0.5, min(future))) if future else poll_interval
                time.sleep(sleep_s)
        finally:
            _best_effort_sync(env)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return 0


def on_turn_finished(seat, *, session_id='', allow_self_todo=False, env=None, start_watcher=True, now=None):
    """Hook callback after a turn stops: trigger queued wakeup watcher, schedule idle self-todo relay, and sync tmux badges."""
    env = os.environ if env is None else env
    in_tm = tmux.in_tmux(env)
    has_external = bool(seat and any(q.get('direction') != 'self_todo' for q in queued_for(seat)))
    if seat and queued_for(seat):
        if start_watcher and (in_tm or antigravity_api.resolve_agentapi_cmd(env=env)):
            ensure_watcher(env=env)
    if seat and allow_self_todo and not has_external:
        schedule_self_todo(seat, session_id=session_id, env=env, start_watcher=start_watcher, now=now)
    if in_tm:
        _best_effort_sync(env)


def _best_effort_sync(env=None):
    try:
        if tmux.in_tmux(env):
            snap = antigravity_api.collect_org_snapshot(env=env, include_tmux=True)
            tmux.sync_status_badges(snap, env=env)
    except Exception:
        pass
