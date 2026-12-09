"""CLI+tmux interactive collaboration graph (Scheme 3A): curses TUI with mouse click, popup/sidebar, and text output."""
import curses
import os
import re
import shlex
from pathlib import Path
import sys
import time
import unicodedata

from . import antigravity_api, dispatch, seats, store, tmux
from .i18n import t

STATUS_ORDER = ('running', 'confirm', 'error', 'done', 'idle', 'paused', 'unbound')

KIND_LABELS = {
    'dispatch': '派单',
    'dispatch-queued': '派单',
    'proposal': '提案',
    'crossseat': '跨窗',
    'daily-review': '巡检',
    'digest': '周报',
    'admit': '准入',
    'admit-review': '准入',
    'notice': '通知',
    'error': '异常',
    'escalate': '升级',
    'confirm': '确认',
    'unapproved': '待批',
    'selfcheck': '自检',
}

FLOW_STATE_BADGES = {
    'pending': '待',
    'running': '▶',
    'queued': '排',
    'done': '✓',
}

FLOW_STATE_LABELS = {
    'pending': '待处理',
    'running': '执行中',
    'queued': '排队',
    'done': '已完成',
}

_FLOW_PREFIX_RE = re.compile(
    r'^(?:\[(?:policy|proposal|rule|norm|memory|skill|crossseat)\]\s*|'
    r'(?:CEO|总控)\s*(?:派单|交办任务|追加交办任务)(?:[（(][^）)]*[）)])?\s*[：:]\s*)',
    re.I,
)


def short_seat_name(seat_id, name_by_id=None):
    """Compact display name for a seat ID, shortening dir:/path/to/repo to repo basename."""
    if not seat_id:
        return '-'
    if name_by_id and seat_id in name_by_id:
        return name_by_id[seat_id]
    if seat_id == 'system':
        return '系统'
    if seat_id == 'governance':
        return '总控'
    if seat_id.startswith('dir:'):
        return Path(seat_id[4:]).name or seat_id[4:]
    if seat_id.startswith('name:'):
        return seat_id[5:]
    return seat_id


def compact_kind_label(kind):
    return KIND_LABELS.get(str(kind or '').lower(), str(kind or '通知')[:4])


def clean_flow_text(text):
    s = ' '.join(str(text or '').splitlines()).strip()
    return _FLOW_PREFIX_RE.sub('', s).strip() or s


def format_flow_line(fl, name_by_id, *, compact=False, max_cols=None):
    """Format a unified collaboration timeline line for compact 34-col sidebar or wide text output."""
    frm = short_seat_name(fl.get('from', ''), name_by_id)
    to = short_seat_name(fl.get('to', ''), name_by_id)
    kind_zh = compact_kind_label(fl.get('kind', ''))
    state = fl.get('state', 'pending')
    body = clean_flow_text(fl.get('text', ''))
    bang = '!' if fl.get('blocking') else ''
    if compact:
        badge = FLOW_STATE_BADGES.get(state, '·')
        line = f"{badge}{bang}[{kind_zh}] {frm}→{to}: {body}"
        return clip_text(line, max_cols) if max_cols else line
    st_label = FLOW_STATE_LABELS.get(state, state)
    fid = fl.get('id', '')
    clipped = clip_text(body, max_cols or 64)
    return f"  - [{st_label}] {fid}{bang} [{kind_zh}] {frm} -> {to}: {clipped}" 


def disp_width(text):
    """Terminal display column width (East Asian Wide/Fullwidth = 2, others = 1)."""
    width = 0
    for ch in str(text or ''):
        if ch in ('\n', '\r', '\t'):
            width += 1
        elif unicodedata.combining(ch):
            continue
        elif unicodedata.east_asian_width(ch) in ('W', 'F'):
            width += 2
        else:
            width += 1
    return width


def clip_text(text, max_cols):
    """Truncate text cleanly to fit within `max_cols` terminal columns."""
    if max_cols <= 0:
        return ''
    s = ' '.join(str(text or '').splitlines())
    if disp_width(s) <= max_cols:
        return s
    if max_cols == 1:
        return '…'
    out = []
    used = 0
    limit = max_cols - 1
    for ch in s:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return ''.join(out) + '…'


def pad_text(text, cols):
    """Clip and right-pad `text` with spaces to exact column width `cols`."""
    clipped = clip_text(text, cols)
    pad = max(0, cols - disp_width(clipped))
    return clipped + (' ' * pad)


