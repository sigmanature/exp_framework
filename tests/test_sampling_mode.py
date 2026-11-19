"""采样模式（sample_config.mode）与 `expf sampling` 命令。

守住三件事：
1. 缺省 full 完全等于老行为；light/off 是显式选择，不改老配置。
2. light 的集合只由采样器自己的 `light` 声明决定（vmstat 固定保留），
   trace / smaps 这类重采样不在其中。
3. 命令只改 mode 一个键：参数保留、切回 full 能恢复、校验不过不落盘。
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.platform  # noqa: E402,F401
from exp_framework import cli, explain, modes  # noqa: E402
from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment.config import (resolve_sample_config,  # noqa: E402
                                             sampler_config_keys)
from exp_framework.experiment.validation import sample_config_errors  # noqa: E402

LIGHT_KEYS = ("vmstat", "counters", "buddyinfo", "thermal", "cpufreq", "tasktime")


def on_keys(merged):
    return {k for k, v in merged.items()
            if isinstance(v, dict) and k != "cycle_sample" and v.get("enabled")}


def sample_cfg(**extra):
    sc = {"vmstat": {}, "trace": {"captures": [{"name": "m", "events": ["a:b"]}]},
          "tasktime": {"procs": ["kswapd0"]}, "smaps": {}, "counters": {},
          "buddyinfo": {}, "thermal": {}, "cpufreq": {}}
    sc.update(extra)
    return sc


def config(sc=None):
    return {"config_version": 2,
            "config": {"exp_ctx": {"exp_name": "t", "platform": "pixel", "serial": "S"},
                       "backend": {"name": "prepare_only", "config": {}}},
            "sample_config": sc if sc is not None else sample_cfg()}


class ResolveModeTest(unittest.TestCase):
    def test_absent_mode_is_full_and_keeps_every_listed_sampler(self):
        m = resolve_sample_config(sample_cfg())
        self.assertEqual(m["mode"], "full")
        self.assertTrue(m["enabled"])
        self.assertEqual(on_keys(m), {"vmstat", "trace", "tasktime", "smaps",
                                      "counters", "buddyinfo", "thermal", "cpufreq"})

    def test_light_keeps_only_declared_light_samplers(self):
        m = resolve_sample_config(sample_cfg(mode="light"))
        self.assertEqual(m["mode"], "light")
        self.assertEqual(on_keys(m), set(LIGHT_KEYS))
        for k in ("trace", "smaps"):
            self.assertFalse(m[k]["enabled"], f"{k} 没有声明 light，必须关闭")

    def test_each_declared_light_sampler_is_kept(self):
        for key in LIGHT_KEYS:
            with self.subTest(sampler=key):
                m = resolve_sample_config({"mode": "light", key: {}})
                self.assertTrue(m[key]["enabled"])

    def test_light_adds_vmstat_when_the_config_never_listed_it(self):
        m = resolve_sample_config({"mode": "light", "tasktime": {"procs": ["a"]}})
        self.assertTrue(m["vmstat"]["enabled"])
        self.assertEqual(m["light_added"], ["vmstat"])
        self.assertGreaterEqual(len(m["vmstat"]["keys"]), 200)   # 参数来自默认层

    def test_light_respects_an_explicit_vmstat_off(self):
        m = resolve_sample_config({"mode": "light", "vmstat": {"enabled": False},
                                   "buddyinfo": {}})
        self.assertFalse(m["vmstat"]["enabled"])
        self.assertNotIn("light_added", m)
        self.assertTrue(m["buddyinfo"]["enabled"])

    def test_off_disables_sampling(self):
        m = resolve_sample_config(sample_cfg(mode="off"))
        self.assertEqual(m["mode"], "off")
        self.assertFalse(m["enabled"])

    def test_legacy_enabled_false_beats_mode(self):
        m = resolve_sample_config({"enabled": False, "mode": "full", "vmstat": {}})
        self.assertEqual(m["mode"], "off")
        self.assertFalse(m["enabled"])

    def test_disabled_samplers_keep_their_params_for_switching_back(self):
        m = resolve_sample_config({"mode": "light", "trace": {"buffer_kb": 4096},
                                   "vmstat": {}})
        self.assertFalse(m["trace"]["enabled"])
        self.assertEqual(m["trace"]["buffer_kb"], 4096)

    def test_mode_is_recorded_for_the_manifest(self):
        self.assertEqual(json.loads(json.dumps(resolve_sample_config({"mode": "light"})))["mode"],
                         "light")


class ValidationTest(unittest.TestCase):
    def test_bad_mode_is_rejected_with_the_command_hint(self):
        errs = sample_config_errors({"mode": "lite"})
        self.assertTrue(errs)
        self.assertIn("full / light / off", errs[0])
        self.assertIn("expf sampling", errs[0])

    def test_valid_modes_pass(self):
        for mode in ("full", "light", "off"):
            with self.subTest(mode=mode):
                self.assertEqual(sample_config_errors({"mode": mode}), [])


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_sampling_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, cfg):
        p = self.tmp / "c.json"
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return p

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def load(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def test_status_does_not_write(self):
        p = self.write(config())
        before = p.read_text(encoding="utf-8")
        rc, out, _ = self.run_cli("sampling", str(p))
        self.assertEqual(rc, 0)
        self.assertIn("采样模式 full", out)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_light_writes_only_mode_and_keeps_every_parameter(self):
        p = self.write(config())
        rc, out, _ = self.run_cli("sampling", str(p), "light")
        self.assertEqual(rc, 0, out)
        sc = self.load(p)["sample_config"]
        self.assertEqual(sc["mode"], "light")
        self.assertEqual(sc["trace"], sample_cfg()["trace"])
        self.assertEqual(sc["tasktime"], sample_cfg()["tasktime"])
        self.assertIn("下一次 enqueue", out)

    def test_off_then_on_returns_to_the_same_config(self):
        p = self.write(config())
        self.assertEqual(self.run_cli("sampling", str(p), "off")[0], 0)
        self.assertEqual(self.run_cli("sampling", str(p), "light")[0], 0)
        rc, out, _ = self.run_cli("sampling", str(p), "on")
        self.assertEqual(rc, 0, out)
        cfg = self.load(p)
        self.assertEqual(cfg["sample_config"]["mode"], "full")
        for key in ("vmstat", "trace", "tasktime", "smaps"):
            self.assertEqual(cfg["sample_config"][key], sample_cfg()[key])

    def test_legacy_enabled_is_replaced_by_mode(self):
        p = self.write(config({"enabled": False, "vmstat": {}}))
        rc, out, _ = self.run_cli("sampling", str(p), "light")
        self.assertEqual(rc, 0, out)
        sc = self.load(p)["sample_config"]
        self.assertNotIn("enabled", sc)
        self.assertEqual(sc["mode"], "light")
        self.assertIn("删除 sample_config.enabled", out)

    def test_already_in_that_mode_changes_nothing(self):
        p = self.write(config({"mode": "light", "vmstat": {}}))
        before = p.read_text(encoding="utf-8")
        rc, out, _ = self.run_cli("sampling", str(p), "light")
        self.assertEqual(rc, 0)
        self.assertIn("没有改动", out)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_on_a_default_config_is_a_no_op(self):
        """没写 mode 就是 full： `on` 不应为了“显式”多写一个键。"""
        p = self.write(config())
        before = p.read_text(encoding="utf-8")
        rc, out, _ = self.run_cli("sampling", str(p), "on")
        self.assertEqual(rc, 0)
        self.assertIn("没有改动", out)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_dry_run_does_not_write(self):
        p = self.write(config())
        before = p.read_text(encoding="utf-8")
        rc, out, _ = self.run_cli("sampling", str(p), "light", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("预览（未写出）", out)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_invalid_config_is_refused_and_left_untouched(self):
        p = self.write(config({"nope": {}}))
        before = p.read_text(encoding="utf-8")
        rc, _, err = self.run_cli("sampling", str(p), "light")
        self.assertEqual(rc, 2)
        self.assertIn("当前配置不合法", err)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_unknown_mode_is_refused(self):
        p = self.write(config())
        before = p.read_text(encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            cli.main(["sampling", str(p), "lite"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("invalid choice", err.getvalue())
        self.assertEqual(p.read_text(encoding="utf-8"), before)


class ManifestLightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_light_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def pkg(self, raw):
        d = self.tmp / "p"
        d.mkdir(exist_ok=True)
        (d / "sampler.json").write_text(json.dumps(raw), encoding="utf-8")
        return d

    def test_light_must_be_boolean(self):
        d = self.pkg({"light": "yes", "source": {"read": "/x", "output": "x.csv"}})
        with self.assertRaises(mf.ManifestError):
            mf.load_manifest(d, "sampler")

    def test_light_defaults_to_false_and_can_be_true(self):
        self.assertFalse(mf.load_manifest(
            self.pkg({"source": {"read": "/x", "output": "x.csv"}}), "sampler").light)
        self.assertTrue(mf.load_manifest(
            self.pkg({"light": True, "source": {"read": "/x", "output": "x.csv"}}),
            "sampler").light)

    def test_shipped_sampler_declarations_match_the_light_set(self):
        keys = sampler_config_keys()
        for key in LIGHT_KEYS:
            with self.subTest(sampler=key):
                self.assertTrue(any(getattr(c, "light", False) for c in keys[key]),
                                f"{key} 应该在轻采样里")
        for key in ("trace", "smaps"):
            with self.subTest(sampler=key):
                self.assertFalse(any(getattr(c, "light", False) for c in keys[key]),
                                 f"{key} 不应该在轻采样里")


class ExplainTest(unittest.TestCase):
    def test_mode_is_explained_at_its_real_path(self):
        e = explain.entry("mode")
        self.assertEqual(e["path"], "sample_config.mode")
        self.assertEqual(e["default"], "full")

    def test_light_capable_sampler_says_so(self):
        facts = dict(explain.entry("vmstat")["facts"])
        self.assertIn("轻采样", facts)
        self.assertNotIn("轻采样", dict(explain.entry("trace")["facts"]))

    def test_catalog_lists_mode(self):
        names = {n for _, items in explain.catalog() for n, _ in items}
        self.assertIn("mode", names)


class DescribeTest(unittest.TestCase):
    def test_validate_states_the_mode_and_what_it_collects(self):
        cfg = config({"mode": "light", "trace": {}, "buddyinfo": {}})
        lines = modes.sampling_lines(cfg)
        text = "\n".join(lines)
        self.assertIn("采样模式: light", text)
        self.assertIn("+ buddyinfo", text)
        self.assertIn("+ vmstat", text)
        self.assertNotIn("+ trace", text)

    def test_off_says_the_workload_still_runs(self):
        self.assertEqual(modes.sampling_lines(config({"mode": "off"})),
                         ["采样模式: off（不采样；工作负载照跑）"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
