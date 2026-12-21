#!/usr/bin/python3 -I
"""Local, independent tmux workspaces for two native CLIs."""

import argparse
import collections
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
HOME = Path.home()
if __name__ == "__main__":
    if sys.argv[1:2] not in (["agy-desk"], ["codex-desk"]):
        sys.exit("请使用 agy-desk 或 codex-desk")
    client = sys.argv.pop(1)
else:
    client = "codex-desk"
BIN = str(BASE / client)
AGY = client == "agy-desk"
KIND = "agy" if AGY else "codex"
TITLE = "Antigravity" if AGY else "Codex"
SESSION = "agy-desk" if AGY else "codex-desk"
STATE = HOME / ".local/state/agent-kit-desk" / KIND
SOCK = STATE / "tmux"
WORK = HOME / SESSION
PLUGIN = HOME / ".gemini/config/plugins/agent-kit"
KIT = PLUGIN if PLUGIN.is_dir() else HOME / ".agent-kit-src"
os.umask(0o077)
os.environ.update(
    PATH=f"{HOME}/.local/bin:{HOME}/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:"
    + os.getenv("PATH", ""),
    LANG="en_US.UTF-8",
    LC_ALL="en_US.UTF-8",
    AP_STATE=str(STATE),
    AP_BIN=BIN,
)


def interactive_colors(env):
    """Do not leak a non-interactive runner's color settings into a new tmux server."""
    if env.get("CODEX_CI") == "1" or env.get("TERM") == "dumb":
        env.pop("CODEX_CI", None)
        env.pop("NO_COLOR", None)
        if not env.get("COLORTERM"):
            env["COLORTERM"] = "truecolor"
        if not env.get("TERM") or env["TERM"] == "dumb":
            env["TERM"] = "xterm-256color"


interactive_colors(os.environ)
for key in list(os.environ):
    if key.startswith(
        ("AGENT_KIT_", "ANTIGRAVITY_", "CODEX_THREAD_", "CODEX_INTERNAL_")
    ):
        del os.environ[key]
os.environ["AGENT_KIT_HOME"] = str(HOME / ".agent-kit" if AGY else STATE / "agent-kit")
TM = [shutil.which("tmux") or "tmux", "-S", str(SOCK), "-f", "/dev/null"]
sys.path.insert(0, str(BASE))
sys.modules["desk"] = sys.modules[__name__]
META = {
    k: {"badge": b, "label": l}
    for k, b, l in [
        ("running", "▶", "运行中"),
        ("confirm", "?", "待确认"),
        ("done", "✓", "已完成"),
        ("idle", "○", "待命"),
        ("error", "!", "异常"),
        ("paused", "⏸", "暂停"),
        ("unbound", "·", "未绑定"),
    ]
}


def tm(*args, ok=False, data=None):
    p = subprocess.run(
        TM + list(args),
        input=data,
        check=False,
        capture_output=True,
        text=True,
    )
    if p.returncode and not ok:
        raise RuntimeError(p.stderr.strip() or "tmux 操作失败")
    return p.stdout.rstrip("\n")


def exists():
    return (
        SOCK.exists()
        and tm("list-sessions", "-F", "#{session_name}", ok=True) == SESSION
    )


def lock(name):
    f = (STATE / name).open("a")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def notify():
    (STATE / "event").touch()


def panes(full=False):
    fields = [
        "window_id",
        "window_index",
        "window_name",
        "window_active",
        "window_width",
        "pane_id",
        "@agent_kit_org_sidebar",
        "pane_current_command",
        "@parent",
        "@badge",
        "pane_in_mode",
        "@app_sid",
    ]
    if full:
        fields += [
            "C/r:esc to interrupt|Esc to interrupt|esc to stop|[0-9]+ task\\(s\\)",
            "C/r:Would you like to|Do you trust|Press enter to confirm|Allow once|Yes#, proceed|Hooks need review|enter Confirm|trust this folder",
            "C/r:^[[:space:]]*(›|>) ",
        ]
    fmt = "\t".join("#{" + key + "}" for key in fields)
    raw = tm("list-panes", "-s", "-t", SESSION, "-F", fmt)
    return [
        dict(zip(fields[:12] + ["busy", "prompt", "input"], line.split("\t")))
        for line in raw.splitlines()
    ]


