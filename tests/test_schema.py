"""核心配置键的声明表（experiment/schema.py）：体检、严格校验、与旧元组/校验的一致、现有模板不被误伤。"""
from __future__ import annotations

import glob
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework.experiment import schema, validation  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402


def _cfg(**conf):
    base = {"exp_ctx": {"exp_name": "t", "platform": "pixel"}, "backend": {"name": "prepare_only", "config": {}}}
    base.update(conf)
    return {"config_version": 2, "config": base, "sample_config": {"enabled": False}}


def _err(cfg):
    try:
        validate_config(cfg)
    except ConfigError as exc:
        return str(exc)
    return ""


class DeclarationsTest(unittest.TestCase):
    def test_every_key_and_every_field_has_a_description(self):
        self.assertEqual(schema.lint(), [])

    def test_lint_actually_catches_a_missing_description(self):
        saved = schema._SPECS["rounds"]["description"]
        try:
            schema._SPECS["rounds"]["description"] = "  "
            self.assertEqual(schema.lint(), ["rounds: 缺 description"])
        finally:
            schema._SPECS["rounds"]["description"] = saved

    def test_lint_also_catches_a_missing_description_on_a_sub_field(self):
        saved = schema._SPECS["sysctl_nodes"]["item_fields"]["patch"]["description"]
        try:
            schema._SPECS["sysctl_nodes"]["item_fields"]["patch"]["description"] = ""
            self.assertEqual(schema.lint(), ["sysctl_nodes.patch: 缺 description"])
        finally:
            schema._SPECS["sysctl_nodes"]["item_fields"]["patch"]["description"] = saved

    def test_all_core_keys_are_declared_and_nothing_else_is_accepted_in_config(self):
        self.assertEqual(set(schema.keys("config")),
                         {"exp_ctx", "backend", "platform", "transport", "sysctl_nodes", "boot_params",
                          "precondition", "rounds", "zram", "vendor_hooks", "hooks"})
        self.assertEqual(set(schema.keys("file")), {"config_version", "name", "config", "sample_config", "delay"})
        self.assertEqual(validation.CONFIG_KEYS, schema.keys("config"))
        self.assertEqual(validation.TOP_LEVEL_KEYS, schema.keys("file"))

    def test_the_old_key_tuples_now_come_from_the_declarations(self):
        self.assertEqual(validation.EXP_CTX_KEYS, ("exp_name", "platform", "serial"))
        self.assertEqual(validation.ZRAM_KEYS, ("device", "disksize", "comp_algorithm", "multi_pages_bypass",
                                                "compact_threshold", "compact_low_threshold", "compact_delay_ms",
                                                "swap_priority", "reset"))
        from exp_framework.utils import vendor_hook
        self.assertEqual(vendor_hook.ITEM_KEYS, ("state", "params", "ko", "description", "patch"))

    def test_field_specs_use_the_same_vocabulary_as_plugin_params(self):
        node = schema.fields_of("sysctl_nodes")
        self.assertEqual({k: (v["type"], bool(v.get("required"))) for k, v in node.items()},
                         {"param": ("string", True), "path": ("string", True), "expected": ("string", True),
                          "description": ("string", False), "patch": ("string", False)})
        self.assertEqual(schema.fields_of("precondition")["mode"]["enum"], ["once", "per_round", "none"])
        self.assertEqual(schema.fields_of("zram")["reset"]["default"], "auto")
        self.assertEqual(schema.fields_of("rounds"), {}, "标量没有子字段")

    def test_notes_exist_where_a_pitfall_is_known(self):
        for key in ("sysctl_nodes", "zram", "vendor_hooks", "precondition", "sample_config"):
            self.assertTrue(schema.spec(key).get("note"), key)