def _seat_win_label(row):
    win = row.get('tmux')
    if not win:
        return '(未开窗)'
    star = '*' if win.get('active') else ''
    return f"#{win['window_index']}:{win['window_name']}{star}"


def _seat_extras(row):
    parts = []
    notices = len([n for n in (row.get('notices') or ()) if n.get('kind') == 'dispatch'])
    queued = len(row.get('queued_dispatches') or ())
    bg_tasks = len(row.get('bg_tasks') or ())
    waiting = len(row.get('waiting_todos') or ())
    inbox = len(row.get('inbox_handling') or ())
    if bg_tasks:
        parts.append(f'后台:{bg_tasks}')
    if notices:
        parts.append(f'待办派单:{notices}')
    if queued:
        reasons = [antigravity_api.QUEUE_REASON_LABELS.get(q.get('reason', ''), '')
                   for q in (row.get('queued_dispatches') or ()) if q.get('reason')]
        reason_tag = ','.join(dict.fromkeys(r for r in reasons if r))
        parts.append(f'排队:{queued}({reason_tag})' if reason_tag else f'排队:{queued}')
    if waiting:
        parts.append(f'待确认待办:{waiting}')
    if inbox:
        parts.append(f'收件箱:{inbox}')
    return ('[' + ' '.join(parts) + ']') if parts else ''


def render_text(snapshot):
    """Render the live org collaboration graph as readable plain text (for --once / non-TTY)."""
    lines = []
    ls_text = '在线' if snapshot.get('ls_reachable') else '离线(磁盘态)'
    tmux_text = snapshot.get('tmux_session') or ('-' if not snapshot.get('in_tmux') else 'tmux')
    lines.append(f"agent-kit 协作图  tier={snapshot.get('tier', 0)}  tmux={tmux_text}  LS={ls_text}")
    counts = snapshot.get('counts') or {}
    summary_parts = [
        f"{antigravity_api.STATUS_META[k]['badge']}{antigravity_api.STATUS_META[k]['label']}:{counts.get(k, 0)}"
        for k in STATUS_ORDER
        if counts.get(k, 0) or k in ('running', 'confirm', 'done', 'idle')
    ]
    lines.append('状态概览: ' + '  '.join(summary_parts))
    lines.append('')
    rows = snapshot.get('seats') or []
    if not rows:
        lines.append('(暂无已注册席位)')
    else:
        for row in rows:
            win_str = _seat_win_label(row)
            extras = _seat_extras(row)
            head = f"{row.get('branch', '')}{row.get('badge', '○')} {row.get('name', row['id'])} [{row.get('role_label', '')}]"
            status_col = row.get('status_label', row.get('status', ''))
            summary = clip_text(row.get('summary') or row.get('duty') or '', 48)
            pieces = [pad_text(head, 30), pad_text(status_col, 8), pad_text(win_str, 16)]
            if extras:
                pieces.append(extras)
            if summary:
                pieces.append(summary)
            lines.append('  '.join(pieces).rstrip())

    pending = snapshot.get('pending_seats') or []
    if pending:
        lines.append('')
        lines.append('待准入席位: ' + ', '.join(pending))

    flows = snapshot.get('flows') or []
    if flows:
        name_by_id = {r['id']: r['name'] for r in rows}
        lines.append('')
        lines.append('最近协作流:')
        for fl in flows[:8]:
            lines.append(format_flow_line(fl, name_by_id, compact=False, max_cols=64))
    return '\n'.join(lines)


def _safe_addstr(win, y, x, text, attr=0):
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return
    room = max_x - x - (1 if y == max_y - 1 else 0)
    if room <= 0:
        return
    clipped = clip_text(text, room)
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def _prompt_line(stdscr, prompt):
    """Single-line input prompt at the bottom of the curses screen."""
    max_y, max_x = stdscr.getmaxyx()
    y = max_y - 1
    curses.curs_set(1)
    curses.echo()
    stdscr.timeout(-1)
    try:
        stdscr.move(y, 0)
        stdscr.clrtoeol()
        _safe_addstr(stdscr, y, 0, prompt, curses.A_BOLD)
        stdscr.refresh()
        start_x = min(max_x - 2, disp_width(prompt))
        raw = stdscr.getstr(y, start_x, max(10, min(200, max_x - start_x - 1)))
        return raw.decode('utf-8', 'replace').strip()
    except (curses.error, KeyboardInterrupt):
        return ''
    finally:
        curses.noecho()
        try:
            curses.curs_set(0)
        except curses.error:
            pass


