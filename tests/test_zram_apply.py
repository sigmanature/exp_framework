"""config.zram 生命周期单测：算法必须先于 disksize，且失败要早于 swapoff。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.utils import zram as zm  # noqa: E402


class FakeZram:
    """最小 zram 状态机：模拟 init_done 后 comp_algorithm 写入被拒。"""

    def __init__(self):
        self.size = "8589934592"
        self.alg = "lzo-rle"
        self.bypass = "1"
        self.active = True
        self.bypass_present = True
        self.cmds = []

    def __call__(self, serial, cmd, timeout_s=30, check=False, **kwargs):
        self.cmds.append(cmd)
        if cmd.startswith("test -e /dev/block/zram0"):
            return "yes\n"
        if cmd == "cat /proc/swaps":
            return ("Filename Type Size Used Priority\n"
                    "/dev/block/zram0 partition 8388604 0 100\n"
                    if self.active else "")
        if cmd.startswith("cat /sys/block/zram0/disksize"):
            return self.size
        if cmd.startswith("cat /sys/block/zram0/comp_algorithm"):
            algs = ["lzo-rle", "lzo", "lz4", "zstd"]
            return " ".join(f"[{a}]" if a == self.alg else a
                            for a in algs)
        if cmd.startswith("cat /proc/sys/vm/zram_multi_pages_bypass"):
            return self.bypass if self.bypass_present else ""
        if cmd.startswith("swapoff "):
            self.active = False
            return ""
        if cmd.startswith("echo 1 > /sys/block/zram0/reset"):
            self.size = "0"
            self.alg = "lzo-rle"
            return ""
        if "comp_algorithm" in cmd and cmd.startswith("echo "):
            # 真实 zram：disksize 写入后 init_done()，写入返回 -EBUSY。
            if self.size != "0":
                return ""
            self.alg = cmd.split()[1]
            return ""
        if "zram_multi_pages_bypass" in cmd and cmd.startswith("echo "):
            self.bypass = cmd.split()[1]
            return ""
        if "disksize" in cmd and cmd.startswith("echo "):
            self.size = cmd.split()[1]
            return ""
        if cmd.startswith("mkswap "):
            return ""
        if cmd.startswith("swapon "):
            self.active = True
            return ""
        return ""


class ZramApplyTest(unittest.TestCase):

    def setUp(self):
        self.fake = FakeZram()
        patcher = mock.patch.object(zm.transport, "shell_root",
                                    side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = {
            "device": "zram0",
            "disksize": 8589934592,
            "comp_algorithm": "lz4",
            "multi_pages_bypass": 0,
            "swap_priority": 100,
            "reset": "always",
        }

    def _idx(self, needle):
        return next(i for i, c in enumerate(self.fake.cmds) if needle in c)

    def test_algorithm_and_bypass_are_written_before_disksize(self):
        state = zm.apply("S", self.cfg)
        i_alg = self._idx("echo lz4 > /sys/block/zram0/comp_algorithm")
        i_byp = self._idx("echo 0 > /proc/sys/vm/zram_multi_pages_bypass")
        i_size = self._idx("echo 8589934592 > /sys/block/zram0/disksize")
        self.assertLess(i_alg, i_size)
        self.assertLess(i_byp, i_size)
        self.assertEqual(self.fake.alg, "lz4")
        self.assertEqual(self.fake.bypass, "0")
        self.assertEqual(state["comp_algorithm"], "lz4")
        self.assertEqual(state["multi_pages_bypass"], "0")
        self.assertTrue(state["swap_active"])

    def test_invalid_algorithm_fails_before_swapoff(self):
        self.cfg["comp_algorithm"] = "bogus"
        with self.assertRaises(zm.ZramError):
            zm.apply("S", self.cfg)
        self.assertFalse(any(c.startswith("swapoff ") for c in self.fake.cmds))
        self.assertFalse(any("reset" in c for c in self.fake.cmds))

    def test_missing_bypass_node_fails_before_swapoff(self):
        self.fake.bypass_present = False
        with self.assertRaises(zm.ZramError):
            zm.apply("S", self.cfg)
        self.assertFalse(any(c.startswith("swapoff ") for c in self.fake.cmds))

    def test_reset_never_refuses_mismatch_without_touching_zram(self):
        self.cfg["reset"] = "never"
        with self.assertRaises(zm.ZramError):
            zm.apply("S", self.cfg)
        self.assertFalse(any(c.startswith("swapoff ") for c in self.fake.cmds))

    def test_disksize_zero_turns_swap_off_without_swapon(self):
        self.cfg = {"device": "zram0", "disksize": 0, "reset": "always"}
        state = zm.apply("S", self.cfg)
        self.assertTrue(any(c.startswith("swapoff ") for c in self.fake.cmds))
        self.assertTrue(any(c.startswith("echo 1 > /sys/block/zram0/reset")
                            for c in self.fake.cmds))
        self.assertFalse(any(c.startswith("mkswap ") for c in self.fake.cmds))
        self.assertFalse(any(c.startswith("swapon ") for c in self.fake.cmds))
        self.assertEqual(state["disksize"], "0")
        self.assertFalse(state["swap_active"])
        self.assertFalse(self.fake.active)

    def test_disksize_zero_rejects_compression_settings(self):
        self.cfg["disksize"] = 0
        with self.assertRaises(zm.ZramError):
            zm.apply("S", self.cfg)
        self.assertFalse(any(c.startswith("swapoff ") for c in self.fake.cmds))


if __name__ == "__main__":
    unittest.main()
