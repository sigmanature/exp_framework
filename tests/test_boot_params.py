"""boot_params：新写法（省略 path → 读 /proc/cmdline、token 精确匹配、expected 可写成 param=value）
与旧写法（显式 path，可选 contains 子串）并存；absent 取反且不写进 bootconfig。

回归背景（两件真事）：
  - expected="memory" 曾经是子串匹配，会被 /proc/cmdline 里的 cgroup.memory=nokmem 误命中，
    于是"要求 memcg 已关"的 spec 在不该通过的时候通过了；
  - boot_params 触发重打包刷机会重启回锁屏，douyin_coldstart.sh 每轮补了 dismiss-keyguard
    （那条改动不在本文件覆盖范围内，这里只锁住匹配/注入语义）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.experiment import schema  # noqa: E402
from exp_framework.platform.pixel import vendor_boot  # noqa: E402
from exp_framework.utils import kernel_boot_utils as kbu  # noqa: E402

# 真机 /proc/cmdline 的形态：cgroup_disable=memory 与 cgroup.memory=nokmem 同时存在。
CMDLINE = ("cgroup_disable=memory fs_disable_large_folio=1 thp_anon=16K:never "
           "cgroup.memory=nokmem rcupdate.rcu_expedited=1")


class TokenMatchTest(unittest.TestCase):
    """省略 path 的项按 token 精确匹配，不做子串。"""

    def test_bare_value_is_matched_as_param_equals_value(self):
        p = {"param": "fs_disable_large_folio", "expected": "1"}
        self.assertTrue(kbu._match_param(CMDLINE, p))

    def test_bare_value_is_not_a_substring_of_a_longer_number(self):
        p = {"param": "fs_disable_large_folio", "expected": "1"}
        self.assertFalse(kbu._match_param("fs_disable_large_folio=10 other=1", p))

    def test_expected_containing_equals_is_a_whole_token(self):
        p = {"param": "cgroup_disable", "expected": "cgroup_disable=memory"}
        self.assertTrue(kbu._match_param(CMDLINE, p))
        self.assertFalse(kbu._match_param("cgroup.memory=nokmem", p))

    def test_memory_alone_never_matches_cgroup_memory_nokmem(self):
        """expected="memory" 是 cgroup.memory=nokmem 的子串；没有 cgroup_disable=memory 时必须不匹配。"""
        p = {"param": "cgroup_disable", "expected": "memory"}
        no_memcg_off = "cgroup.memory=nokmem thp_anon=16K:never"
        self.assertFalse(kbu._match_param(no_memcg_off, p))
        legacy = {"param": "cgroup_disable", "path": "/proc/cmdline",
                  "expected": "memory", "contains": True}
        self.assertTrue(kbu._match_param(no_memcg_off, legacy),
                        "旧写法确实会被 cgroup.memory=nokmem 误命中（这就是要修的那个洞）")

    def test_token_requires_a_whole_whitespace_separated_field(self):
        p = {"param": "thp_anon", "expected": "16K:never"}
        self.assertFalse(kbu._match_param("thp_anon=16K:never,always", p))


class AbsentTest(unittest.TestCase):
    """absent=true：匹配结果取反，且不写进 bootconfig。"""

    def test_absent_fails_when_the_token_is_there(self):
        p = {"param": "cgroup_disable", "expected": "cgroup_disable=memory", "absent": True}
        self.assertFalse(kbu._match_param(CMDLINE, p))

    def test_absent_passes_when_the_token_is_gone(self):
        p = {"param": "cgroup_disable", "expected": "cgroup_disable=memory", "absent": True}
        self.assertTrue(kbu._match_param("cgroup.memory=nokmem thp_anon=16K:never", p))

    def test_absent_with_a_bare_expected_uses_param_equals_value(self):
        p = {"param": "fs_disable_large_folio", "expected": "1", "absent": True}
        self.assertFalse(kbu._match_param(CMDLINE, p))
        self.assertTrue(kbu._match_param("fs_disable_large_folio=0", p))

    def test_absent_still_inverts_the_legacy_contains_match(self):
        p = {"param": "cgroup_disable", "path": "/proc/cmdline",
             "expected": "cgroup_disable=memory", "contains": True, "absent": True}
        self.assertFalse(kbu._match_param(CMDLINE, p))
        self.assertTrue(kbu._match_param("cgroup.memory=nokmem", p))


class LegacyFormTest(unittest.TestCase):
    """显式 path（和 contains）的老条目行为完全不变。"""

    def test_explicit_path_keeps_strict_equality(self):
        p = {"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"}
        self.assertTrue(kbu._match_param("60", p))
        self.assertFalse(kbu._match_param("60 1", p))

    def test_explicit_path_with_contains_keeps_substring_semantics(self):
        p = {"param": "cgroup_disable", "path": "/proc/cmdline",
             "expected": "memory", "contains": True}
        self.assertTrue(kbu._match_param(CMDLINE, p),
                        "旧写法的子串语义必须保留：存量配置依赖它")

    def test_explicit_path_without_contains_still_requires_equality(self):
        p = {"param": "thp_anon", "path": "/proc/cmdline", "expected": "16K:never"}
        self.assertFalse(kbu._match_param(CMDLINE, p),
                         "显式 path 但没写 contains 时仍是整串相等，不能变成 token 匹配")


class ReadParamsTest(unittest.TestCase):
    def test_omitted_path_reads_proc_cmdline_once_for_all_params(self):
        params = [{"param": "cgroup_disable", "expected": "cgroup_disable=memory"},
                  {"param": "thp_anon", "expected": "16K:never"},
                  {"param": "fs_disable_large_folio", "expected": "1"}]
        with mock.patch.object(kbu.device_nodes, "read_node", return_value=CMDLINE) as read:
            results = kbu.read_params("SERIAL", params)
        self.assertEqual([r["ok"] for r in results], [True, True, True])
        self.assertEqual(read.call_args_list, [mock.call("SERIAL", "/proc/cmdline")])

    def test_explicit_paths_are_still_read_one_by_one(self):
        params = [{"param": "a", "path": "/sys/a", "expected": "1"},
                  {"param": "b", "path": "/sys/b", "expected": "2"}]
        with mock.patch.object(kbu.device_nodes, "read_node",
                               side_effect=["1", "2"]) as read:
            results = kbu.read_params("SERIAL", params)
        self.assertEqual([r["ok"] for r in results], [True, True])
        self.assertEqual([c.args[1] for c in read.call_args_list], ["/sys/a", "/sys/b"])

    def test_absent_result_is_reported_per_item(self):
        params = [{"param": "cgroup_disable", "expected": "cgroup_disable=memory",
                   "absent": True}]
        with mock.patch.object(kbu.device_nodes, "read_node", return_value=CMDLINE):
            results = kbu.read_params("SERIAL", params)
        self.assertEqual(results, [{"param": "cgroup_disable",
                                    "expected": "cgroup_disable=memory",
                                    "actual": CMDLINE, "ok": False}])


class BootconfigInjectionTest(unittest.TestCase):
    """写到 bootconfig 的值：value（deprecated）→ "<param>=<v>" 前缀 → expected。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_bp_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        official = self.tmp / "vendor_boot_official"
        official.mkdir()
        (official / "bootconfig.txt").write_text(
            "androidboot.boot_devices=14700000.ufs\n", encoding="utf-8")
        patcher = mock.patch.dict(os.environ,
                                  {"VENDOR_BOOT_OFFICIAL_DIR": str(official)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def kernel_block(self, params):
        text = vendor_boot.build_bootconfig_text(params)
        self.assertTrue(text.startswith("androidboot.boot_devices=14700000.ufs"))
        return text

    def test_param_equals_value_is_split_into_param_and_value(self):
        text = self.kernel_block([{"param": "cgroup_disable",
                                   "expected": "cgroup_disable=memory"}])
        self.assertIn("cgroup_disable = memory", text.splitlines())
        self.assertNotIn("cgroup_disable = cgroup_disable=memory", text.splitlines())

    def test_bare_expected_is_written_as_is(self):
        text = self.kernel_block([{"param": "thp_anon", "expected": "16K:never"},
                                  {"param": "fs_disable_large_folio", "expected": "1"}])
        self.assertIn("thp_anon = 16K:never", text.splitlines())
        self.assertIn("fs_disable_large_folio = 1", text.splitlines())

    def test_legacy_value_field_still_wins_but_is_deprecated(self):
        text = self.kernel_block([{"param": "cgroup_disable",
                                   "path": "/proc/cmdline",
                                   "expected": "whatever-the-readback-wants",
                                   "value": "memory"}])
        self.assertIn("cgroup_disable = memory", text.splitlines())

    def test_absent_params_are_not_injected(self):
        text = self.kernel_block([{"param": "cgroup_disable",
                                   "expected": "cgroup_disable=memory",
                                   "absent": True},
                                  {"param": "thp_anon", "expected": "16K:never"}])
        self.assertNotIn("cgroup_disable", text)
        self.assertIn("thp_anon = 16K:never", text.splitlines())

    def test_all_absent_params_produce_no_kernel_block(self):
        text = self.kernel_block([{"param": "cgroup_disable",
                                   "expected": "cgroup_disable=memory",
                                   "absent": True}])
        self.assertNotIn("kernel {", text)
        self.assertNotIn("cgroup_disable", text)


class MinimalSpecShapeTest(unittest.TestCase):
    """新写法通过声明表的形状校验（path 不再是必填）。"""

    def test_minimal_entries_are_valid(self):
        self.assertEqual(schema.check_key("boot_params", [
            {"param": "cgroup_disable", "expected": "cgroup_disable=memory"},
            {"param": "fs_disable_large_folio", "expected": "1"},
            {"param": "thp_anon", "expected": "16K:never"},
        ]), [])


if __name__ == "__main__":
    unittest.main()
