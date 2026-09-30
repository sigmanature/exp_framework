"""Phase 1 platform 轴组合测试（全 mock adb，不碰真实设备）。

验证核心契约（与 Phase 0 行为保真，零行为变化）：
- 老 schema case=memstress（无 platform 块）→ shim 合成 cooldown+lock_freq →
  Pixel.prepare_device 调用 prepare_cooldown_and_lock；teardown 解频 + start lmkd。
- 老 schema case=madvise_pagout（无 platform 块）→ 不冷却；teardown 无解频/lmkd。
- 新 schema 显式 platform 块 → 按块配置生效（cooldown=true → 冷却被调用）。
- 组合顺序：每轮 platform.prepare_device() 先于 backend.prepare()。
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment.config import platform_from_config  # noqa: E402
from exp_framework.experiment.platform import create_platform  # noqa: E402
from exp_framework.utils.device_prep import LOCK_FREQ_UNLOCK_CMD  # noqa: E402

SERIAL = "SERIAL"


def _old_schema(backend_name="memstress", platform_ctx="pixel"):
    """老 schema：无 config.config.platform 块，只有 backend + exp_ctx。"""
    return {
        "config": {
            "exp_ctx": {"exp_name": "t", "domain": "pixel",
                        "platform": platform_ctx},
            "backend": {"name": backend_name, "config": {"packages": []}},
        },
        "sample_config": {},
    }


def _new_schema(platform_cfg):
    """新 schema：显式 config.config.platform 块。"""
    return {
        "config": {
            "backend": {"name": "memstress", "config": {}},
            "platform": {"name": "pixel", "config": platform_cfg},
            "rounds": 1,
        },
        "sample_config": {},
    }


def _make_pixel(config):
    name, platform_cfg = platform_from_config(config)
    return create_platform(name, platform_cfg, {}, SERIAL,
                           Path("/tmp/expf_compose"), threading.Event())


class TestPlatformCompose(unittest.TestCase):

    def test_old_schema_memstress_shim_and_commands(self):
        """用例 A：老 schema memstress → 冷却+锁频被调用；teardown 解频+lmkd。"""
        name, pcfg = platform_from_config(_old_schema("memstress"))
        self.assertEqual((name, pcfg), ("pixel",
                                        {"cooldown": True, "lock_freq": True}))
        with mock.patch(
                "exp_framework.utils.device_prep.prepare_cooldown_and_lock") \
                as m_prep, \
             mock.patch("exp_framework.utils.adb_utils.adb_shell_root") \
                as m_shell:
            pixel = _make_pixel(_old_schema("memstress"))
            self.assertEqual(pixel.prepare_device(), {})
            m_prep.assert_called_once_with(
                SERIAL, out_dir=pixel.out_dir, retries=3, retry_sleep_s=2,
                stop_event=pixel.stop_event)
            pixel.teardown()
            m_shell.assert_any_call(SERIAL, LOCK_FREQ_UNLOCK_CMD,
                                    timeout_s=10, check=False)
            m_shell.assert_any_call(SERIAL, "start lmkd",
                                    timeout_s=10, check=False)
            self.assertEqual(m_shell.call_count, 2)

    def test_old_schema_madvise_no_cooldown(self):
        """用例 B：老 schema madvise_pagout → 不冷却、teardown 无解频/lmkd。"""
        name, pcfg = platform_from_config(_old_schema("madvise_pagout"))
        self.assertEqual((name, pcfg), ("pixel",
                                        {"cooldown": False, "lock_freq": False}))
        with mock.patch(
                "exp_framework.utils.device_prep.prepare_cooldown_and_lock") \
                as m_prep, \
             mock.patch("exp_framework.utils.adb_utils.adb_shell_root") \
                as m_shell:
            pixel = _make_pixel(_old_schema("madvise_pagout"))
            self.assertEqual(pixel.prepare_device(), {})
            m_prep.assert_not_called()
            pixel.teardown()
            m_shell.assert_not_called()

    def test_new_schema_explicit_cooldown(self):
        """用例 C：新 schema 显式 cooldown+lock_freq=true → 冷却被调用。"""
        with mock.patch(
                "exp_framework.utils.device_prep.prepare_cooldown_and_lock") \
                as m_prep, \
             mock.patch("exp_framework.utils.adb_utils.adb_shell_root") \
                as m_shell:
            pixel = _make_pixel(_new_schema({"cooldown": True,
                                             "lock_freq": True}))
            self.assertEqual(pixel.prepare_device(), {})
            m_prep.assert_called_once()
            pixel.teardown()
            self.assertEqual(m_shell.call_count, 2)

    def test_new_schema_explicit_no_cooldown(self):
        """新 schema 显式全 false → 不冷却、teardown 无命令。"""
        with mock.patch(
                "exp_framework.utils.device_prep.prepare_cooldown_and_lock") \
                as m_prep, \
             mock.patch("exp_framework.utils.adb_utils.adb_shell_root") \
                as m_shell:
            pixel = _make_pixel(_new_schema({"cooldown": False,
                                             "lock_freq": False}))
            self.assertEqual(pixel.prepare_device(), {})
            m_prep.assert_not_called()
            pixel.teardown()
            m_shell.assert_not_called()

    def test_legacy_platform_default(self):
        """老 schema 无 exp_ctx.platform → 默认 pixel。"""
        cfg = {"config": {"backend": {"name": "memstress", "config": {}}}}
        self.assertEqual(platform_from_config(cfg)[0], "pixel")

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

        args = mock.Mock(rounds=None, precondition_mode=None, counters="",
                         interval_s=60, no_crash_detect=True,
                         clear_logcat=False)

        class _Sess:
            sampling_result = {"samples": 0, "errors": 0}
            crash_event = threading.Event()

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
                {"config": {}, "sample_config": {}}, {}, args,
                threading.Event(), round_no=1, total_rounds=1,
                precond_mode=None)
        self.assertEqual(order, ["platform.prepare_device", "case.prepare"])


if __name__ == "__main__":
    unittest.main()