def mains(full=False):
    return [p for p in panes(full) if p["@agent_kit_org_sidebar"] != "1"]


def sync(cleanup_only=False):
    with lock("layout.lock"):
        if not exists():
            return
        grouped = collections.defaultdict(list)
        for p in panes():
            grouped[p["window_id"]].append(p)
        for ps in grouped.values():
            side = [p for p in ps if p["@agent_kit_org_sidebar"] == "1"]
            main = [p for p in ps if p not in side]
            wide = int(ps[0]["window_width"]) >= 92
            if not main or not wide or (STATE / "hidden").exists():
                for p in side:
                    tm("kill-pane", "-t", p["pane_id"], ok=True)
            elif not side and not cleanup_only:
                pid = tm(
                    "split-window",
                    "-fhd",
                    "-b",
                    "-l",
                    "34",
                    "-t",
                    main[0]["pane_id"],
                    "-P",
                    "-F",
                    "#{pane_id}",
                    'exec "$AP_BIN" sidebar',
                    ok=True,
                )
                if pid:
                    tm(
                        "set-option",
                        "-p",
                        "-t",
                        pid,
                        "@agent_kit_org_sidebar",
                        "1",
                        ok=True,
                    )
            elif side and len(main) == 1 and not cleanup_only:
                width = tm(
                    "display-message",
                    "-p",
                    "-t",
                    side[0]["pane_id"],
                    "#{pane_width}",
                    ok=True,
                )
                if width and width != "34":
                    tm("resize-pane", "-t", side[0]["pane_id"], "-x", "34", ok=True)
        if (
            AGY
            and not cleanup_only
            and grouped
            and all(
                int(ps[0]["window_width"]) < 92 or (STATE / "hidden").exists()
                for ps in grouped.values()
            )
        ):
            snapshot()
        notify()


def toggle(mode="toggle"):
    flag = STATE / "hidden"
    if mode == "off":
        flag.touch()
        tm("run-shell", "-b", 'exec "$AP_BIN" sync')
        return
    if not flag.exists():
        flag.touch()
    else:
        flag.unlink()
    sync()


def clean(value):
    return "".join(ch if ch.isprintable() else " " for ch in str(value or ""))


def period():
    path = STATE / "period"
    value = path.read_text() if AGY and path.exists() else "24h"
    return value if value in ("24h", "7d", "open") else "24h"


def desktop(span):
    if not AGY:
        return {}
    store = KIT / "sidecars/org_pane/store.mjs"
    if not store.is_file():
        store = BASE / "store.mjs"
    try:
        out = subprocess.run(
            ["node", str(BASE / "source.mjs"), str(store), span],
            capture_output=True,
            timeout=4,
            check=True,
        )
        return json.loads(out.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"warning": "App 图暂不可用"}


def tree(rows):
    ordered = []
    seen = set()

    def visit(wid, pre="", branch=""):
        if wid in seen:
            return
        seen.add(wid)
        row = rows[wid]
        row["branch"] = pre + branch
        ordered.append(row)
        sub = [w for w, r in rows.items() if r["parent"] == wid]
        for n, w in enumerate(sub):
            visit(
                w,
                pre + ({"├─": "│ ", "└─": "  "}.get(branch, "")),
                "└─" if n == len(sub) - 1 else "├─",
            )

    for wid, r in rows.items():
        if r["parent"] not in rows:
            visit(wid)
    for wid in rows:
        visit(wid)
    return ordered


