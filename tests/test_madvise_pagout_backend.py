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
        self.corpus_size = ""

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
        if cmd.startswith("test -f "):
            return "yes\n"
        if cmd.startswith("stat -c %s "):
            return self.corpus_size + "\n"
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

    def test_stop_after_prepare_cleanup_leaves_framework_stopped(self):
        meta = self._prepare(framework_stop=True)
        self.assertIs(meta["framework_stopped"], True)
        self.assertIn("stop", self.dev.cmds)
        self.assertFalse(self.dev.running)
        self.assertLess(self.dev.cmds.index(
            "cat /sys/block/zram0/multi_pages_stat"), self.dev.cmds.index("stop"))
        self.exp.cleanup()
        self.assertNotIn("start", self.dev.cmds)
        self.assertFalse(self.dev.running)
        self.assertFalse(getattr(self.exp, "_framework_stop_active", False))
        self.assertEqual(self.exp.device_residuals("S"), [])
        manual = self.tmp / "framework_manual_start.txt"
        self.assertEqual(
            manual.read_text().strip(), "adb -s S shell su -c start")

    def test_stop_failure_fails_fast_then_cleanup_never_starts(self):
        self.dev.ignore_stop = True
        with self.assertRaises(RuntimeError):
            self._prepare(framework_stop=True)
        self.exp.cleanup()
        self.assertNotIn("start", self.dev.cmds)

    def test_stop_wait_aborted_by_stop_event_never_starts(self):
        self.stop.set()
        meta = self._prepare(framework_stop=True)
        self.assertEqual(meta["framework_stopped"],
                         "aborted_by_stop_request")
        self.exp.cleanup()
        self.assertNotIn("start", self.dev.cmds)
        self.assertFalse(self.dev.running)

    def test_framework_stop_must_be_boolean(self):
        with self.assertRaises(RuntimeError):
            self._prepare(framework_stop="yes")
        self.assertNotIn("stop", self.dev.cmds)

    def test_framework_rounds_must_be_one(self):
        self.exp.global_config = {"rounds": 2}
        with self.assertRaises(RuntimeError):
            self._prepare()

    def test_bench_rounds_are_not_framework_rounds(self):
        self.exp.group = "16k_singlepage"
        self.exp.bench_rounds = 3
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
             "--size-mb 100 --pattern period2k"])
        self.assertEqual(meta["bench_rounds_done"], 3)
        self.assertEqual(meta["bench_rounds"], 3)
        tsv = (self.exp.work_dir / "16k_singlepage.tsv").read_text()
        self.assertEqual(
            tsv.splitlines()[0],
            "group round pattern size_mb write_s pageout_s orig_delta "
            "compr_delta huge_delta same_delta zram_alg bypass thp16k "
            "swapin_s swapin_minflt swapin_majflt swap_before_kb "
            "swap_after_kb rss_before_kb rss_after_kb mp_read_delta "
            "mp_read_partial_delta mp_failed_reads_delta "
            "swapin_zram_mem swapin_chk")
        self.assertIn(
            "16k_singlepage 1 period2k 100 0.01 0.20 100 40 0 0 "
            "lzo-rle 1 always", tsv)
        self.assertIn(
            "16k_singlepage 3 period2k 100 0.03 0.22 102 42 2 0 "
            "lzo-rle 1 always", tsv)
        self.assertFalse(any(c.startswith("awk ") for c in self.dev.cmds))

    def test_bench_file_uses_real_size_and_corpus_label(self):
        self.dev.corpus_size = "310472704"  # 296 MiB，页对齐的 app corpus
        self._prepare(bench_file="/data/local/tmp/anon_app_32546.pages",
                      rounds=1)
        self.dev.bench_output = (
            "round 0 fill=0.10 pageout=0.50 orig_delta=310472704 "
            "compr_delta=120000000 huge_delta=0 same_delta=0 "
            "mp_write_delta=0 mp_write_partial_delta=0 "
            "mp_failed_writes_delta=0\n")
        self.exp.run()
        lines = (self.exp.work_dir / "16k_kcompressd.tsv").read_text(
        ).splitlines()
        rec = dict(zip(lines[0].split(), lines[1].split()))
        self.assertEqual(rec["pattern"], "anon_app_32546")
        self.assertEqual(rec["size_mb"], "296")

    def test_swapin_adds_flag_and_records_columns(self):
        self.exp.group = "16k_singlepage"
        self.exp.bench_rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.exp.swapin = True
        self.dev.bench_output = (
            "round 0 fill=0.10 pageout=0.50 orig_delta=25600 "
            "compr_delta=12000 huge_delta=0 same_delta=0 "
            "mp_write_delta=0 mp_write_partial_delta=0 "
            "mp_failed_writes_delta=0 swapin=0.30 swapin_minflt=12 "
            "swapin_majflt=6400 swap_before_kb=102000 "
            "swap_after_kb=4 rss_before_kb=500 rss_after_kb=103000 "
            "mp_read_delta=6400 mp_read_partial_delta=0 "
            "mp_failed_reads_delta=0 swapin_zram_mem=0 "
            "swapin_zs_obj=0 swapin_chk=0x1234\n")
        meta = self.exp.run()
        self.assertEqual(
            self.dev.bench_cmds,
            ["taskset 80 /data/local/tmp/madvise_pagout_bench --rounds 1 "
             "--size-mb 100 --pattern period2k --swapin"])
        self.assertIs(meta["swapin"], True)
        lines = (self.exp.work_dir / "16k_singlepage.tsv").read_text(
        ).splitlines()
        rec = dict(zip(lines[0].split(), lines[1].split()))
        self.assertEqual(rec["swapin_s"], "0.30")
        self.assertEqual(rec["swapin_majflt"], "6400")
        self.assertEqual(rec["swap_before_kb"], "102000")
        self.assertEqual(rec["swap_after_kb"], "4")
        self.assertEqual(rec["swapin_chk"], "0x1234")
        env = (self.exp.work_dir / "16k_singlepage_env.txt").read_text()
        self.assertIn("swapin: True", env)

    def test_swapin_fails_when_pageout_did_not_swap(self):
        self.exp.group = "16k_singlepage"
        self.exp.bench_rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.exp.swapin = True
        self.dev.bench_output = (
            "round 0 fill=0.10 pageout=0.00 orig_delta=0 "
            "compr_delta=0 huge_delta=0 same_delta=0 mp_write_delta=0 "
            "mp_write_partial_delta=0 mp_failed_writes_delta=0 "
            "swapin=0.05 swapin_minflt=0 swapin_majflt=0 "
            "swap_before_kb=0 swap_after_kb=0 rss_before_kb=103000 "
            "rss_after_kb=103000 mp_read_delta=0 "
            "mp_read_partial_delta=0 mp_failed_reads_delta=0 "
            "swapin_zram_mem=0 swapin_zs_obj=0 swapin_chk=0x1\n")
        with self.assertRaises(RuntimeError) as ctx:
            self.exp.run()
        self.assertIn("swap_before_kb=0", str(ctx.exception))

    def test_missing_bypass_node_is_ok_for_4k_but_rejects_no_bypass(self):
        self.exp.mode = "4k"
        self.exp._verify_mode({"thp16k": "never", "bypass": "n/a"})
        self.exp.mode = "16k_no_bypass"
        with self.assertRaises(RuntimeError):
            self.exp._verify_mode({"thp16k": "always", "bypass": "n/a"})

    def test_lock_freq_false_skips_locking(self):
        self.exp.backend_config = {"lock_freq": False}
        mp.MadvisePagout._lock_max(self.exp)
        self.assertFalse(any("global_freq_lock" in c for c in self.dev.cmds))

    def test_lock_freq_must_be_explicit(self):
        self.exp.backend_config = {}
        with self.assertRaises(RuntimeError):
            mp.MadvisePagout._lock_max(self.exp)

    def test_swapin_must_be_boolean(self):
        with self.assertRaises(RuntimeError):
            self._prepare(swapin="yes")

    def test_run_injects_pid_file_and_start_delay_wrapper(self):
        self.exp.group = "16k_singlepage"
        self.exp.bench_rounds = 1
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
             "--size-mb 100 --pattern period2k'"])

    def test_run_raises_on_incomplete_bench_output(self):
        self.exp.group = "16k_singlepage"
        self.exp.bench_rounds = 2
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        with self.assertRaises(RuntimeError):
            self.exp.run()

    def test_run_passes_pattern_size_seed_and_records_env(self):
        self.exp.group = "16k_singlepage"
        self.exp.bench_rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.exp.pattern = "period2k"
        self.exp.size_mb = 200
        self.exp.seed = 1234
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        self.exp.run()
        self.assertEqual(
            self.dev.bench_cmds,
            ["taskset 80 /data/local/tmp/madvise_pagout_bench --rounds 1 "
             "--size-mb 200 --pattern period2k --seed 1234"])
        tsv = (self.exp.work_dir / "16k_singlepage.tsv").read_text()
        self.assertIn("16k_singlepage 1 period2k 200 0.01 0.20", tsv)
        env = (self.exp.work_dir / "16k_singlepage_env.txt").read_text()
        self.assertIn("mode: 16k_bypass", env)
        self.assertIn("zram_alg: lzo-rle", env)

    def test_bench_file_uses_file_mode_without_pattern(self):
        self.exp.bench_file = "/data/local/tmp/corpus.pages"
        self.exp.bench_rounds = 3
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.exp.bench_pid_file = ""
        self.exp.bench_start_delay_s = 0
        self.assertEqual(
            self.exp._bench_command(),
            "taskset 80 /data/local/tmp/madvise_pagout_bench --rounds 3 "
            "--file /data/local/tmp/corpus.pages")

    def test_mode_mismatch_fails_before_bench(self):
        self.exp.group = "16k_singlepage"   # mode=16k_bypass，要求 thp16k=always
        self.exp.bench_rounds = 1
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


    def test_16k_no_bypass_runs_without_counter_gate(self):
        self.exp.group = "16k_no_bypass"
        self.exp.bench_rounds = 1
        self.exp.pin_cpu = "80"
        self.exp.bench_remote = "/data/local/tmp/madvise_pagout_bench"
        self.dev.bypass = "0"
        self.dev.bench_output = (
            "round 0 fill=0.01 pageout=0.20 orig_delta=100 "
            "compr_delta=40 huge_delta=0 same_delta=0 mp_write_delta=0 "
            "mp_write_partial_delta=0 mp_failed_writes_delta=0\n")
        meta = self.exp.run()
        self.assertEqual(meta["mode"], "16k_no_bypass")


if __name__ == "__main__":
    unittest.main()
