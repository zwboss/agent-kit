"""Interactive sidebar and bound desktop conversation reader."""

import collections
import curses
import json
import time
import unicodedata

import desk

LABELS = {
    "propose": "提案",
    "proposal": "提案",
    "dispatch": "派单",
    "daily-review": "巡检",
    "digest": "周报",
    "notice": "通知",
    "receipt": "回执",
    "crossseat": "跨窗",
}
SPANS = {"24h": "24h", "7d": "7天", "open": "未闭环"}
COLORS = {"running": 1, "confirm": 2, "done": 3, "error": 4}


def disp_width(text):
    """Terminal display column width (East Asian Wide/Fullwidth = 2, others = 1)."""
    width = 0
    for ch in str(text or ""):
        if ch in ("\n", "\r", "\t"):
            width += 1
        elif unicodedata.combining(ch):
            continue
        elif unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 2
        else:
            width += 1
    return width


def clip_text(text, max_cols):
    """Truncate text cleanly to fit within `max_cols` terminal columns."""
    if max_cols <= 0:
        return ""
    s = " ".join(str(text or "").splitlines())
    if disp_width(s) <= max_cols:
        return s
    if max_cols == 1:
        return "…"
    out = []
    used = 0
    limit = max_cols - 1
    for ch in s:
        w = (
            0
            if unicodedata.combining(ch)
            else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        )
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def pad_text(text, cols):
    """Clip and right-pad `text` with spaces to exact column width `cols`."""
    clipped = clip_text(text, cols)
    pad = max(0, cols - disp_width(clipped))
    return clipped + (" " * pad)


def setup(win):
    curses.curs_set(0)
    curses.mousemask(curses.ALL_MOUSE_EVENTS | getattr(curses, "BUTTON5_PRESSED", 0))
    curses.mouseinterval(0)
    win.timeout(350)
    if curses.has_colors():
        curses.use_default_colors()
        for i, fg in enumerate([2, 3, 6, 1, 7], 1):
            curses.init_pair(i, fg, -1)
        for i, fg, bg in [(6, 7, 4), (7, 0, 6), (8, 0, 7)]:
            curses.init_pair(i, fg, bg)


def color(n):
    if curses.has_colors():
        return curses.color_pair(n)
    return curses.A_REVERSE if n >= 6 else 0


def put(win, y, x, text, attr=0):
    h, w = win.getmaxyx()
    if 0 <= y < h and 0 <= x < w:
        try:
            win.addstr(y, x, clip_text(desk.clean(text), w - x - (y == h - 1)), attr)
        except curses.error:
            pass


def mouse():
    try:
        _, x, y, _, b = curses.getmouse()
    except curses.error:
        return None, None
    if b & curses.BUTTON1_PRESSED:
        return x, y
    if b & curses.BUTTON4_PRESSED:
        return None, -1
    if b & getattr(curses, "BUTTON5_PRESSED", 0):
        return None, 1
    return None, None


def run(compact):
    curses.wrapper(panel, compact)