def compose(ps, app):
    rows = {}
    viewers = {}
    for p in ps:
        wid = p["window_id"]
        if p["@app_sid"]:
            viewers[p["@app_sid"]] = p
            continue
        if wid in rows:
            continue
        status = "idle"
        if p["prompt"] != "0":
            status = "confirm"
        elif p["busy"] != "0":
            status = "running"
        elif p["@badge"] in ("▶", "✓"):
            status = "done"
        rows[wid] = {
            "id": wid,
            "name": clean(p["window_name"]),
            "parent": p["@parent"],
            "source": p,
            "status": status,
            "duty": "Ctrl+b c 新建 · Ctrl+b , 改名",
        }
    for s in app.get("seats", []) if AGY else ():
        status = {
            "working": "running",
            "waiting": "done" if s.get("ended") else "idle",
            "error": "error",
            "paused": "paused",
        }.get(s["status"], "unbound")
        rows[s["id"]] = {
            **s,
            "name": clean(s["name"]),
            "source": viewers.get(s["sid"]),
            "status": status,
        }
    for row in rows.values():
        p = row.pop("source")
        if p:
            row.update(
                pane=p["pane_id"],
                window=p["window_id"],
                index=p["window_index"],
                active=p["window_active"] == "1",
            )
    return tree(rows)


def tab_id(row):
    return "d" + hashlib.sha256(row["id"].encode()).hexdigest()[:14]


def tab_lines(rows, width):
    from graph import clip_text, disp_width

    result = []
    line = "#[bold] [agy-desk] #[default]"
    used = 12
    for row in rows:
        # Literal data only. Neither names nor message text can become a tmux format.
        name = clean(row["name"]).replace("#", "＃").replace(";", "；")
        number = row.get("index")
        prefix = number + ":" if number is not None else ""
        text = (
            " "
            + prefix
            + clip_text(name, min(22, max(6, width - 20)))
            + " "
            + META[row["status"]]["badge"]
            + " "
        )
        if len(result) < 4 and used + disp_width(text) > width - 1:
            result.append(line)
            line = ""
            used = 0
        if len(result) == 4 and used + disp_width(text) > width - 12:
            line += "#[range=right,bold] [协作图]#[norange,default]"
            break
        # Let tmux resolve the highlight during its normal window switch. Rewriting
        # status-format for each selection also repaints the entire terminal.
        style = ""
        target = "user|" + tab_id(row)
        wid = row.get("window", "")
        if re.fullmatch(r"@\d+", wid) and number and number.isdecimal():
            target = "window|" + number
            active = "#{==:#{window_id}," + wid + "}"
            style = (
                f",bg=#{{?{active},colour24,colour112}},fg=#{{?{active},white,black}}"
            )
        line += f"#[range={target}{style}]{text}#[norange,default]"
        used += disp_width(text)
    if used + 12 < width and len(result) < 4:
        line += "#[align=right,range=right,bg=colour24,fg=white,bold] [协作图] #[norange,default]"
    return result + [line]


def update_tabs(rows, width):
    lines = tab_lines(rows, width)
    if getattr(update_tabs, "previous", None) == lines:
        return
    args = []
    for index, line in enumerate(lines):
        args += ["set-option", "-g", f"status-format[{index}]", line, ";"]
    tm(
        *args,
        "set-option",
        "-g",
        "status",
        "on" if len(lines) == 1 else str(len(lines)),
    )
    update_tabs.previous = lines


def snapshot():
    span = period()
    app = desktop(span)
    ps = mains(True)
    rows = compose(ps, app)
    if AGY and ps:
        update_tabs(rows, min(int(p["window_width"]) for p in ps))
    badges = {p["window_id"]: p["@badge"] for p in ps}
    for row in rows:
        wid = row.get("window")
        badge = META[row["status"]]["badge"]
        if wid and "sid" not in row and badges[wid] != badge:
            tm("set-option", "-w", "-t", wid, "@badge", badge, ok=True)
    path = STATE / "drafts.json"
    drafts = json.loads(path.read_text()) if path.exists() else []
    return {
        "seats": rows,
        "flows": app.get("flows", []) if AGY else drafts,
        "warning": app.get("warning"),
        "span": span,
        "older": app.get("older", 0),
    }