def _color_for(status):
    return {
        'running': 1,
        'confirm': 2,
        'done': 3,
        'error': 4,
        'paused': 5,
        'idle': 5,
        'unbound': 5,
    }.get(status, 5)


def _filter_rows(rows, active_only):
    if not active_only:
        return list(rows)
    filtered = [
        r for r in rows
        if r.get('status') in ('running', 'confirm', 'error')
        or r.get('notices')
        or r.get('queued_dispatches')
        or r.get('confirm_inbox')
    ]
    return filtered or list(rows)


def _open_seat(row, *, focus=True, env=None):
    reg = seats.registry(cache_import=False)
    if focus:
        res = tmux.select_or_open_seat(
            row['id'],
            reg,
            session_id=row.get('session_id', ''),
            env=env,
        )
    else:
        res = tmux.open_seat_window(
            row['id'],
            reg,
            session_id=row.get('session_id', ''),
            focus=False,
            env=env,
        )
    antigravity_api.invalidate_org_snapshot()
    return res


def run_tui(*, close_on_select=False, compact=False, refresh_s=2.0, env=None):
    """Run the interactive curses + mouse clickable collaboration graph."""
    env = os.environ if env is None else env
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        snap = antigravity_api.collect_org_snapshot(env=env, include_tmux=True)
        print(render_text(snap))
        return 0

    def _app(stdscr):
        curses.curs_set(0)
        stdscr.keypad(True)
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        curses.mouseinterval(0)
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_GREEN, -1)
            curses.init_pair(2, curses.COLOR_YELLOW, -1)
            curses.init_pair(3, curses.COLOR_CYAN, -1)
            curses.init_pair(4, curses.COLOR_RED, -1)
            curses.init_pair(5, curses.COLOR_WHITE, -1)
            curses.init_pair(6, curses.COLOR_WHITE, curses.COLOR_BLUE)
            curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(8, curses.COLOR_BLACK, curses.COLOR_WHITE)

        selected_id = ''
        manual_select = False
        active_only = False
        toast = ''
        toast_until = 0.0
        snap = None
        last_refresh = 0.0

        def refresh_now(*, force=False):
            nonlocal snap, last_refresh
            if compact:
                snap, _ = antigravity_api.cached_org_snapshot(
                    max_age=refresh_s, force=force, env=env, include_tmux=True
                )
            else:
                snap = antigravity_api.collect_org_snapshot(env=env, include_tmux=True)
                if snap.get('in_tmux'):
                    tmux.sync_status_badges(snap, env=env)
            last_refresh = time.time()

        def set_toast(msg):
            nonlocal toast, toast_until
            toast = msg
            toast_until = time.time() + 4.0

        refresh_now(force=not compact)

        while True:
            poll_ms = 500 if compact else max(250, int(refresh_s * 1000))
            if time.time() - last_refresh >= (0.5 if compact else refresh_s):
                refresh_now(force=False)
            stdscr.timeout(poll_ms)
            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()
            hitboxes = []

            all_rows = snap.get('seats') or []
            rows = _filter_rows(all_rows, active_only)
            ids = [r['id'] for r in rows]
            if compact and not manual_select:
                active_row = next((r for r in rows if (r.get('tmux') or {}).get('active')), None)
                if active_row:
                    selected_id = active_row['id']
            if selected_id in ids:
                sel_idx = ids.index(selected_id)
            else:
                sel_idx = 0
                selected_id = ids[0] if ids else ''

            # Header bar (row 0)
            ls_tag = 'LS在线' if snap.get('ls_reachable') else '磁盘态'
            tmux_tag = snap.get('tmux_session') or '非tmux'
            title = f" 协作图 [{ls_tag}] " if compact else f" agent-kit 协作图 [{tmux_tag} · {ls_tag}] "
            header_attr = curses.color_pair(6) | curses.A_BOLD if curses.has_colors() else curses.A_REVERSE
            _safe_addstr(stdscr, 0, 0, pad_text(title, max_x), header_attr)

            # Action chips bar (row 1)
            if compact:
                chips = [
                    ('[刷新]', 'refresh'),
                    ('[待关注]' if not active_only else '[全部]', 'toggle_filter'),
                    ('[×]', 'quit'),
                ]
            else:
                chips = [
                    ('[刷新]', 'refresh'),
                    ('[仅待关注]' if not active_only else '[显示全部]', 'toggle_filter'),
                    ('[同步状态栏]', 'sync_tmux'),
                    ('[退出]', 'quit'),
                ]
            cx = 1
            chip_attr = curses.color_pair(8) | curses.A_BOLD if curses.has_colors() else curses.A_REVERSE
            for label, act in chips:
                w = disp_width(label)
                if cx + w >= max_x - 1:
                    break
                _safe_addstr(stdscr, 1, cx, label, chip_attr)
                hitboxes.append((1, cx, cx + w - 1, act, None))
                cx += w + (1 if compact else 2)

            # Status summary line (row 2)
            counts = snap.get('counts') or {}
            if compact:
                stats_line = ' '.join(
                    f"{antigravity_api.STATUS_META[k]['badge']}{counts.get(k, 0)}"
                    for k in ('running', 'confirm', 'done', 'idle', 'error')
                    if counts.get(k, 0) or k in ('running', 'confirm', 'done', 'idle')
                )
            else:
                stats_line = '  '.join(
                    f"{antigravity_api.STATUS_META[k]['badge']}{antigravity_api.STATUS_META[k]['label']}:{counts.get(k, 0)}"
                    for k in ('running', 'confirm', 'done', 'idle', 'paused', 'error')
                    if counts.get(k, 0) or k in ('running', 'confirm', 'done', 'idle')
                )
            _safe_addstr(stdscr, 2, 1, stats_line, curses.A_DIM)

            # Layout split: left tree pane + optional right detail pane.
            show_detail = (not compact) and max_x >= 78
            left_w = max(36, int(max_x * 0.56)) if show_detail else max_x
            body_top = 4
            footer_y = max_y - 1
            body_bottom = max(body_top + 1, footer_y - 1)

            # Tree rows
            y = body_top
            if not rows:
                _safe_addstr(stdscr, y, 2, '(暂无已注册席位)', curses.A_DIM)
                y += 1
            else:
                for idx, row in enumerate(rows):
                    if y >= body_bottom - 3:
                        break
                    is_sel = idx == sel_idx
                    win = row.get('tmux')
                    if compact:
                        left_text = f"{row.get('branch', '')}{row.get('badge', '○')} {row.get('name', row['id'])}"
                        right_text = f"#{win['window_index']}{'*' if win.get('active') else ''}" if win else '未开'
                    else:
                        win_str = _seat_win_label(row)
                        extras = _seat_extras(row)
                        left_text = f"{row.get('branch', '')}{row.get('badge', '○')} {row.get('name', row['id'])} [{row.get('role_label', '')}]"
                        right_text = f"{row.get('status_label', '')} {win_str}"
                        if extras:
                            right_text += f" {extras}"
                    avail = left_w - 2
                    right_w = disp_width(right_text)
                    name_w = max(10, avail - right_w - 1)
                    line = pad_text(left_text, name_w) + ' ' + right_text
                    if is_sel:
                        attr = curses.color_pair(7) | curses.A_BOLD if curses.has_colors() else curses.A_REVERSE
                    else:
                        attr = curses.color_pair(_color_for(row['status'])) if curses.has_colors() else 0
                        if row['status'] in ('running', 'confirm', 'error'):
                            attr |= curses.A_BOLD
                    _safe_addstr(stdscr, y, 1, pad_text(line, avail), attr)
                    hitboxes.append((y, 0, left_w - 1, 'select_seat', idx))
                    y += 1

            # Compact selected-seat mini card when in sidebar mode
            if compact and rows and 0 <= sel_idx < len(rows) and y + 4 < body_bottom:
                cur = rows[sel_idx]
                y += 1
                _safe_addstr(stdscr, y, 1, '─' * max(4, left_w - 2), curses.A_DIM)
                y += 1
                _safe_addstr(stdscr, y, 1, f"{cur['name']} · {cur['status_label']}", curses.A_BOLD)
                y += 1
                if cur.get('bg_tasks') and y < body_bottom:
                    _safe_addstr(stdscr, y, 1, clip_text('后台: ' + ', '.join(cur['bg_tasks'][:2]), left_w - 2),
                                 curses.color_pair(1) if curses.has_colors() else curses.A_DIM)
                    y += 1
                elif cur.get('summary') and y < body_bottom:
                    _safe_addstr(stdscr, y, 1, clip_text(cur['summary'], left_w - 2), curses.A_DIM)
                    y += 1
                if cur.get('waiting_todos') and y < body_bottom:
                    wt = cur['waiting_todos']
                    _safe_addstr(stdscr, y, 1, clip_text(f"待办({len(wt)}): {wt[0].get('title', '')}", left_w - 2), curses.A_DIM)
                    y += 1
                if y < body_bottom:
                    b_disp = '[派发任务]'
                    _safe_addstr(stdscr, y, 1, b_disp, chip_attr)
                    hitboxes.append((y, 1, 1 + disp_width(b_disp) - 1, 'dispatch', sel_idx))
                    y += 1

            # Recent collaboration flows below tree if room remains
            flows = snap.get('flows') or []
            if flows and y + 2 < body_bottom:
                y += 1
                _safe_addstr(stdscr, y, 1, '最近协作流:', curses.A_BOLD | curses.A_UNDERLINE)
                y += 1
                name_by_id = {r['id']: r['name'] for r in all_rows}
                for fl in flows:
                    if y >= body_bottom:
                        break
                    fl_state = fl.get('state', 'pending')
                    if compact:
                        line = format_flow_line(fl, name_by_id, compact=True, max_cols=left_w - 2)
                    else:
                        frm = short_seat_name(fl.get('from', ''), name_by_id)
                        to = short_seat_name(fl.get('to', ''), name_by_id)
                        st_b = FLOW_STATE_BADGES.get(fl_state, '·')
                        line = f"{st_b} {fl.get('id', '')} [{compact_kind_label(fl.get('kind', ''))}] {frm}→{to}: {clean_flow_text(fl.get('text', ''))}"
                    if curses.has_colors():
                        if fl_state == 'running':
                            f_attr = curses.color_pair(1)
                        elif fl_state in ('pending', 'queued'):
                            f_attr = curses.color_pair(2)
                        else:
                            f_attr = curses.color_pair(3) | curses.A_DIM
                    else:
                        f_attr = curses.A_DIM if fl_state == 'done' else 0
                    _safe_addstr(stdscr, y, 1, clip_text(line, left_w - 2), f_attr)
                    y += 1

            # Right detail pane
            if show_detail:
                sep_x = left_w
                for ry in range(body_top - 1, body_bottom + 1):
                    _safe_addstr(stdscr, ry, sep_x, '│', curses.A_DIM)
                dx = sep_x + 2
                dw = max_x - dx - 1
                if rows and 0 <= sel_idx < len(rows):
                    cur = rows[sel_idx]
                    dy = body_top
                    _safe_addstr(stdscr, dy, dx, f"{cur['name']} ({cur['id']})", curses.A_BOLD)
                    dy += 1
                    st_attr = (curses.color_pair(_color_for(cur['status'])) | curses.A_BOLD) if curses.has_colors() else curses.A_BOLD
                    _safe_addstr(
                        stdscr, dy, dx,
                        f"状态: {cur['badge']} {cur['status_label']}  (runState={cur.get('run_state', '-')})",
                        st_attr,
                    )
                    dy += 1
                    _safe_addstr(stdscr, dy, dx, f"角色: {cur.get('role_label', '-')}  tmux窗口: {_seat_win_label(cur)}")
                    dy += 1
                    if cur.get('session_id'):
                        _safe_addstr(stdscr, dy, dx, f"会话: {cur['session_id']}", curses.A_DIM)
                        dy += 1
                    if cur.get('duty'):
                        _safe_addstr(stdscr, dy, dx, f"职责: {clip_text(cur['duty'], dw - 6)}")
                        dy += 1
                    if cur.get('summary'):
                        _safe_addstr(stdscr, dy, dx, f"摘要: {clip_text(cur['summary'], dw - 6)}")
                        dy += 1

                    # Action buttons for selected seat
                    dy += 1
                    if dy < body_bottom - 1:
                        btns = [('[切到/打开窗口]', 'open_focus'), ('[后台打开]', 'open_bg'), ('[派发任务]', 'dispatch')]
                        bx = dx
                        for blabel, bact in btns:
                            bw = disp_width(blabel)
                            if bx + bw >= max_x - 1:
                                break
                            _safe_addstr(stdscr, dy, bx, blabel, chip_attr)
                            hitboxes.append((dy, bx, bx + bw - 1, bact, sel_idx))
                            bx += bw + 2
                        dy += 2

                    # Undelivered notices / queued dispatches / inbox items / waiting todos
                    sections = [
                        ('运行中后台任务', list(cur.get('bg_tasks') or ())),
                        ('排队派发', [f"{q.get('id')} {q.get('notice_id', '')} ({q.get('reason', '')})" for q in cur.get('queued_dispatches') or ()]),
                        ('未读派发/通知', [f"{n.get('id')} [{n.get('kind', 'notice')}] {n.get('text', '')}" for n in cur.get('notices') or ()]),
                        ('待处理收件箱', [f"{it.get('id')} [{it.get('kind')}] {it.get('text', '')}" for it in cur.get('inbox_handling') or ()]),
                        ('待确认待办', [f"{it.get('title', '')}" for it in cur.get('waiting_todos') or ()]),
                    ]
                    for sec_title, items in sections:
                        if not items or dy >= body_bottom:
                            continue
                        _safe_addstr(stdscr, dy, dx, f"{sec_title} ({len(items)}):", curses.A_BOLD)
                        dy += 1
                        for item_text in items[:4]:
                            if dy >= body_bottom:
                                break
                            _safe_addstr(stdscr, dy, dx, clip_text(f"- {item_text}", dw), curses.A_DIM)
                            dy += 1

            # Footer / Toast
            if toast and time.time() < toast_until:
                _safe_addstr(stdscr, footer_y, 1, pad_text(toast, max_x - 2), curses.A_BOLD)
            else:
                help_bar = (
                    '单击切窗 d:派单 r:刷新 q:关'
                    if compact else
                    '单击/Enter:切窗或启动  o:后台启动  d:派发任务  f:筛选  s:同步状态栏  r:刷新  q:退出'
                )
                _safe_addstr(stdscr, footer_y, 1, clip_text(help_bar, max_x - 2), curses.A_DIM)

            stdscr.refresh()
            ch = stdscr.getch()
            if ch == -1:
                continue

            action = None
            payload = None

            if ch in (ord('q'), ord('Q'), 27):
                return 0
            elif ch in (curses.KEY_UP, ord('k')):
                if rows:
                    sel_idx = (sel_idx - 1) % len(rows)
                    selected_id = rows[sel_idx]['id']
                    manual_select = True
            elif ch in (curses.KEY_DOWN, ord('j')):
                if rows:
                    sel_idx = (sel_idx + 1) % len(rows)
                    selected_id = rows[sel_idx]['id']
                    manual_select = True
            elif ch in (10, 13, curses.KEY_ENTER, ord(' ')):
                action, payload = 'open_focus', sel_idx
            elif ch in (ord('o'), ord('O')):
                action, payload = 'open_bg', sel_idx
            elif ch in (ord('d'), ord('D')):
                action, payload = 'dispatch', sel_idx
            elif ch in (ord('f'), ord('F')):
                action = 'toggle_filter'
            elif ch in (ord('s'), ord('S')):
                action = 'sync_tmux'
            elif ch in (ord('r'), ord('R')):
                action = 'refresh'
            elif ch == curses.KEY_MOUSE:
                try:
                    _, mx, my, _, bstate = curses.getmouse()
                except curses.error:
                    continue
                clicked = bool(bstate & (
                    curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED | curses.BUTTON1_DOUBLE_CLICKED
                ))
                if clicked:
                    for hy, hx1, hx2, hact, hpay in hitboxes:
                        if my == hy and hx1 <= mx <= hx2:
                            action, payload = hact, hpay
                            break

            if action == 'quit':
                if compact and snap.get('in_tmux'):
                    launch_sidebar(mode='off', env=env)
                return 0
            elif action == 'refresh':
                refresh_now(force=True)
                set_toast('已刷新状态')
            elif action == 'toggle_filter':
                active_only = not active_only
                set_toast('已切换为仅看运行中/待确认/未读席位' if active_only else '已显示全部席位')
            elif action == 'sync_tmux':
                refresh_now(force=True)
                n = tmux.sync_status_badges(snap, env=env)
                set_toast(t('org.tmux-synced', n=n))
            elif action in ('select_seat', 'open_focus', 'open_bg') and rows and payload is not None and 0 <= payload < len(rows):
                target = rows[payload]
                selected_id = target['id']
                manual_select = False
                focus = action != 'open_bg'
                if not snap.get('in_tmux'):
                    set_toast(t('org.not-in-tmux'))
                    continue
                res = _open_seat(target, focus=focus, env=env)
                if not res.get('ok'):
                    set_toast(t('seat.tmux-failed', err=res.get('error', 'unknown')))
                else:
                    if focus and close_on_select:
                        return 0
                    if focus and compact:
                        # If target window was newly created without a pinned sidebar, attach one in background.
                        attach_sidebar_to_active_window(env=env)
                    else:
                        refresh_now(force=True)
                    key = 'seat.tmux-existing' if res.get('action') == 'existing' else 'seat.tmux-opened'
                    set_toast(t(key, window=res['window_name'], index=res['window_index'], cmd=res.get('command', '')))
            elif action == 'dispatch' and rows and payload is not None and 0 <= payload < len(rows):
                target = rows[payload]
                selected_id = target['id']
                text = _prompt_line(stdscr, f"派发给 {target['name']}: ")
                if text:
                    try:
                        res = dispatch.dispatch(target['id'], text, env=env)
                        refresh_now()
                        act = res.get('action')
                        if act == 'woken':
                            set_toast(t('dispatch.woken', id=res['notice_id'], seat=target['name'], window=res['window'], state=res.get('run_state', '')))
                        elif act == 'launched':
                            set_toast(t('dispatch.launched', id=res['notice_id'], seat=target['name'], window=res['window']))
                        elif act == 'queued':
                            set_toast(t('dispatch.queued', id=res['notice_id'], seat=target['name'], state=res.get('run_state', '')))
                        else:
                            set_toast(t('dispatch.no-window', id=res['notice_id'], seat=target['name']))
                    except ValueError as exc:
                        set_toast(f'派发失败: {exc}')

    try:
        return curses.wrapper(_app)
    except curses.error:
        snap = antigravity_api.collect_org_snapshot(env=env, include_tmux=True)
        print(render_text(snap))
        return 0