def panel(win, compact):
    setup(win)
    reader = desk.Reader(compact)
    selected = None
    watch = False
    show_flows = False
    offset = first = 0
    msg = ""
    until = 0
    active = None
    force = True
    while True:
        snap = reader.get(force)
        force = False
        h, w = win.getmaxyx()
        win.erase()
        all_rows = snap["seats"]
        rows = [
            r
            for r in all_rows
            if not watch or r["status"] in ("running", "confirm", "error")
        ]
        ids = [r["id"] for r in rows]
        current = next((r["id"] for r in rows if r.get("active")), None)
        if selected not in ids or current != active:
            selected = current
            active = current
        i = ids.index(selected) if selected in ids else 0
        title = snap.get("warning") or desk.TITLE
        put(win, 0, 0, pad_text(f" 协作图 [{title}]", w), color(6) | curses.A_BOLD)
        clicks = []

        def button(y, x, name, action, clicks=clicks):
            put(win, y, x, name, color(8))
            clicks.append((y, x, x + disp_width(name), action))
            return x + disp_width(name) + 1

        x = button(1, 1, "[刷新]", "r")
        x = button(1, x, "[全部]" if watch else "[关注]", "f")
        if desk.AGY:
            x = button(1, x, "[" + SPANS[snap["span"]] + "]", "t")
        x = button(1, x, "[+新建]", "n")
        button(1, x, "[×]", "q")
        counts = collections.Counter(r["status"] for r in all_rows)
        stats = " ".join(
            m["badge"] + str(counts[k])
            for k, m in desk.META.items()
            if counts[k] or k in ("running", "confirm", "done", "idle")
        )
        if snap.get("older"):
            stats += f" 早期待办 {snap['older']}"
        put(win, 2, 1, stats, curses.A_DIM)
        flows = snap["flows"]
        names = {r["id"]: r["name"] for r in all_rows}
        y = 4
        if not show_flows:
            cap = max(1, h - (15 if h >= 20 else 8))
            first = max(0, min(max(first, i - cap + 1), i, max(0, len(rows) - cap)))
            if not rows:
                put(win, y, 1, "暂无待关注窗口", curses.A_DIM)
            if len(rows) > cap:
                put(win, 3, 1, f"{first + 1}–{first + cap} / {len(rows)}", curses.A_DIM)
            for j, r in enumerate(rows[first : first + cap], first):
                badge = desk.META[r["status"]]["badge"]
                left = f"{r['branch']}{badge} {r['name']}"
                right = (
                    ("#" + r["index"] + ("*" if r.get("active") else ""))
                    if "index" in r
                    else ("App" if r.get("sid") else "未绑定")
                )
                if not compact:
                    right = desk.META[r["status"]]["label"] + "  " + right
                line = pad_text(left, w - 3 - disp_width(right)) + " " + right
                put(win, y, 1, line, color(7 if i == j else COLORS.get(r["status"], 5)))
                clicks.append((y, 0, w, j))
                y += 1
            if rows and y + 5 < h:
                r = rows[i]
                put(win, y + 1, 1, "─" * (w - 2), curses.A_DIM)
                put(
                    win,
                    y + 2,
                    1,
                    r["name"] + " · " + desk.META[r["status"]]["label"],
                    curses.A_BOLD,
                )
                put(win, y + 3, 1, r.get("duty", ""), curses.A_DIM)
                button(y + 4, 1, "[派发任务]" if "sid" in r else "[派单草稿]", "d")
                y += 6
        if y < h - 2:
            button(
                y, 1, "[返回窗口]" if show_flows else f"[最近协作流 {len(flows)}]", "l"
            )
            y += 1
            offset = (
                max(0, min(offset, len(flows) - max(1, h - y - 1))) if show_flows else 0
            )
            for f in flows[offset : offset + max(0, h - y - 1)]:
                kind = LABELS.get(f["kind"], f["kind"])
                a, b = [names.get(f.get(k), f.get(k) or "系统") for k in ("from", "to")]
                done = f.get("state") == "done"
                tag = "✓" if done else ("·" if f.get("state") == "draft" else "待")
                put(
                    win,
                    y,
                    1,
                    f"{tag}[{kind}] {a}→{b}：{f.get('text', '')}",
                    color(3 if done else 2),
                )
                y += 1
        helptext = "↑↓ 浏览 · l 返回" if show_flows else "单击切窗 d:派单 l:协作流 q:关"
        put(win, h - 1, 1, msg if time.time() < until else helptext, curses.A_DIM)
        win.refresh()
        ch = win.getch()
        if ch < 0:
            continue
        key = chr(ch) if 0 <= ch < 128 else ""
        move = {
            curses.KEY_UP: -1,
            curses.KEY_DOWN: 1,
            curses.KEY_NPAGE: 8,
            curses.KEY_PPAGE: -8,
            ord("j"): 1,
            ord("k"): -1,
        }.get(ch, 0)
        if ch == curses.KEY_MOUSE:
            x, y = mouse()
            if x is None:
                move = y or 0
            else:
                key = next(
                    (a for cy, x1, x2, a in clicks if cy == y and x1 <= x < x2), ""
                )
        try:
            if move:
                if show_flows:
                    offset += move
                elif rows:
                    selected = ids[max(0, min(i + move, len(rows) - 1))]
            elif key in ("q", "\x1b"):
                if compact:
                    desk.toggle("off")
                return
            elif key == "r":
                force = True
            elif key == "l":
                show_flows = not show_flows
                offset = 0
            elif key == "f":
                watch = not watch
                show_flows = False
            elif key == "t" and desk.AGY:
                spans = list(SPANS)
                (desk.STATE / "period").write_text(
                    spans[(spans.index(snap["span"]) + 1) % len(spans)]
                )
                desk.notify()
                force = True
                offset = 0
            elif key == "n" or (rows and not show_flows and key == "d"):
                action, target = (
                    ("create", "") if key == "n" else ("draft", desk.target_of(rows[i]))
                )
                if compact:
                    desk.popup(action, target)
                else:
                    curses.def_prog_mode()
                    curses.endwin()
                    try:
                        desk.wizard() if action == "create" else desk.draft(target)
                    finally:
                        curses.reset_prog_mode()
                    return
            elif (
                rows
                and not show_flows
                and (isinstance(key, int) or key in ("\r", "\n", " "))
            ):
                desk.focus(rows[key if isinstance(key, int) else i])
                if not compact:
                    return
                selected = None
                force = True
        except (RuntimeError, OSError, ValueError) as err:
            msg = str(err)
            until = time.time() + 4