class Reader:
    # Only one sidebar reads pane states. No periodic writes or work in the keystroke path.
    def __init__(self, compact):
        self.compact = compact
        self.fd = (STATE / "watcher.lock").open("a")
        self.next = 0
        self.event = 0
        self.cache = STATE / "view.json"

    def get(self, force):
        if not self.compact:
            if force or time.monotonic() >= self.next:
                self.view = snapshot()
                self.next = time.monotonic() + 1.8
            return self.view
        event = (STATE / "event").stat().st_mtime_ns
        now = time.monotonic()
        if force or event != self.event or now >= self.next or not self.cache.exists():
            self.next = now + (
                2.5 if tm("list-clients", "-F", "#{client_pid}", ok=True) else 20
            )
            self.event = event
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if force:
                    notify()
                self.next = now + 0.75
            else:
                raw = json.dumps(snapshot(), ensure_ascii=False)
                if not self.cache.exists() or self.cache.read_text() != raw:
                    tmp = STATE / "view.new"
                    tmp.write_text(raw)
                    tmp.replace(self.cache)
        if self.cache.exists():
            stamp = self.cache.stat().st_mtime_ns
            if getattr(self, "stamp", None) != stamp:
                self.view = json.loads(self.cache.read_text())
                self.stamp = stamp
            return self.view
        return snapshot()


def target_of(row):
    if "sid" in row:
        if not AGY or not row["sid"]:
            raise ValueError("没有唯一绑定的 App 会话")
        return row["sid"]
    return row["id"]


def app_seat(sid):
    if not AGY or not re.fullmatch(r"[0-9a-fA-F-]{36}", sid):
        raise ValueError("目标无效")
    matches = [s for s in desktop("24h").get("seats", []) if s["sid"] == sid]
    if len(matches) != 1:
        raise ValueError("会话绑定已变化，请刷新")
    return matches[0]


def select(p):
    tm("select-pane", "-t", p["pane_id"], ";", "select-window", "-t", p["window_id"])


def show_app_window(wid):
    # A detached window exists before curses has painted its panes. Keep the
    # current window visible until the new one has a frame, even on a slow disk.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        rendered = tm(
            "list-panes",
            "-t",
            wid,
            "-F",
            "#{?@agent_kit_org_sidebar,#{C:协作图},#{C:Enter 发送}}",
        ).splitlines()
        if rendered and all(line.isdigit() and int(line) for line in rendered):
            if len(rendered) == 1:
                break
            # Wait for the sidebar snapshot to include the new tab too.
            try:
                seats = json.loads((STATE / "view.json").read_text())["seats"]
            except (OSError, ValueError, KeyError):
                seats = []
            if any(r.get("window") == wid for r in seats):
                break
        time.sleep(0.02)
    tm("select-window", "-t", wid)


def focus(row, reader=None):
    key = target_of(row)
    if key.startswith("@"):
        return select(pick(key, mains()))
    with lock("create.lock"):
        for p in mains():
            if p["@app_sid"] == key:
                return select(p)
        seat = app_seat(key) if reader is not None else row
        name = re.sub(r"[^\w .·（）()-]", "_", seat["name"])[:32] or "App"
        wid = tm(
            "new-window",
            "-d",
            "-t",
            SESSION + ":",
            "-c",
            str(HOME),
            "-n",
            name,
            "-P",
            "-F",
            "#{window_id}",
            BIN,
            "view",
            key,
        )
        # Configure only this new window in one tmux transaction. Running
        # separate set-option calls can repaint the previously visible window.
        args = ["set-option", "-w", "-t", wid, "@app_sid", key]
        width = int(tm("display-message", "-p", "-t", wid, "#{window_width}"))
        if width >= 92 and not (STATE / "hidden").exists():
            args += [
                ";",
                "split-window",
                "-fhd",
                "-b",
                "-l",
                "34",
                "-t",
                wid,
                'exec "$AP_BIN" sidebar',
                ";",
                "set-option",
                "-p",
                "-t",
                wid + ".{left}",
                "@agent_kit_org_sidebar",
                "1",
            ]
        tm(*args)
        notify()
        # This sidebar may own the snapshot lock. Publish before waiting on
        # another pane to display it, or the owner would wait on itself.
        if reader is not None and reader.compact:
            reader.get(True)
        show_app_window(wid)


