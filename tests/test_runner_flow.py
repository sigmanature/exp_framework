"""run_with_config 编排流功能测试（全 mock，不碰真实设备/真实锁文件）。

验证的核心契约：
- rounds=1/3 与 precondition once/per_round 的调用次数
- 任何终态（正常/失败/占用）都经 _finish_with_lock 收尾：
  锁只在此释放，manifest 终态只在此写出
- 生命周期出错语义：无锁阶段（_plan）出错快速返回，配置类错误拒绝队列项且
  不占锁；认领之后任何出错都保证放锁
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
import sys
sys.path.insert(0, str(SRC))

from exp_framework.experiment import runner
from exp_framework.experiment.runner import StopRequested, run_with_config
from exp_framework.experiment.validation import ConfigError

CLAIM_KEY = "pixel:SERIAL"


class FakeSession:
    def __init__(self):
        self.sampling_result = {"samples": 1, "errors": 0}
        self.crash_event = threading.Event()
        self.errors = []
        self.samplers = []          # 与真 SampleSession 一致：已启动的采样器


class FakePlatform:
    def __init__(self):
        self.prepare_calls = 0
        self.teardown_calls = 0
        self.teardown_exc = None
        self.residuals = []
        self.reboots = []                      # precondition.restart 现在调平台自己的方法，替身自己记
        self.events = []                       # 调用顺序（reboot / boot_params）

    def reboot_device_and_wait(self, serial, stop_event=None):
        self.reboots.append(serial)
        self.events.append("reboot")
        return {"booted": True}

    def apply_boot_params(self, params):
        self.events.append("boot_params")
        return [{"param": p["param"], "expected": p["expected"],
                 "actual": p["expected"], "ok": True} for p in params]

    def prepare_device(self):
        self.prepare_calls += 1
        return {}

    def teardown(self):
        self.teardown_calls += 1
        if self.teardown_exc:
            raise self.teardown_exc

    def device_residuals(self, serial):
        return list(self.residuals)


class FakeBackend:
    def __init__(self):
        self.name = "fake"
        self.work_dir = Path("/tmp/fake")
        self.precondition_calls = 0
        self.run_calls = 0
        self.cleanup_calls = 0
        self.cleanup_exc = None
        self.residual_exc = None
        self.fail_on_round_2 = False

    def prepare(self):
        return {"packages_resolved": {}}

    def precondition(self):
        self.precondition_calls += 1
        return {"fragment": {"ok": 1}}

    def assign_work_dir(self, path: Path) -> None:
        self.work_dir = path
        path.mkdir(parents=True, exist_ok=True)

    def run(self):
        self.run_calls += 1
        if self.run_calls == 2 and self.fail_on_round_2:
            raise RuntimeError("boom in round 2")
        return {"total_cycles": 1, "timing": {"mean_cycle_s": 0.1}}

    def stop_device(self):
        pass

    def cleanup(self):
        self.cleanup_calls += 1
        if self.cleanup_exc:
            raise self.cleanup_exc

    def device_residuals(self, serial):
        if self.residual_exc:
            raise self.residual_exc
        return []


def _peek_item(launch_pid=None, exp_id="exp-test") -> dict:
    """调度器盖过印记的队首项（launch_pid 默认 = 本进程，即"属于本 runner"）。"""
    return {"exp_id": exp_id, "state": "queued", "out_base": "/unused",
            "run_dir": "", "config_path": "/specs/exp-test.json",
            "launch_pid": os.getpid() if launch_pid is None else launch_pid}


def _input_cfg(rounds=None, precond_mode=None, boot_params=None, restart=False):
    cfg = {"exp_ctx": {"exp_name": "t", "platform": "pixel"},
           "backend": {"name": "fake", "config": {}}}
    if rounds is not None:
        cfg["rounds"] = rounds
    if precond_mode is not None:
        cfg["precondition"] = {"mode": precond_mode}
    if restart:
        cfg.setdefault("precondition", {})["restart"] = True
    if boot_params:
        cfg["boot_params"] = boot_params
    return {"config_version": 2, "config": cfg, "sample_config": {}}


class TestRunnerFlow(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.platform = FakePlatform()
        self.releases = []          # (state, reason) exp_lock_release 记录
        self.tmpdir = tempfile.mkdtemp(prefix="expf_flow_")
        self.cfg = _input_cfg()     # load_config 返回其深拷贝（runner 会注入 serial）
        self.peek = _peek_item()
        self.claim_calls = 0        # 认领发生次数（0 = 从未占过锁）

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _patches(self):
        def _claim(d, s, stamp):
            self.claim_calls += 1
            return ("running",
                    {"exp_id": "exp-test", "out_base": str(self.tmpdir),
                     "run_dir": f"{self.tmpdir}/exp-test",
                     "config_path": "/specs/exp-test.json"})
        return [
            mock.patch("exp_framework.experiment.session."
                       "exp_lock_claim_head_stamped", side_effect=_claim),
            mock.patch("exp_framework.experiment.runner.exp_lock_peek",
                       side_effect=lambda p, d: self.peek),
            mock.patch("exp_framework.experiment.runner.load_config",
                       side_effect=lambda path: copy.deepcopy(self.cfg)),
            mock.patch.dict(
                "exp_framework.experiment.experiment.REGISTRY", {"fake": object}),
            mock.patch("exp_framework.experiment.runner.sample_cleanup_remote"),
            mock.patch("exp_framework.experiment.session.exp_lock_heartbeat",
                       return_value="ok"),
            mock.patch("exp_framework.experiment.session.exp_lock_progress",
                       return_value="ok"),
            mock.patch("exp_framework.experiment.session.exp_lock_release",
                       side_effect=lambda d, s, e, st, outcome=None:
                       self.releases.append((st, outcome)) or f"ok:{st}"),
            mock.patch("exp_framework.transport.adb.AdbTransport.ensure_available"),   # 不依赖本机装了 adb
            mock.patch("exp_framework.transport.ensure_privilege"),
            mock.patch("exp_framework.transport.wait_online", return_value=True),     # runner 启动先等设备上线：测试里设备永远“在线”
            mock.patch("exp_framework.experiment.runner._device_online",
                       return_value=True),
            mock.patch("exp_framework.experiment.runner._device_residual_check",
                       return_value=[]),
            mock.patch("exp_framework.experiment.runner.create_experiment",
                       side_effect=lambda *a, **k: self.backend),
            mock.patch("exp_framework.experiment.runner.create_platform",
                       side_effect=lambda *a, **k: self.platform),
            mock.patch("exp_framework.experiment.runner.sample_start",
                       return_value=FakeSession()),
            mock.patch("exp_framework.experiment.runner.sample_end"),
        ]

    def _run(self, input_cfg, extra_patches=(), stop_event=None):
        self.cfg = input_cfg
        with contextlib.ExitStack() as stack:
            for p in list(self._patches()) + list(extra_patches):
                stack.enter_context(p)
            return run_with_config("SERIAL", CLAIM_KEY,
                                   stop_event or threading.Event())

    def _final_manifest(self) -> dict:
        """读实验根目录（唯一子目录）下的最终 run_manifest.json。"""
        matches = list(Path(self.tmpdir).glob("*/run_manifest.json"))
        self.assertEqual(len(matches), 1, "实验根目录应恰有一个 run_manifest.json")
        return json.loads(matches[0].read_text("utf-8"))

    def test_default_single_round(self):
        manifest = self._run(_input_cfg())
        self.assertEqual(self.backend.run_calls, 1)
        self.assertEqual(self.backend.precondition_calls, 0)
        self.assertEqual(self.platform.prepare_calls, 1)   # 每轮先平台拉起
        self.assertEqual(self.platform.teardown_calls, 1)  # 收尾平台收拾
        self.assertEqual(manifest["status"], "finished")
        self.assertEqual(manifest["rounds_done"], 1)
        self.assertEqual(len(self.releases), 1)
        self.assertEqual(self.releases[0][0], "done")
        self.assertEqual(self.releases[0][1]["reason_code"], "ok")
        self.assertEqual(self._final_manifest()["status"], "finished")

    def test_three_rounds_loops(self):
        manifest = self._run(_input_cfg(rounds=3))
        self.assertEqual(self.backend.run_calls, 3)
        self.assertEqual(self.platform.prepare_calls, 3)   # 每轮平台拉起一次
        self.assertEqual(len(manifest["rounds"]), 3)
        self.assertEqual(manifest["samples"], 3)
        self.assertEqual(manifest["status"], "finished")

    def test_rounds_valid_counts(self):
        """后端返回 valid=false 的轮次进入 rounds[]，实验级聚合 valid/invalid 数。"""
        orig_run = self.backend.run

        def run_with_quality():
            result = orig_run()
            ok = self.backend.run_calls != 2
            result.update({"valid": ok,
                           "invalid_reason": None if ok else "page_cache_not_cold"})
            return result

        self.backend.run = run_with_quality
        manifest = self._run(_input_cfg(rounds=3))
        self.assertEqual(manifest["rounds_valid"], 2)
        self.assertEqual(manifest["rounds_invalid"], 1)
        self.assertFalse(manifest["rounds"][1]["valid"])
        self.assertEqual(manifest["rounds"][1]["invalid_reason"],
                         "page_cache_not_cold")

    def test_backend_rounds_are_a_separate_layer(self):
        """框架轮与后端轮分开统计：rounds_done 只算框架轮，backend_rounds_* 单独累加。"""
        orig_run = self.backend.run

        def run_with_backend_rounds():
            result = orig_run()
            result.update({
                "backend_rounds": [
                    {"round": 1, "of": 2, "valid": True},
                    {"round": 2, "of": 2, "valid": False},
                ],
                "backend_rounds_planned": 2,
                "backend_rounds_done": 2,
                "backend_rounds_valid": 1,
            })
            return result

        self.backend.run = run_with_backend_rounds
        manifest = self._run(_input_cfg(rounds=2))
        self.assertEqual(manifest["rounds_done"], 2)          # 框架轮
        self.assertEqual(manifest["backend_rounds_done"], 4)  # 后端轮
        self.assertEqual(manifest["backend_rounds_valid"], 2)
        self.assertEqual(manifest["backend_rounds_planned"], 4)
        self.assertEqual([r["framework_round"] for r in manifest["backend_rounds"]],
                         [1, 1, 2, 2])

    def test_all_backend_rounds_invalid_marks_the_round_invalid(self):
        """3 轮全挂不能继续以 valid=true 收场——否则"有效样本"是假的。"""
        orig_run = self.backend.run

        def run_all_failed():
            result = orig_run()
            result.update({
                "backend_rounds": [
                    {"round": 1, "of": 2, "valid": False},
                    {"round": 2, "of": 2, "valid": False},
                ],
                "backend_rounds_planned": 2,
                "backend_rounds_done": 2,
                "backend_rounds_valid": 0,
            })
            return result

        self.backend.run = run_all_failed
        manifest = self._run(_input_cfg(rounds=1))
        self.assertEqual(manifest["rounds_valid"], 0)
        self.assertEqual(manifest["rounds_invalid"], 1)
        self.assertEqual(manifest["rounds"][0]["invalid_reason"],
                         "all_backend_rounds_failed")

    def test_boot_params_verified_after_reboot_when_restart_planned(self):
        """有 precondition.restart 时，boot_params 必须在重启之后核对。"""
        cfg = _input_cfg(rounds=1, precond_mode="once", restart=True,
                         boot_params=[{"param": "memmap", "path": "/proc/cmdline",
                                       "expected": "memmap=32G$0", "contains": True}])
        manifest = self._run(cfg)
        self.assertEqual(manifest["status"], "finished")
        self.assertEqual(self.platform.events[:2], ["reboot", "boot_params"])

    def test_boot_params_verified_at_bring_up_without_restart(self):
        cfg = _input_cfg(rounds=1,
                         boot_params=[{"param": "memmap", "path": "/proc/cmdline",
                                       "expected": "memmap=32G$0", "contains": True}])
        manifest = self._run(cfg)
        self.assertEqual(manifest["status"], "finished")
        self.assertEqual(self.platform.events, ["boot_params"])

    def test_precondition_once(self):
        manifest = self._run(_input_cfg(rounds=3, precond_mode="once"))
        self.assertEqual(self.backend.precondition_calls, 1)
        self.assertEqual(self.backend.run_calls, 3)
        self.assertIn("fragment", manifest)

    def test_precondition_per_round(self):
        self._run(_input_cfg(rounds=3, precond_mode="per_round"))
        self.assertEqual(self.backend.precondition_calls, 3)
        self.assertEqual(self.backend.run_calls, 3)

    def test_precondition_restart_once(self):
        """restart:true -> 框架层先重启再打碎（once 模式共一次）。"""
        manifest = self._run({
            "config_version": 2,
            "config": {
                "exp_ctx": {"exp_name": "t", "platform": "pixel"},
                "backend": {"name": "fake", "config": {}},
                "precondition": {"mode": "once", "restart": True},
            },
            "sample_config": {},
        })
        self.assertEqual(self.platform.reboots, ["SERIAL"])   # 重启先发生一次（调的是平台自己的 reboot_device_and_wait）
        self.assertEqual(self.backend.precondition_calls, 1)
        self.assertIn("fragment", manifest)

    def test_round_failure_reaches_finish(self):
        self.backend.fail_on_round_2 = True
        with self.assertRaises(RuntimeError):
            self._run(_input_cfg(rounds=3))
        # 失败也走 _finish_with_lock：cleanup 执行 + 锁 release(failed)
        self.assertEqual(self.backend.cleanup_calls, 1)
        self.assertEqual(self.releases[-1][0], "failed")
        final = self._final_manifest()
        self.assertEqual(final["status"], "failed")
        self.assertIn("boom", final["stop_reason"]["detail"])

    def test_stop_releases_stopped(self):
        """主动停止（无异常）→ 锁终态 stopped，与 manifest.status 一致。"""
        ev = threading.Event()
        orig_run = self.backend.run

        def run_and_stop():
            ev.set()
            return orig_run()
        self.backend.run = run_and_stop
        # 停止请求会在阶段检查点以 StopRequested 抛出（main() 把它转成退出码 130）；锁照常放成 stopped、manifest 一致
        with self.assertRaises(StopRequested):
            self._run(_input_cfg(), stop_event=ev)
        self.assertEqual(self.releases[-1][0], "stopped")
        self.assertEqual(self._final_manifest()["status"], "stopped")

    def test_terminal_state_mapping(self):
        from exp_framework.experiment.runner import _terminal_state
        self.assertEqual(_terminal_state(None, False, {"reason_code": "ok"}),
                         "done")
        self.assertEqual(_terminal_state(None, True,
                                         {"reason_code": "signal"}), "stopped")
        self.assertEqual(_terminal_state(None, True,
                                         {"reason_code": "user_stop"}),
                         "stopped")
        # 看门狗停滞也经 stop_event 收尾，但属于故障
        self.assertEqual(_terminal_state(None, True,
                                         {"reason_code": "progress_timeout"}),
                         "failed")
        self.assertEqual(_terminal_state(RuntimeError("x"), True,
                                         {"reason_code": "signal"}), "failed")

    def test_busy_does_not_claim(self):
        with contextlib.ExitStack() as stack:
            for p in self._patches():
                stack.enter_context(p)
            stack.enter_context(mock.patch(
                "exp_framework.experiment.session.exp_lock_claim_head_stamped",
                return_value=("rejected:no-queued", None)))
            with self.assertRaises(RuntimeError):
                run_with_config("SERIAL", CLAIM_KEY, threading.Event())
        # 未被拒绝的 claim 上锁不放 -> 不调用 release/cleanup
        self.assertEqual(self.releases, [])
        self.assertEqual(self.backend.cleanup_calls, 0)

    # ---------------- 生命周期出错语义（无锁快速返回 / 认领后必放锁）----------------

    def _run_expect(self, input_cfg, exc_type, **kw):
        with self.assertRaises(exc_type):
            self._run(input_cfg, **kw)

    def test_invalid_config_rejected_before_claim(self):
        """rounds=0 是配置错误：无锁阶段拒绝队列项（config_invalid），
        从未认领、从未创建后端/平台——这是"认领后到 try 之前"那个洞的回归。"""
        self._run_expect(_input_cfg(rounds=0), ConfigError)
        self.assertEqual(self.claim_calls, 0, "配置错误不应认领锁")
        self.assertEqual(len(self.releases), 1)
        state, outcome = self.releases[0]
        self.assertEqual(state, "failed")
        self.assertEqual(outcome["reason_code"], "config_invalid")
        self.assertIn("rounds", outcome["reason_detail"])
        self.assertEqual(self.backend.run_calls, 0)
        self.assertEqual(self.backend.cleanup_calls, 0)
        self.assertEqual(self.platform.prepare_calls, 0)

    def test_invalid_precondition_mode_rejected_before_claim(self):
        self._run_expect(_input_cfg(precond_mode="bogus"), ConfigError)
        self.assertEqual(self.claim_calls, 0)
        self.assertEqual(self.releases[0][1]["reason_code"], "config_invalid")

    def test_unregistered_backend_rejected_before_claim(self):
        cfg = _input_cfg()
        cfg["config"]["backend"]["name"] = "no_such_backend"
        self._run_expect(cfg, ConfigError)
        self.assertEqual(self.claim_calls, 0)
        self.assertEqual(self.releases[0][1]["reason_code"], "config_invalid")

    def test_unreadable_config_rejected_before_claim(self):
        """spec 文件读不到 / JSON 损坏：同样是无锁阶段拒绝。"""
        for err in (FileNotFoundError("no spec"),
                    json.JSONDecodeError("bad json", "{", 0)):
            self.releases.clear()
            with self.subTest(err=type(err).__name__):
                extra = [mock.patch(
                    "exp_framework.experiment.runner.load_config",
                    side_effect=err)]
                with self.assertRaises(ConfigError):
                    self._run(_input_cfg(), extra_patches=extra)
                self.assertEqual(self.releases[0][1]["reason_code"],
                                 "config_invalid")

    def test_reject_only_items_stamped_for_this_process(self):
        """手动误起的 runner（队首印记不是本进程）不能替别人拒绝队首项。"""
        self.peek = _peek_item(launch_pid=os.getpid() + 1)
        self._run_expect(_input_cfg(rounds=0), ConfigError)
        self.assertEqual(self.releases, [])
        self.assertEqual(self.claim_calls, 0)

    def test_no_queued_head_raises_without_claim(self):
        self.peek = None
        self._run_expect(_input_cfg(), RuntimeError)
        self.assertEqual(self.claim_calls, 0)
        self.assertEqual(self.releases, [])

    def test_failure_right_after_claim_still_releases(self):
        """认领后的第一步就失败（队首在 peek 与认领之间变了）：锁仍被放掉。"""
        self.peek = _peek_item(exp_id="someone-else")
        self._run_expect(_input_cfg(), RuntimeError)
        self.assertEqual(self.claim_calls, 1)
        self.assertEqual(self.releases[-1][0], "failed")
        self.assertEqual(self.backend.run_calls, 0)

    def test_failure_creating_backend_still_releases(self):
        """create_experiment 抛异常（backend 对象从未创建）：锁放掉，且不炸 cleanup。"""
        extra = [mock.patch(
            "exp_framework.experiment.runner.create_experiment",
            side_effect=RuntimeError("cannot create"))]
        with self.assertRaises(RuntimeError):
            self._run(_input_cfg(), extra_patches=extra)
        self.assertEqual(self.releases[-1][0], "failed")
        self.assertEqual(self.backend.cleanup_calls, 0)

    def test_finish_crash_still_forces_release(self):
        """收尾函数自己崩了：最外层兜底强制放锁（游标不能卡 running）。"""
        extra = [mock.patch(
            "exp_framework.experiment.runner._finish_with_lock",
            side_effect=RuntimeError("finish exploded"))]
        self._run(_input_cfg(), extra_patches=extra)
        self.assertEqual(self.releases[-1][0], "failed")

    def test_device_cleanup_before_finish_on_exception(self):
        """异常路径：设备端遗留要在残留检查（_finish_with_lock）之前先停。"""
        order = []
        extra = [
            mock.patch("exp_framework.experiment.runner.device_cleanup",
                       side_effect=lambda *a, **k: order.append("cleanup")),
            mock.patch("exp_framework.experiment.runner._finish_with_lock",
                       side_effect=lambda *a, **k: order.append("finish")),
        ]
        self.backend.fail_on_round_2 = True
        with self.assertRaises(RuntimeError):
            self._run(_input_cfg(rounds=3), extra_patches=extra)
        self.assertEqual(order, ["cleanup", "finish"])

    def test_normal_run_does_not_call_device_cleanup(self):
        extra = [mock.patch("exp_framework.experiment.runner.device_cleanup")]
        with contextlib.ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in extra]
            self._run(_input_cfg())
        mocks[0].assert_not_called()

    def test_live_holder_cleared_after_run(self):
        self._run(_input_cfg())
        self.assertIsNone(runner._LIVE.session)
        self.assertIsNone(runner._LIVE.backend)

    def test_serial_injected_into_exp_ctx(self):
        """verify 系列从 exp_ctx.serial 读设备号：以 runner 参数为准注入。"""
        manifest = self._run(_input_cfg())
        self.assertEqual(manifest["config"]["exp_ctx"]["serial"], "SERIAL")

    # ---------------- 实际采了什么写进 manifest ----------------

    def _manifest_with_samplers(self, names, sampling_enabled=True):
        sess = FakeSession()
        sess.samplers = [mock.Mock(**{"name": n}) for n in names]
        for m, n in zip(sess.samplers, names):
            m.name = n
        cfg = _input_cfg()
        if not sampling_enabled:
            cfg["sample_config"] = {"enabled": False}
        patch = mock.patch("exp_framework.experiment.runner.sample_start", return_value=sess)
        return self._run(cfg, extra_patches=[patch])

    def test_manifest_records_started_samplers_and_crash_detection_on(self):
        m = self._manifest_with_samplers(["tasktime", "vmstat_snapshot", "logcat"])
        self.assertEqual(m["rounds"][0].get("samplers"), None)          # 回合摘要不重复存
        fm = self._final_manifest()
        self.assertEqual(fm["samplers"], ["tasktime", "vmstat_snapshot", "logcat"])
        self.assertEqual(fm["crash_detection"], "enabled")

    def test_manifest_crash_detection_off_without_target_packages(self):
        self._manifest_with_samplers(["vmstat_snapshot"])
        fm = self._final_manifest()
        self.assertEqual(fm["samplers"], ["vmstat_snapshot"])
        self.assertEqual(fm["crash_detection"], "disabled: 后端没有目标包")

    def test_manifest_records_sampling_switched_off(self):
        self._manifest_with_samplers([], sampling_enabled=False)
        fm = self._final_manifest()
        self.assertEqual(fm["samplers"], [])
        self.assertEqual(fm["crash_detection"], "disabled: sample_config.enabled=false")
        self.assertEqual(fm["sampling"], "disabled")

    # ---------------- 产物索引 artifacts.json ----------------

    def _run_dir(self) -> Path:
        dirs = [p for p in Path(self.tmpdir).iterdir() if p.is_dir()]
        self.assertEqual(len(dirs), 1)
        return dirs[0]

    def test_run_ends_with_an_artifact_index_that_lists_the_final_state_files(self):
        self._run(_input_cfg())
        run_dir = self._run_dir()
        idx = json.loads((run_dir / "artifacts.json").read_text("utf-8"))
        by = {f["path"]: f for f in idx["files"]}
        self.assertEqual(idx["version"], 1)
        for rel, role in (("run_manifest.json", "config"), ("state/exit_code", "evidence"),
                          ("state/outcome.json", "evidence"), ("state/stop_reason.json", "evidence")):
            self.assertIn(rel, by, "索引是最后写的，终态文件都要在里面")
            self.assertEqual((by[rel]["role"], by[rel]["producer"]), (role, "framework"))
        on_disk = sorted(str(p.relative_to(run_dir)) for p in run_dir.rglob("*") if p.is_file())
        self.assertEqual(sorted([*by, "artifacts.json"]), sorted(on_disk), "索引与磁盘上的文件逐个一致")
        self.assertGreaterEqual((run_dir / "artifacts.json").stat().st_mtime_ns,
                                (run_dir / "state" / "outcome.json").stat().st_mtime_ns)

    def test_index_is_written_for_a_failed_run_too(self):
        self.backend.fail_on_round_2 = True
        with self.assertRaises(Exception):
            self._run(_input_cfg(rounds=3))
        idx = json.loads((self._run_dir() / "artifacts.json").read_text("utf-8"))
        self.assertIn("state/outcome.json", {f["path"] for f in idx["files"]})

    def test_a_failing_index_write_never_changes_the_run_outcome(self):
        import io
        buf = io.StringIO()
        extra = [mock.patch("exp_framework.experiment.artifacts.write_index", side_effect=OSError("disk full"))]
        with contextlib.redirect_stderr(buf):
            manifest = self._run(_input_cfg(), extra_patches=extra)
        self.assertEqual(manifest["status"], "finished")
        self.assertEqual([r[0] for r in self.releases], ["done"])
        self.assertFalse((self._run_dir() / "artifacts.json").exists())
        self.assertIn("收尾告警: artifacts.json: OSError: disk full", buf.getvalue(), "失败要当告警说出来")
        self.assertNotIn("close_session crashed", buf.getvalue(), "是软告警，不能把收尾搞成崩溃")

    def test_unclaimed_files_are_called_out_on_stderr(self):
        import io
        buf = io.StringIO()

        def _stray(*a, **k):
            (self._run_dir() / "stray_file.dat").write_text("x")
            return FakeSession()
        extra = [mock.patch("exp_framework.experiment.runner.sample_start", side_effect=_stray)]
        with contextlib.redirect_stderr(buf):
            self._run(_input_cfg(), extra_patches=extra)
        self.assertIn("没有声明者", buf.getvalue())
        self.assertIn("stray_file.dat", buf.getvalue())

    # ---------------- 收尾错误作为数据（safe_call）----------------

    def test_cleanup_failure_marks_cleanup_failed_and_records_errors(self):
        self.backend.cleanup_exc = RuntimeError("boom")
        marked = []
        extra = [mock.patch(
            "exp_framework.experiment.session.exp_lock_mark_cleanup_failed",
            side_effect=lambda d, s, e, reason: marked.append(reason) or "ok")]
        self._run(_input_cfg(), extra_patches=extra)
        self.assertEqual(self.releases, [], "清理失败不放锁，只标 cleanup_failed")
        self.assertEqual(len(marked), 1)
        self.assertIn("backend.cleanup: RuntimeError: boom", marked[0])
        final = self._final_manifest()
        self.assertEqual(final["cleanup_errors"],
                         ["backend.cleanup: RuntimeError: boom"])

    def test_teardown_failure_does_not_skip_backend_cleanup_and_vice_versa(self):
        self.backend.cleanup_exc = RuntimeError("c")
        self.platform.teardown_exc = OSError("t")
        extra = [mock.patch(
            "exp_framework.experiment.session.exp_lock_mark_cleanup_failed",
            return_value="ok")]
        self._run(_input_cfg(), extra_patches=extra)
        self.assertEqual(self.backend.cleanup_calls, 1)
        self.assertEqual(self.platform.teardown_calls, 1)
        errs = self._final_manifest()["cleanup_errors"]
        self.assertEqual(len(errs), 2)
        self.assertTrue(errs[0].startswith("backend.cleanup: RuntimeError"))
        self.assertTrue(errs[1].startswith("platform.teardown: OSError"))

    def test_clean_run_has_no_cleanup_errors_key(self):
        self._run(_input_cfg())
        self.assertNotIn("cleanup_errors", self._final_manifest())

    def test_residuals_are_collected_and_a_failing_layer_is_data(self):
        """_device_residual_check：某一层检查抛异常→记成数据，其余层照常合并。"""
        self.backend.residual_exc = RuntimeError("probe failed")
        self.platform.residuals = ["cvd still up"]
        with mock.patch("exp_framework.experiment.runner."
                        "sample_device_residuals",
                        return_value=["trace probe 残留"]):
            problems = runner._device_residual_check(
                "SERIAL", self.backend, self.platform)
        # 顺序 = sample → backend → platform；backend 层的失败是数据，不阻断 platform 层
        self.assertEqual(problems, [
            "trace probe 残留",
            "backend residual check: RuntimeError: probe failed",
            "cvd still up"])


if __name__ == "__main__":
    unittest.main()