def transcript(path, width):
    # Bound work even for long-running conversations. Never display tool payloads.
    with path.open("rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 512 * 1024))
        if f.tell():
            f.readline()
        rows = []
        for line in f:
            try:
                step = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(step, dict):
                continue
            label = {"USER_INPUT": "你", "PLANNER_RESPONSE": "Antigravity"}.get(
                step.get("type")
            )
            body = step.get("content")
            if not label or not isinstance(body, str) or not body.strip():
                continue
            rows.extend(
                [
                    "",
                    label
                    + "  "
                    + str(step.get("created_at", ""))[:19].replace("T", " "),
                ]
            )
            for paragraph in body.strip().splitlines():
                part = []
                size = 0
                for c in desk.clean(paragraph):
                    cost = disp_width(c)
                    if size + cost > width:
                        rows.append("".join(part))
                        part = []
                        size = 0
                    part.append(c)
                    size += cost
                rows.append("".join(part))
        return rows or ["暂无可展示的对话记录"]


def view(sid):
    seat = desk.app_seat(sid)
    root = desk.HOME / ".gemini/antigravity/brain"
    path = root / sid / ".system_generated/logs/transcript.jsonl"
    if root.resolve() not in path.resolve().parents:
        raise ValueError("记录路径无效")

    def reader(win):
        setup(win)
        offset = 0
        stamp = None
        hint = "↑↓ 翻阅   Enter 派发任务   q 关闭视图"
        while True:
            h, w = win.getmaxyx()
            try:
                current = (w, path.stat().st_mtime_ns)
                if stamp != current:
                    lines = transcript(path, max(2, w - 4))
                    stamp = current
            except OSError:
                lines = ["本地暂未生成此会话的记录"]
                stamp = None
            cap = max(1, h - 3)
            offset = max(0, min(offset, len(lines) - cap))
            end = len(lines) - offset
            win.erase()
            put(
                win,
                0,
                0,
                pad_text(" App · " + seat["name"], w),
                color(6) | curses.A_BOLD,
            )
            for y, line in enumerate(lines[max(0, end - cap) : end], 1):
                put(
                    win,
                    y,
                    2,
                    line,
                    color(3) if line.startswith(("你  ", "Antigravity  ")) else 0,
                )
            put(win, h - 1, 1, hint, curses.A_DIM)
            win.refresh()
            k = win.getch()
            if k in (27, ord("q")):
                return
            if k in (10, 13, ord("d")):
                try:
                    desk.popup("draft", sid)
                except RuntimeError:
                    hint = "请先连接到此终端"
            if k == curses.KEY_MOUSE:
                offset -= 3 * (mouse()[1] or 0)
            if k == curses.KEY_END:
                offset = 0
            offset += {
                curses.KEY_PPAGE: cap,
                curses.KEY_NPAGE: -cap,
                curses.KEY_UP: 1,
                curses.KEY_DOWN: -1,
            }.get(k, 0)

    curses.wrapper(reader)
