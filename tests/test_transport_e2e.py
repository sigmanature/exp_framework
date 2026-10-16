"""端到端：框架里**原样不变**的通用逻辑（sysctl 节点设置+回读、周期采样引擎 + 内置 vmstat/buddyinfo 采样包、
exec_proc 的设备侧进程）经 local 与 ssh 传输真的跑起来，读写的是这台 Linux 机器上真实的文件。

这回答的是：“只换调用接口（传输），框架默认采样器和 sysctl 逻辑本身不用改，是不是就全部生效？”
ssh 用假 ssh 可执行文件（在本机执行远端命令串），所以连 ssh 的命令行构造、特权（sudo）、scp 传文件都走了真路径。
"""
from __future__ import annotations

import csv
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exp_framework.platform  # noqa: E402,F401
from fake_bins import make_fake_bin_dir, with_path  # noqa: E402
from exp_framework import transport  # noqa: E402
from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment.samplers import packaged  # noqa: E402
from exp_framework.utils import cycle_sample, exec_proc, sysctl_util  # noqa: E402

KINDS = {"local": "this-machine", "ssh": "tester@fakehost"}


class StopWithAdd(threading.Event):
    """和真实会话的 combined_stop 一样支持 add()：周期引擎把自己的心跳线程停止事件挂上来。"""

    def __init__(self):
        super().__init__()
        self.added = []

    def add(self, ev):
        self.added.append(ev)

    def finish(self):
        self.set()
        for ev in self.added:
            ev.set()


class E2E:
    KIND = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix=f"expf_e2e_{self.KIND}_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        fake = make_fake_bin_dir(self.tmp)
        patcher = mock.patch.dict(os.environ, with_path(fake, {
            "FAKE_SUDO_NOPASSWD": "1", "XDG_CACHE_HOME": str(self.tmp / "cache"), "FAKE_LOG": str(self.tmp / "calls.jsonl")}))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.serial = KINDS[self.KIND]
        self.t = transport.use(self.serial, self.KIND, privilege=True)
        self.t.scratch_dir = str(self.tmp / "scratch")          # 设备侧暂存目录放进测试目录，不碰 /tmp 里别人的东西
        Path(self.t.scratch_dir).mkdir()


class SysctlMixin(E2E):
    def node(self, name, initial):
        p = self.tmp / name
        p.write_text(initial + "\n")
        return p

    def test_set_and_read_back_nodes_through_the_unchanged_sysctl_logic(self):
        a, b = self.node("kswapd_order2", "0"), self.node("thp_mode", "always madvise [never]")
        cfg = {"exp_ctx": {"serial": self.serial}, "sysctl_nodes": [
            {"param": "kswapd_order2", "path": str(a), "expected": "2048"},
            {"param": "thp_mode", "path": str(b), "expected": "[never]"}]}      # 方括号期望值：写入时剥掉括号
        results = sysctl_util.apply(cfg)
        self.assertEqual([(r["param"], r["actual"], r["ok"]) for r in results],
                         [("kswapd_order2", "2048", True), ("thp_mode", "never", False)])      # 第二项文件里没有 [never] 标记
        self.assertEqual(a.read_text().strip(), "2048")
        self.assertEqual(b.read_text().strip(), "never")                        # 写的是不带括号的值

    def test_check_is_read_only(self):
        a = self.node("n", "7")
        out = sysctl_util.check({"exp_ctx": {"serial": self.serial},
                                 "sysctl_nodes": [{"param": "n", "path": str(a), "expected": "9"}]})
        self.assertEqual((out[0]["actual"], out[0]["ok"]), ("7", False))
        self.assertEqual(a.read_text().strip(), "7")

    def test_a_node_that_cannot_be_written_is_reported_as_a_mismatch(self):
        a = self.node("ro", "1")
        a.chmod(0o444)
        if os.geteuid() == 0:
            self.skipTest("root 能写只读文件")
        results = sysctl_util.verify({"exp_ctx": {"serial": self.serial},
                                      "sysctl_nodes": [{"param": "ro", "path": str(a), "expected": "5"}]})
        self.assertEqual((results[0]["actual"], results[0]["ok"]), ("1", False))

    def test_the_platform_hook_receives_the_applied_nodes(self):
        a = self.node("zram_disksize", "0")
        plat = mock.Mock()
        sysctl_util.apply({"exp_ctx": {"serial": self.serial},
                           "sysctl_nodes": [{"param": "zram_disksize", "path": str(a), "expected": "1"}]}, plat)
        plat.after_nodes_applied.assert_called_once()


