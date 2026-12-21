"""Fixtures only. Never attach a tmux client or contact a live desktop."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