def launch_popup(*, env=None):
    """Open the interactive collaboration graph in a centered tmux popup (auto-closes on window select)."""
    env = os.environ if env is None else env
    if not tmux.in_tmux(env):
        print(t('org.not-in-tmux'), file=sys.stderr)
        return 1
    ak = str(store.REPO / 'bin' / 'agent-kit')
    cmd = f'{shlex.quote(ak)} org --tui --close-on-select'
    p = tmux.run_tmux(
        'display-popup', '-E', '-w', '85%', '-h', '80%', '-T', ' agent-kit 协作图 ',
        cmd,
        env=env,
        timeout=None,
    )
    return p.returncode if p else 1


def _find_sidebar_panes(env=None):
    """Return list of (window_id, pane_id, width) for panes tagged @agent_kit_org_sidebar=1 in current session."""
    p = tmux.run_tmux(
        'list-panes', '-s', '-F', '#{window_id}\t#{pane_id}\t#{@agent_kit_org_sidebar}\t#{@agent_kit_sidebar_width}',
        env=env,
    )
    if not p or p.returncode != 0:
        return []
    out = []
    for line in p.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) >= 3 and parts[2] == '1':
            w = 34
            if len(parts) >= 4 and parts[3].isdigit():
                w = max(24, int(parts[3]))
            out.append((parts[0], parts[1], w))
    return out