class SamplerMixin(E2E):
    """框架内置的 vmstat / buddyinfo 采样包（清单里的 /proc 读法），经通用周期引擎，在这台机器上采到真数据。"""

    def probes(self, name, values):
        return [cycle_sample.norm_probe(p, 1) for p in mf.to_probes(packaged.MANIFESTS[name], name, values)]

    def test_builtin_vmstat_and_buddyinfo_samplers_collect_real_data(self):
        cfg = {"interval_s": 1, "probes": (
            self.probes("vmstat", {"interval_s": 1, "keys": ["nr_free_pages", "pgscan_direct", "pgfault"]})
            + self.probes("buddyinfo", {"interval_s": 1}))}
        out = self.tmp / "out"
        out.mkdir()
        stop = StopWithAdd()
        warnings = []
        threads = cycle_sample.start_cycle_probes(self.serial, out, cfg, stop)
        time.sleep(3.5)
        counts = cycle_sample.stop_cycle_probes(self.serial, out, cfg, warnings=warnings)
        stop.finish()
        for t in threads:
            t.join(timeout=20)
            self.assertFalse(t.is_alive(), "心跳线程应随停止事件退出")
        self.assertEqual(warnings, [])
        self.assertGreaterEqual(counts["vmstat"], 2)
        self.assertGreaterEqual(counts["buddyinfo"], 2)
        rows = list(csv.DictReader((out / "vmstat_samples.csv").open()))
        self.assertGreaterEqual(len(rows), 2)
        self.assertTrue(rows[0]["nr_free_pages"].isdigit(), rows[0])
        self.assertTrue(rows[0]["host_ts"].isdigit())
        self.assertGreater(int(rows[0]["nr_free_pages"]), 0)
        buddy = (out / "buddyinfo_samples.csv").read_text()
        self.assertIn("Normal", buddy + (out / "buddyinfo_samples.csv").read_text())       # 真实的 /proc/buddyinfo 区名
        self.assertTrue((out / "cycle_probe_sampler.sh").exists())
        # 脚本和原始数据都落在传输的暂存目录里，不是写死的 /data/local/tmp
        self.assertTrue((Path(self.t.scratch_dir) / "cycle_probe" / "sampler.sh").exists())
        self.assertNotIn("/data/local/tmp", (out / "cycle_probe_sampler.sh").read_text())


class ExecProcMixin(E2E):
    """打包后端 / exec 型采样器的“设备侧进程”：推脚本 → 起进程 → 取退出码 → 取回产物目录。"""

    def test_device_side_process_lifecycle(self):
        entry = self.tmp / "tool.sh"
        entry.write_text("#!/bin/sh\necho hello from $EXPF_SERIAL > \"$EXPF_OUT/result.txt\"\necho done\nexit 3\n")
        entry.chmod(0o755)
        handle = exec_proc.start("device", self.serial, "tool", entry, [])
        self.assertEqual(handle.workdir, f"{self.t.scratch_dir}/expf/tool")
        deadline = time.time() + 15
        while time.time() < deadline and exec_proc.is_alive(handle):
            time.sleep(0.2)
        self.assertFalse(exec_proc.is_alive(handle))
        self.assertEqual(exec_proc.read_exit_code(handle), 3)
        out = self.tmp / "collected"
        files = exec_proc.collect(handle, out)
        self.assertIn("result.txt", files)
        self.assertEqual((out / "tool" / "result.txt").read_text().strip(), f"hello from {self.serial}")
        self.assertIn("done", (out / "tool" / "stdout.log").read_text())
        exec_proc.cleanup("device", self.serial, "tool")


class LocalSysctl(SysctlMixin, unittest.TestCase):
    KIND = "local"


class SshSysctl(SysctlMixin, unittest.TestCase):
    KIND = "ssh"


class LocalSampler(SamplerMixin, unittest.TestCase):
    KIND = "local"


class SshSampler(SamplerMixin, unittest.TestCase):
    KIND = "ssh"


class LocalExecProc(ExecProcMixin, unittest.TestCase):
    KIND = "local"


class SshExecProc(ExecProcMixin, unittest.TestCase):
    KIND = "ssh"


if __name__ == "__main__":
    unittest.main()
