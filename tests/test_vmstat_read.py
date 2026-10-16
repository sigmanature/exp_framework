"""vmstat 读取：读失败必须是错误，不能是“空数据”。

回归背景：read_vmstat 曾吞掉所有异常返回 {}。起止快照因此会静默写出 `vmstat_start.json = {}`，
实验照跑，derive_metrics 拿空快照算出全 0 的指标，没有任何人知道（expf check 里还会把它误报成
“所有 key 都缺失”，把权限/连接问题伪装成设备没有这些计数器）。
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment.samplers import vmstat as vmstat_sampler  # noqa: E402
from exp_framework.utils import pkg_utils, vmstat_utils  # noqa: E402

GOOD = "nr_free_pages 100\npgfault 5\nallocstall_normal 7\nworkingset_refault 0\n"
ROOT = "exp_framework.utils.vmstat_utils.transport.shell_root"


class ReadVmstatTest(unittest.TestCase):
    def test_reads_requested_keys_only(self):
        with mock.patch(ROOT, return_value=GOOD):
            self.assertEqual(vmstat_utils.read_vmstat("S", keys=["pgfault", "nr_free_pages"]),
                             {"pgfault": 5, "nr_free_pages": 100})

    def test_missing_keys_are_absent_not_an_error(self):
        """读到了、只是设备没有这个 key：这是合法结果（由调用方决定怎么报），不是读失败。"""
        with mock.patch(ROOT, return_value=GOOD):
            self.assertEqual(vmstat_utils.read_vmstat("S", keys=["pgfault", "ghost"]), {"pgfault": 5})

    def test_command_failure_raises_instead_of_returning_empty(self):
        with mock.patch(ROOT, side_effect=RuntimeError("adb: device offline")):
            with self.assertRaisesRegex(RuntimeError, "读取 /proc/vmstat 失败.*offline"):
                vmstat_utils.read_vmstat("S", keys=["pgfault"])

    def test_empty_or_garbage_output_raises(self):
        for out in ("", "   \n", "cat: /proc/vmstat: Permission denied\n", "garbage"):
            with self.subTest(out=out), mock.patch(ROOT, return_value=out):
                with self.assertRaisesRegex(RuntimeError, "没有任何 `key value` 行"):
                    vmstat_utils.read_vmstat("S", keys=["pgfault"])


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_failed_read_writes_no_snapshot_file(self):
        with mock.patch(ROOT, side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                vmstat_sampler.record_vmstat_start("S", self.tmp, keys=["pgfault"])
        self.assertFalse((self.tmp / "vmstat_start.json").exists(),
                         "读失败不能留下一个空的 vmstat_start.json 让下游当真")

    def test_good_read_writes_the_snapshot(self):
        with mock.patch(ROOT, return_value=GOOD):
            vmstat_sampler.record_vmstat_end("S", self.tmp, keys=["pgfault"])
        self.assertEqual(json.loads((self.tmp / "vmstat_end.json").read_text()), {"pgfault": 5})


class VerifyTest(unittest.TestCase):
    CFG = {"exp_ctx": {"serial": "S"}, "sample_config": {"vmstat": {"keys": ["pgfault", "ghost"]}}}

    def _verify(self, **patch):
        buf = io.StringIO()
        with mock.patch(ROOT, **patch), contextlib.redirect_stdout(buf):
            rows = vmstat_utils.verify(self.CFG)
        return rows, buf.getvalue()

    def test_missing_key_is_reported_as_missing(self):
        rows, out = self._verify(return_value=GOOD)
        self.assertEqual(rows[0]["ok"], False)
        self.assertIn("1/2 存在", out)
        self.assertIn("MISMATCH(缺 ['ghost'])", out)

    def test_read_failure_is_not_reported_as_all_keys_missing(self):
        rows, out = self._verify(side_effect=RuntimeError("permission denied"))
        self.assertFalse(rows[0]["ok"])
        self.assertIn("READ_FAILED", out)
        self.assertIn("permission denied", out)
        self.assertNotIn("MISMATCH", out, "读失败不能伪装成 key 缺失")
        self.assertIn("读取失败", rows[0]["actual"])


class PkgVerifyTest(unittest.TestCase):
    def _cfg(self, pkgs):
        return {"exp_ctx": {"serial": "S"}, "config": {"backend": {"name": "memstress", "config": {"packages": pkgs}}}}

    def _run(self, cfg, out=None, exc=None):
        buf = io.StringIO()
        target = "exp_framework.transport.shell"
        kw = {"side_effect": exc} if exc else {"return_value": out}
        with mock.patch(target, **kw), contextlib.redirect_stdout(buf):
            return pkg_utils.verify(cfg), buf.getvalue()

    def test_reads_the_backend_config_path_not_the_dead_legacy_one(self):
        rows, out = self._run(self._cfg(["a.b", "c.d"]), "package:a.b\npackage:x.y\n")
        self.assertEqual(len(rows), 1, "旧实现读 config.memstress.packages，永远得到空列表")
        self.assertFalse(rows[0]["ok"])
        self.assertIn("1/2 已装", out)
        self.assertIn("'c.d'", out)

    def test_all_installed_is_ok(self):
        rows, out = self._run(self._cfg(["a.b"]), "package:a.b\n")
        self.assertTrue(rows[0]["ok"])
        self.assertIn("[OK]", out)

    def test_backend_without_packages_is_skipped(self):
        for cfg in ({"exp_ctx": {"serial": "S"}, "config": {"backend": {"name": "idle", "config": {}}}},
                    self._cfg([]), {"exp_ctx": {"serial": "S"}, "config": {}}):
            with self.subTest(cfg=cfg):
                self.assertEqual(self._run(cfg, "package:a.b\n")[0], [])

    def test_failure_to_list_packages_is_read_failed_not_all_missing(self):
        rows, out = self._run(self._cfg(["a.b"]), exc=RuntimeError("device offline"))
        self.assertFalse(rows[0]["ok"])
        self.assertIn("READ_FAILED", out)
        self.assertNotIn("MISMATCH", out)

    def test_empty_package_list_output_is_read_failed(self):
        rows, out = self._run(self._cfg(["a.b"]), "")
        self.assertFalse(rows[0]["ok"])
        self.assertIn("READ_FAILED", out)


if __name__ == "__main__":
    unittest.main()