def popup(action, target=""):
    if action not in ("create", "draft") or (
        target and not re.fullmatch("@[0-9]+|[0-9a-fA-F-]{36}", target)
    ):
        raise ValueError("目标无效")
    tm(
        "display-popup",
        "-E",
        "-w",
        "72",
        "-h",
        "15",
        "-T",
        " 新建窗口 " if action == "create" else " 派发任务 ",
        'exec "$AP_BIN" ' + action + " " + target,
    )


def pick(key, ps):
    match = [p for p in ps if key in (p["window_id"], p["window_index"])]
    if not match and not key.startswith("@"):
        match = [p for p in ps if key == p["window_name"]]
    if len(match) != 1:
        raise ValueError("找不到唯一窗口，请填写窗口编号")
    return match[0]


def menu(ps):
    print(
        "  ".join("#" + p["window_index"] + " " + clean(p["window_name"]) for p in ps),
        flush=True,
    )


def app_draft(sid):
    seat = app_seat(sid)
    name = clean(seat["name"])
    msg = input("给 App「" + name + "」的消息：").strip()
    if (
        not msg
        or input("确认发给「" + name + "」？输入 y 发送：").strip().lower() != "y"
    ):
        return
    send_app(sid, seat, msg)


def send_app(sid, seat, msg):
    if str(KIT) not in sys.path:
        sys.path.insert(0, str(KIT))
    try:
        from agentkit.wake_drivers import antigravity as api
    except ImportError:
        raise ValueError("本机插件未提供会话发送接口，请在 App 内发送")
    if app_seat(sid)["id"] != seat["id"]:
        raise ValueError("绑定已变化，已取消")
    hub, conv, err = api.resolve(sid)
    if err or not conv or api.conversation_state(conv) != "idle":
        raise ValueError("目标忙碌或离线，未发送")
    try:
        api.send(hub, sid, msg)
    except (RuntimeError, OSError, ValueError):
        raise ValueError("未确认送达，请在 App 核实后再试") from None
    notify()


def draft(target):
    if not target.startswith("@"):
        return app_draft(target)
    chosen = pick(target, mains())
    print("仅填入输入框，核对后在目标窗口回车发送。")
    msg = input("给 " + clean(chosen["window_name"]) + " 的草稿：").strip()
    if not msg:
        return
    if not msg.isprintable():
        raise ValueError("仅接受单行可打印文字")
    p = pick(target, mains(True))
    if (
        p["pane_id"] != chosen["pane_id"]
        or p["@app_sid"]
        or p["pane_current_command"] not in (KIND, "node" if not AGY else "antigravity")
        or p["pane_in_mode"] == "1"
        or p["input"] == "0"
        or p["prompt"] != "0"
        or p["busy"] != "0"
    ):
        raise ValueError("请先让目标窗口回到空闲的 CLI 输入框")
    label = "desk-draft-" + str(os.getpid())
    tm("load-buffer", "-b", label, "-", data=msg)
    try:
        tm("paste-buffer", "-p", "-d", "-b", label, "-t", p["pane_id"])
    finally:
        tm("delete-buffer", "-b", label, ok=True)
    select(p)
    if not AGY:
        with lock("draft.lock"):
            path = STATE / "drafts.json"
            items = json.loads(path.read_text()) if path.exists() else []
            items.insert(
                0,
                dict(
                    kind="草稿",
                    state="draft",
                    text=time.strftime("%H:%M"),
                    to=p["window_name"],
                    **{"from": "用户"},
                ),
            )
            tmp = STATE / "drafts.new"
            tmp.write_text(json.dumps(items[:30]))
            tmp.replace(path)
    notify()