def _all_windows_info(env=None):
    """Return list of (window_id, active, width, is_org_window) for windows in current session."""
    p = tmux.run_tmux(
        'list-windows', '-F', '#{window_id}\t#{window_active}\t#{window_width}\t#{@agent_kit_org_window}',
        env=env,
    )
    if not p or p.returncode != 0:
        return []
    out = []
    for line in p.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) >= 4:
            w = int(parts[2]) if parts[2].isdigit() else 0
            out.append((parts[0], parts[1] == '1', w, parts[3] == '1'))
    return out


def _sidebar_width_setting(env=None, default=34):
    p = tmux.run_tmux('show-option', '-qv', '@agent_kit_sidebar_width', env=env)
    val = p.stdout.strip() if p and p.returncode == 0 else ''
    return max(24, int(val)) if val.isdigit() else max(24, int(default))


def _ensure_sidebar_on_window(win_id, width, *, env=None):
    """Create a pinned left sidebar pane on `win_id` if it does not already have one."""
    ak = str(store.REPO / 'bin' / 'agent-kit')
    cmd = f'{shlex.quote(ak)} org --tui --compact'
    p = tmux.run_tmux(
        'split-window', '-h', '-b', '-d', '-l', str(width),
        '-t', win_id, '-P', '-F', '#{pane_id}',
        cmd,
        env=env,
    )
    if not p or p.returncode != 0 or not p.stdout.strip():
        return ''
    pane_id = p.stdout.strip().splitlines()[0]
    tmux.run_tmux('set-option', '-p', '-t', pane_id, '@agent_kit_org_sidebar', '1', env=env)
    tmux.run_tmux('set-option', '-p', '-t', pane_id, '@agent_kit_sidebar_width', str(width), env=env)
    return pane_id


