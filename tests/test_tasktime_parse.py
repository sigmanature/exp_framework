"""tasktime 解析与设备目标解析的单元测试。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework import transport  # noqa: E402
from exp_framework.experiment.samplers.tasktime import (  # noqa: E402
    TasktimeTarget, _finish_tasktime)
from exp_framework.utils import device_targets  # noqa: E402

RAW = """Tracing running time of PIDs: 97; reclaim is system-wide ... Ctrl-C to stop
libbpf: elf: skipping unrecognized data section(41) .comment
PID       running(ms)
97        100.000
83        5.000

reclaim (system-wide)  count       total(ms)    avg(us)      max(us)
direct                 1           0.100        100.000     100.000
memcg                  0           0.000        0.000       0.000
node                   0           0.000        0.000       0.000

kswapd wall (nid = 0) episodes = 2
  total = 3000 us, max = 2000 us
     usecs               : count    distribution
       512 -> 1023       : 1        |****|
      1024 -> 2047       : 1        |****|

kswapd running (nid = 0) episodes = 2
  total = 2500 us, max = 1500 us

kswapd runnable (nid = 0) episodes = 2
  total = 500 us, max = 300 us

PID       running(ms)
97        250.500
83        6.000

reclaim (system-wide)  count       total(ms)    avg(us)      max(us)
direct                 2           0.300        150.000     200.000
memcg                  0           0.000        0.000       0.000
node                   0           0.000        0.000       0.000

kswapd wall (nid = 0) episodes = 1
  total = 1000 us, max = 1000 us

kswapd running (nid = 0) episodes = 1
  total = 900 us, max = 900 us

kswapd runnable (nid = 0) episodes = 1
  total = 100 us, max = 100 us
"""


class TasktimeParseTest(unittest.TestCase):
    def test_deltas_and_histograms(self):
        report = _finish_tasktime(RAW, [TasktimeTarget("kswapd0", 97),
                                        TasktimeTarget("kcompactd0", 83)])
        self.assertIn("97   150.500   kswapd0", report)
        self.assertIn("83   1.000   kcompactd0", report)
        direct = next(l for l in report.splitlines() if l.startswith("direct "))
        self.assertEqual(direct.split()[1:],
                         ["1", "0.200", "200.000", "200.000"])

        # bucket 行不能被当成 PID
        self.assertNotIn("512", report)
        self.assertNotIn("1023", report)

        # 直方图跨 interval 求和；max 取最大
        self.assertIn("wall         0          3      4.000", report)
        self.assertIn("running      0          3      3.400", report)
        self.assertIn("runnable     0          3      0.600", report)

    def test_empty_output(self):
        self.assertEqual(_finish_tasktime("", []), "")
        self.assertEqual(_finish_tasktime("no samples\n", []), "")


class DeviceTargetsTest(unittest.TestCase):
    def test_resolve_once(self):
        def shell(serial, cmd, **kw):
            if "pgrep -x kswapd0" in cmd:
                return "97\n"
            if cmd.startswith("test -d /proc/97"):
                return "1\n"
            return ""

        with mock.patch.object(transport, "shell_root", shell, create=True):
            got = device_targets.resolve_names("SER", ["kswapd0"])
        self.assertEqual([(r.name, r.pid) for r in got], [("kswapd0", 97)])

    def test_missing_strict_raises(self):
        with mock.patch.object(transport, "shell_root",
                               lambda *a, **k: "", create=True):
            got = device_targets.resolve_names("SER", ["ghost"], strict=False)
            self.assertIsNone(got[0].pid)
            with self.assertRaises(RuntimeError):
                device_targets.resolve_names("SER", ["ghost"], strict=True)

    def test_wait_appear(self):
        calls = {"n": 0}

        def shell(serial, cmd, **kw):
            if "pgrep -x late" in cmd:
                calls["n"] += 1
                return "123\n" if calls["n"] >= 2 else ""
            if cmd.startswith("test -d /proc/123"):
                return "1\n"
            return ""

        with mock.patch.object(transport, "shell_root", shell, create=True):
            got = device_targets.resolve_names("SER", ["late"], wait_s=2)
        self.assertEqual(got[0].pid, 123)
        self.assertGreaterEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
