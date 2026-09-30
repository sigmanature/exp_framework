"""RunMonitor 单测：workload 阶段门（轮间不判停滞）+ 停滞升级路径。"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment.monitor import RunMonitor, derive_progress_timeout
from exp_framework.experiment.session import RunSession


class _FakeBackend:
    backend_config = {"burst_size": 4, "max_cycles": 15,
                      "hold_ms": 15, "launch_gap_ms": 15,
                      "cycle_sleep_ms": 1000}

    def __init__(self):
        self.counter = 0

    def progress(self):
        return self.counter, f"cycle={self.counter}/15"

    def evidence(self, code):
        return ["hang_snapshot.log"]

    def stop_device(self):
        pass

    def force_kill_device(self, grace_s=0):
        pass


def _session(exp_id="exp-t"):
    return RunSession("pixel", "dev", exp_id, Path("/tmp/x"))


class TestRunMonitor(unittest.TestCase):
    @mock.patch("exp_framework.experiment.session.RunSession.heartbeat")
    @mock.patch("exp_framework.experiment.session.RunSession.progress")
    def test_stall_only_within_workload(self, m_progress, m_hb):
        """轮间（非 workload）停滞不触发升级；workload 内停滞才升。"""
        stop = threading.Event()
        mon = RunMonitor(_session(), _FakeBackend(), stop,
                         timeout_s=0.2, poll_s=0.05)
        mon._last_counter = 0
        mon._stall_since = time.monotonic() - 10  # 模拟已停滞很久
        mon._loop_once_for_test = True  # 直接单拍调用内部逻辑
        # 非 workload：即使 stale 也不 escalate
        mon._in_workload = False
        mon._check_tick()
        self.assertFalse(mon.escalated)
        # workload：停滞超时 → escalate
        mon._in_workload = True
        mon._check_tick()
        self.assertTrue(mon.escalated)
        self.assertTrue(stop.is_set())

    @mock.patch("exp_framework.experiment.session.RunSession.heartbeat")
    def test_derive_uses_backend_config(self, _m):
        t = derive_progress_timeout({"burst_size": 4, "max_cycles": 15})
        # budget=15*(4*10.03+1)+120≈732; *3≈2196 > fallback1500
        self.assertGreaterEqual(t, 1500.0)
        self.assertLess(t, 2600.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)