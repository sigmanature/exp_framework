"""madvise_pagout 打包后端：清单、参数映射、无设备 dry-run、awk 解析与脚本默认值。

原来的 Python 后端（backend/madvise_pagout.py）已删除；这里守住“能力没有丢”：
mode 三值、参数→命令行、prepare/run 的 device.env、TSV 列、swapin 门禁所需的字段。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "backends" / "madvise_pagout"
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401  (注册副作用)
from exp_framework.backend import packaged  # noqa: E402
from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment.experiment import create_experiment  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402
from exp_framework.utils import exec_proc  # noqa: E402


def _cfg(backend_config, platform="pixel"):
    return {"config_version": 2, "config": {
        "exp_ctx": {"exp_name": "t", "platform": platform},
        "backend": {"name": "madvise_pagout", "config": backend_config},
    }}


class ManifestTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.m = mf.load_manifest(PKG, "backend")

    def test_it_is_a_host_mode_android_only_package(self):
        self.assertEqual(self.m.runs_on, "host")
        self.assertEqual(self.m.requires_os, ("android",))
        self.assertTrue(self.m.requires_root)
        for p in (self.m.entry, self.m.prepare, self.m.cleanup):
            self.assertTrue(p.is_file(), p)
            self.assertTrue(os.access(p, os.X_OK), f"{p} 没有执行位")

    def test_registry_exposes_requires_os_for_validation(self):
        cls = packaged.MANIFESTS.get("madvise_pagout")
        self.assertIsNotNone(cls, packaged.DISCOVERY_ERRORS)
        self.assertEqual(cls.requires_os, ("android",))

    def test_mode_is_required_and_has_exactly_three_values(self):
        spec = self.m.params["mode"]
        self.assertEqual(spec["enum"], ["4k", "16k_bypass", "16k_no_bypass"])
        self.assertTrue(spec["required"])
        errs = mf.validate_values(self.m, {}, "config.backend.config(madvise_pagout)")
        self.assertTrue(any("mode" in e for e in errs), errs)

    def test_android_target_accepts_it_and_linux_target_is_refused_early(self):
        self.assertIsNone(validate_config(_cfg({"mode": "4k"})))
        with self.assertRaises(ConfigError) as ctx:
            validate_config(_cfg({"mode": "4k"}, platform="linux"))
        self.assertIn("需要目标系统", str(ctx.exception))

    def test_framework_rounds_is_not_confused_with_bench_rounds(self):
        # 打包后端拿不到顶层 rounds，只能靠文档约定；这里守住“内部轮数参数叫 bench_rounds”。
        self.assertEqual(self.m.params["bench_rounds"]["default"], 10)
        self.assertNotIn("rounds", self.m.params)


class ParamMappingTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.m = mf.load_manifest(PKG, "backend")

    def test_names_are_mapped_to_the_script_flags(self):
        values = {
            "mode": "16k_no_bypass", "group": "g", "bench_rounds": 3,
            "pattern": "legacy", "size_mb": 50, "swapin": True,
            "framework_stop": True, "bench_file": "/data/local/tmp/x.pages",
            "pin_cpu": "0x80", "lock_freq": "global",
        }
        self.assertEqual(exec_proc.build_argv(values, self.m.params), [
            "--modes", "16k_no_bypass",
            "--group", "g",
            "--rounds", "3",
            "--pattern", "legacy",
            "--size-mb", "50",
            "--swapin",
            "--framework-stop",
            "--file", "/data/local/tmp/x.pages",
            "--pin", "0x80",
            "--lock-freq", "global",
        ])

    def test_only_user_keys_are_passed_and_scripts_own_the_defaults(self):
        # 打包后端不合并清单默认值（和 filebench 一样：默认值在脚本里）。
        # 因此 backend.json 的 default 与 lib.sh 的默认值必须一致，由
        # ScriptTest.test_defaults_in_lib_match_backend_json 守住。
        exp = create_experiment("madvise_pagout", {"mode": "4k"}, {}, "S",
                                Path(tempfile.mkdtemp(prefix="expf_mp_")),
                                threading.Event())
        self.assertEqual(exp.argv(), ["--modes", "4k"])


class ScriptTest(unittest.TestCase):
    """不连设备的脚本层测试：dry-run、mode 冲突、awk 解析、默认值。"""

    def setUp(self):
        self.tmp = Path(self.enterContext(
            tempfile.TemporaryDirectory(prefix="expf_mpbench_")))

    def run_script(self, script, *args, env=None):
        e = os.environ.copy()
        e.update({"OUT_BASE": str(self.tmp / "out"), "EXPF_SERIAL": "FAKE"})
        e.update(env or {})
        return subprocess.run(["bash", str(PKG / script), *args],
                              capture_output=True, text=True, env=e, timeout=60)

    def test_prepare_and_run_dry_run_do_not_touch_adb(self):
        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        marker = self.tmp / "adb-called"
        (fake_bin / "adb").write_text(f"#!/bin/sh\ntouch {marker}\nexit 42\n")
        (fake_bin / "adb").chmod(0o755)
        env = {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

        p = self.run_script("prepare.sh", "--modes", "16k_no_bypass",
                            "--group", "16k_multipage", "--rounds", "3",
                            "--dry-run", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("WANT_THP=always", p.stdout)
        self.assertIn("WANT_BYPASS=0", p.stdout)
        self.assertIn("ROUNDS=3", p.stdout)
        self.assertFalse(marker.exists(), "dry-run 不应该调用 adb")

        r = self.run_script("run.sh", "--modes", "4k", "--dry-run", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WANT_THP=never", r.stdout)
        self.assertIn("WANT_BYPASS=1", r.stdout)
        self.assertFalse(marker.exists(), "dry-run 不应该调用 adb")

    def test_mode_and_group_conflict_is_rejected(self):
        p = self.run_script("prepare.sh", "--modes", "4k",
                            "--group", "16k_multipage", "--dry-run")
        self.assertEqual(p.returncode, 2)
        self.assertIn("冲突", p.stderr)

    def test_defaults_in_lib_match_backend_json(self):
        m = mf.load_manifest(PKG, "backend")
        keys = ("bench_rounds", "pattern", "size_mb", "pin_cpu", "lock_freq",
                "zram_reset", "settle_s", "bench_remote", "remote_dir")
        script = PKG / "lib.sh"
        # 变量名与参数名不是一一对应（bench_rounds -> ROUNDS 等），逐个映射读取
        cmd = (f'. "{script}"; '
               'echo "$ROUNDS|$PATTERN|$SIZE_MB|$PIN_CPU|$LOCK_FREQ_MODE|'
               '$ZRAM_RESET|$SETTLE_S|$BENCH_REMOTE|$REMOTE_DIR"')
        out = subprocess.run(["bash", "-c", cmd], capture_output=True,
                             text=True, timeout=30).stdout.strip().split("|")
        got = dict(zip(keys, out))
        defaults = mf.param_defaults(m)
        for key in keys:
            self.assertEqual(str(got[key]), str(defaults[key]), key)

    def test_parse_bench_awk_emits_the_columns_the_gate_needs(self):
        log = self.tmp / "bench.log"
        log.write_text(
            "round 0 fill=0.1 pageout=0.5 orig_delta=100 compr_delta=40 "
            "huge_delta=1 same_delta=0 mp_write_delta=2 "
            "mp_write_partial_delta=0 mp_failed_writes_delta=0 "
            "zs_class_cap_delta=1 zs_mem_delta=2 zs_mem_raw_delta=2 "
            "zs_internal_frag_delta=0 zs_class_rounding_delta=0 "
            "zs_obj_delta=3 swapin=0.3 swapin_minflt=1 swapin_majflt=2 "
            "swap_before_kb=100 swap_after_kb=1 rss_before_kb=1 "
            "rss_after_kb=2 mp_read_delta=1 mp_read_partial_delta=0 "
            "mp_failed_reads_delta=0 swapin_zram_mem=0 swapin_zs_obj=0 "
            "swapin_chk=0x1 po_start_ns=1 po_end_ns=2\n", encoding="utf-8")
        p = subprocess.run(
            ["awk", "-f", str(PKG / "tools" / "parse_bench.awk"),
             "-v", "group=16k_singlepage", "-v", "mode=16k_bypass",
             "-v", "pattern=period2k", "-v", "size_mb=100",
             "-v", "alg=lzo-rle", "-v", "thp=always", "-v", "bypass=1",
             str(log)], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        header = lines[0].split("\t")
        row = dict(zip(header, lines[1].split("\t")))
        self.assertEqual(row["group"], "16k_singlepage")
        self.assertEqual(row["round"], "1")
        self.assertEqual(row["pageout_s"], "0.5")
        self.assertEqual(row["swapin_s"], "0.3")
        self.assertEqual(row["swap_before_kb"], "100")
        self.assertEqual(row["bypass"], "1")
        self.assertEqual(row["thp16k"], "always")

    def test_device_scripts_are_syntactically_valid_and_know_all_three_modes(self):
        for name in ("device_prepare.sh", "device_run_bench.sh",
                     "switch_zram_alg.sh"):
            path = PKG / "scripts" / name
            p = subprocess.run(["sh", "-n", str(path)],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, f"{name}: {p.stderr}")
            # 停止靠固定 pidfile，不用会自匹配的模式查找
            self.assertNotIn("p" + "kill -f", path.read_text(encoding="utf-8"))
        text = (PKG / "scripts" / "device_run_bench.sh").read_text(encoding="utf-8")
        for mode in ("4k", "16k_bypass", "16k_no_bypass"):
            self.assertIn(mode, text)


if __name__ == "__main__":
    unittest.main()
