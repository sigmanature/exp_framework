"""采样器契约（experiment/sampler.py + sample.py 的框架循环）。

用隔离的注册表 + 假采样器验证：启停顺序、回滚、软启动失败、停止隔离、
finalize 时机、残留清理/检查的隔离，以及内置采样器的注册顺序。
"""
from __future__ import annotations

import contextlib
import io
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment import sample as sample_mod  # noqa: E402
from exp_framework.experiment.config import resolve_sample_config  # noqa: E402
from exp_framework.experiment.sampler import (SAMPLER_REGISTRY, Sampler,  # noqa: E402
                                              SampleSession, ordered_samplers,
                                              register_sampler)
from exp_framework.experiment.samplers.vmstat import DERIVE_SCRIPTS_DIR  # noqa: E402


def make(log, name, *, fail_start=None, fail_stop=None, fail_finalize=None,
         required=True, applies=True, fail_cleanup=None, fail_residuals=None,
         residual_list=()):
    """造一个把调用记进 log 的假采样器类。"""
    def _maybe(exc, what):
        log.append(f"{name}.{what}")
        if exc:
            raise exc

    def _residuals(cls, serial):
        log.append(f"{name}.residuals")
        if fail_residuals:
            raise fail_residuals
        return list(residual_list)

    # 方法必须在类创建时就带上：ABC 在创建时计算抽象方法集合，事后赋值不生效
    return type("Fake_" + name, (Sampler,), {
        "name": name,
        "required": required,
        "applies": lambda self: applies,
        "start": lambda self: _maybe(fail_start, "start"),
        "stop": lambda self: _maybe(fail_stop, "stop"),
        "finalize": lambda self: _maybe(fail_finalize, "finalize"),
        "cleanup_remote": classmethod(
            lambda cls, serial: _maybe(fail_cleanup, "cleanup")),
        "residuals": classmethod(_residuals),
    })


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.log = []
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_contract_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(SAMPLER_REGISTRY, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stop_event = threading.Event()

    def register(self, *classes):
        for c in classes:
            register_sampler(c)

    def start(self):
        return sample_mod.sample_start("S", self.tmp, {}, {}, self.stop_event)

    # ------------------------------------------------------------ 顺序

    def test_start_in_registration_order_stop_reversed_finalize_last(self):
        self.register(make(self.log, "a"), make(self.log, "b"),
                      make(self.log, "c"))
        sess = self.start()
        sample_mod.sample_end(sess)
        self.assertEqual(self.log, [
            "a.start", "b.start", "c.start",
            "c.stop", "b.stop", "a.stop",
            "a.finalize", "b.finalize", "c.finalize"])
        self.assertEqual(sess.errors, [])

    def test_not_applicable_sampler_is_neither_started_nor_stopped(self):
        self.register(make(self.log, "a"),
                      make(self.log, "skip", applies=False),
                      make(self.log, "c"))
        sample_mod.sample_end(self.start())
        self.assertNotIn("skip.start", self.log)
        self.assertNotIn("skip.stop", self.log)
        self.assertNotIn("skip.finalize", self.log)

    def test_normal_end_sets_local_stop_not_the_global_stop_event(self):
        self.register(make(self.log, "a"))
        sess = self.start()
        sample_mod.sample_end(sess)
        self.assertTrue(sess.local_stop.is_set())
        self.assertFalse(self.stop_event.is_set(),
                         "否则 manifest 会被记成 stopped、退出码 130")

    # ------------------------------------------------------------ 启动失败

    def test_required_start_failure_rolls_back_started_in_reverse_and_raises(self):
        self.register(make(self.log, "a"), make(self.log, "b"),
                      make(self.log, "bad", fail_start=RuntimeError("bad boom")),
                      make(self.log, "never"))
        with self.assertRaisesRegex(RuntimeError, "bad boom"):
            self.start()
        self.assertEqual(self.log, ["a.start", "b.start", "bad.start",
                                    "b.stop", "a.stop"])

    def test_rollback_stop_errors_do_not_mask_the_original_exception(self):
        self.register(make(self.log, "a", fail_stop=OSError("stop failed")),
                      make(self.log, "bad", fail_start=RuntimeError("original")))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                self.assertRaisesRegex(RuntimeError, "original"):
            self.start()
        self.assertIn("a.stop: OSError: stop failed", err.getvalue())

    def test_base_exception_during_start_also_rolls_back(self):
        self.register(make(self.log, "a"),
                      make(self.log, "bad", fail_start=KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            self.start()
        self.assertIn("a.stop", self.log)

    def test_soft_start_failure_is_recorded_and_the_rest_still_start(self):
        self.register(make(self.log, "a"),
                      make(self.log, "soft", required=False,
                           fail_start=RuntimeError("target missing")),
                      make(self.log, "c"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            sess = self.start()
            sample_mod.sample_end(sess)
        self.assertEqual(self.log, [
            "a.start", "soft.start", "c.start",
            "c.stop", "a.stop",                    # soft 没启动成功 → 不 stop
            "a.finalize", "c.finalize"])
        self.assertEqual(sess.errors,
                         ["soft.start: RuntimeError: target missing"])
        self.assertIn("soft.start: RuntimeError", err.getvalue())   # 启动时就可见

    # ------------------------------------------------------------ 停止隔离

    def test_stop_failure_is_isolated_recorded_and_end_does_not_raise(self):
        self.register(make(self.log, "a"),
                      make(self.log, "b", fail_stop=RuntimeError("b stop")),
                      make(self.log, "c"))
        sess = self.start()
        with contextlib.redirect_stderr(io.StringIO()):
            sample_mod.sample_end(sess)
        for step in ("c.stop", "b.stop", "a.stop", "a.finalize", "b.finalize",
                     "c.finalize"):
            self.assertIn(step, self.log)
        self.assertEqual(sess.errors, ["b.stop: RuntimeError: b stop"])

    def test_finalize_failure_is_isolated_and_recorded(self):
        self.register(make(self.log, "a", fail_finalize=ValueError("derive")),
                      make(self.log, "b"))
        sess = self.start()
        with contextlib.redirect_stderr(io.StringIO()):
            sample_mod.sample_end(sess)
        self.assertIn("b.finalize", self.log)
        self.assertEqual(sess.errors, ["a.finalize: ValueError: derive"])

    def test_errors_are_printed_to_stderr_at_end(self):
        self.register(make(self.log, "a", fail_stop=RuntimeError("x")))
        sess = self.start()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            sample_mod.sample_end(sess)
        self.assertIn("[S] sample: a.stop: RuntimeError: x", err.getvalue())

    # ------------------------------------------------------------ 设备端清理 / 残留

    def test_cleanup_remote_visits_every_sampler_and_isolates_failures(self):
        self.register(make(self.log, "a"),
                      make(self.log, "b", fail_cleanup=RuntimeError("adb gone")),
                      make(self.log, "c"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            sample_mod.sample_cleanup_remote("S")
        self.assertEqual(self.log, ["a.cleanup", "b.cleanup", "c.cleanup"])
        self.assertIn("b.cleanup_remote: RuntimeError: adb gone", err.getvalue())

    def test_residuals_merged_and_a_failing_check_becomes_data(self):
        self.register(make(self.log, "a", residual_list=["a leftover"]),
                      make(self.log, "b", fail_residuals=RuntimeError("probe")),
                      make(self.log, "c", residual_list=["c leftover"]))
        problems = sample_mod.sample_device_residuals("S")
        self.assertEqual(problems, ["a leftover",
                                    "b residual check: RuntimeError: probe",
                                    "c leftover"])

    # ------------------------------------------------------------ 注册表

    def test_register_requires_a_name(self):
        class NoName(Sampler):
            def start(self): ...
            def stop(self): ...
        with self.assertRaises(ValueError):
            register_sampler(NoName)

    def test_abstract_start_and_stop_are_required(self):
        class Incomplete(Sampler):
            name = "inc"
        with self.assertRaises(TypeError):
            Incomplete(mock.Mock())

    def test_optional_hooks_default_to_noop(self):
        class Minimal(Sampler):
            name = "min"
            def start(self): ...
            def stop(self): ...
        m = Minimal(mock.Mock())
        self.assertTrue(m.applies())
        self.assertTrue(m.required)
        self.assertEqual(m.cfg, {})
        m.finalize()
        Minimal.cleanup_remote("S")
        self.assertEqual(Minimal.residuals("S"), [])


class BuiltinRegistryTest(unittest.TestCase):
    """内置采样器 + 仓库内置源包（不隔离注册表）。"""

    @staticmethod
    def names():
        return [c.name for c in ordered_samplers()]

    def test_start_order_by_order_key(self):
        names = self.names()
        head = ["tasktime", "drprof", "trace", "simpleperf", "deferred_split",
                "mlat", "perfetto", "pgl", "procmem", "scudo", "smaps", "zram_mm",
                "lock_stat", "vmstat_snapshot", "power"]
        self.assertEqual(names[:len(head)], head)
        self.assertEqual(names[-2:], ["cycle_sample", "logcat"])
        sources = set(names[len(head):-2])
        self.assertEqual(sources, {
            "buddyinfo", "counters", "cpufreq", "drop_caches", "fragmem",
            "meminfo", "migref", "pagetypeinfo", "patch_hits", "patch_hits_end",
            "swapin_split", "thermal", "vmstat", "zram_mp"})

    def test_external_tools_start_before_any_baseline_snapshot(self):
        order = self.names()
        for tool in ("tasktime", "trace", "simpleperf"):
            for baseline in ("vmstat_snapshot", "power"):
                self.assertLess(order.index(tool), order.index(baseline))
        self.assertLess(order.index("lock_stat"), order.index("vmstat_snapshot"))
        self.assertLess(order.index("power"), order.index("cycle_sample"))

    def test_periodic_sources_start_before_the_engine(self):
        order = self.names()
        for cls in ordered_samplers():
            if cls.periodic:
                self.assertLess(order.index(cls.name), order.index("cycle_sample"))
                self.assertGreater(order.index(cls.name), order.index("power"))

    def test_soft_start_builtins_are_the_external_probes(self):
        soft = [c.name for c in ordered_samplers() if not c.required]
        self.assertEqual(soft, ["drprof", "simpleperf", "deferred_split", "mlat",
                                "perfetto", "pgl", "procmem", "scudo", "smaps", "zram_mm"])

    def test_only_source_packages_are_periodic(self):
        periodic = {c.name for c in ordered_samplers() if c.periodic}
        self.assertEqual(periodic, {
            "buddyinfo", "counters", "cpufreq", "drop_caches", "fragmem",
            "meminfo", "migref", "pagetypeinfo", "patch_hits", "patch_hits_end",
            "swapin_split", "thermal", "vmstat", "zram_mp"})

    def test_no_package_failed_to_load(self):
        from exp_framework.experiment.samplers import packaged
        self.assertEqual(packaged.DISCOVERY_ERRORS, {})

    def test_derive_script_path_is_valid(self):
        """derive 在 finalize 里调用；mock 会掩盖路径错误，这里单独守住。"""
        self.assertTrue((DERIVE_SCRIPTS_DIR / "derive_metrics.py").is_file())

    def test_applies_means_listed_in_the_experiment_config(self):
        def applies(overrides, pkgs=None):
            cfg = resolve_sample_config(overrides)
            sess = SampleSession("S", Path("/tmp"), cfg, {}, threading.Event(), pkgs)
            return {c.name: c(sess).applies() for c in ordered_samplers()}

        self.assertFalse(any(applies({}).values()), "空配置：什么都不开")
        # logcat 例外：后端有目标包就开
        self.assertEqual([n for n, v in applies({}, pkgs=["com.a"]).items() if v],
                         ["logcat"])
        on = applies({"tasktime": {"procs": ["kswapd0"]},
                      "trace": {"captures": [{"name": "m", "events": ["a:b"]}]},
                      "simpleperf": {}, "lock_stat": {}, "power": {}, "vmstat": {},
                      "migref": {}})
        for name in ("tasktime", "trace", "simpleperf", "lock_stat", "power",
                     "vmstat_snapshot", "vmstat", "migref"):
            self.assertTrue(on[name], name)
        # 引擎是否启用取决于"已启动的周期源"而不是配置本身（流程测试覆盖）
        self.assertFalse(on["cycle_sample"])
        off = applies({"tasktime": {"enabled": False, "procs": ["x"]},
                       "power": {"enabled": False}})
        self.assertFalse(off["tasktime"])
        self.assertFalse(off["power"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
