"""expf wait：等到指定实验全部终态（不是"设备空闲"）。"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework import cli  # noqa: E402


class WaitTest(unittest.TestCase):
    def args(self, ids, *, timeout=0.0, json_out=False):
        return argparse.Namespace(exp_ids=list(ids), serial=None, platform=None,
                                  poll_s=0.01, timeout=timeout, json=json_out)

    def test_returns_zero_when_all_terminal(self):
        states = {"a": "done", "b": "running"}
        calls = {"n": 0}

        def find(exp_id, platform, serial):
            if exp_id == "b":
                calls["n"] += 1
                if calls["n"] >= 2:
                    states["b"] = "done"
            out = {"reason_code": "ok" if states[exp_id] == "done" else "oom"}
            return {"exp_id": exp_id, "state": states[exp_id],
                    "outcome": out, "run_dir": f"/runs/{exp_id}"}

        out = io.StringIO()
        with mock.patch.object(cli, "_resolve_item",
                               side_effect=lambda e, p, s: {"exp_id": e}), \
                mock.patch.object(cli, "_find_run_row", side_effect=find), \
                contextlib.redirect_stdout(out):
            rc = cli.cmd_wait(self.args(["a", "b"]))
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("[wait] a done ok", text)
        self.assertIn("[wait] b done ok", text)

    def test_timeout_reports_pending_and_returns_one(self):
        find = lambda e, p, s: {"exp_id": e, "state": "running", "outcome": {}}
        err = io.StringIO()
        with mock.patch.object(cli, "_resolve_item",
                               side_effect=lambda e, p, s: {"exp_id": e}), \
                mock.patch.object(cli, "_find_run_row", side_effect=find), \
                contextlib.redirect_stderr(err):
            rc = cli.cmd_wait(self.args(["a"], timeout=0.05))
        self.assertEqual(rc, 1)
        self.assertIn("超时", err.getvalue())
        self.assertIn("a", err.getvalue())

    def test_unknown_exp_id_returns_two(self):
        err = io.StringIO()
        with mock.patch.object(cli, "_resolve_item", return_value=None), \
                contextlib.redirect_stderr(err):
            rc = cli.cmd_wait(self.args(["nope"]))
        self.assertEqual(rc, 2)
        self.assertIn("找不到", err.getvalue())

    def test_terminal_but_failed_returns_three(self):
        find = lambda e, p, s: {"exp_id": e, "state": "failed",
                                "outcome": {"reason_code": "crash"},
                                "run_dir": "/runs/x"}
        err = io.StringIO()
        with mock.patch.object(cli, "_resolve_item",
                               side_effect=lambda e, p, s: {"exp_id": e}), \
                mock.patch.object(cli, "_find_run_row", side_effect=find), \
                contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = cli.cmd_wait(self.args(["x"]))
        self.assertEqual(rc, 3)
        self.assertIn("没有成功", err.getvalue())

    def test_json_shape(self):
        find = lambda e, p, s: {"exp_id": e, "state": "done",
                                "outcome": {"reason_code": "ok",
                                            "reason_detail": "ok"},
                                "run_dir": "/runs/x"}
        out = io.StringIO()
        with mock.patch.object(cli, "_resolve_item",
                               side_effect=lambda e, p, s: {"exp_id": e}), \
                mock.patch.object(cli, "_find_run_row", side_effect=find), \
                contextlib.redirect_stdout(out):
            rc = cli.cmd_wait(self.args(["x"], json_out=True))
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["all_terminal"])
        self.assertEqual(payload["runs"][0]["exp_id"], "x")
        self.assertEqual(payload["runs"][0]["reason_code"], "ok")
        self.assertEqual(payload["runs"][0]["run_dir"], "/runs/x")


if __name__ == "__main__":
    unittest.main(verbosity=2)