class SysctlNodesTest(unittest.TestCase):
    NODE = {"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"}

    def test_a_valid_node_with_and_without_the_optional_fields(self):
        self.assertEqual(_err(_cfg(sysctl_nodes=[self.NODE])), "")
        self.assertEqual(_err(_cfg(sysctl_nodes=[{**self.NODE, "description": "回收倾向", "patch": "patches/x.patch"}])), "")
        self.assertEqual(_err(_cfg(sysctl_nodes=[])), "")

    def test_a_typo_is_reported_with_a_suggestion_instead_of_silently_ignored(self):
        err = _err(_cfg(sysctl_nodes=[{"param": "x", "path": "/p", "expcted": "0"}]))
        self.assertIn("未知参数 'expcted'（是不是 'expected'？）", err)
        self.assertIn("缺少必填参数 ['expected']", err)
        self.assertIn("config.sysctl_nodes[0](x)", err, "错误里要指出是第几项、哪个 param")

    def test_missing_required_fields_are_each_reported(self):
        for drop in ("param", "path", "expected"):
            with self.subTest(drop=drop):
                node = {k: v for k, v in self.NODE.items() if k != drop}
                self.assertIn(f"缺少必填参数 ['{drop}']", _err(_cfg(sysctl_nodes=[node])))

    def test_expected_accepts_numbers_and_booleans(self):
        for v in (60, 0.5, True, False, "60"):
            with self.subTest(expected=v):
                self.assertEqual(_err(_cfg(sysctl_nodes=[{**self.NODE, "expected": v}])), "")

    def test_expected_is_written_and_compared_as_text(self):
        from exp_framework.utils import sysctl_util, values
        self.assertEqual(values.as_text(60), "60")
        self.assertEqual(values.as_text(True), "1")
        self.assertEqual(values.as_text(False), "0")
        self.assertTrue(sysctl_util._match("Y", values.as_text(True)))
        self.assertTrue(sysctl_util._match("always [madvise] never", "[madvise]"))
        self.assertFalse(sysctl_util._match("61", values.as_text(60)))

    def test_shape_errors(self):
        self.assertIn("必须是数组", _err(_cfg(sysctl_nodes={"param": "x"})))
        self.assertIn("必须是对象", _err(_cfg(sysctl_nodes=["swappiness"])))

    def test_the_second_bad_node_is_the_one_named(self):
        err = _err(_cfg(sysctl_nodes=[self.NODE, {**self.NODE, "param": "b", "path": 5}]))
        self.assertIn("config.sysctl_nodes[1](b)", err)
        self.assertNotIn("sysctl_nodes[0]", err)


class BootParamsAndPreconditionTest(unittest.TestCase):
    def test_boot_params_keep_their_real_shapes(self):
        self.assertEqual(_err(_cfg(boot_params=[{"param": "thp", "path": "/sys/x", "expected": "[madvise]"},
                                                {"param": "cmdline", "expected": "thp_anon=16K:always", "contains": True}])), "")
        self.assertIn("应为 boolean", _err(_cfg(boot_params=[{"param": "a", "expected": "b", "contains": "yes"}])))
        self.assertIn("是不是 'expected'", _err(_cfg(boot_params=[{"param": "a", "expcted": "b"}])))

    def test_precondition(self):
        self.assertEqual(_err(_cfg(precondition={"mode": "once", "restart": True})), "")
        self.assertEqual(_err(_cfg(precondition={"mode": None, "restart": True})), "", "null 等于没写")
        self.assertIn("是不是 'mode'", _err(_cfg(precondition={"mod": "once"})))
        self.assertIn("不在候选", _err(_cfg(precondition={"mode": "sometimes"})))
        self.assertIn("应为 boolean", _err(_cfg(precondition={"restart": "yes"})))


class NonObjectBlocksDoNotCrashTest(unittest.TestCase):
    """校验函数不能被“写错类型”的块弄崩：以前 `precondition: "once"`（字符串）会让后面把它当 dict 用的代码抛 AttributeError，
    用户看到的是一个 Python 异常而不是“不是对象”。现在在更早的位置就拦下，给出人话。"""

    def test_precondition_given_as_a_string_is_a_config_error_not_an_attribute_error(self):
        err = _err(_cfg(precondition="once"))
        self.assertIn("config.precondition 必须是对象", err)

    def test_each_object_block_reports_the_wrong_type_instead_of_crashing(self):
        for key, bad in (("precondition", [1]), ("precondition", 5)):
            with self.subTest(key=key, bad=bad):
                self.assertIn(f"config.{key} 必须是对象", _err(_cfg(**{key: bad})))


class ExistingTemplatesTest(unittest.TestCase):
    def test_no_shipped_template_is_rejected_by_the_declared_shapes(self):
        bad = {}
        n = 0
        for f in sorted(glob.glob(str(ROOT / "tests" / "fixtures" / "configs" / "*.json"))):
            try:
                d = json.loads(Path(f).read_text(encoding="utf-8"))
            except ValueError:
                continue
            c = d.get("config")
            if not isinstance(c, dict):
                continue
            n += 1
            errs = schema.check_config(c)
            if errs:
                bad[Path(f).name] = errs[:2]
        self.assertGreaterEqual(n, 5, "确实扫到了模板")
        self.assertEqual(bad, {})


class PluginDeclarationsTest(unittest.TestCase):
    def test_every_declared_plugin_param_has_a_description(self):
        """已声明 params 的内置插件，每个参数都要有说明（explain / UI 提示读它）。没声明 params 的类不在这里报，
        `expf explain` 会把它们标为“(未声明)”。"""
        from exp_framework.experiment.experiment import REGISTRY
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        from exp_framework.transport import TRANSPORT_REGISTRY
        miss = []
        classes = [("backend", n, c) for n, c in REGISTRY.items()] + \
                  [("platform", n, c) for n, c in PLATFORM_REGISTRY.items()] + \
                  [("transport", n, c) for n, c in TRANSPORT_REGISTRY.items()]
        for kind, name, cls in classes:
            for k, v in (cls.declared_params() or {}).items():
                if not (v.get("description") or "").strip():
                    miss.append(f"{kind}:{name}.{k}")
        self.assertEqual(miss, [])


if __name__ == "__main__":
    unittest.main()
