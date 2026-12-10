"""平台注册与能力查询：类名派生 key、能力声明、通用代码不写平台名。

这一层是“通用代码不认识具体平台”的契约：
- 注册 key 默认来自类名（CamelCase → snake_case），公开/稳定平台可以显式覆盖；
- 平台用 capabilities 声明行为策略，用 default_for 声明传输兜底；
- runner / scheduler / UI 只调用查询 API。
"""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.platform  # noqa: E402,F401
from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment.platform import (Cap, PLATFORM_REGISTRY, Platform,  # noqa: E402
                                               default_platform_for, platform_has,
                                               platform_names, platforms_with,
                                               register_platform)


class RegistryTest(unittest.TestCase):
    def test_key_defaults_to_class_name(self):
        @register_platform
        class MyBoard(Platform):
            transports = ("ssh",)

        self.addCleanup(PLATFORM_REGISTRY.pop, "my_board", None)
        self.assertEqual(MyBoard.name, "my_board")
        self.assertIn("my_board", platform_names(transport="ssh"))
        self.assertNotIn("my_board", platform_names(transport="adb"))

    def test_acronym_class_name_becomes_snake_case(self):
        @register_platform
        class CVDPlatform(Platform):
            pass

        self.addCleanup(PLATFORM_REGISTRY.pop, "cvd_platform", None)
        self.assertEqual(CVDPlatform.name, "cvd_platform")

    def test_explicit_name_wins_over_class_name(self):
        @register_platform("stable_key")
        class Whatever(Platform):
            pass

        self.addCleanup(PLATFORM_REGISTRY.pop, "stable_key", None)
        self.assertEqual(Whatever.name, "stable_key")
        self.assertNotIn("whatever", PLATFORM_REGISTRY)

    def test_duplicate_name_is_rejected_not_silently_overwritten(self):
        @register_platform("dup_key")
        class First(Platform):
            pass

        self.addCleanup(PLATFORM_REGISTRY.pop, "dup_key", None)
        with self.assertRaises(mf.ManifestError):
            @register_platform("dup_key")
            class Second(Platform):
                pass
        self.assertIs(PLATFORM_REGISTRY["dup_key"], First)

    def test_subclass_does_not_inherit_the_base_registration_key(self):
        @register_platform
        class BaseBoard(Platform):
            pass

        @register_platform
        class VariantBoard(BaseBoard):
            pass

        self.addCleanup(PLATFORM_REGISTRY.pop, "variant_board", None)
        self.addCleanup(PLATFORM_REGISTRY.pop, "base_board", None)
        self.assertEqual(BaseBoard.name, "base_board")
        self.assertEqual(VariantBoard.name, "variant_board")
        self.assertIs(PLATFORM_REGISTRY["base_board"], BaseBoard)
        self.assertIs(PLATFORM_REGISTRY["variant_board"], VariantBoard)


class CapabilityTest(unittest.TestCase):
    def test_unknown_capability_fails_at_class_creation(self):
        with self.assertRaises(TypeError):
            class Bad(Platform):
                capabilities = {"not_a_real_capability"}

    def test_capabilities_are_normalized_and_queryable(self):
        @register_platform("cap_board")
        class CapBoard(Platform):
            transports = ("adb",)
            capabilities = {Cap.SELF_BOOT, "adb_loopback"}

        self.addCleanup(PLATFORM_REGISTRY.pop, "cap_board", None)
        self.assertTrue(platform_has("cap_board", Cap.SELF_BOOT))
        self.assertTrue(platform_has("cap_board", Cap.ADB_LOOPBACK))
        self.assertEqual(platforms_with(Cap.SELF_BOOT), ["cap_board"])
        self.assertEqual(platforms_with(Cap.ADB_LOOPBACK, transport="adb"), ["cap_board"])
        self.assertEqual(platforms_with(Cap.ADB_LOOPBACK, transport="ssh"), [])
        self.assertFalse(platform_has("missing", Cap.SELF_BOOT))

    def test_old_boolean_declarations_still_work(self):
        @register_platform("old_board")
        class OldBoard(Platform):
            self_boot = True
            adb_loopback = True

        self.addCleanup(PLATFORM_REGISTRY.pop, "old_board", None)
        self.assertTrue(platform_has("old_board", Cap.SELF_BOOT))
        self.assertTrue(platform_has("old_board", Cap.ADB_LOOPBACK))

    def test_default_for_is_declared_not_hardcoded(self):
        @register_platform("default_board")
        class DefaultBoard(Platform):
            transports = ("telnet",)
            default_for = ("telnet",)

        self.addCleanup(PLATFORM_REGISTRY.pop, "default_board", None)
        self.assertEqual(default_platform_for("telnet"), "default_board")
        self.assertIsNone(default_platform_for("no_such_transport"))


class GenericCodeHasNoPlatformNamesTest(unittest.TestCase):
    """通用模块里出现已注册平台名的字符串字面量 = 抽象又漏了。"""

    def test_no_registered_platform_name_literals_outside_platform_package(self):
        names = set(platform_names())
        platform_dir = ROOT / "src" / "exp_framework" / "platform"
        bad = []
        for path in sorted((ROOT / "src" / "exp_framework").rglob("*.py")):
            if platform_dir in path.parents or "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            doc_nodes = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                    body = getattr(node, "body", [])
                    if (body and isinstance(body[0], ast.Expr)
                            and isinstance(body[0].value, ast.Constant)
                            and isinstance(body[0].value.value, str)):
                        doc_nodes.add(id(body[0].value))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and node.value in names and id(node) not in doc_nodes):
                    bad.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.value!r}")
        self.assertEqual(bad, [], "通用代码里出现平台名；改用 capabilities / default_for 查询")


if __name__ == "__main__":
    unittest.main()
