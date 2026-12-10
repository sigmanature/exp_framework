"""平台设置（config.platform）的声明与校验。

平台和采样器/后端是同一套契约：名字 + 声明的参数（类型/默认/枚举/说明/必填）→ 同时驱动校验、默认值、UI 提示。
以前 config.platform 是自由对象：我实测放进 {"cooldwon": true, "lock_frq": true} 校验照样通过，开关拼错就静默不生效。

这里用本地假平台验证通用规则；具体平台的设置由它自己的测试负责。
"""
from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.platform  # noqa: E402,F401
from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment.platform import (PLATFORM_REGISTRY, Platform,  # noqa: E402
                                               create_platform, register_platform)
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402


def _cfg(platform_name="pixel", platform=None, ctx=None, config=None, backend=None):
    conf = {"exp_ctx": {"exp_name": "t", "platform": platform_name, **(ctx or {})},
            "backend": backend or {"name": "prepare_only", "config": {}}, **(config or {})}
    if platform is not None:
        conf["platform"] = platform
    return {"config_version": 2, "config": conf, "sample_config": {}}


def _errors(cfg):
    try:
        validate_config(cfg)
    except ConfigError as exc:
        return str(exc)
    return ""


def _register(name, params):
    cls = type(name.title(), (Platform,), {"params": params})
    register_platform(name)(cls)
    return cls


class DeclarationTest(unittest.TestCase):
    def test_builtin_platforms_declare_their_settings(self):
        self.assertIsNotNone(PLATFORM_REGISTRY["pixel"].declared_params())
        self.assertEqual(sorted(PLATFORM_REGISTRY["pixel"].declared_params()),
                         ["cooldown", "lock_freq", "lock_freq_percent",
                          "vendor_boot_dir", "vendor_boot_dist_dir", "vendor_boot_drop_bootargs"])

    def test_every_declared_setting_has_a_description(self):
        for name, cls in PLATFORM_REGISTRY.items():
            for k, spec in cls.declared_params().items():
                self.assertTrue(spec.get("description"), f"{name}.{k} 缺说明（UI 提示和文档都靠它）")

    def test_bad_declaration_fails_at_registration_not_at_run_time(self):
        with self.assertRaises(mf.ManifestError):
            @register_platform("tmp_bad_decl")
            class Bad(Platform):
                params = {"x": {"type": "float"}}
        PLATFORM_REGISTRY.pop("tmp_bad_decl", None)

    def test_defaults_are_merged_into_cfg_and_user_values_win(self):
        _register("tmp_defaults", {"port": {"type": "integer", "default": 1234},
                                   "resume": {"type": "boolean", "default": True}})
        self.addCleanup(PLATFORM_REGISTRY.pop, "tmp_defaults", None)
        p = create_platform("tmp_defaults", {"port": 9}, {}, "S",
                            Path("/tmp/x"), threading.Event())
        self.assertEqual(p.cfg["port"], 9)
        self.assertEqual(p.cfg["resume"], True)

    def test_undeclared_platform_is_passed_through_unvalidated(self):
        @register_platform("tmp_undeclared")
        class Free(Platform):
            pass
        try:
            self.assertIsNone(Free.declared_params())
            self.assertEqual(_errors(_cfg("tmp_undeclared", {"anything": 1})), "")
        finally:
            PLATFORM_REGISTRY.pop("tmp_undeclared", None)


