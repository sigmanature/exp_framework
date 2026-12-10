"""platform 轴组合测试（全 mock adb，不碰真实设备）。

契约：
- 平台身份**只有一个来源** config.exp_ctx.platform；config.platform 是该平台自己的
  设置（扁平）。没有 platform 块 = 空设置——不再按后端名悄悄给 memstress 打开
  冷却+锁频（旧 shim 已移除，需要就显式写）。
- Pixel：cooldown/lock_freq 任一为真 → 每轮 prepare 冷却锁频，teardown 解频 + start lmkd。
- 组合顺序：每轮 platform.prepare_device() 先于 backend.prepare()。
- boot_params：每个平台自己决定怎么处理；基类默认只读，Pixel 才会刷机，自举平台只读 cmdline。
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.platform  # noqa: E402,F401  (注册内置平台)
from exp_framework.experiment.config import (backend_from_config,  # noqa: E402
                                             platform_from_config)
from exp_framework.experiment.platform import Cap, Platform, create_platform  # noqa: E402
from exp_framework.platform.pixel.prep import LOCK_FREQ_UNLOCK_CMD  # noqa: E402

SERIAL = "SERIAL"


def _cfg(platform_settings=None, platform_name="pixel", backend="memstress", **ctx):
    conf = {"exp_ctx": {"exp_name": "t", "platform": platform_name, **ctx},
            "backend": {"name": backend, "config": {}}}
    if platform_settings is not None:
        conf["platform"] = platform_settings
    return {"config": conf, "sample_config": {}}


def _make(config, global_cfg=None):
    name, platform_cfg = platform_from_config(config)
    return create_platform(name, platform_cfg, global_cfg or {}, SERIAL,
                           Path("/tmp/expf_compose"), threading.Event())


class TestPlatformIdentity(unittest.TestCase):
    def test_identity_comes_only_from_exp_ctx_platform(self):
        self.assertEqual(platform_from_config(_cfg(platform_name="linux"))[0],
                         "linux")

    def test_missing_exp_ctx_platform_is_an_error_not_a_default(self):
        cfg = {"config": {"exp_ctx": {"exp_name": "t"},
                          "backend": {"name": "memstress"}}}
        with self.assertRaisesRegex(ValueError, "exp_ctx.platform"):
            platform_from_config(cfg)
        with self.assertRaisesRegex(ValueError, "exp_ctx.platform"):
            platform_from_config({"config": {"backend": {"name": "memstress"}}})

    def test_platform_block_is_the_flat_settings_dict(self):
        name, settings = platform_from_config(_cfg({"cooldown": True, "port": 1}))
        self.assertEqual((name, settings), ("pixel", {"cooldown": True, "port": 1}))

    def test_no_platform_block_means_empty_settings_for_every_backend(self):
        """旧 shim 会给 memstress 悄悄打开冷却+锁频；现在一律空设置。"""
        for backend in ("memstress", "madvise_pagout", "frag_ab"):
            self.assertEqual(platform_from_config(_cfg(backend=backend))[1], {}, backend)

    def test_backend_name_has_no_implicit_default(self):
        name, backend_cfg, glob = backend_from_config({"config": {"exp_ctx": {}}})
        self.assertIsNone(name)

    def test_platform_block_not_part_of_global_cfg(self):
        _, _, glob = backend_from_config(_cfg({"cooldown": True}))
        self.assertNotIn("platform", glob)
        self.assertNotIn("backend", glob)
        self.assertIn("exp_ctx", glob)


class TestPlatformCompose(unittest.TestCase):
    def test_explicit_cooldown_and_lock_freq_run_and_teardown_unlocks(self):
        with mock.patch("exp_framework.platform.pixel.prep.prepare_cooldown_and_lock") as m_prep, \
             mock.patch("exp_framework.utils.android_device.keep_screen_on"), \
             mock.patch("exp_framework.transport.shell_root") as m_shell:
            pixel = _make(_cfg({"cooldown": True, "lock_freq": True}))
            self.assertEqual(pixel.prepare_device(), {})
            m_prep.assert_called_once_with(
                SERIAL, out_dir=pixel.out_dir, retries=3, retry_sleep_s=2,
                stop_event=pixel.stop_event, lock_freq_percent=75, cool=True)
            pixel.teardown()
            m_shell.assert_any_call(SERIAL, LOCK_FREQ_UNLOCK_CMD, timeout_s=10, check=False)
            m_shell.assert_any_call(SERIAL, "start lmkd", timeout_s=10, check=False)
            self.assertEqual(m_shell.call_count, 2)

    def test_lock_only_skips_cooling(self):
        """cooldown=false + lock_freq=true：只锁频，不做温度轮询。"""
        with mock.patch("exp_framework.platform.pixel.prep.prepare_cooldown_and_lock") as m_prep, \
             mock.patch("exp_framework.transport.shell_root"):
            pixel = _make(_cfg({"lock_freq": True, "cooldown": False}))
            pixel.prepare_device()
        self.assertFalse(m_prep.call_args.kwargs["cool"])

    def test_either_flag_alone_triggers_the_bundle(self):
        for settings in ({"cooldown": True}, {"lock_freq": True}):
            with self.subTest(settings=settings), \
                 mock.patch("exp_framework.platform.pixel.prep.prepare_cooldown_and_lock") as m_prep, \
                 mock.patch("exp_framework.transport.shell_root"):
                _make(_cfg(settings)).prepare_device()
                m_prep.assert_called_once()

    def test_no_settings_means_no_cooldown_and_no_teardown_commands(self):
        with mock.patch("exp_framework.platform.pixel.prep.prepare_cooldown_and_lock") as m_prep, \
             mock.patch("exp_framework.utils.android_device.keep_screen_on"), \
             mock.patch("exp_framework.transport.shell_root") as m_shell:
            pixel = _make(_cfg())
            self.assertEqual(pixel.prepare_device(), {})
            m_prep.assert_not_called()
            pixel.teardown()
            m_shell.assert_not_called()

    def test_explicit_false_flags_do_nothing(self):
        with mock.patch("exp_framework.platform.pixel.prep.prepare_cooldown_and_lock") as m_prep, \
             mock.patch("exp_framework.utils.android_device.keep_screen_on"), \
             mock.patch("exp_framework.transport.shell_root") as m_shell:
            pixel = _make(_cfg({"cooldown": False, "lock_freq": False}))
            pixel.prepare_device()
            pixel.teardown()
            m_prep.assert_not_called()
            m_shell.assert_not_called()

    def test_runner_compose_order_prepare_before_case(self):
        """组合流程：每轮 platform.prepare_device() 先于 backend.prepare()。"""
        from exp_framework.experiment import runner
        order = []

        class RecCase:
            name = "fake"

            def prepare(self):
                order.append("case.prepare")
                return {}

            def run(self):
                return {}

        class RecPlatform:
            def prepare_device(self):
                order.append("platform.prepare_device")
                return {}

        class _Sess:
            sampling_result = {"samples": 0, "errors": 0}
            crash_event = threading.Event()
            errors = []
            samplers = []

        with mock.patch.object(runner, "create_experiment",
                               return_value=RecCase()), \
             mock.patch.object(runner, "create_platform",
                               return_value=RecPlatform()), \
             mock.patch.object(runner, "sample_start",
                               return_value=_Sess()), \
             mock.patch.object(runner, "sample_end"), \
             mock.patch.object(runner, "_verify_vmstat_keys_present",
                               return_value=[]):
            runner._run_one_round(
                SERIAL, RecCase(), RecPlatform(), Path("/tmp/expf_order"),
                {"config": {}, "sample_config": {}}, {},
                threading.Event(), round_no=1, total_rounds=1,
                precond_mode=None)
        self.assertEqual(order, ["platform.prepare_device", "case.prepare"])



class TestBootParams(unittest.TestCase):
    """每个平台自己决定怎么处理 boot_params；基类默认只读，只有 pixel 会刷机。"""
    PARAMS = [{"param": "thp_anon", "path": "/sys/module/kernel/parameters/thp_anon",
               "expected": "16K:always"}]

    def _node(self, value):
        return mock.patch("exp_framework.utils.device_nodes.read_node", return_value=value)

    def test_base_platform_never_flashes(self):
        class Plain(Platform):
            name = "plain"
        plain = Plain({}, {}, SERIAL, Path("/tmp/x"), threading.Event())
        with self._node("wrong"), \
             mock.patch("exp_framework.platform.pixel.boot.flash_and_reboot") as flash, \
             mock.patch("exp_framework.platform.pixel.boot.repackage_vendor_boot") as repack:
            res = plain.apply_boot_params(self.PARAMS)
        self.assertEqual([r["ok"] for r in res], [False])
        flash.assert_not_called()
        repack.assert_not_called()

    def test_base_check_equals_apply_and_prints_every_item(self):
        class Plain(Platform):
            name = "plain"
        plain = Plain({}, {}, SERIAL, Path("/tmp/x"), threading.Event())
        import contextlib
        import io
        buf = io.StringIO()
        with self._node("16K:always"), contextlib.redirect_stdout(buf):
            res = plain.check_boot_params(self.PARAMS)
        self.assertTrue(res[0]["ok"])
        self.assertIn("thp_anon", buf.getvalue())
        self.assertIn("[OK]", buf.getvalue())

    def test_pixel_apply_matching_does_not_flash(self):
        pixel = _make(_cfg())
        with self._node("16K:always"), \
             mock.patch("exp_framework.platform.pixel.boot.flash_and_reboot") as flash:
            res = pixel.apply_boot_params(self.PARAMS)
        self.assertTrue(res[0]["ok"])
        flash.assert_not_called()

    def test_pixel_apply_mismatch_repackages_flashes_then_rereads(self):
        # vendor_boot_* 是 Pixel 自己的设置，写在 config.platform（以前错放在通用的 exp_ctx 里）
        pixel = _make(_cfg({"vendor_boot_dir": "/vb", "vendor_boot_dist_dir": "/dist"}))
        reads = iter(["wrong", "16K:always"])
        with mock.patch("exp_framework.utils.device_nodes.read_node",
                        side_effect=lambda *a: next(reads)), \
             mock.patch("exp_framework.platform.pixel.boot.repackage_vendor_boot",
                        return_value="/vb/new.img") as repack, \
             mock.patch("exp_framework.platform.pixel.boot.flash_and_reboot") as flash:
            res = pixel.apply_boot_params(self.PARAMS)
        repack.assert_called_once_with(SERIAL, self.PARAMS, "/vb", dist_dir="/dist",
                                       drop_bootargs=[])
        flash.assert_called_once_with(SERIAL, "/vb/new.img")
        self.assertTrue(res[0]["ok"])

    def test_pixel_check_is_read_only_even_on_mismatch(self):
        pixel = _make(_cfg())
        with self._node("wrong"), \
             mock.patch("exp_framework.platform.pixel.boot.flash_and_reboot") as flash, \
             mock.patch("exp_framework.platform.pixel.boot.repackage_vendor_boot") as repack:
            res = pixel.check_boot_params(self.PARAMS)
        self.assertFalse(res[0]["ok"])
        flash.assert_not_called()
        repack.assert_not_called()

    def test_self_boot_platform_defers_boot_params_and_stays_read_only(self):
        from exp_framework.experiment.platform import PLATFORM_REGISTRY, register_platform

        @register_platform("tmp_selfboot")
        class SelfBoot(Platform):
            capabilities = {Cap.SELF_BOOT}
            boot_params_after_prepare = True

            def check_boot_params(self, boot_params):
                return [{"param": p["param"], "expected": p["expected"],
                         "actual": p["expected"], "ok": True} for p in boot_params]

        self.addCleanup(PLATFORM_REGISTRY.pop, "tmp_selfboot", None)
        plat = _make(_cfg(platform_name="tmp_selfboot"))
        self.assertTrue(plat.boot_params_after_prepare)
        self.assertFalse(_make(_cfg()).boot_params_after_prepare)
        with mock.patch("exp_framework.platform.pixel.boot.flash_and_reboot") as flash:
            res = plat.apply_boot_params([{"param": "a", "expected": "1"}])
        self.assertEqual([r["ok"] for r in res], [True])
        flash.assert_not_called()

    def test_default_platform_registry_has_no_name_dispatch_left(self):
        from exp_framework.utils import kernel_boot_utils
        self.assertFalse(hasattr(kernel_boot_utils, "verify"))


if __name__ == "__main__":
    unittest.main()
