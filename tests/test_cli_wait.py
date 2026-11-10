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
                                  poll_s=0.01, timeout=timeout, json=json_out,
                                  lines=5, no_log=False)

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


    def test_block_reports_rounds_backend_and_failure_context(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        (d / "run_manifest.json").write_text(json.dumps({
            "start_host_ts": 1000, "end_host_ts": 1240,
            "rounds_done": 1, "rounds_total": 1,
            "rounds_valid": 0, "rounds_invalid": 1,
            "samples": 0, "sample_errors": 0,
            "backend_rounds_planned": 3, "backend_rounds_done": 3,
            "backend_rounds_valid": 0,
            "backend_rounds": [
                {"round": 1, "of": 3, "valid": False, "wall": "1.1s"},
                {"round": 2, "of": 3, "valid": False, "wall": "1.0s"},
                {"round": 3, "of": 3, "valid": False, "wall": "1.1s"},
            ],
        }), encoding="utf-8")
        (d / "runner.log").write_text("head\nboom line\n", encoding="utf-8")
        row = {"exp_id": "x", "state": "failed",
               "outcome": {"reason_code": "crash",
                           "reason_detail": "all_backend_rounds_failed"},
               "run_dir": str(d)}
        out = io.StringIO()
        with mock.patch.object(cli, "_resolve_item",
                               side_effect=lambda e, p, s: {"exp_id": e}), \
                mock.patch.object(cli, "_find_run_row", return_value=row), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            rc = cli.cmd_wait(self.args(["x"]))
        text = out.getvalue()
        self.assertEqual(rc, 3)
        self.assertIn("[wait] x failed crash (4m00s)", text)
        self.assertIn("rounds 1/1 (valid 0, invalid 1)", text)
        self.assertIn("backend 0/3 valid", text)
        self.assertIn("round 1/3 FAIL 1.1s", text)
        self.assertIn("reason: all_backend_rounds_failed", text)
        self.assertIn("log| boom line", text)
        self.assertIn(f"run_dir: {d}", text)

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
