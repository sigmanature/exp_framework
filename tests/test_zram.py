"""config.zram 生命周期单测：命令顺序、单次 reset、auto/never、失败自检。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.utils import zram  # noqa: E402
from exp_framework.experiment.validation import (  # noqa: E402
    ConfigError, validate_config)


class FakeZram:
    def __init__(self, size="8589934592", alg="lzo-rle", bypass="1",
                 swap=True, swapon_ok=True):
        self.size = size
        self.alg = alg
        self.bypass = bypass
        self.swap = swap
        self.swapon_ok = swapon_ok
        self.cmds = []

    def __call__(self, serial, cmd, timeout_s=30, check=False, **kwargs):
        self.cmds.append(cmd)
        if cmd == "cat /sys/block/zram0/disksize":
            return self.size + "\n"
        if cmd == "cat /sys/block/zram0/comp_algorithm":
            return f"[{self.alg}] lzo lz4 zstd\n"
        if cmd == "cat /proc/sys/vm/zram_multi_pages_bypass":
            return self.bypass + "\n"
        if cmd == "cat /proc/swaps":
            return ("Filename Type Size Used Priority\n"
                    "/dev/block/zram0 partition 8388604 0 100\n"
                    if self.swap else "Filename Type Size Used Priority\n")
        if cmd.startswith("swapoff "):
            self.swap = False
            return ""
        if cmd == "echo 1 > /sys/block/zram0/reset":
            self.size = "0"
            return ""
        if cmd.endswith("> /sys/block/zram0/disksize"):
            self.size = cmd.split()[1]
            return ""
        if cmd.endswith("> /sys/block/zram0/comp_algorithm"):
            self.alg = cmd.split()[1]
            return ""
        if cmd.endswith("> /proc/sys/vm/zram_multi_pages_bypass"):
            self.bypass = cmd.split()[1]
            return ""
        if cmd.startswith("mkswap "):
            return ""
        if cmd.startswith("swapon "):
            if self.swapon_ok:
                self.swap = True
            return ""
        return ""


CFG = {
    "device": "zram0",
    "disksize": 8589934592,
    "comp_algorithm": "lzo-rle",
    "multi_pages_bypass": 0,
    "swap_priority": 100,
    "reset": "always",
}


class ZramApplyTest(unittest.TestCase):

    def setUp(self):
        self.dev = FakeZram()
        for patcher in (
                mock.patch.object(zram.transport, "shell_root",
                                  side_effect=self.dev),
                mock.patch.object(zram.time, "sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _idx(self, prefix):
        for i, cmd in enumerate(self.dev.cmds):
            if cmd.startswith(prefix):
                return i
        self.fail(f"command not found: {prefix}\n{self.dev.cmds}")

    def test_always_resets_once_in_lifecycle_order(self):
        out = zram.apply("S", CFG)
        self.assertTrue(out["reset"])
        self.assertEqual(
            sum(c == "echo 1 > /sys/block/zram0/reset"
                for c in self.dev.cmds), 1)
        order = [
            self._idx("swapoff "),
            self._idx("echo 1 > /sys/block/zram0/reset"),
            self._idx("echo 8589934592 > /sys/block/zram0/disksize"),
            self._idx("echo lzo-rle > /sys/block/zram0/comp_algorithm"),
            self._idx("echo 0 > /proc/sys/vm/zram_multi_pages_bypass"),
            self._idx("mkswap "),
            self._idx("swapon "),
        ]
        self.assertEqual(order, sorted(order))
        self.assertTrue(out["swap_active"])
        self.assertEqual(out["multi_pages_bypass"], "0")

    def test_auto_is_noop_when_state_matches(self):
        self.dev.bypass = "1"
        cfg = dict(CFG, multi_pages_bypass=1, reset="auto")
        out = zram.apply("S", cfg)
        self.assertFalse(out["reset"])
        self.assertFalse(any(c.startswith("swapoff ") for c in self.dev.cmds))
        self.assertFalse(any(c.startswith("mkswap ") for c in self.dev.cmds))
        self.assertFalse(any(c.startswith("swapon ") for c in self.dev.cmds))

    def test_auto_resets_when_bypass_differs(self):
        self.dev.bypass = "1"
        cfg = dict(CFG, multi_pages_bypass=0, reset="auto")
        out = zram.apply("S", cfg)
        self.assertTrue(out["reset"])
        self.assertEqual(out["multi_pages_bypass"], "0")

    def test_never_refuses_mismatch_without_touching_device(self):
        self.dev.size = "1073741824"
        cfg = dict(CFG, reset="never")
        with self.assertRaises(zram.ZramError):
            zram.apply("S", cfg)
        self.assertFalse(any(c.startswith("swapoff ") for c in self.dev.cmds))
        self.assertFalse(any("zram0/reset" in c for c in self.dev.cmds))

    def test_swapon_failure_raises(self):
        self.dev.swap = False
        self.dev.swapon_ok = False
        with self.assertRaises(zram.ZramError):
            zram.apply("S", dict(CFG, reset="never"))

class ZramValidationTest(unittest.TestCase):

    def _cfg(self, zram_cfg=None, nodes=None):
        return {
            "config_version": 2,
            "config": {
                "exp_ctx": {"exp_name": "t", "platform": "pixel",
                            "serial": "S"},
                "backend": {"name": "idle", "config": {}},
                "sysctl_nodes": nodes or [],
                "zram": zram_cfg,
            },
        }

    def test_valid_zram_passes(self):
        validate_config(self._cfg(dict(CFG)))

    def test_unknown_zram_key_rejected(self):
        with self.assertRaises(ConfigError):
            validate_config(self._cfg(dict(CFG, delya=1)))

    def test_zram_and_sysctl_zram_nodes_conflict(self):
        nodes = [{"param": "zram_disksize",
                  "path": "/sys/block/zram0/disksize",
                  "expected": "8589934592"}]
        with self.assertRaises(ConfigError) as cm:
            validate_config(self._cfg(dict(CFG), nodes))
        self.assertIn("冲突", str(cm.exception))

    def test_bad_reset_mode_rejected(self):
        with self.assertRaises(ConfigError):
            validate_config(self._cfg(dict(CFG, reset="sometimes")))

    def test_bad_disksize_rejected(self):
        with self.assertRaises(ConfigError):
            validate_config(self._cfg(dict(CFG, disksize=0)))


if __name__ == "__main__":
    unittest.main()
