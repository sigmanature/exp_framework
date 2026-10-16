"""实验启动延时：配置 delay 解析、调度器对延时队首的处理、start-now。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
os.environ.setdefault("EXP_SCHED_PIDFILE", "/tmp/expf_delay_test.pid")

import exp_framework.utils.exp_lock as lockmod
import exp_framework.scheduler as sched
from exp_framework import queue_control as qc
from exp_framework.experiment.config import parse_delay

P, D = "pixel", "delay-dev"


def _iso(dt):
    return dt.isoformat(timespec="seconds")


def _spec(exp_id, delay_s=0):
    s = {"exp_id": exp_id, "out_base": "/out", "run_dir": f"/out/{exp_id}",
         "config_path": f"/specs/{exp_id}.json"}
    if delay_s:
        s["not_before"] = _iso(datetime.now(timezone.utc)
                               + timedelta(seconds=delay_s))
    return s


class ParseDelayTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(parse_delay(None), 0)
        self.assertEqual(parse_delay(0), 0)
        self.assertEqual(parse_delay(90), 90)
        self.assertEqual(parse_delay("90"), 90)
        self.assertEqual(parse_delay("90s"), 90)
        self.assertEqual(parse_delay("40m"), 2400)
        self.assertEqual(parse_delay("1.5h"), 5400)

    def test_invalid_rejected(self):
        for bad in ("abc", "10d", "-5", True, -1):
            with self.assertRaises(ValueError, msg=bad):
                parse_delay(bad)


class DelayQueueTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="expf_delay_")
        lockmod.CURSOR_FILE = Path(self._tmp) / "run_cursor.json"
        lockmod.LOCK_FILE = Path(self._tmp) / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = Path(self._tmp) / "hist.json"
        sched.PIDFILE = Path(self._tmp) / "sched.pid"

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _tick(self):
        fake = mock.Mock()
        fake.pid = 4242
        with mock.patch.object(sched, "_spawn_runner",
                               return_value=fake) as sp:
            sched.tick()
        return sp

    def test_delayed_head_blocks_queue(self):
        lockmod.exp_lock_enqueue(P, D, _spec("a", delay_s=3600))
        lockmod.exp_lock_enqueue(P, D, _spec("b"))
        sp = self._tick()
        sp.assert_not_called()          # 不拉起 a，也不越过 a 拉起 b
        self.assertTrue(lockmod.is_delayed(lockmod.exp_lock_peek(P, D)))

    def test_expired_delay_launches(self):
        lockmod.exp_lock_enqueue(P, D, _spec("a", delay_s=-1))
        self.assertFalse(lockmod.is_delayed(lockmod.exp_lock_peek(P, D)))
        self.assertEqual(self._tick().call_count, 1)

    def test_start_now(self):
        lockmod.exp_lock_enqueue(P, D, _spec("a", delay_s=3600))
        lockmod.exp_lock_enqueue(P, D, _spec("b"))
        self.assertEqual(qc.start_now("a"), "started")
        self.assertEqual(qc.start_now("a"), "not-delayed")
        self.assertEqual(qc.start_now("nope"), "error:not-found")
        self.assertEqual(self._tick().call_count, 1)  # 现在拉起的是 a
        self.assertEqual(lockmod.exp_lock_peek(P, D)["launch_pid"], 4242)
        self.assertEqual(lockmod.exp_lock_peek(P, D)["exp_id"], "a")

    def test_start_now_on_later_item_keeps_fifo(self):
        lockmod.exp_lock_enqueue(P, D, _spec("a", delay_s=3600))
        lockmod.exp_lock_enqueue(P, D, _spec("b", delay_s=3600))
        qc.start_now("b")               # b 不延时了，但 a 仍在队首延时
        self._tick().assert_not_called()

    def test_cli_enqueue_delay(self):
        from exp_framework import cli
        cfg = Path(self._tmp) / "c.json"
        cfg.write_text(json.dumps({"config_version": 2, "delay": "30m", "config": {
            "exp_ctx": {"exp_name": "t", "platform": P},
            "backend": {"name": "prepare_only", "config": {}}}}))
        with mock.patch.object(cli, "SPEC_ROOT", Path(self._tmp) / "specs"), \
                mock.patch.object(cli, "_ensure"):
            self.assertEqual(cli.main(["enqueue", "--config", str(cfg),
                                       "--serial", D]), 0)
            item = lockmod.exp_lock_peek(P, D)
            left = (datetime.fromisoformat(item["not_before"])
                    - datetime.now(timezone.utc)).total_seconds()
            self.assertTrue(1700 < left <= 1800, left)
            # --delay 覆盖配置；格式错误拒绝入队
            self.assertEqual(cli.main(["enqueue", "--config", str(cfg),
                                       "--serial", D, "--delay", "x"]), 2)


if __name__ == "__main__":
    unittest.main()
