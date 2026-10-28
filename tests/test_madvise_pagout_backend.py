"""madvise_pagout 后端 framework_stop 单测（adb 全 mock）。"""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.backend  # noqa: E402,F401  (register side effect)
from exp_framework.backend import madvise_pagout as mp  # noqa: E402
from exp_framework.experiment.experiment import create_experiment  # noqa: E402


class FakeDevice:
    """记录 shell_root 命令；system_server 状态可模拟消失/恢复。"""

    def __init__(self):
        self.cmds = []
        self.bench_cmds = []
        self.bench_output = ""
        self.running = True
        self.zram_size = "8589934592"
        self.thp16k = "always"
        self.bypass = "1"
        self.zram_alg = "lzo-rle"
        self.ignore_stop = False
        self.start_restores = True

    def __call__(self, serial, cmd, timeout_s=30, check=False, **kwargs):
        self.cmds.append(cmd)
        if "madvise_pagout_bench" in cmd or "apbench" in cmd:
            self.bench_cmds.append(cmd)
            return self.bench_output
        if cmd == "stop":
            if not self.ignore_stop:
                self.running = False
            return ""
        if cmd == "start":
            if self.start_restores:
                self.running = True
            return ""
        if cmd == "pidof system_server":
            return "1572\n" if self.running else ""
        if cmd.startswith("cat /sys/block/zram0/disksize"):
            return self.zram_size + "\n"
        if cmd.startswith("cat /sys/block/zram0/comp_algorithm"):
            return f"[{self.zram_alg}] lzo lz4 zstd\n"
        if cmd.startswith("cat /proc/sys/vm/zram_multi_pages_bypass"):
            return self.bypass + "\n"
        if cmd.startswith("cat /sys/kernel/mm/transparent_hugepage/"
                          "hugepages-16kB/enabled"):
            return f"always inherit madvise [{self.thp16k}]\n"
        if cmd.startswith("echo 1 > /sys/block/zram0/reset"):
            self.zram_size = "0"
            return ""
        if cmd.startswith("cat /sys/block/zram0/multi_pages_stat"):
            return "order2_large_pages 0\n"
        return ""


