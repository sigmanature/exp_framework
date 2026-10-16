"""周期采样的心跳线程：采样会话结束（local_stop 置位）后必须马上退出。

以前它只响应 combined_stop，而 `CycleSample.stop()` 故意不去置位 combined_stop（那会让 manifest 被记成 stopped），
结果心跳线程既不退出，`stop()` 里 `t.join(timeout=10)` 还每次白等满 10 秒。
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.experiment.sampler import StopEvent  # noqa: E402
from exp_framework.utils import cycle_sample  # noqa: E402

CFG = {"interval_s": 1, "probes": [{"name": "vmstat", "kind": "cmd", "cmd": "cat /proc/vmstat", "out": "v.csv"}]}


def _start(stop_event, touches):
    with mock.patch.object(cycle_sample, "visible_probes", return_value=CFG["probes"]), \
            mock.patch.object(cycle_sample, "build_probe_script", return_value="#!/bin/sh\n"), \
            mock.patch.object(cycle_sample, "_start_device_sampler"), \
            mock.patch.object(cycle_sample, "_adb", side_effect=lambda s, cmd, **k: touches.append(cmd) or ""), \
            mock.patch.object(cycle_sample, "_hb_file", return_value="/tmp/hb"):
        return cycle_sample.start_cycle_probes("dev", Path("/tmp"), CFG, stop_event)


class HeartbeatStopsTest(unittest.TestCase):
    def setUp(self):
        self.combined, self.global_stop, self.local_stop = StopEvent(), threading.Event(), threading.Event()
        self.combined.add(self.global_stop)
        self.combined.add(self.local_stop)           # 和 SamplerSession 里一样的组合
        self.touches = []

    def _stopped_within(self, hb, seconds=2.0):
        hb.join(timeout=seconds)
        return not hb.is_alive()

    def test_it_beats_while_the_session_is_running(self):
        (hb,) = _start(self.combined, self.touches)
        self.addCleanup(self.local_stop.set)
        time.sleep(0.3)
        self.assertTrue(hb.is_alive())
        self.assertEqual(len(self.touches), 1, "启动即 touch 一次")
        self.assertIn("touch /tmp/hb", self.touches[0])

    def test_local_stop_ends_it_promptly_without_touching_the_global_stop(self):
        """这是 CycleSample.stop() 实际做的事：只置位本会话的 local_stop。"""
        (hb,) = _start(self.combined, self.touches)
        started = time.monotonic()
        self.local_stop.set()
        self.assertTrue(self._stopped_within(hb), "local_stop 置位后心跳线程还活着")
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(self.global_stop.is_set(), "不能因为停心跳就把全局 stop 置位（会让 manifest 记成 stopped）")

    def test_the_global_stop_still_ends_it(self):
        (hb,) = _start(self.combined, self.touches)
        self.global_stop.set()
        self.assertTrue(self._stopped_within(hb))

    def test_setting_the_whole_combined_event_still_works(self):
        (hb,) = _start(self.combined, self.touches)
        self.combined.set()
        self.assertTrue(self._stopped_within(hb))

    def test_a_plain_threading_event_works_too(self):
        plain = threading.Event()
        (hb,) = _start(plain, self.touches)
        plain.set()
        self.assertTrue(self._stopped_within(hb))

    def test_no_touch_happens_after_the_stop(self):
        (hb,) = _start(self.combined, self.touches)
        self.local_stop.set()
        self.assertTrue(self._stopped_within(hb))
        n = len(self.touches)
        time.sleep(0.3)
        self.assertEqual(len(self.touches), n)


if __name__ == "__main__":
    unittest.main()
