"""Fixtures only. Never attach a tmux client or contact a live desktop."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import desk
import graph


def pane(index, parent="", sid=""):
    return {
        "window_id": "@" + str(index),
        "pane_id": "%" + str(index),
        "window_index": str(index),
        "window_name": f"Example {index}",
        "window_active": "0",
        "@app_sid": sid,
        "@parent": parent,
        "@badge": "",
        "prompt": "0",
        "busy": "0",
    }


class DeskTests(unittest.TestCase):
    def test_runner_colors(self):
        env = {"TERM": "dumb", "CODEX_CI": "1", "NO_COLOR": "1", "COLORTERM": ""}
        desk.interactive_colors(env)
        self.assertEqual(env, {"TERM": "xterm-256color", "COLORTERM": "truecolor"})

    def test_preserve_terminal_preference(self):
        env = {"TERM": "xterm-256color", "NO_COLOR": "1"}
        desk.interactive_colors(env)
        self.assertEqual(env["NO_COLOR"], "1")

    def test_tree(self):
        rows = desk.compose([pane(1, "@0"), pane(0), pane(2, "@0"), pane(3, "@2")], {})
        self.assertEqual(
            [(r["id"], r["branch"]) for r in rows],
            [("@0", ""), ("@1", "├─"), ("@2", "└─"), ("@3", "  └─")],
        )
        self.assertEqual(len(desk.compose([pane(0, "@1"), pane(1, "@0")], {})), 2)

    @patch.object(desk, "AGY", False)
    def test_isolation(self):
        with patch.object(desk.subprocess, "run", side_effect=AssertionError):
            self.assertEqual(desk.desktop("24h"), {})
        self.assertEqual(len(desk.compose([pane(0)], {"seats": [{}]})), 1)
        with self.assertRaises(ValueError):
            desk.target_of({"sid": "example"})

    @patch.object(desk, "AGY", True)
    def test_app_viewer_matches_id(self):
        seat = {
            "id": "sample",
            "name": "Sample",
            "sid": "fixture",
            "status": "working",
            "parent": "",
        }
        rows = desk.compose([pane(0), pane(1, sid="fixture")], {"seats": [seat]})
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["index"], "1")
        self.assertEqual(rows[1]["status"], "running")
        with self.assertRaises(ValueError):
            desk.target_of({"sid": ""})
        with self.assertRaises(ValueError):
            desk.app_seat("../outside")

    def test_busy_and_confirm(self):
        a, b = pane(0), pane(1)
        a.update(busy="2", prompt="1")
        b.update(busy="3")
        self.assertEqual(
            [r["status"] for r in desk.compose([a, b], {})], ["confirm", "running"]
        )
        with self.assertRaises(ValueError):
            desk.pick("@4", [dict(a, window_name="@4")])

    @patch.object(desk, "AGY", True)
    @patch.object(desk, "KIND", "agy")
    def test_draft_never_submits(self):
        a = dict(pane(0), pane_in_mode="0", input="1", pane_current_command="agy")
        with (
            patch.object(desk, "mains", return_value=[a]),
            patch("builtins.input", return_value="sample"),
            patch.object(desk, "tm") as tm,
            patch.object(desk, "notify"),
        ):
            desk.draft("@0")
            self.assertEqual(
                [c.args[0] for c in tm.call_args_list],
                ["load-buffer", "paste-buffer", "delete-buffer", "select-pane"],
            )
            a["prompt"] = "1"
            with self.assertRaises(ValueError):
                desk.draft("@0")

    def test_status_ranges(self):
        rows = desk.compose([pane(i) for i in range(20)], {})
        rows[1]["name"] = "#(example);"
        lines = desk.tab_lines(rows, 145)
        self.assertGreater(len(lines), 1)
        self.assertLessEqual(len(lines), 5)
        content = "".join(lines)
        self.assertNotIn("#(", content)
        for row in rows:
            self.assertIn("range=window|" + row["index"] + ",", content)
        rows[1]["active"] = True
        self.assertEqual(lines, desk.tab_lines(rows, 145))
        rows[1].pop("window")
        self.assertIn(
            "range=user|" + desk.tab_id(rows[1]), "".join(desk.tab_lines(rows, 145))
        )
        overflow = desk.tab_lines(rows, 45)
        self.assertEqual(len(overflow), 5)
        self.assertIn("协作图", overflow[-1])

    @patch.object(desk, "tm")
    def test_single_status_line(self, tm):
        rows = desk.compose([pane(0)], {})
        desk.update_tabs(rows, 145)
        self.assertEqual(tm.call_args.args[-2:], ("status", "on"))

    @patch.object(desk.time, "sleep")
    @patch.object(desk, "tm")
    def test_switch_waits_for_chat(self, tm, sleep):
        tm.side_effect = ["0", "28", ""]
        desk.show_app_window("@2")
        self.assertEqual(
            [c.args[0] for c in tm.call_args_list],
            ["list-panes", "list-panes", "select-window"],
        )
        sleep.assert_called_once()

    def test_input_width(self):
        self.assertEqual(graph.wrap_input("中a文", 2, 4), (["中a", "文"], (1, 0)))
        self.assertEqual(graph.wrap_input("q\n中文", 4, 8), (["q", "中文"], (1, 4)))

    @patch.object(desk, "notify")
    @patch.object(desk, "app_seat")
    def test_app_send(self, lookup, notify):
        api = Mock()
        api.resolve.return_value = (1, True, "")
        seat = {"id": "example"}
        drivers = Mock(antigravity=api)
        with (
            patch.dict("sys.modules", {"agentkit.wake_drivers": drivers}),
            patch("sys.path", []),
        ):
            lookup.return_value = {"id": "other"}
            with self.assertRaises(ValueError):
                desk.send_app("fixture", seat, "test")
            api.resolve.assert_not_called()
            lookup.return_value = seat
            api.conversation_state.return_value = "busy"
            with self.assertRaises(ValueError):
                desk.send_app("fixture", seat, "test")
            api.send.assert_not_called()
            api.conversation_state.return_value = "idle"
            desk.send_app("fixture", seat, "test")
            api.send.assert_called_once_with(1, "fixture", "test")
            notify.assert_called_once()

    def test_viewer(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "test"
            p.write_text(
                "\n".join(
                    json.dumps({"type": k, "content": v})
                    for k, v in [
                        ("USER_INPUT", "abc"),
                        ("GENERIC", "tool"),
                        ("PLANNER_RESPONSE", "xyz"),
                    ]
                )
            )
            text = " ".join(graph.transcript(p, 20))
            self.assertNotIn("tool", text)
            self.assertIn("abc", text)
            self.assertIn("xyz", text)
        self.assertEqual(graph.disp_width(graph.pad_text("样例", 3)), 3)
        self.assertNotIn("\x1b", desk.clean("\x1b[31m"))


if __name__ == "__main__":
    unittest.main()