def create(name, parent=None, cwd=None):
    if not re.fullmatch(r"[\w .·（）()-]{1,40}", name) or not name.strip():
        raise ValueError("窗口名请用 1–40 个中英文、数字、空格或常用分隔符")
    binary = shutil.which(KIND)
    if not binary:
        raise ValueError("找不到 " + KIND)
    if cwd is None:
        WORK.mkdir(exist_ok=True)
        folder = WORK
    else:
        folder = Path(cwd).expanduser().resolve(strict=True)
    if not folder.is_dir():
        raise ValueError("工作目录不存在")
    with lock("create.lock"):
        first = not exists()
        if first and parent:
            raise ValueError("还没有可选的上级窗口")
        boss = (
            pick(parent, [p for p in mains() if not p["@app_sid"]])["window_id"]
            if parent
            else ""
        )
        args = ["-P", "-F", "#{window_id}", "-n", name.strip(), "-c", str(folder)]
        # Keep standalone terminals out of desktop auto-admission and vice versa.
        if AGY:
            args += ["-e", "AGENT_KIT_EPHEMERAL=1", binary]
        else:
            args += [binary, "--no-alt-screen"]
        if first:
            for path in ("view.json", "drafts.json"):
                (STATE / path).unlink(missing_ok=True)
            notify()
            wid = tm("new-session", "-d", "-s", SESSION, "-x", "145", "-y", "44", *args)
            tm("source-file", str(BASE / "desk.conf"))
        else:
            wid = tm("new-window", "-d", "-t", SESSION + ":", *args)
        if boss:
            tm("set-option", "-w", "-t", wid, "@parent", boss)
        sync()
        tm("select-window", "-t", wid)


def wizard():
    menu([p for p in mains() if not p["@app_sid"]])
    name = input("新窗口名称（留空取消）：").strip()
    if name:
        parent = input("上级 CLI 窗口编号（留空独立）：").strip()
        cwd = input("工作目录（留空默认）：").strip()
        create(name, parent, cwd or None)


def main():
    cli = argparse.ArgumentParser(
        prog=SESSION,
        usage="%(prog)s [窗口名或编号] | new 名称 [--parent 编号] [--cwd 目录] | start | list",
        description="Ctrl+b c 新建，Ctrl+b , 改名，Ctrl+b g 协作图，Ctrl+b G 显示/隐藏侧栏，Ctrl+b d 离开。",
    )
    cli.add_argument("action", nargs="?", default="attach")
    cli.add_argument("target", nargs="?")
    cli.add_argument("--cwd")
    cli.add_argument("--parent")
    opt = cli.parse_args()
    act = opt.action
    if act == "list":
        if exists():
            menu(mains())
        else:
            print("还没有启动 " + SESSION)
        return
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if act == "tab" and AGY and opt.target:
        matches = [
            r
            for r in compose(mains(True), desktop(period()))
            if tab_id(r) == opt.target
        ]
        if len(matches) == 1:
            return focus(matches[0])
        raise ValueError("窗口已变化，请刷新")
    if act == "sync":
        return sync()
    if act == "cleanup":
        return sync(True)
    if act == "toggle":
        return toggle()
    if act == "create":
        return wizard()
    if act == "draft" and opt.target:
        return draft(opt.target)
    if act in ("sidebar", "graph", "view"):
        import graph

        if act == "view" and opt.target:
            return graph.view(opt.target)
        return graph.run(act == "sidebar")
    if act == "new":
        if not opt.target:
            cli.error("请填写窗口名称")
        create(opt.target, opt.parent, opt.cwd)
        return menu(mains())
    if act not in ("start", "attach"):
        if opt.target:
            cli.error("多余参数")
        opt.target = act
    if act != "start" and not sys.stdin.isatty():
        cli.error("请在交互式终端启动")
    if not exists():
        create(opt.target or TITLE, opt.parent, opt.cwd)
    else:
        sync()
        if opt.target:
            select(pick(opt.target, mains()))
    if act == "start" or os.getenv("TMUX", "").split(",")[0] == str(SOCK):
        return
    cmd = TM + ["attach-session", "-t", "=" + SESSION]
    os.execv(cmd[0], cmd)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, KeyboardInterrupt, EOFError) as exc:
        print(SESSION, str(exc), file=sys.stderr)
        if sys.argv[1:2] in (["draft"], ["create"]):
            time.sleep(2)
        sys.exit(1)
