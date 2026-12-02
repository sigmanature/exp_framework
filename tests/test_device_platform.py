"""device_platform 的设备→平台推断单测（不连真机）。"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.platform  # noqa: E402,F401  (注册副作用)
from exp_framework import cli, device_platform as dp  # noqa: E402

INFOS = [
    {"serial": "P1", "state": "device", "product": "oriole",
     "model": "Pixel_6"},
    {"serial": "X1", "state": "device", "product": "private_device",
     "model": "2612CRPFFC"},
    {"serial": "O1", "state": "device", "product": "unknown_board",
     "model": "PRIVATE_MODEL"},
    {"serial": "N1", "state": "device"},
]


class ProductMappingTest(unittest.TestCase):
    def test_declared_products_map_to_platforms(self):
        self.assertEqual(dp.platform_for_product("oriole"), "pixel")
        self.assertEqual(dp.platform_for_product("cvd"), "cvd")
        self.assertEqual(dp.platform_for_product("private_device"), "private_device")
        self.assertEqual(dp.platform_for_product("private_device"), "private_device")

    def test_undeclared_or_empty_product_is_unknown(self):
        self.assertEqual(dp.platform_for_product("unknown_board"), "")
        self.assertEqual(dp.platform_for_product(""), "")

    def test_exact_name_beats_a_variant_claiming_the_same_product(self):
        """private_device 真机同时被 private_device / private_device_image 声明时，必须选中 private_device。"""
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        if "private_device_image" not in PLATFORM_REGISTRY:
            self.skipTest("用户插件 private_device_image 未加载")
        self.assertEqual(dp.platform_for_product("private_device"), "private_device")


class VariantInheritanceTest(unittest.TestCase):
    """插件变体（继承基础平台、因而继承它的 device_products）不能把设备判成 unknown。

    真实案例：用户插件 pixel_boot_image 继承 pixel，两者都声明 oriole。曾经按
    “平台名 == product”兜底，oriole 既不等于 pixel 也不等于 pixel_boot_image，
    于是 platform_for_product('oriole') 返回空 —— UI 提示“无法从设备信息判断平台”，
    expf devices 把 Pixel 6 显示成 unknown。设备身份应由基础平台决定。
    """

    def test_an_inherited_variant_resolves_to_the_base_platform(self):
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        from exp_framework.platform.pixel import Pixel

        class PixelVariant(Pixel):        # 与 pixel_boot_image 同形：只继承、不重声明
            pass

        with mock.patch.dict(PLATFORM_REGISTRY,
                             {"pixel": Pixel, "pixel_variant": PixelVariant}, clear=True):
            self.assertEqual(dp.platform_for_product("oriole"), "pixel")
            self.assertEqual(dp.base_platforms(["pixel", "pixel_variant"]), ["pixel"])

    def test_platforms_that_are_not_variants_of_each_other_stay_unknown(self):
        from exp_framework.experiment.platform import PLATFORM_REGISTRY, Platform
        from exp_framework.platform.pixel import Pixel

        class SameProductElsewhere(Platform):
            device_products = ("oriole",)

        with mock.patch.dict(PLATFORM_REGISTRY,
                             {"pixel": Pixel, "elsewhere": SameProductElsewhere}, clear=True):
            self.assertEqual(dp.platform_for_product("oriole"), "",
                             "互不继承的平台抢同一 product 时不能猜")


class InferTest(unittest.TestCase):
    def test_product_is_used_and_unknown_is_not_guessed(self):
        self.assertEqual(dp.infer_platform("X1", INFOS), ("private_device", "product"))
        self.assertEqual(dp.infer_platform("O1", INFOS), ("", "product"))
        self.assertEqual(dp.infer_platform("N1", INFOS), ("", ""))
        self.assertEqual(dp.infer_platform("MISSING", INFOS), ("", ""))

    def test_adb_failure_returns_empty_not_raise(self):
        with mock.patch.object(dp, "adb_device_infos",
                               side_effect=RuntimeError("adb missing")):
            self.assertEqual(dp.infer_platform("X1"), ("", ""))


class SerialResolveTest(unittest.TestCase):
    def test_explicit_wins_over_inference(self):
        with mock.patch.object(dp, "infer_platform",
                               return_value=("private_device", "product")):
            self.assertEqual(dp.platform_for_serial("X1", "pixel"), "pixel")

    def test_live_product_then_unique_history(self):
        with mock.patch.object(dp, "infer_platform",
                               return_value=("private_device", "product")):
            self.assertEqual(dp.platform_for_serial("X1"), "private_device")
        with mock.patch.object(dp, "infer_platform", return_value=("", "")):
            self.assertEqual(
                dp.platform_for_serial("X1", rows=[{"platform": "private_device"}]),
                "private_device")
            self.assertIsNone(dp.platform_for_serial(
                "X1", rows=[{"platform": "pixel"}, {"platform": "private_device"}]))


class ApplyConfigTest(unittest.TestCase):
    def test_fills_missing_platform(self):
        cfg = {"config": {"exp_ctx": {"serial": "X1"}}}
        with mock.patch.object(dp, "infer_platform",
                               return_value=("private_device", "product")):
            self.assertIsNone(dp.apply_device_platform(cfg, "X1"))
        self.assertEqual(cfg["config"]["exp_ctx"]["platform"], "private_device")

    def test_rejects_mismatch_but_keeps_unknown(self):
        cfg = {"config": {"exp_ctx": {"platform": "pixel"}}}
        with mock.patch.object(dp, "infer_platform",
                               return_value=("private_device", "product")):
            err = dp.apply_device_platform(cfg, "X1")
        self.assertIn("private_device", err)
        self.assertIn("pixel", err)
        with mock.patch.object(dp, "infer_platform", return_value=("", "")):
            self.assertIsNone(dp.apply_device_platform(cfg, "X1"))
        self.assertEqual(cfg["config"]["exp_ctx"]["platform"], "pixel")

    def test_variant_platform_on_same_product_is_kept(self):
        """显式选 private_device_image 时不能被基础平台 private_device 误判为冲突。"""
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        if "private_device_image" not in PLATFORM_REGISTRY:
            self.skipTest("用户插件 private_device_image 未加载")
        cfg = {"config": {"exp_ctx": {"platform": "private_device_image"}}}
        with mock.patch.object(dp, "infer_platform",
                               return_value=("private_device", "product")):
            self.assertIsNone(dp.apply_device_platform(cfg, "V1"))
        self.assertEqual(cfg["config"]["exp_ctx"]["platform"], "private_device_image")

    def test_non_adb_transport_is_not_inferred(self):
        cfg = {"config": {"exp_ctx": {"platform": "linux"},
                          "transport": {"name": "ssh"}}}
        with mock.patch.object(dp, "infer_platform",
                               return_value=("private_device", "product")) as infer:
            self.assertIsNone(dp.apply_device_platform(cfg, "u@h"))
        infer.assert_not_called()


class CliDevicesTest(unittest.TestCase):
    def test_devices_prints_serial_product_and_platform(self):
        out = io.StringIO()
        with mock.patch.object(dp, "adb_device_infos", return_value=INFOS), \
                contextlib.redirect_stdout(out):
            rc = cli.cmd_devices(SimpleNamespace(json=False))
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("private_device", text)
        self.assertIn("pixel", text)
        self.assertIn("unknown", text)

    def test_devices_json_is_structured(self):
        out = io.StringIO()
        with mock.patch.object(dp, "adb_device_infos", return_value=INFOS), \
                contextlib.redirect_stdout(out):
            rc = cli.cmd_devices(SimpleNamespace(json=True))
        self.assertEqual(rc, 0)
        rows = {r["serial"]: r for r in json.loads(out.getvalue())}
        self.assertEqual(rows["X1"]["platform"], "private_device")
        self.assertEqual(rows["O1"]["platform"], "unknown")

    def test_devices_failure_returns_2(self):
        err = io.StringIO()
        with mock.patch.object(dp, "adb_device_infos",
                               side_effect=RuntimeError("adb missing")), \
                contextlib.redirect_stderr(err):
            rc = cli.cmd_devices(SimpleNamespace(json=False))
        self.assertEqual(rc, 2)
        self.assertIn("adb", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
