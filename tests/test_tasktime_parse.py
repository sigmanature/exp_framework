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

    def test_kswapd_bucket_percentiles(self):
        report = _finish_tasktime(RAW, [TasktimeTarget("kswapd0", 97)])
        self.assertIn("p50_ms", report)
        wall = next(l for l in report.splitlines() if l.startswith("wall "))
        self.assertEqual(wall.split()[-3:], ["1.023", "2.047", "2.047"])

    def test_hist_objects_selects_sections(self):
        block = """
tgid = 0 (all) kind = direct reclaim  count = 1
 wall total = 1000 us, max = 1000 us
     usecs               : count    distribution
       512 -> 1023       : 1        |****|
 sleep total = 0 us (wall - running - runnable)
"""
        raw = "PID       running(ms)\n97  1.0\n" + block
        only_direct = _finish_tasktime(raw, [], hist_objects=("direct",))
        self.assertIn("direct reclaim aggregate (all tgids, -A)", only_direct)
        self.assertNotIn("kswapd busy windows", only_direct)
        only_kswapd = _finish_tasktime(
            RAW, [TasktimeTarget("kswapd0", 97)], hist_objects=("kswapd",))
        self.assertIn("kswapd busy windows", only_kswapd)
        self.assertNotIn("direct reclaim aggregate", only_kswapd)

    def test_aggregate_direct_reclaim_block(self):
        block = """
tgid = 0 (all) kind = direct reclaim  count = 3
 wall total = 10000 us, max = 5000 us
     usecs               : count    distribution
       512 -> 1023       : 1        |****|
      1024 -> 2047       : 1        |****|
      4096 -> 8191       : 1        |****|
 running total = 7000 us, max = 3500 us
     usecs               : count    distribution
       512 -> 1023       : 1        |****|
      1024 -> 2047       : 1        |****|
      4096 -> 8191       : 1        |****|
 runnable total = 1000 us, max = 500 us
     usecs               : count    distribution
       512 -> 1023       : 1        |****|
 sleep total = 2000 us (wall - running - runnable)
"""
        report = _finish_tasktime(
            "PID       running(ms)\n97  1.0\n" + block + block, [])
        self.assertIn("direct reclaim aggregate (all tgids, -A)", report)
        self.assertIn("intervals=2 events=6 wall=0.020", report)
        self.assertIn("wall     total=    0.020s max=    5.000ms "
                      "p50~2.047ms p90~8.191ms p99~8.191ms", report)
        self.assertIn("running  total=    0.014s max=    3.500ms", report)
        self.assertIn("runnable total=    0.002s max=    0.500ms", report)
        self.assertIn("sleep    total=    0.004s", report)
        self.assertIn("on_cpu   running=0.014s (70.0% of wall)", report)
        self.assertIn("off_cpu  wall-running=0.006s (30.0%) "
                      "[runnable=0.002s (10.0%), sleep=0.004s (20.0%)]",
                      report)

    def test_empty_output(self):
        self.assertEqual(_finish_tasktime("", []), "")
        self.assertEqual(_finish_tasktime("no samples\n", []), "")

    def test_agg_flag_is_passed_to_device_argv(self):
        from exp_framework.experiment.samplers import tasktime as tt
        with mock.patch.object(tt.exec_proc, "start") as start:
            tt._start_tasktime("SER", "95", interval_s=2, hist=True,
                               binary="/bin/tasktime", agg=True)
        argv = start.call_args[0][4]
        self.assertEqual(argv, ["-p", "95", "-H", "-A", "2"])


class DeviceTargetsTest(unittest.TestCase):
    def test_one_shot_uses_one_adb(self):
        calls = []

        def shell(serial, cmd, **kw):
            calls.append(cmd)
            return "97\n" if "pgrep -x kswapd0" in cmd else ""

        with mock.patch.object(transport, "shell_root", shell, create=True):
            got = device_targets.resolve_names("SER", ["kswapd0"])
        self.assertEqual([(r.name, r.pid) for r in got], [("kswapd0", 97)])
        self.assertEqual(len(calls), 1)

    def test_missing_strict_raises(self):
        with mock.patch.object(transport, "shell_root",
                               lambda *a, **k: "", create=True):
            got = device_targets.resolve_names("SER", ["ghost"], strict=False)
            self.assertIsNone(got[0].pid)
            with self.assertRaises(RuntimeError):
                device_targets.resolve_names("SER", ["ghost"], strict=True)

    def test_wait_polls_on_device_in_one_adb(self):
        calls = []

        def shell(serial, cmd, **kw):
            calls.append(cmd)
            return "123\n" if "pgrep -x late" in cmd else ""

        with mock.patch.object(transport, "shell_root", shell, create=True):
            got = device_targets.resolve_names("SER", ["late"], wait_s=2,
                                               poll_s=0.05)
        self.assertEqual(got[0].pid, 123)
        self.assertEqual(len(calls), 1)
        self.assertIn("while [ $i -lt 41 ]", calls[0])
        self.assertIn("usleep 50000", calls[0])

    def test_wait_timeout_is_one_adb(self):
        calls = []

        def shell(serial, cmd, **kw):
            calls.append(cmd)
            return ""

        with mock.patch.object(transport, "shell_root", shell, create=True):
            got = device_targets.resolve_names("SER", ["ghost"], wait_s=1,
                                               strict=False)
        self.assertIsNone(got[0].pid)
        probes = [c for c in calls if "while [ $i" in c]
        self.assertEqual(len(probes), 1)
        self.assertIn("usleep 50000", probes[0])

    def test_pidfile(self):
        def shell(serial, cmd, **kw):
            return "321\n" if "cat /tmp/t.pid" in cmd else ""

        with mock.patch.object(transport, "shell_root", shell, create=True):
            got = device_targets.resolve_targets(
                "SER", [device_targets.TargetSpec("pidfile", "/tmp/t.pid")])
        self.assertEqual(got[0].pid, 321)


if __name__ == "__main__":
    unittest.main()