def attach_sidebar_to_active_window(*, width=None, env=None):
    """Ensure any window missing a pinned sidebar gets one when persistent sidebar mode is enabled."""
    env = os.environ if env is None else env
    if not tmux.in_tmux(env):
        return 0
    enabled = tmux.run_tmux('show-option', '-qv', '@agent_kit_sidebar_enabled', env=env)
    if not enabled or enabled.returncode != 0 or enabled.stdout.strip() != '1':
        return 0
    target_width = max(24, int(width)) if width else _sidebar_width_setting(env=env)
    existing_wins = {win_id for win_id, _, _ in _find_sidebar_panes(env=env)}
    for win_id, _, win_w, is_org_win in _all_windows_info(env=env):
        if is_org_win or win_id in existing_wins:
            continue
        if win_w and win_w < target_width + 36:
            continue
        _ensure_sidebar_on_window(win_id, target_width, env=env)
    return 0


def launch_sidebar(*, width=34, mode='toggle', env=None):
    """Open, close, or toggle a stationary compact sidebar pinned on every tmux window (zero-flash switching)."""
    env = os.environ if env is None else env
    if not tmux.in_tmux(env):
        print(t('org.not-in-tmux'), file=sys.stderr)
        return 1
    width = max(24, int(width))
    ak = str(store.REPO / 'bin' / 'agent-kit')
    follow_cmd = f'{shlex.quote(ak)} org --follow-sidebar'
    existing = _find_sidebar_panes(env=env)

    def turn_off():
        tmux.run_tmux('set-option', '-u', '@agent_kit_sidebar_enabled', env=env)
        tmux.run_tmux('set-hook', '-gu', 'session-window-changed', env=env)
        tmux.run_tmux('set-hook', '-gu', 'after-new-window', env=env)
        for _, pid, _ in existing:
            tmux.run_tmux('kill-pane', '-t', pid, env=env)
        return 0

    if mode == 'off':
        return turn_off()
    if existing and mode == 'toggle':
        return turn_off()

    tmux.run_tmux('set-option', '@agent_kit_sidebar_enabled', '1', env=env)
    tmux.run_tmux('set-option', '@agent_kit_sidebar_width', str(width), env=env)
    # Remove any old window-switch moving hook; only attach to newly created windows.
    tmux.run_tmux('set-hook', '-gu', 'session-window-changed', env=env)
    tmux.run_tmux('set-hook', '-g', 'after-new-window', f'run-shell -b "{follow_cmd}"', env=env)

    existing_wins = {win_id for win_id, _, _ in existing}
    for win_id, _, win_w, is_org_win in _all_windows_info(env=env):
        if is_org_win or win_id in existing_wins:
            continue
        if win_w and win_w < width + 36:
            continue
        _ensure_sidebar_on_window(win_id, width, env=env)
    return 0


