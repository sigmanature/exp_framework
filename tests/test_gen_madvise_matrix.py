"""gen_madvise_matrix 的维度映射单测（不写盘、不连设备）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "gen_madvise_matrix", ROOT / "scripts" / "gen_madvise_matrix.py")
gen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gen)


def make_args():
    return SimpleNamespace(
        serial="S", platform="pixel", bench_rounds=2, size_mb=50, seed=7,
        bench_src=gen.DEFAULT_BENCH_SRC, bench_out=gen.DEFAULT_BENCH_OUT,
        bench_remote="/data/local/tmp/bench", pin_cpu="80",
        framework_stop=True, swapin=False, thp_defrag="",
        disksize=8589934592, restart_each=False,
        lock_freq_little=1803000, lock_freq_mid=2253000,
        lock_freq_big=2802000)


class MatrixConfigTest(unittest.TestCase):

    def test_16k_bypass_keeps_16k_thp_but_bypasses_large_block(self):
        cfg = gen.build_config(make_args(), algorithm="lz4",
                               mode="16k_bypass",
                               pattern="period2k", exp_name="x", index=1)
        zram = cfg["config"]["zram"]
        self.assertEqual(zram["comp_algorithm"], "lz4")
        self.assertEqual(zram["multi_pages_bypass"], 1)
        nodes = {n["param"]: n["expected"]
                 for n in cfg["config"]["sysctl_nodes"]}
        self.assertEqual(nodes["mthp_16k"], "[always]")
        backend = cfg["config"]["backend"]["config"]
        self.assertEqual(backend["mode"], "16k_bypass")
        self.assertEqual(backend["pattern"], "period2k")
        self.assertEqual(backend["size_mb"], 50)
        self.assertEqual(backend["bench_rounds"], 2)
        self.assertFalse(cfg["sample_config"]["enabled"])

    def test_16k_no_bypass_uses_16k_thp_and_enables_multipage(self):
        cfg = gen.build_config(make_args(), algorithm="zstd",
                               mode="16k_no_bypass", pattern="period2k",
                               exp_name="x", index=1)
        zram = cfg["config"]["zram"]
        self.assertEqual(zram["comp_algorithm"], "zstd")
        self.assertEqual(zram["multi_pages_bypass"], 0)
        nodes = {n["param"]: n["expected"]
                 for n in cfg["config"]["sysctl_nodes"]}
        self.assertEqual(nodes["mthp_16k"], "[always]")
        self.assertEqual(cfg["config"]["backend"]["config"]["mode"],
                         "16k_no_bypass")

    def test_swapin_is_written_into_backend_config(self):
        args = make_args()
        args.swapin = True
        cfg = gen.build_config(args, algorithm="lzo", mode="4k",
                               pattern="period2k", exp_name="x", index=1)
        backend = cfg["config"]["backend"]["config"]
        self.assertIs(backend["swapin"], True)
        self.assertIs(gen.build_config(
            make_args(), algorithm="lzo", mode="4k", pattern="period2k",
            exp_name="y", index=2)["config"]["backend"]["config"]["swapin"],
            False)

    def test_4k_mode_uses_4k_thp(self):
        cfg = gen.build_config(make_args(), algorithm="lzo", mode="4k",
                               pattern="period2k", exp_name="x", index=1)
        nodes = {n["param"]: n["expected"]
                 for n in cfg["config"]["sysctl_nodes"]}
        self.assertEqual(nodes["mthp_16k"], "[never]")
        self.assertEqual(cfg["config"]["zram"]["multi_pages_bypass"], 1)


if __name__ == "__main__":
    unittest.main()