class FrameworkStopTest(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(self.enterContext(
            tempfile.TemporaryDirectory(prefix="expf_madvise_")))
        self.stop = threading.Event()
        self.exp = create_experiment("madvise_pagout", {}, {}, "S",
                                     self.tmp, self.stop)
        self.dev = FakeDevice()
        for patcher in (
                mock.patch.object(mp.transport, "shell_root",
                                  side_effect=self.dev),
                mock.patch.object(mp.time, "sleep"),
                mock.patch.object(self.exp, "_lock_max"),
                mock.patch.object(self.exp, "_build_and_push_bench")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.exp.backend_config = {
            "group": "16k_kcompressd", "rounds": 1, "pin_cpu": "80"}

    def _prepare(self, **extra):
        self.exp.backend_config.update(extra)
        return self.exp.prepare()

    def test_default_off_does_not_touch_framework(self):
        meta = self._prepare()
        self.assertIs(meta["framework_stopped"], False)
        self.assertNotIn("stop", self.dev.cmds)
        self.exp.cleanup()
        self.assertNotIn("start", self.dev.cmds)
        self.assertTrue(self.dev.running)

    def test_stop_after_prepare_and_cleanup_starts(self):
        meta = self._prepare(framework_stop=True)
        self.assertIs(meta["framework_stopped"], True)
        self.assertIn("stop", self.dev.cmds)
        self.assertFalse(self.dev.running)
        self.assertLess(self.dev.cmds.index(
            "cat /sys/block/zram0/multi_pages_stat"), self.dev.cmds.index("stop"))
        self.exp.cleanup()
        self.assertIn("start", self.dev.cmds)
        self.assertTrue(self.dev.running)
        self.assertFalse(getattr(self.exp, "_framework_stop_active", False))
        self.assertEqual(self.exp.device_residuals("S"), [])

    def test_stop_failure_fails_fast_then_cleanup_restores(self):
        self.dev.ignore_stop = True
        with self.assertRaises(RuntimeError):
            self._prepare(framework_stop=True)
        self.assertTrue(getattr(self.exp, "_framework_stop_active", False))
        self.exp.cleanup()
        self.assertIn("start", self.dev.cmds)
        self.assertTrue(self.dev.running)
        self.assertFalse(getattr(self.exp, "_framework_stop_active", False))

    def test_stop_wait_aborted_by_stop_event(self):
        self.stop.set()
        meta = self._prepare(framework_stop=True)
        self.assertEqual(meta["framework_stopped"],
                         "aborted_by_stop_request")
        self.exp.cleanup()
        self.assertIn("start", self.dev.cmds)
        self.assertTrue(self.dev.running)

    def test_cleanup_restart_failure_raises_and_reports_residual(self):
        self._prepare(framework_stop=True)
        self.dev.start_restores = False
        with self.assertRaises(RuntimeError):
            self.exp.cleanup()
        self.assertTrue(getattr(self.exp, "_framework_stop_active", False))
        self.assertTrue(self.exp.device_residuals("S"))

    def test_framework_stop_must_be_boolean(self):
        with self.assertRaises(RuntimeError):
            self._prepare(framework_stop="yes")
        self.assertNotIn("stop", self.dev.cmds)

    def test_framework_restore_false_leaves_framework_stopped(self):
        meta = self._prepare(framework_stop=True, framework_restore=False)
        self.assertIs(meta["framework_restore"], False)
        self.exp.cleanup()
        self.assertNotIn("start", self.dev.cmds)
        self.assertFalse(self.dev.running)
        self.assertTrue(getattr(self.exp, "_framework_stop_active", False))
        self.assertEqual(self.exp.device_residuals("S"), [])
        restore_file = self.tmp / "framework_restore.txt"
        self.assertEqual(
            restore_file.read_text().strip(),
            "adb -s S shell su -c start")

    def test_framework_restore_must_be_boolean(self):
        with self.assertRaises(RuntimeError):
            self._prepare(framework_stop=True, framework_restore="no")
        self.assertNotIn("stop", self.dev.cmds)

    def test_run_uses_one_bench_process_with_internal_rounds(self):
        self.exp.group = "16k_singlepage"
        self.exp.rounds = 3
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n"
            "round 1 fill=0.02 pageout=0.21 orig_delta=101 "
            "compr_delta=41 huge_delta=1 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n"
            "round 2 fill=0.03 pageout=0.22 orig_delta=102 "
            "compr_delta=42 huge_delta=2 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n"
            "avg fill=0.02 pageout=0.21 (n=3)\n")
        meta = self.exp.run()
        self.assertEqual(
            self.dev.bench_cmds,
            ["taskset 80 /data/local/tmp/madvise_pagout_bench --rounds 3 "
             "--size-mb 100 --pattern legacy"])
        self.assertEqual(meta["rounds_done"], 3)
        tsv = (self.exp.work_dir / "16k_singlepage.tsv").read_text()
        self.assertEqual(
            tsv.splitlines()[0],
            "group round pattern size_mb write_s pageout_s orig_delta "
            "compr_delta huge_delta same_delta mp_write_delta "
            "mp_write_partial_delta mp_failed_writes_delta zram_alg bypass "
            "thp16k")
        self.assertIn(
            "16k_singlepage 1 legacy 100 0.01 0.20 100 40 0 0 0 0 0 "
            "lzo-rle 1 always", tsv)
        self.assertIn(
            "16k_singlepage 3 legacy 100 0.03 0.22 102 42 2 0 0 0 0 "
            "lzo-rle 1 always", tsv)
        self.assertFalse(any(c.startswith("awk ") for c in self.dev.cmds))

    def test_run_injects_pid_file_and_start_delay_wrapper(self):
        self.exp.group = "16k_singlepage"
        self.exp.rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/apbench"
        self.exp.bench_pid_file = "/data/local/tmp/apbench.pid"
        self.exp.bench_start_delay_s = 5.0
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        self.exp.run()
        self.assertEqual(
            self.dev.bench_cmds,
            ["taskset 80 sh -c 'echo $$ > /data/local/tmp/apbench.pid; "
             "sleep 5; exec /data/local/tmp/apbench --rounds 1 "
             "--size-mb 100 --pattern legacy'"])

    def test_run_raises_on_incomplete_bench_output(self):
        self.exp.group = "16k_singlepage"
        self.exp.rounds = 2
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        with self.assertRaises(RuntimeError):
            self.exp.run()

    def test_run_passes_pattern_size_seed_and_records_env(self):
        self.exp.group = "16k_singlepage"
        self.exp.rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.exp.pattern = "random"
        self.exp.size_mb = 200
        self.exp.seed = 1234
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        self.exp.run()
        self.assertEqual(
            self.dev.bench_cmds,
            ["taskset 80 /data/local/tmp/madvise_pagout_bench --rounds 1 "
             "--size-mb 200 --pattern random --seed 1234"])
        tsv = (self.exp.work_dir / "16k_singlepage.tsv").read_text()
        self.assertIn("16k_singlepage 1 random 200 0.01 0.20", tsv)
        env = (self.exp.work_dir / "16k_singlepage_env.txt").read_text()
        self.assertIn("mode: 4k_bypass", env)
        self.assertIn("zram_alg: lzo-rle", env)

    def test_run_passes_defeat_same_filled(self):
        self.exp.group = "16k_singlepage"
        self.exp.rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.exp.defeat_same_filled = True
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        self.exp.run()
        self.assertEqual(
            self.dev.bench_cmds,
            ["taskset 80 /data/local/tmp/madvise_pagout_bench --rounds 1 "
             "--size-mb 100 --pattern legacy --defeat-same-filled"])

    def test_mode_mismatch_fails_before_bench(self):
        self.exp.group = "16k_singlepage"   # mode=4k_bypass，要求 thp16k=always
        self.exp.rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.thp16k = "never"
        with self.assertRaises(RuntimeError):
            self.exp.run()
        self.assertEqual(self.dev.bench_cmds, [])

    def test_prepare_rejects_mode_group_conflict(self):
        with self.assertRaises(RuntimeError):
            self._prepare(mode="4k", group="16k_singlepage")

    def test_prepare_rejects_bad_pattern(self):
        with self.assertRaises(RuntimeError):
            self._prepare(pattern="zeros")


    def test_largeblock_requires_and_accepts_multi_pages_writes(self):
        self.exp.group = "4k_largeblock"
        self.exp.rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.bypass = "0"
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=4096 "
            "mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        meta = self.exp.run()
        self.assertEqual(meta["mode"], "4k_largeblock")

    def test_largeblock_rejects_zero_multi_pages_writes(self):
        self.exp.group = "4k_largeblock"
        self.exp.rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.bypass = "0"
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 "
            "mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        with self.assertRaises(RuntimeError):
            self.exp.run()

    def test_bypass_rejects_multi_pages_writes(self):
        self.exp.group = "16k_singlepage"
        self.exp.rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=1 "
            "mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        with self.assertRaises(RuntimeError):
            self.exp.run()


if __name__ == "__main__":
    unittest.main()
