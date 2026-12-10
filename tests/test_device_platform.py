"""device_platform 的设备→平台推断单测（不连真机）。

用本地假平台验证通用规则：product 声明、变体收敛、冲突不猜、历史兜底。
不依赖任何真实设备代号。
"""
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
from exp_framework.experiment.platform import (PLATFORM_REGISTRY, Platform,  # noqa: E402
                                               register_platform)


class FakePhone(Platform):
    device_products = ("fake_phone",)


class FakePhoneVariant(FakePhone):
    """与真实变体插件同形：只继承、不重声明 device_products。"""


class OtherPhone(Platform):
    device_products = ("other_phone",)


class SameProductElsewhere(Platform):
    device_products = ("fake_phone",)


INFOS = [
    {"serial": "P1", "state": "device", "product": "fake_phone", "model": "Fake_1"},
    {"serial": "O1", "state": "device", "product": "other_phone", "model": "Other_1"},
    {"serial": "N1", "state": "device"},
]


def _registry(**extra):
    table = {"fake_phone": FakePhone, "other_phone": OtherPhone}
    table.update(extra)
    return mock.patch.dict(PLATFORM_REGISTRY, table, clear=True)


class ProductMappingTest(unittest.TestCase):
    def test_declared_products_map_to_platforms(self):
        with _registry():
            self.assertEqual(dp.platform_for_product("fake_phone"), "fake_phone")
            self.assertEqual(dp.platform_for_product("other_phone"), "other_phone")

    def test_undeclared_or_empty_product_is_unknown(self):
        with _registry():
            self.assertEqual(dp.platform_for_product("unknown_board"), "")
            self.assertEqual(dp.platform_for_product(""), "")

    def test_exact_name_beats_a_variant_claiming_the_same_product(self):
        with _registry(fake_phone_image=FakePhoneVariant):
            self.assertEqual(dp.platform_for_product("fake_phone"), "fake_phone")

    def test_platforms_that_are_not_variants_of_each_other_stay_unknown(self):
        with _registry(fake_phone_second=SameProductElsewhere):
            self.assertEqual(dp.platform_for_product("fake_phone"), "",
                             "互不继承的平台抢同一 product 时不能猜")


class InferTest(unittest.TestCase):
    def test_product_is_used_and_unknown_is_not_guessed(self):
        with _registry():
            self.assertEqual(dp.infer_platform("P1", INFOS), ("fake_phone", "product"))
            self.assertEqual(dp.infer_platform("N1", INFOS), ("", ""))
            self.assertEqual(dp.infer_platform("MISSING", INFOS), ("", ""))

    def test_adb_failure_returns_empty_not_raise(self):
        with mock.patch.object(dp, "adb_device_infos",
                               side_effect=RuntimeError("adb missing")):
            self.assertEqual(dp.infer_platform("P1"), ("", ""))


class SerialResolveTest(unittest.TestCase):
    def test_explicit_wins_over_inference(self):
        with mock.patch.object(dp, "infer_platform",
                               return_value=("fake_phone", "product")):
            self.assertEqual(dp.platform_for_serial("P1", "other_phone"), "other_phone")

    def test_live_product_then_unique_history(self):
        with mock.patch.object(dp, "infer_platform",
                               return_value=("fake_phone", "product")):
            self.assertEqual(dp.platform_for_serial("P1"), "fake_phone")
        with mock.patch.object(dp, "infer_platform", return_value=("", "")):
            self.assertEqual(
                dp.platform_for_serial("P1", rows=[{"platform": "fake_phone"}]),
                "fake_phone")
            self.assertIsNone(dp.platform_for_serial(
                "P1", rows=[{"platform": "other_phone"}, {"platform": "fake_phone"}]))


class ApplyConfigTest(unittest.TestCase):
    def test_fills_missing_platform(self):
        cfg = {"config": {"exp_ctx": {"serial": "P1"}}}
        with mock.patch.object(dp, "infer_platform",
                               return_value=("fake_phone", "product")):
            self.assertIsNone(dp.apply_device_platform(cfg, "P1"))
        self.assertEqual(cfg["config"]["exp_ctx"]["platform"], "fake_phone")

    def test_rejects_mismatch_but_keeps_unknown(self):
        cfg = {"config": {"exp_ctx": {"platform": "other_phone"}}}
        with _registry(), mock.patch.object(dp, "infer_platform",
                                            return_value=("fake_phone", "product")):
            err = dp.apply_device_platform(cfg, "P1")
        self.assertIn("fake_phone", err)
        self.assertIn("other_phone", err)
        with mock.patch.object(dp, "infer_platform", return_value=("", "")):
            self.assertIsNone(dp.apply_device_platform(cfg, "P1"))
        self.assertEqual(cfg["config"]["exp_ctx"]["platform"], "other_phone")

    def test_variant_platform_on_same_product_is_kept(self):
        """显式选变体平台时不能被基础平台误判为冲突。"""
        with _registry(fake_phone_image=FakePhoneVariant):
            cfg = {"config": {"exp_ctx": {"platform": "fake_phone_image"}}}
            with mock.patch.object(dp, "infer_platform",
                                   return_value=("fake_phone", "product")):
                self.assertIsNone(dp.apply_device_platform(cfg, "P1"))
            self.assertEqual(cfg["config"]["exp_ctx"]["platform"], "fake_phone_image")

    def test_non_adb_transport_is_not_inferred(self):
        cfg = {"config": {"exp_ctx": {"platform": "linux"},
                          "transport": {"name": "ssh"}}}
        with mock.patch.object(dp, "infer_platform",
                               return_value=("fake_phone", "product")) as infer:
            self.assertIsNone(dp.apply_device_platform(cfg, "u@h"))
        infer.assert_not_called()


class CliDevicesTest(unittest.TestCase):
    def test_devices_prints_serial_product_and_platform(self):
        out = io.StringIO()
        with _registry(), mock.patch.object(dp, "adb_device_infos", return_value=INFOS), \
                contextlib.redirect_stdout(out):
            rc = cli.cmd_devices(SimpleNamespace(json=False))
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("fake_phone", text)
        self.assertIn("other_phone", text)
        self.assertIn("unknown", text)

    def test_devices_json_is_structured(self):
        out = io.StringIO()
        with _registry(), mock.patch.object(dp, "adb_device_infos", return_value=INFOS), \
                contextlib.redirect_stdout(out):
            rc = cli.cmd_devices(SimpleNamespace(json=True))
        self.assertEqual(rc, 0)
        rows = {r["serial"]: r for r in json.loads(out.getvalue())}
        self.assertEqual(rows["P1"]["platform"], "fake_phone")
        self.assertEqual(rows["O1"]["platform"], "other_phone")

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
