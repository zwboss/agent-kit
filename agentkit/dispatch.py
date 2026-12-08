"""Two-tier cross-seat dispatch with state-aware wakeup and non-interrupting queue drain."""
import fcntl
import os
import subprocess
import time

from . import antigravity_api, govern, seats, store, tmux

QUEUE_FILE = 'dispatch-queue.json'
WATCHER_LOCK = 'dispatch-watcher.lock'
DEFAULT_TRIGGER = '请查收收件箱任务 {id} 并按要求执行'


def _read_queue():
    data = store.read_json(store.state(QUEUE_FILE), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault('next', 1)
    data.setdefault('items', [])
    return data


def queue_items(status='queued'):
    items = _read_queue().get('items') or []
    if status is None:
        return [dict(it) for it in items if isinstance(it, dict)]
    return [dict(it) for it in items if isinstance(it, dict) and it.get('status') == status]


def queued_for(seat):
    return [it for it in queue_items('queued') if it.get('seat') == seat]


def _notice_still_pending(seat, notice_id):
    p = govern.seatbox(seat)
    if not p.exists():
        return False
    data = store.read_json(p, {})
    for it in data.get('items') or []:
        if isinstance(it, dict) and it.get('id') == notice_id and not it.get('delivered'):
            return True
    return False


def enqueue(seat, notice_id, trigger, *, session_id='', reason='busy'):
    path = store.state(QUEUE_FILE)
    with store.update_json(path, within=store.state()) as d:
        d.setdefault('next', 1)
        d.setdefault('items', [])
        qid = f"Q-{d['next']:04d}"
        d['next'] += 1
        d['items'].append({
            'id': qid,
            'seat': seat,
            'session': session_id,
            'notice_id': notice_id,
            'trigger': trigger,
            'reason': reason,
            'status': 'queued',
            'attempts': 0,
            'created': store.now(),
            'created_unix': time.time(),
        })
        # Prune old completed entries (> 100).
        done = [it for it in d['items'] if it.get('status') != 'queued']
        queued = [it for it in d['items'] if it.get('status') == 'queued']
        d['items'] = done[-50:] + queued
    return qid


def _seat_run_state(seat, reg, *, session_states=None, env=None):
    """Determine (session_id, run_state, busy_bool, waiting_user_bool)."""
    session_states = antigravity_api.load_session_states() if session_states is None else session_states
    sids = antigravity_api.seat_session_ids(seat, reg, session_states)
    sid = sids[0] if sids else ''
    conv = antigravity_api.get_conversation(sid, env=env) if sid else None
    if conv:
        rs = conv.get('runState') or ''
        upper = rs.upper()
        if 'WAITING' in upper:
            return sid, rs, True, True
        if rs == 'RUN_STATE_RUNNING':
            return sid, rs, True, False
        if rs == 'RUN_STATE_IDLE':
            return sid, rs, False, False
    # Fallback when LS is unreachable: check local session journal / transcript state.
    live = antigravity_api.seat_live_state(seat, reg, live_convs={}, session_states=session_states)
    if live['status'] == 'running':
        return sid, live['run_state'], True, False
    if live['status'] == 'confirm':
        return sid, live['run_state'], True, True
    return sid, (conv or {}).get('runState') or 'RUN_STATE_IDLE', False, False


def dispatch(seat, text, *, actor=None, trigger='', auto_open=True, cwd='', harness='', env=None, start_watcher=True):
    """Write a dispatched task to `seat`'s inbox and wake it immediately if idle, or queue if busy."""
    env = os.environ if env is None else env
    reg = seats.registry()
    mid = govern.tell(seat, text, actor=actor, kind='dispatch')
    short_trigger = (trigger or DEFAULT_TRIGGER.format(id=mid)).strip()
    session_states = antigravity_api.load_session_states()
    sid, run_state, busy, waiting_user = _seat_run_state(seat, reg, session_states=session_states, env=env)

    if not tmux.in_tmux(env):
        return {
            'notice_id': mid,
            'seat': seat,
            'action': 'no-window',
            'run_state': run_state,
            'window': '',
            'queue_id': '',
        }

    win = tmux.find_seat_window(seat, reg, session_states=session_states, env=env)
    if not win:
        if auto_open and sid:
            # Launch new tmux window with a concise initial prompt referencing the inbox task.
            init_prompt = short_trigger if len(text) > 280 else f'{short_trigger}：{text}'
            opened = tmux.open_seat_window(
                seat, reg, session_id=sid, cwd=cwd, harness=harness, prompt=init_prompt, focus=False, env=env
            )
            if opened.get('ok'):
                _best_effort_sync(env)
                return {
                    'notice_id': mid,
                    'seat': seat,
                    'action': 'launched',
                    'run_state': run_state,
                    'window': opened.get('window_name', ''),
                    'queue_id': '',
                }
        return {
            'notice_id': mid,
            'seat': seat,
            'action': 'no-window',
            'run_state': run_state,
            'window': '',
            'queue_id': '',
        }

    if busy or waiting_user:
        qid = enqueue(seat, mid, short_trigger, session_id=sid, reason='waiting_user' if waiting_user else 'busy')
        if start_watcher:
            ensure_watcher(env=env)
        _best_effort_sync(env)
        return {
            'notice_id': mid,
            'seat': seat,
            'action': 'queued',
            'run_state': run_state,
            'window': win['window_name'],
            'queue_id': qid,
        }

    woken = tmux.send_wakeup(win['pane_id'], short_trigger, env=env)
    if woken:
        _best_effort_sync(env)
        return {
            'notice_id': mid,
            'seat': seat,
            'action': 'woken',
            'run_state': run_state,
            'window': win['window_name'],
            'queue_id': '',
        }
    qid = enqueue(seat, mid, short_trigger, session_id=sid, reason='send_failed')
    if start_watcher:
        ensure_watcher(env=env)
    return {
        'notice_id': mid,
        'seat': seat,
        'action': 'queued',
        'run_state': run_state,
        'window': win['window_name'],
        'queue_id': qid,
    }


def drain_queue(*, seat=None, env=None):
    """Attempt to wake any queued seats that have become idle; cancel items already delivered."""
    env = os.environ if env is None else env
    path = store.state(QUEUE_FILE)
    if not path.exists():
        return []
    reg = seats.registry(cache_import=False)
    session_states = antigravity_api.load_session_states()
    events = []
    with store.update_json(path, within=store.state()) as d:
        items = d.get('items') or []
        by_seat = {}
        for it in items:
            if not isinstance(it, dict) or it.get('status') != 'queued':
                continue
            target = it.get('seat', '')
            if seat and target != seat:
                continue
            if it.get('notice_id') and not _notice_still_pending(target, it['notice_id']):
                it['status'] = 'delivered'
                it['closed'] = store.now()
                it['note'] = 'already delivered'
                events.append({'seat': target, 'notice_id': it.get('notice_id'), 'action': 'already-delivered'})
                continue
            by_seat.setdefault(target, []).append(it)

        for target, group in by_seat.items():
            if not tmux.in_tmux(env):
                continue
            win = tmux.find_seat_window(target, reg, session_states=session_states, env=env)
            if not win or not win.get('pane_id'):
                continue
            _, run_state, busy, waiting_user = _seat_run_state(target, reg, session_states=session_states, env=env)
            if busy or waiting_user:
                continue
            ids = ', '.join(x['notice_id'] for x in group if x.get('notice_id'))
            trigger = group[-1].get('trigger') if len(group) == 1 else f'请查收收件箱任务 {ids} 并按要求执行'
            ok = tmux.send_wakeup(win['pane_id'], trigger, env=env)
            for x in group:
                x['attempts'] = int(x.get('attempts') or 0) + 1
                if ok:
                    x['status'] = 'woken'
                    x['closed'] = store.now()
            if ok:
                events.append({'seat': target, 'notice_id': ids, 'action': 'woken', 'run_state': run_state})
    if events:
        _best_effort_sync(env)
    return events


def ensure_watcher(*, env=None):
    """Spawn a single detached background queue watcher if not already running."""
    env = os.environ if env is None else env
    if not tmux.in_tmux(env):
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
    ak = str(store.REPO / 'bin' / 'agent-kit')
    try:
        subprocess.Popen(
            [ak, 'dispatch', '--watch-queue'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=dict(env),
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
                if not queue_items('queued'):
                    break
                drain_queue(env=env)
                if not queue_items('queued'):
                    break
                time.sleep(poll_interval)
        finally:
            _best_effort_sync(env)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return 0


def on_turn_finished(seat, *, env=None):
    """Hook callback after a turn stops: trigger queued wakeup watcher and sync tmux badges."""
    env = os.environ if env is None else env
    if not tmux.in_tmux(env):
        return
    if seat and queued_for(seat):
        ensure_watcher(env=env)
    _best_effort_sync(env)


def _best_effort_sync(env=None):
    try:
        if tmux.in_tmux(env):
            snap = antigravity_api.collect_org_snapshot(env=env, include_tmux=True)
            tmux.sync_status_badges(snap, env=env)
    except Exception:
        pass
