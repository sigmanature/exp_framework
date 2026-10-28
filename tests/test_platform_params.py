"""平台设置（config.platform）的声明与校验。

平台和采样器/后端是同一套契约：名字 + 声明的参数（类型/默认/枚举/说明/必填）→ 同时驱动校验、默认值、UI 提示。
以前 config.platform 是自由对象：我实测放进 {"cooldwon": true, "lock_frq": true} 校验照样通过，开关拼错就静默不生效。
"""
from __future__ import annotations

import ast
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.platform  # noqa: E402,F401
from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment.platform import (PLATFORM_REGISTRY, Platform,  # noqa: E402
                                               create_platform, register_platform)
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

CVD_OK = {"home": "/h", "run_dir": "/r"}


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


class DeclarationTest(unittest.TestCase):
    def test_builtin_platforms_declare_their_settings(self):
        for name in ("pixel", "cvd"):
            self.assertIsNotNone(PLATFORM_REGISTRY[name].declared_params(), name)
        self.assertEqual(sorted(PLATFORM_REGISTRY["pixel"].declared_params()),
                         ["cooldown", "lock_freq", "lock_freq_percent",
                          "vendor_boot_dir", "vendor_boot_dist_dir"])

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
        p = create_platform("cvd", {**CVD_OK, "port": 1234}, {}, "S", Path("/tmp/x"), __import__("threading").Event())
        self.assertEqual(p.cfg["port"], 1234)
        self.assertEqual(p.cfg["cid"], 3)
        self.assertEqual(p.cfg["resume"], True)
        self.assertNotIn("extra_kernel_cmdline", p.cfg, "“有没有写”本身是语义的键不能被补默认值")
        self.assertNotIn("folio_cap_expected", p.cfg)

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

    def test_valid_pixel_and_cvd_settings_pass(self):
        self.assertEqual(_errors(_cfg(platform={"cooldown": True, "lock_freq": True, "vendor_boot_dist_dir": "/d"})), "")
        self.assertEqual(_errors(_cfg("cvd", {**CVD_OK, "port": 16532, "resume": True, "adb_root_required": False})), "")

    def test_required_settings_are_enforced_even_when_the_block_is_absent(self):
        self.assertIn("缺少必填参数 ['home', 'run_dir']", _errors(_cfg("cvd")))
        self.assertIn("缺少必填参数 ['run_dir']", _errors(_cfg("cvd", {"home": "/h"})))
        self.assertEqual(_errors(_cfg("pixel")), "", "pixel 没有必填项，不写 platform 块照常")

    def test_integer_zero_one_is_not_a_boolean(self):
        """真实模板里曾有 adb_root_required: 1。严格类型就是要把这种含糊挡住（模板已规整成 true）。"""
        self.assertIn("应为 boolean", _errors(_cfg("cvd", {**CVD_OK, "adb_root_required": 1})))

    def test_vendor_boot_in_exp_ctx_is_rejected_with_the_new_location(self):
        err = _errors(_cfg(ctx={"vendor_boot_dist_dir": "/d"}))
        self.assertIn("exp_ctx.vendor_boot_dist_dir", err)
        self.assertIn("已迁到 config.platform.vendor_boot_dist_dir", err)
        self.assertIn("clean_templates.py", err)

    def test_unknown_exp_ctx_and_config_keys_are_rejected(self):
        err = _errors(_cfg(ctx={"exp_nmae": "x"}, config={"sysctl_node": []}))
        self.assertIn("未知键 'exp_nmae'", err)
        self.assertIn("是不是 'exp_name'", err)
        self.assertIn("未知键 'sysctl_node'", err)
        self.assertIn("是不是 'sysctl_nodes'", err)

    def test_dead_config_keys_say_why(self):
        err = _errors(_cfg(config={"counters": ["a"], "interval_s": 60}))
        self.assertIn("没有任何代码读 config.counters", err)
        self.assertIn("没有任何代码读 config.interval_s", err)

    def test_all_problems_are_reported_together(self):
        err = _errors(_cfg(platform={"cooldwon": True}, ctx={"vendor_boot_dir": "/x"}, config={"counters": []}))
        for part in ("cooldwon", "vendor_boot_dir", "config.counters"):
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
        err = _errors(_cfg(backend={"name": "tpb", "config": {}}, config={"precondition": {"mode": "once", "restart": True}}))
        self.assertIn("对打包后端 'tpb' 无效", err)
        self.assertIn("配了也不会执行", err)

    def test_explicit_none_and_no_block_are_fine(self):
        self._packaged()
        self.assertEqual(_errors(_cfg(backend={"name": "tpb", "config": {}}, config={"precondition": {"mode": "none"}})), "")
        self.assertEqual(_errors(_cfg(backend={"name": "tpb", "config": {}})), "")

    def test_builtin_backends_keep_precondition(self):
        self.assertEqual(_errors(_cfg(backend={"name": "memstress", "config": {"packages": ["a.b"]}},
                                      config={"precondition": {"mode": "once"}})), "")


class CuttlefishInlineDefaultsDriftTest(unittest.TestCase):
    """cvd 的 lifecycle/guest/workload_install 里为了能脱离平台类单独调用，保留了内联默认值
    （`cfg.get("port", 16520)`）。声明（params.py）才是权威：这里逐个核对二者一致，防止漂移。"""

    def test_inline_literal_defaults_equal_the_declared_defaults(self):
        specs = PLATFORM_REGISTRY["cvd"].declared_params()
        found = 0
        for path in sorted((ROOT / "src/exp_framework/platform/cvd").glob("*.py")):
            if path.name == "params.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "get" and len(node.args) == 2
                        and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                        and isinstance(node.args[1], ast.Constant)):
                    continue
                key, lit = node.args[0].value, node.args[1].value
                if key not in specs or "default" not in specs[key]:
                    continue
                found += 1
                self.assertEqual(lit, specs[key]["default"],
                                 f"{path.name}:{node.lineno} cfg.get({key!r}, {lit!r}) 与声明的默认值 "
                                 f"{specs[key]['default']!r} 不一致（以 params.py 为准）")
        self.assertGreater(found, 15, "扫描器没扫到足够多的内联默认值——是不是写法变了？")

    def test_declared_defaults_have_the_declared_type(self):
        for k, spec in PLATFORM_REGISTRY["cvd"].declared_params().items():
            if "default" in spec:
                self.assertEqual(mf._value_errors(spec["default"], spec, k), [], k)


class RepoTemplatesTest(unittest.TestCase):
    def test_every_template_platform_block_validates_against_its_platform(self):
        n = 0
        for f in sorted((ROOT / "config").glob("*.json")):
            if f.name == "default_sample_config.json":
                continue
            d = json.loads(f.read_text(encoding="utf-8"))
            with self.subTest(template=f.name):
                validate_config(d)
                n += 1
        self.assertGreater(n, 100)


if __name__ == "__main__":
    unittest.main()
