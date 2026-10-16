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

class TestRunMonitorErrorPaths(unittest.TestCase):
    """报错路径必须可见且不拖垮监控线程。

    回归背景：monitor.py 曾缺 `import sys`，这两条路径一执行就 NameError——
    监控链路自己的故障反而把真正的错误吞掉，而此前没有任何测试覆盖它们。"""

    def _mon(self, backend=None):
        mon = RunMonitor(_session("exp-err"), backend or _FakeBackend(), threading.Event(),
                         timeout_s=100, poll_s=0.05)
        mon._in_workload = True
        return mon

    @mock.patch("exp_framework.experiment.session.RunSession.heartbeat")
    def test_probe_failure_is_visible_and_does_not_count_as_progress(self, _hb):
        import contextlib
        import io
        b = _FakeBackend()
        b.progress = mock.Mock(side_effect=RuntimeError("probe boom"))
        mon = self._mon(b)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            mon._check_tick()                         # 不抛
        self.assertIn("progress() failed: probe boom", err.getvalue())
        self.assertIn("exp-err", err.getvalue())
        self.assertIsNone(mon._last_counter, "探针故障不算进展")
        self.assertFalse(mon.escalated, "探针故障本身不触发停滞升级")

    @mock.patch("exp_framework.experiment.session.RunSession.progress",
                side_effect=OSError("cursor write failed"))
    @mock.patch("exp_framework.experiment.session.RunSession.heartbeat",
                side_effect=OSError("heartbeat write failed"))
    def test_session_write_failures_are_logged_not_raised(self, _hb, _pg):
        import contextlib
        import io
        mon = self._mon()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            mon._check_tick()                         # 心跳和进展写入都失败：不抛、不停监控
        out = err.getvalue()
        self.assertIn("heartbeat failed: heartbeat write failed", out)
        self.assertIn("progress failed: cursor write failed", out)

    @mock.patch("exp_framework.experiment.session.RunSession.heartbeat")
    def test_backend_without_progress_only_keeps_alive(self, hb):
        class NoProgress:
            backend_config = {}
        mon = self._mon(NoProgress())
        mon._check_tick()
        hb.assert_called_once()
        self.assertFalse(mon.escalated)
        self.assertIsNone(mon._last_counter)


if __name__ == "__main__":
    unittest.main(verbosity=2)
