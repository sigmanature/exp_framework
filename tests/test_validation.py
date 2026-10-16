"""配置形状校验 + 入队前拒绝 + RunSession 终态标志。

validate_config 是纯函数（不碰设备/队列），入队（CLI/GUI）与 runner 认领前共用。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
os.environ.setdefault("EXP_SCHED_PIDFILE", "/tmp/expf_validation_test.pid")

import exp_framework.utils.exp_lock as lockmod  # noqa: E402
from exp_framework import cli  # noqa: E402
from exp_framework.experiment.session import REASON_CODES, RunSession  # noqa: E402
from exp_framework.experiment.validation import (ConfigError,  # noqa: E402
                                                 validate_config)
from exp_framework.ui.registry import validate_case_platform  # noqa: E402


def _cfg(sample_config=None, **conf):
    """最小合法配置（prepare_only 是内置注册的空壳后端）。"""
    base = {"exp_ctx": {"exp_name": "t", "platform": "pixel"},
            "backend": {"name": "prepare_only", "config": {}}}
    base.update(conf)
    return {"config_version": 2, "config": base,
            "sample_config": {} if sample_config is None else sample_config}


class ValidateConfigTest(unittest.TestCase):
    def test_minimal_valid(self):
        validate_config(_cfg())

    def test_valid_with_rounds_and_precondition(self):
        validate_config(_cfg(rounds=3, precondition={"mode": "per_round"}))
        validate_config(_cfg(precondition={"restart": True}))   # 未写 mode 缺省 once
        validate_config(_cfg(precondition={"mode": "none"}))

    def test_not_a_config_object(self):
        for bad in (None, [], {}, {"config": []}, {"config": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                validate_config(bad)

    def test_backend_name_required_and_registered(self):
        with self.assertRaisesRegex(ConfigError, "backend.name"):
            validate_config(_cfg(backend={"config": {}}))
        with self.assertRaisesRegex(ConfigError, "backend.name"):
            validate_config(_cfg(backend="memstress"))   # 不是对象
        with self.assertRaisesRegex(ConfigError, "未注册"):
            validate_config(_cfg(backend={"name": "no_such_backend"}))

    def test_platform_identity_is_exp_ctx_platform_only(self):
        validate_config(_cfg())
        with self.assertRaisesRegex(ConfigError, "exp_ctx.platform 缺失"):
            validate_config(_cfg(exp_ctx={"exp_name": "t"}))
        with self.assertRaisesRegex(ConfigError, "平台 'nope' 未注册"):
            validate_config(_cfg(exp_ctx={"exp_name": "t", "platform": "nope"}))
        with self.assertRaisesRegex(ConfigError, "exp_ctx 缺失"):
            validate_config({"config_version": 2, "config": {"backend": {"name": "prepare_only"}}})

    def test_legacy_domain_rejected_with_migration_hint(self):
        with self.assertRaisesRegex(ConfigError, "domain 已移除.*migrate_sample_config"):
            validate_config(_cfg(exp_ctx={"exp_name": "t", "platform": "pixel", "domain": "pixel"}))

    def test_platform_block_is_flat_settings(self):
        validate_config(_cfg(platform={"cooldown": True, "lock_freq": False}))
        validate_config(_cfg(platform={}))
        with self.assertRaisesRegex(ConfigError, "必须是对象"):
            validate_config(_cfg(platform="pixel"))

    def test_old_wrapped_platform_block_rejected(self):
        for old in ({"name": "pixel", "config": {}}, {"config": {"cooldown": True}}):
            with self.subTest(old=old), \
                    self.assertRaisesRegex(ConfigError, "不再含 name/config.*migrate_sample_config"):
                validate_config(_cfg(platform=old))

    def test_rounds_must_be_positive_int(self):
        for bad in (0, -1, 1.5, "x", None, True):
            with self.subTest(rounds=bad), self.assertRaisesRegex(ConfigError, "rounds"):
                validate_config(_cfg(rounds=bad))

    def test_precondition_mode_enum(self):
        with self.assertRaisesRegex(ConfigError, "precondition"):
            validate_config(_cfg(precondition={"mode": "bogus"}))
        with self.assertRaisesRegex(ConfigError, "precondition"):
            validate_config(_cfg(precondition="once"))      # 不是对象

    def test_exp_ctx_must_be_object(self):
        with self.assertRaisesRegex(ConfigError, "exp_ctx"):
            validate_config(_cfg(exp_ctx="x"))

    def test_backend_name_has_no_implicit_default(self):
        with self.assertRaisesRegex(ConfigError, "backend.name"):
            validate_config({"config_version": 2, "config": {"exp_ctx": {"platform": "pixel"}}})

    def test_config_error_is_value_error(self):
        """runner 的无锁阶段按 ValueError 统一捕获（ConfigError ⊂ ValueError）。"""
        self.assertTrue(issubclass(ConfigError, ValueError))

    def test_config_version_2_is_required(self):
        """新旧格式同一份 JSON 含义可能相反，不能靠结构猜：必须显式标注版本。"""
        c = _cfg()
        del c["config_version"]
        with self.assertRaisesRegex(ConfigError, "config_version.*migrate_sample_config"):
            validate_config(c)
        c["config_version"] = 1
        with self.assertRaisesRegex(ConfigError, "config_version"):
            validate_config(c)

    def test_ui_wrapper_returns_text_or_none(self):
        self.assertIsNone(validate_case_platform(_cfg()))
        msg = validate_case_platform(_cfg(rounds=0))
        self.assertIsInstance(msg, str)
        self.assertIn("rounds", msg)


class SampleConfigValidationTest(unittest.TestCase):
    """sample_config：只允许已注册采样器的键；参数按清单声明严格校验；旧写法报错。"""

    def err(self, sample_config):
        with self.assertRaises(ConfigError) as cm:
            validate_config(_cfg(sample_config))
        return str(cm.exception)

    def test_valid_selections(self):
        validate_config(_cfg({}))
        validate_config(_cfg({"enabled": False}))
        validate_config(_cfg({"vmstat": {}, "buddyinfo": {"interval_s": 5},
                              "migref": {}, "power": {}, "tasktime": {"procs": ["kswapd0"]},
                              "cycle_sample": {"interval_s": 20},
                              "thermal": {"keys": ["thermal_zone0"], "cols": ["t0"]},
                              "cpufreq": {"keys": [0, 1], "cols": ["f0", "f1"]}}))
        validate_config(_cfg({"power": None}))          # 列出但没参数

    def test_unknown_sampler_with_suggestion(self):
        msg = self.err({"vmstatt": {}})
        self.assertIn("未知采样器", msg)
        self.assertIn("'vmstat'", msg)

    def test_legacy_probes_rejected_with_migration_hint(self):
        msg = self.err({"cycle_sample": {"interval_s": 5, "probes": [{"name": "vmstat"}]}})
        self.assertIn("probes 已移除", msg)
        self.assertIn("migrate_sample_config", msg)

    def test_cycle_sample_only_allows_a_positive_integer_interval(self):
        self.assertIn("interval_s", self.err({"cycle_sample": {"interval_s": 0}}))
        self.assertIn("interval_s", self.err({"cycle_sample": {"interval_s": "5"}}))
        self.assertIn("未知字段", self.err({"cycle_sample": {"foo": 1}}))
        self.assertIn("应为对象", self.err({"cycle_sample": 5}))

    def test_package_params_are_validated_strictly(self):
        self.assertIn("未知参数 'intreval_s'", self.err({"buddyinfo": {"intreval_s": 5}}))
        self.assertIn("应为 integer", self.err({"buddyinfo": {"interval_s": "5"}}))
        self.assertIn("keys", self.err({"vmstat": {"keys": "pgscan"}}))
        self.assertIn("应为 integer", self.err({"cpufreq": {"keys": ["0"]}}))

    def test_source_packages_without_params_reject_any_field(self):
        """migref 没有任何参数：写了字段就是写错（没有消费者），报错而不是静默忽略。"""
        self.assertIn("未知参数 'x'", self.err({"migref": {"x": 1}}))

    def test_enabled_must_be_boolean_everywhere(self):
        self.assertIn("enabled", self.err({"enabled": "no"}))
        self.assertIn("enabled", self.err({"vmstat": {"enabled": 1}}))

    def test_value_must_be_object_or_none(self):
        self.assertIn("应为对象", self.err({"vmstat": [1]}))
        self.assertIn("应为对象", self.err({"vmstat": True}))

    def test_sample_config_itself_must_be_an_object(self):
        with self.assertRaises(ConfigError):
            validate_config({"config_version": 2, "config": _cfg()["config"],
                             "sample_config": []})

    def test_all_errors_are_reported_together(self):
        msg = self.err({"vmstatt": {}, "buddyinfo": {"nope": 1}})
        self.assertIn("vmstatt", msg)
        self.assertIn("nope", msg)

    def test_broken_package_is_reported_when_used_not_hidden(self):
        from exp_framework.experiment.samplers import packaged
        with mock.patch.dict(packaged.DISCOVERY_ERRORS,
                             {"/x/samplers/mybroken": "未知字段 'runs_onn'"}):
            msg = self.err({"mybroken": {}})
        self.assertIn("mybroken", msg)
        self.assertIn("加载失败", msg)
        self.assertIn("runs_onn", msg)


class EnqueueRejectsInvalidConfigTest(unittest.TestCase):
    P, D = "pixel", "val-dev"

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="expf_val_")
        lockmod.CURSOR_FILE = Path(self._tmp) / "run_cursor.json"
        lockmod.LOCK_FILE = Path(self._tmp) / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = Path(self._tmp) / "hist.json"
        self.addCleanup(shutil.rmtree, self._tmp, True)

    def _enqueue(self, cfg_obj):
        path = Path(self._tmp) / "c.json"
        path.write_text(json.dumps(cfg_obj), encoding="utf-8")
        with mock.patch.object(cli, "SPEC_ROOT", Path(self._tmp) / "specs"), \
                mock.patch.object(cli, "_ensure"):
            return cli.main(["enqueue", "--config", str(path),
                             "--serial", self.D])

    def test_invalid_config_returns_2_and_is_not_queued(self):
        for bad in (_cfg(rounds=0),
                    _cfg(backend={"name": "no_such_backend"}),
                    _cfg(precondition={"mode": "bogus"})):
            with self.subTest(cfg=bad["config"]):
                self.assertEqual(self._enqueue(bad), 2)
                self.assertIsNone(lockmod.exp_lock_peek(self.P, self.D),
                                  "非法配置不应入队")
        self.assertFalse((Path(self._tmp) / "specs").exists(),
                         "非法配置不应落 spec 快照")

    def test_valid_config_is_queued(self):
        self.assertEqual(self._enqueue(_cfg()), 0)
        self.assertIsNotNone(lockmod.exp_lock_peek(self.P, self.D))


class RunSessionFinalizedTest(unittest.TestCase):
    ITEM = {"exp_id": "e1", "run_dir": "/r/e1", "out_base": "/r",
            "config_path": "/specs/e1.json"}

    def test_config_invalid_is_a_known_reason_code(self):
        self.assertIn("config_invalid", REASON_CODES)
        s = RunSession.from_item("pixel", "d", self.ITEM)
        s.set_outcome("config_invalid", "rounds bad")
        self.assertEqual(s.outcome["reason_code"], "config_invalid")   # 未被改写成 cleanup_failed

    def test_from_item_does_not_touch_the_queue(self):
        with mock.patch("exp_framework.experiment.session."
                        "exp_lock_claim_head_stamped") as claim:
            s = RunSession.from_item("pixel", "d", self.ITEM)
        claim.assert_not_called()
        self.assertEqual((s.exp_id, str(s.run_dir)), ("e1", "/r/e1"))
        self.assertEqual(s.spec["config_path"], "/specs/e1.json")
        self.assertFalse(s.finalized)

    def test_release_marks_finalized(self):
        s = RunSession.from_item("pixel", "d", self.ITEM)
        with mock.patch("exp_framework.experiment.session.exp_lock_release",
                        return_value="ok:failed") as rel:
            self.assertEqual(s.release("failed"), "ok:failed")
        rel.assert_called_once()
        self.assertTrue(s.finalized)

    def test_release_failure_leaves_not_finalized(self):
        """放锁调用本身抛异常：不能当成已放锁，兜底路径才会重试。"""
        s = RunSession.from_item("pixel", "d", self.ITEM)
        with mock.patch("exp_framework.experiment.session.exp_lock_release",
                        side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                s.release("failed")
        self.assertFalse(s.finalized)

    def test_mark_cleanup_failed_marks_finalized(self):
        s = RunSession.from_item("pixel", "d", self.ITEM)
        with mock.patch("exp_framework.experiment.session."
                        "exp_lock_mark_cleanup_failed",
                        return_value="ok:cleanup_failed") as mk:
            s.mark_cleanup_failed("residue")
        mk.assert_called_once_with("pixel", "d", "e1", "residue")
        self.assertTrue(s.finalized)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TopLevelKeysTest(unittest.TestCase):
    """顶层键白名单。以前不管顶层未知键：116 个模板里混进了 `_template`、从不被读取的 `serial`、
    39 份 run_manifest 复制来的空占位键，拼写错误（如 `delya`）也被悄悄忽略。"""

    def _cfg(self, **extra):
        c = _cfg()
        c.update(extra)
        return c

    def test_allowed_top_level_keys_pass(self):
        c = self._cfg(name="my template", delay="5m")
        validate_config(c)

    def test_legacy_template_key_is_rejected_with_the_rename_hint(self):
        with self.assertRaisesRegex(ConfigError, r"(?s)`_template` 已改名为 `name`.*clean_templates"):
            validate_config(self._cfg(_template="old title"))

    def test_top_level_serial_is_rejected(self):
        with self.assertRaisesRegex(ConfigError, "顶层 `serial` 不起作用"):
            validate_config(self._cfg(serial="ABC"))

    def test_runtime_result_keys_are_rejected(self):
        for k in ("start_host_ts", "end_host_ts", "status", "packages_resolved", "samples", "sample_errors"):
            with self.subTest(key=k), self.assertRaisesRegex(ConfigError, f"`{k}` 是运行结果字段"):
                validate_config(self._cfg(**{k: None}))

    def test_typo_gets_a_suggestion(self):
        with self.assertRaisesRegex(ConfigError, r"未知顶层键 'delya'.*是不是 'delay'"):
            validate_config(self._cfg(delya="5m"))

    def test_all_problems_are_reported_together(self):
        with self.assertRaises(ConfigError) as ctx:
            validate_config(self._cfg(_template="x", serial="S", status="pending"))
        msg = str(ctx.exception)
        for part in ("_template", "serial", "status"):
            self.assertIn(part, msg)