class ValidationTest(unittest.TestCase):
    def test_typos_are_reported_with_a_suggestion(self):
        err = _errors(_cfg(platform={"cooldwon": True, "lock_frq": True}))
        self.assertIn("未知参数 'cooldwon'", err)
        self.assertIn("是不是 'cooldown'", err)
        self.assertIn("是不是 'lock_freq'", err)

    def test_wrong_types_are_reported(self):
        err = _errors(_cfg(platform={"lock_freq": "yes", "vendor_boot_dir": 5}))
        self.assertIn("lock_freq: 应为 boolean", err)
        self.assertIn("vendor_boot_dir: 应为 string", err)

    def test_lock_freq_percent_enum(self):
        self.assertEqual(_errors(_cfg(platform={"lock_freq": True,
                                                "lock_freq_percent": 50})), "")
        err = _errors(_cfg(platform={"lock_freq_percent": 60}))
        self.assertIn("lock_freq_percent", err)
        self.assertIn("30, 40, 50, 75, 100", err)

    def test_valid_pixel_settings_pass(self):
        self.assertEqual(_errors(_cfg(platform={"cooldown": True, "lock_freq": True,
                                                "vendor_boot_dist_dir": "/d"})), "")
        self.assertEqual(_errors(_cfg()), "")

    def test_required_settings_are_enforced_even_when_the_block_is_absent(self):
        _register("tmp_required", {"home": {"type": "string", "required": True},
                                   "run_dir": {"type": "string", "required": True}})
        self.addCleanup(PLATFORM_REGISTRY.pop, "tmp_required", None)
        self.assertIn("缺少必填参数 ['home', 'run_dir']", _errors(_cfg("tmp_required")))
        self.assertIn("缺少必填参数 ['run_dir']", _errors(_cfg("tmp_required", {"home": "/h"})))
        self.assertEqual(_errors(_cfg("pixel")), "", "pixel 没有必填项，不写 platform 块照常")

    def test_integer_zero_one_is_not_a_boolean(self):
        """真实模板里曾有 adb_root_required: 1。严格类型就是要把这种含糊挡住。"""
        _register("tmp_bool", {"flag": {"type": "boolean", "default": False}})
        self.addCleanup(PLATFORM_REGISTRY.pop, "tmp_bool", None)
        self.assertIn("应为 boolean", _errors(_cfg("tmp_bool", {"flag": 1})))

    def test_platform_setting_in_exp_ctx_is_rejected(self):
        err = _errors(_cfg(ctx={"vendor_boot_dist_dir": "/d"}))
        self.assertIn("未知键 'vendor_boot_dist_dir'", err)

    def test_unknown_exp_ctx_and_config_keys_are_rejected(self):
        err = _errors(_cfg(ctx={"exp_nmae": "x"}, config={"sysctl_node": []}))
        self.assertIn("未知键 'exp_nmae'", err)
        self.assertIn("是不是 'exp_name'", err)
        self.assertIn("未知键 'sysctl_node'", err)
        self.assertIn("是不是 'sysctl_nodes'", err)

    def test_unused_config_keys_are_rejected(self):
        err = _errors(_cfg(config={"counters": ["a"], "interval_s": 60}))
        self.assertIn("未知键 'counters'", err)
        self.assertIn("未知键 'interval_s'", err)

    def test_all_problems_are_reported_together(self):
        err = _errors(_cfg(platform={"cooldwon": True}, ctx={"vendor_boot_dir": "/x"},
                           config={"counters": []}))
        for part in ("cooldwon", "vendor_boot_dir", "'counters'"):
            self.assertIn(part, err)


class PreconditionWithPackagedBackendTest(unittest.TestCase):
    """precondition 是后端的钩子（backend.precondition()）。打包后端是外部脚本，没有这个钩子——配了也不会执行。"""

    def _packaged(self):
        import shutil
        import tempfile
        from exp_framework.backend import packaged as pb
        from exp_framework.experiment.experiment import REGISTRY, register
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        (d / "tpb").mkdir()
        (d / "tpb" / "run.sh").write_text("#!/bin/sh\n")
        (d / "tpb" / "backend.json").write_text("{}")
        register("tpb")(pb.make_packaged_backend(mf.load_manifest(d / "tpb", "backend")))
        self.addCleanup(REGISTRY.pop, "tpb", None)

    def test_precondition_with_a_packaged_backend_is_an_error_not_a_silent_noop(self):
        self._packaged()
        err = _errors(_cfg(backend={"name": "tpb", "config": {}},
                           config={"precondition": {"mode": "once"}}))
        self.assertIn("对打包后端 'tpb' 无效", err)
        self.assertIn("配了也不会执行", err)

    def test_a_restart_only_precondition_is_fine_for_a_packaged_backend(self):
        """“只重启”（restart: true，且只有 mode / restart 两个键）由平台完成，不依赖后端的 precondition() 钩子。"""
        self._packaged()
        self.assertNotIn("对打包后端", _errors(_cfg(
            platform_name="linux", backend={"name": "tpb", "config": {}},
            config={"precondition": {"mode": "once", "restart": True}})))
        self.assertIn("对打包后端 'tpb' 无效", _errors(_cfg(
            backend={"name": "tpb", "config": {}},
            config={"precondition": {"mode": "once", "restart": False}})))

    def test_explicit_none_and_no_block_are_fine(self):
        self._packaged()
        self.assertEqual(_errors(_cfg(backend={"name": "tpb", "config": {}},
                                      config={"precondition": {"mode": "none"}})), "")
        self.assertEqual(_errors(_cfg(backend={"name": "tpb", "config": {}})), "")

    def test_builtin_backends_keep_precondition(self):
        self.assertEqual(_errors(_cfg(backend={"name": "memstress", "config": {"packages": ["a.b"]}},
                                      config={"precondition": {"mode": "once"}})), "")


class RepoTemplatesTest(unittest.TestCase):
    def test_every_fixture_template_validates(self):
        n = 0
        for f in sorted((ROOT / "tests" / "fixtures" / "configs").glob("*.json")):
            d = json.loads(f.read_text(encoding="utf-8"))
            with self.subTest(template=f.name):
                validate_config(d)
                n += 1
        self.assertGreaterEqual(n, 5)


if __name__ == "__main__":
    unittest.main()