def launch_window(*, focus=True, env=None):
    """Open or focus a dedicated tmux window named '协作图' running the interactive collaboration graph."""
    env = os.environ if env is None else env
    if not tmux.in_tmux(env):
        print(t('org.not-in-tmux'), file=sys.stderr)
        return 1
    p = tmux.run_tmux('list-windows', '-F', '#{window_id}\t#{window_index}\t#{window_name}\t#{@agent_kit_org_window}', env=env)
    if p and p.returncode == 0:
        for line in p.stdout.splitlines():
            parts = line.split('\t')
            if len(parts) >= 4 and (parts[3] == '1' or parts[2] == '协作图'):
                if focus:
                    tmux.run_tmux('select-window', '-t', parts[0], env=env)
                return 0
    ak = str(store.REPO / 'bin' / 'agent-kit')
    cmd = f'{shlex.quote(ak)} org --tui'
    args = ['new-window', '-P', '-F', '#{window_id}', '-n', '协作图', cmd]
    if not focus:
        args.insert(1, '-d')
    created = tmux.run_tmux(*args, env=env)
    if not created or created.returncode != 0 or not created.stdout.strip():
        return 1
    wid = created.stdout.strip().splitlines()[0]
    tmux.run_tmux('set-window-option', '-t', wid, 'automatic-rename', 'off', env=env)
    tmux.run_tmux('set-window-option', '-t', wid, '@agent_kit_org_window', '1', env=env)
    return 0
