"""expf validate / check / apply / sample / manifest check。

全 mock 设备（不碰真机）；队列用临时游标文件。重点守住：
- apply 不入队、不写之前先看有没有 running 实验（有就拒绝、没有 --force）、
  --boot-params 才处理 boot_params、成功项也逐条打印；
- check 绝不写节点、绝不刷机；
- sample 把配置剥成“只采样”（idle 后端、无 sysctl/boot/precondition/platform 设置）。
"""
from __future__ import annotations

import contextlib
import io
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
os.environ.setdefault("EXP_SCHED_PIDFILE", "/tmp/expf_modes_test.pid")

import exp_framework.platform  # noqa: E402,F401
import exp_framework.utils.exp_lock as lockmod  # noqa: E402
from exp_framework import cli, modes  # noqa: E402
from exp_framework.experiment.validation import validate_config  # noqa: E402

P, S = "pixel", "MODE-DEV"
NODES = [{"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"},
         {"param": "thp_enabled", "path": "/sys/kernel/mm/transparent_hugepage/enabled",
          "expected": "[never]"},
         {"param": "zram_disksize", "path": "/sys/block/zram0/disksize", "expected": "1073741824"}]
BOOT = [{"param": "thp_anon", "path": "/sys/module/kernel/parameters/thp_anon",
         "expected": "16K:always"}]


def _cfg(**over):
    c = {"config_version": 2,
         "config": {"exp_ctx": {"exp_name": "t", "platform": P, "serial": S},
                    "backend": {"name": "prepare_only", "config": {}},
                    "sysctl_nodes": NODES, "boot_params": BOOT,
                    "precondition": {"mode": "once", "restart": True},
                    "platform": {"cooldown": True, "lock_freq": True},
                    "rounds": 3},
         "sample_config": {"vmstat": {}, "buddyinfo": {"interval_s": 5}, "power": {}}}
    c.update(over)
    return c


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_modes_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "hist.json"
        # 入口会按配置创建并绑定传输；不依赖本机装了 adb（传输自身的可用性检查在 test_transport_*.py 里测）
        for target, kwargs in (
                ("exp_framework.transport.adb.AdbTransport.ensure_available", {}),
                # 单测不连真机：默认推断为空，需要推断的用例自己再 patch
                ("exp_framework.device_platform.infer_platform",
                 {"return_value": ("", "")})):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, cfg, name="c.json"):
        p = self.tmp / name
        p.write_text(json.dumps(cfg), encoding="utf-8")
        return str(p)

    def run_mode(self, fn, *a, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fn(*a, **kw)
        return rc, out.getvalue(), err.getvalue()


class ValidateModeTest(Base):
    def test_ok_prints_what_the_config_will_do(self):
        rc, out, _ = self.run_mode(modes.run_validate, self.write(_cfg()))
        self.assertEqual(rc, 0)
        for text in ("未连设备、未入队", "后端: prepare_only", "平台: pixel", "rounds: 3",
                     "precondition: once", "sysctl_nodes: 3 项", "boot_params: 1 项",
                     "采样器 启用 3", "+ vmstat", "keys=<", "+ buddyinfo  interval_s=5",
                     "+ power", "采样器 未启用"):
            self.assertIn(text, out)

    def test_platform_defaults_that_the_user_did_not_write_are_shown(self):
        """validate 要把“实际会怎样”写全：没写的 lock_freq 是平台声明补的 false，也得看得见。"""
        cfg = _cfg()
        cfg["config"]["platform"] = {"cooldown": True}
        _, out, _ = self.run_mode(modes.run_validate, self.write(cfg))
        # 用户只写了 cooldown；没写的 lock_freq 的默认值也要显示出来。不绑死 pixel 的全部默认项（它会随新参数增加）
        self.assertIn("设置: {cooldown=True}  默认: {lock_freq=False", out)

    def test_unknown_platform_setting_is_rejected_by_validate(self):
        cfg = _cfg()
        cfg["config"]["platform"] = {"cooldwon": True}
        rc, _, err = self.run_mode(modes.run_validate, self.write(cfg))
        self.assertEqual(rc, 2)
        self.assertIn("是不是 'cooldown'", err)

    def test_master_switch_off_is_stated(self):
        _, out, _ = self.run_mode(modes.run_validate, self.write(_cfg(sample_config={"enabled": False})))
        self.assertIn("采样模式: off", out)
        self.assertIn("不采样", out)

    def test_invalid_returns_2_with_reason_and_does_not_touch_the_queue(self):
        rc, _, err = self.run_mode(modes.run_validate, self.write(_cfg(sample_config={"nope": {}})))
        self.assertEqual(rc, 2)
        self.assertIn("未知采样器", err)
        self.assertIsNone(lockmod.exp_lock_peek(P, S))

    def test_missing_or_broken_file(self):
        self.assertEqual(self.run_mode(modes.run_validate, str(self.tmp / "nope.json"))[0], 2)
        (self.tmp / "bad.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.run_mode(modes.run_validate, str(self.tmp / "bad.json"))[0], 2)

    def test_config_without_version_is_rejected(self):
        old = _cfg()
        del old["config_version"]
        rc, _, err = self.run_mode(modes.run_validate, self.write(old))
        self.assertEqual(rc, 2)
        self.assertIn("config_version", err)

    def test_cli_wiring(self):
        rc = cli.main(["validate", self.write(_cfg())])
        self.assertEqual(rc, 0)


def node_reader(values):
    return mock.patch("exp_framework.utils.device_nodes.read_node",
                      side_effect=lambda s, path: values.get(path, ""))


class CheckModeTest(Base):
    def common(self):
        return [mock.patch("exp_framework.transport.ensure_privilege"),
                mock.patch("exp_framework.utils.device_nodes.set_node")]

    def test_all_ok_prints_every_node_and_never_writes(self):
        values = {n["path"]: n["expected"] if n["expected"] != "[never]" else "always madvise [never]"
                  for n in NODES}
        values[BOOT[0]["path"]] = "16K:always"
        with contextlib.ExitStack() as st:
            priv, setn = [st.enter_context(p) for p in self.common()]
            st.enter_context(node_reader(values))
            st.enter_context(mock.patch(
                "exp_framework.transport.shell_root",
                return_value="\n".join(f"{k} 1" for k in ("nr_free_pages", "pgscan_direct")),
                create=True))
            flash = st.enter_context(mock.patch(
                "exp_framework.platform.pixel.boot.flash_and_reboot"))
            rc, out, _ = self.run_mode(modes.run_check, self.write(_cfg(
                sample_config={"vmstat": {"keys": ["nr_free_pages", "pgscan_direct"]}})), None)
        self.assertEqual(rc, 0, out)
        setn.assert_not_called()                      # 只读：永不写节点
        flash.assert_not_called()
        for n in NODES:
            self.assertIn(n["param"], out)            # 成功项也逐条打印
        self.assertEqual(out.count("[OK]"), len(NODES) + 1 + 1, out)   # 节点 + boot + vmstat keys
        self.assertIn("sysctl_nodes] 3 项", out)
        self.assertIn("总计: 5/5 OK", out)

    def test_diff_is_reported_with_expected_and_actual_and_returns_1(self):
        values = {n["path"]: "WRONG" for n in NODES}
        values[BOOT[0]["path"]] = "nope"
        with contextlib.ExitStack() as st:
            priv, setn = [st.enter_context(p) for p in self.common()]
            st.enter_context(node_reader(values))
            flash = st.enter_context(mock.patch(
                "exp_framework.platform.pixel.boot.flash_and_reboot"))
            repack = st.enter_context(mock.patch(
                "exp_framework.platform.pixel.boot.repackage_vendor_boot"))
            rc, out, _ = self.run_mode(modes.run_check, self.write(_cfg(sample_config={"enabled": False})), None)
        self.assertEqual(rc, 1)
        self.assertIn("DIFF(期望=60)", out)
        self.assertIn("'WRONG'", out)
        self.assertIn("MISMATCH", out)                # boot_params 的不一致
        setn.assert_not_called()
        flash.assert_not_called()                     # 不匹配也绝不刷机
        repack.assert_not_called()

    def test_missing_vmstat_keys_reported(self):
        with contextlib.ExitStack() as st:
            [st.enter_context(p) for p in self.common()]
            st.enter_context(node_reader({n["path"]: n["expected"] for n in NODES}))
            st.enter_context(mock.patch("exp_framework.transport.shell_root",
                                        return_value="nr_free_pages 1\n", create=True))
            cfg = _cfg(sample_config={"vmstat": {"keys": ["nr_free_pages", "ghost_key"]}})
            cfg["config"].pop("boot_params")
            rc, out, _ = self.run_mode(modes.run_check, self.write(cfg), None)
        self.assertEqual(rc, 1)
        self.assertIn("1/2 存在", out)
        self.assertIn("ghost_key", out)

    def _sampler_only(self, sample_config, **patches):
        """只测采样器前置条件段：无 sysctl/boot_params。"""
        cfg = _cfg(sample_config=sample_config)
        cfg["config"].pop("boot_params")
        cfg["config"].pop("sysctl_nodes")
        with contextlib.ExitStack() as st:
            [st.enter_context(p) for p in self.common()]
            for target, kw in patches.items():
                st.enter_context(mock.patch(target.replace("__", "."), **kw))
            return self.run_mode(modes.run_check, self.write(cfg), None)

    def test_tasktime_processes_checked_via_existing_verify(self):
        from exp_framework.experiment.samplers.tasktime import TasktimeTarget
        rc, out, _ = self._sampler_only(
            {"tasktime": {"procs": ["kswapd0", "ghostd"]}},
            **{"exp_framework__utils__tasktime_utils__resolve_tasktime_targets": {
                "return_value": [TasktimeTarget("kswapd0", 42), TasktimeTarget("ghostd", None)]}})
        self.assertEqual(rc, 1, out)
        self.assertIn("kswapd0=42", out)
        self.assertIn("MISMATCH(缺 ['ghostd'])", out)

    def test_trace_events_stacktrace_and_filters_checked(self):
        sc = {"trace": {"captures": [{"name": "main", "events": ["a:b", "c:d"],
                                      "stacktrace": True, "filters": {"a:b": "x>1"}}]}}
        rc, out, _ = self._sampler_only(
            sc,
            **{"exp_framework__utils__trace_utils__validate_events": {"return_value": ["c:d"]},
               "exp_framework__utils__trace_utils___adb_ok": {"return_value": True}})
        self.assertEqual(rc, 1, out)
        self.assertIn("1/2 可用", out)                       # 事件：缺 c:d
        self.assertIn("trace_stacktrace", out)
        self.assertIn("trace_filters", out)
        self.assertIn("总计: 2/3 OK，1 项不一致", out)

    def test_only_enabled_samplers_are_precheck(self):
        """没列出的采样器不检查（默认层里 tasktime/trace 的默认参数不能触发预检）。"""
        with mock.patch("exp_framework.utils.tasktime_utils.resolve_tasktime_targets") as tt, \
                mock.patch("exp_framework.utils.trace_utils.validate_events") as tr:
            rc, out, _ = self._sampler_only({"power": {}, "thermal": {}})
        tt.assert_not_called()
        tr.assert_not_called()
        self.assertEqual(rc, 0)
        self.assertIn("无设备端预检（跳过）: power, thermal", out)

    def _backend_check(self, packages, installed):
        cfg = _cfg(sample_config={"enabled": False})
        cfg["config"].pop("boot_params")
        cfg["config"].pop("sysctl_nodes")
        cfg["config"]["backend"] = {"name": "memstress", "config": {"packages": packages}}
        with contextlib.ExitStack() as st:
            [st.enter_context(p) for p in self.common()]
            st.enter_context(mock.patch("exp_framework.transport.shell",
                                        return_value="".join(f"package:{x}\n" for x in installed)))
            return self.run_mode(modes.run_check, self.write(cfg), None)

    def test_backend_packages_not_installed_are_reported(self):
        rc, out, _ = self._backend_check(["a.b", "c.d"], ["a.b"])
        self.assertEqual(rc, 1, out)
        self.assertIn("[后端]", out)
        self.assertIn("1/2 已装", out)
        self.assertIn("'c.d'", out)

    def test_backend_packages_all_installed_ok(self):
        rc, out, _ = self._backend_check(["a.b"], ["a.b", "x.y"])
        self.assertEqual(rc, 0, out)
        self.assertIn("总计: 1/1 OK", out)

    def test_backend_without_packages_is_skipped_explicitly(self):
        cfg = _cfg(sample_config={"enabled": False})
        cfg["config"].pop("boot_params")
        cfg["config"].pop("sysctl_nodes")
        with contextlib.ExitStack() as st:
            [st.enter_context(p) for p in self.common()]
            rc, out, _ = self.run_mode(modes.run_check, self.write(cfg), None)   # prepare_only：无 packages
        self.assertEqual(rc, 0)
        self.assertIn("后端没有 packages，无需检查", out)

    def test_no_root_is_a_clear_error(self):
        with mock.patch("exp_framework.transport.ensure_privilege",
                        side_effect=RuntimeError("no privilege mode available")):
            rc, _, err = self.run_mode(modes.run_check, self.write(_cfg()), None)
        self.assertEqual(rc, 2)
        self.assertIn("root", err)

    def test_running_experiment_is_noted_but_check_still_runs(self):
        lockmod.exp_lock_enqueue(P, S, {"exp_id": "e1", "out_base": "/o", "run_dir": "/o/e1",
                                        "config_path": "/c"})
        lockmod.exp_lock_stamp_head(P, S, 1)
        lockmod.exp_lock_claim_head_stamped(P, S, stamp=1)
        with contextlib.ExitStack() as st:
            [st.enter_context(p) for p in self.common()]
            st.enter_context(node_reader({n["path"]: n["expected"] for n in NODES}))
            cfg = _cfg(sample_config={"enabled": False})
            cfg["config"].pop("boot_params")
            rc, out, _ = self.run_mode(modes.run_check, self.write(cfg), None)
        self.assertIn("running 的实验 ['e1']", out)

    def test_serial_required(self):
        cfg = _cfg()
        del cfg["config"]["exp_ctx"]["serial"]
        rc, _, err = self.run_mode(modes.run_check, self.write(cfg), None)
        self.assertEqual(rc, 2)
        self.assertIn("--serial", err)


class ApplyModeTest(Base):
    def stack(self, st, read_values=None):
        st.enter_context(mock.patch("exp_framework.transport.ensure_privilege"))
        written = {}
        st.enter_context(mock.patch("exp_framework.utils.device_nodes.set_node",
                                    side_effect=lambda s, p, v: written.__setitem__(p, v)))
        st.enter_context(mock.patch(
            "exp_framework.utils.device_nodes.read_node",
            side_effect=lambda s, p: (read_values or {}).get(p, written.get(p, ""))))
        return written, None

    def test_writes_nodes_reads_back_prints_everything_and_enqueues_nothing(self):
        with contextlib.ExitStack() as st:
            written, _ = self.stack(st, read_values={
                "/sys/kernel/mm/transparent_hugepage/enabled": "always madvise [never]"})
            flash = st.enter_context(mock.patch("exp_framework.platform.pixel.boot.flash_and_reboot"))
            rc, out, _ = self.run_mode(modes.run_apply, self.write(_cfg()), None, False)
        self.assertEqual(rc, 0, out)
        self.assertEqual(written["/proc/sys/vm/swappiness"], "60")
        self.assertEqual(written["/sys/kernel/mm/transparent_hugepage/enabled"], "never")  # 方括号剥掉
        for n in NODES:
            self.assertIn(n["param"], out)                        # 成功项也打印
        self.assertEqual(out.count("[OK]"), 3)
        self.assertIn("boot_params 1 项（不处理", out)
        flash.assert_not_called()
        self.assertIsNone(lockmod.exp_lock_peek(P, S), "apply 不入队")
        self.assertEqual(lockmod.exp_lock_get(P, S), None)

    def test_boot_params_only_with_flag_and_before_nodes(self):
        order = []
        with contextlib.ExitStack() as st:
            written, _ = self.stack(st)
            boot = st.enter_context(mock.patch(
                "exp_framework.platform.pixel.Pixel.apply_boot_params",
                side_effect=lambda bp: order.append("boot") or [{"param": "thp_anon", "ok": True,
                                                                        "expected": "x", "actual": "x"}]))
            orig = written.__setitem__
            st.enter_context(mock.patch("exp_framework.utils.device_nodes.set_node",
                                        side_effect=lambda s, p, v: (order.append("node"), orig(p, v))))
            self.run_mode(modes.run_apply, self.write(_cfg()), None, False)
            self.assertNotIn("boot", order, "不加 --boot-params 绝不处理 boot_params")
            order.clear()
            rc, out, _ = self.run_mode(modes.run_apply, self.write(_cfg()), None, True)
        self.assertEqual(order[0], "boot")                         # 先 boot_params 后节点
        self.assertIn("node", order)
        boot.assert_called_once()
        self.assertIn("[boot_params]", out)

    def test_boot_params_logic_is_whatever_the_platform_does(self):
        """原样执行平台的 boot_params 处理：Pixel 不匹配 → 重打包 + 刷机 + 回读。"""
        reads = iter(["wrong", "16K:always"])
        with contextlib.ExitStack() as st:
            self.stack(st)
            st.enter_context(mock.patch("exp_framework.utils.device_nodes.read_node",
                                        side_effect=lambda s, p: next(reads) if "thp_anon" in p else "60"))
            st.enter_context(mock.patch("exp_framework.platform.pixel.boot.repackage_vendor_boot",
                                        return_value="/x.img"))
            flash = st.enter_context(mock.patch("exp_framework.platform.pixel.boot.flash_and_reboot"))
            cfg = _cfg()
            cfg["config"]["sysctl_nodes"] = []
            rc, out, _ = self.run_mode(modes.run_apply, self.write(cfg), None, True)
        flash.assert_called_once_with(S, "/x.img")
        self.assertEqual(rc, 0, out)

    def test_refuses_when_an_experiment_is_running_and_touches_nothing(self):
        lockmod.exp_lock_enqueue(P, S, {"exp_id": "busy1", "out_base": "/o", "run_dir": "/o/b",
                                        "config_path": "/c"})
        lockmod.exp_lock_stamp_head(P, S, 7)
        lockmod.exp_lock_claim_head_stamped(P, S, stamp=7)
        with contextlib.ExitStack() as st:
            written, _ = self.stack(st)
            priv = st.enter_context(mock.patch("exp_framework.transport.ensure_privilege"))
            rc, out, err = self.run_mode(modes.run_apply, self.write(_cfg()), None, True)
        self.assertEqual(rc, 1)
        self.assertIn("拒绝 apply", err)
        self.assertIn("busy1", err)
        self.assertEqual(written, {}, "拒绝时一个节点都不能写")
        priv.assert_not_called()

    def test_queued_but_not_running_does_not_block(self):
        lockmod.exp_lock_enqueue(P, S, {"exp_id": "q1", "out_base": "/o", "run_dir": "/o/q",
                                        "config_path": "/c"})
        with contextlib.ExitStack() as st:
            written, _ = self.stack(st, read_values={
                "/sys/kernel/mm/transparent_hugepage/enabled": "[never]"})
            rc, _, _ = self.run_mode(modes.run_apply, self.write(_cfg()), None, False)
        self.assertEqual(rc, 0)
        self.assertTrue(written)

    def test_mismatch_returns_1_and_names_the_node(self):
        with contextlib.ExitStack() as st:
            self.stack(st, read_values={"/proc/sys/vm/swappiness": "99",
                                        "/sys/kernel/mm/transparent_hugepage/enabled": "[never]",
                                        "/sys/block/zram0/disksize": "1073741824"})
            rc, out, _ = self.run_mode(modes.run_apply, self.write(_cfg()), None, False)
        self.assertEqual(rc, 1)
        self.assertIn("MISMATCH(期望=60)", out)
        self.assertIn("总计: 2/3 OK，1 项不一致", out)

    def test_no_root_is_a_clear_error_and_nothing_is_written(self):
        with mock.patch("exp_framework.transport.ensure_privilege",
                        side_effect=RuntimeError("no privilege")), \
                mock.patch("exp_framework.utils.device_nodes.set_node") as setn:
            rc, _, err = self.run_mode(modes.run_apply, self.write(_cfg()), None, False)
        self.assertEqual(rc, 2)
        self.assertIn("root", err)
        setn.assert_not_called()

    def test_invalid_config_returns_2_before_touching_anything(self):
        with mock.patch("exp_framework.transport.ensure_privilege") as priv:
            rc, _, _ = self.run_mode(modes.run_apply, self.write(_cfg(sample_config=[])), None, False)
        self.assertEqual(rc, 2)
        priv.assert_not_called()

    def test_cli_flags_and_alias(self):
        for flag in ("--boot-params", "--bootarg"):
            with self.subTest(flag=flag), mock.patch.object(modes, "run_apply", return_value=0) as m:
                cli.main(["apply", self.write(_cfg()), "--serial", S, flag])
            m.assert_called_once_with(self.write(_cfg()), S, True)


class SampleModeTest(Base):
    def test_config_is_stripped_to_sampling_only(self):
        new = modes.sample_config_for(_cfg(), S, 30)
        c = new["config"]
        self.assertEqual(c["backend"], {"name": "idle", "config": {"duration_s": 30}})
        for k in ("sysctl_nodes", "boot_params", "precondition", "rounds"):
            self.assertNotIn(k, c, k)
        # platform 块不再是“剥掉”，而是写成该平台的显式关闭设置（见 SampleOnlyDoesNotChangeTheDeviceTest）：
        # 意图不变——所有会改设备状态的平台动作都是关的。
        self.assertEqual(c["platform"], {"cooldown": False, "lock_freq": False})
        self.assertEqual(new["sample_config"], _cfg()["sample_config"])     # 采样配置原样保留
        validate_config(new)

    def test_no_duration_means_until_stopped(self):
        self.assertEqual(modes.sample_config_for(_cfg(), S, None)["config"]["backend"]["config"], {})

    def test_refuses_when_no_sampler_is_listed(self):
        for sc in ({}, {"enabled": False}, {"vmstat": {"enabled": False}}):
            with self.subTest(sc=sc):
                rc, _, err = self.run_mode(modes.run_sample, self.write(_cfg(sample_config=sc)), S, None)
                self.assertEqual(rc, 2)
                self.assertIn("没有启用任何采样器", err)

    def test_enqueues_an_idle_experiment_and_follows_to_done(self):
        states = iter(["queued", "running", "running", "done"])
        seen = {}

        def fake_find(exp_id):
            seen["exp_id"] = exp_id
            st = next(states)
            return {"state": st, "outcome": {"reason_code": "ok", "reason_detail": "ok"}}

        with mock.patch("exp_framework.cli._ensure"), \
                mock.patch.object(cli, "SPEC_ROOT", self.tmp / "specs"), \
                mock.patch.object(modes, "_find_run", side_effect=fake_find):
            rc, out, _ = self.run_mode(modes.run_sample, self.write(_cfg()), S, 5, poll_s=0,
                                       _sleep=lambda s: None)
        self.assertEqual(rc, 0, out)
        item = lockmod.exp_lock_peek(P, S)
        spec = json.loads(Path(item["config_path"]).read_text())
        self.assertEqual(spec["config"]["backend"]["name"], "idle")
        self.assertEqual(spec["config"]["backend"]["config"], {"duration_s": 5})
        self.assertIn("状态: queued", out)
        self.assertIn("状态: done", out)
        self.assertIn("终态 done", out)
        self.assertIn("已剥离", out)

    def test_ctrl_c_cancels_waits_for_terminal_and_reports_artifacts(self):
        run_dir = self.tmp / "runs" / "x"
        run_dir.mkdir(parents=True)
        (run_dir / "vmstat_samples.csv").write_text("a,b\n1,2\n")
        (run_dir / "run_manifest.json").write_text(json.dumps({"status": "stopped", "samples": 7, "rounds": []}))
        calls = {"n": 0}

        def sleeper(_):
            calls["n"] += 1
            if calls["n"] == 1:
                raise KeyboardInterrupt

        states = iter(["running", "running", "running", "stopped"])
        with mock.patch.object(modes, "_find_run", side_effect=lambda e: {"state": next(states)}), \
                mock.patch("exp_framework.queue_control.cancel", return_value="signaled:1") as cancel:
            rc, out, _ = self.run_mode(modes.follow_run, "exp1", str(run_dir), poll_s=0, _sleep=sleeper)
        self.assertEqual(rc, 0)
        cancel.assert_called_once_with("exp1")
        self.assertIn("Ctrl-C → cancel", out)
        self.assertIn("终态 stopped", out)
        self.assertIn("vmstat_samples.csv", out)
        self.assertIn("samples=7", out)

    def test_second_ctrl_c_gives_up_waiting_with_130(self):
        def sleeper(_):
            raise KeyboardInterrupt
        with mock.patch.object(modes, "_find_run", return_value={"state": "running"}), \
                mock.patch("exp_framework.queue_control.cancel", return_value="signaled:1"):
            rc, out, _ = self.run_mode(modes.follow_run, "exp1", str(self.tmp), poll_s=0, _sleep=sleeper)
        self.assertEqual(rc, 130)
        self.assertIn("不再等待", out)

    def test_failed_run_returns_1(self):
        with mock.patch.object(modes, "_find_run", return_value={"state": "failed"}):
            rc, _, _ = self.run_mode(modes.follow_run, "e", str(self.tmp / "none"), poll_s=0)
        self.assertEqual(rc, 1)

    def test_runner_log_is_relayed(self):
        d = self.tmp / "r"
        d.mkdir()
        (d / "runner.log").write_text("hello from runner\n")
        with mock.patch.object(modes, "_find_run", return_value={"state": "done"}):
            _, out, _ = self.run_mode(modes.follow_run, "e", str(d), poll_s=0)
        self.assertIn("hello from runner", out)


class SampleOnlyDoesNotChangeTheDeviceTest(unittest.TestCase):
    """`expf sample` 承诺“只采样、不改设备”。回归：以前 sample_config_for 把整个 platform 块剥掉，而 linux 平台每轮固定 CPU 调频 /
    关 turbo 是“默认开”的，剥掉设置反而回到默认开——在有 root 的机器上悄悄写 sysfs，没有 root 的机器上整个 sample 失败。"""

    def derived(self, plat_name, **conf):
        cfg = {"config_version": 2, "config": {"exp_ctx": {"exp_name": "t", "platform": plat_name, "serial": "S"},
                                               "backend": {"name": "idle", "config": {}}, **conf}, "sample_config": {"vmstat": {}}}
        return modes.sample_config_for(cfg, "S", 5)

    def test_linux_gets_its_cpu_locking_explicitly_turned_off(self):
        new = self.derived("linux", sysctl_nodes=[NODES[0]])
        self.assertEqual(new["config"]["platform"], {"cpu_governor": "", "no_turbo": ""})
        from exp_framework.experiment.privilege import needs_root
        self.assertEqual(needs_root(new), [], "只采样的 linux 配置不该需要 root")
        validate_config(new)

    def test_a_user_who_asked_linux_to_lock_the_cpu_is_overridden_in_sample_mode(self):
        new = self.derived("linux", platform={"cpu_governor": "powersave", "no_turbo": "0"})
        self.assertEqual(new["config"]["platform"], {"cpu_governor": "", "no_turbo": ""})

    def test_pixel_cooldown_and_lock_freq_are_explicitly_off_even_if_the_user_turned_them_on(self):
        new = self.derived("pixel", platform={"cooldown": True, "lock_freq": True})
        self.assertEqual(new["config"]["platform"], {"cooldown": False, "lock_freq": False})

    def test_a_platform_with_nothing_to_turn_off_gets_no_platform_block(self):
        from exp_framework.experiment.platform import PLATFORM_REGISTRY, Platform, register_platform

        @register_platform
        class NoopBoard(Platform):
            pass

        self.addCleanup(PLATFORM_REGISTRY.pop, "noop_board", None)
        new = self.derived("noop_board")
        self.assertNotIn("platform", new["config"])

    def test_everything_that_changes_state_is_still_stripped(self):
        new = self.derived("linux", sysctl_nodes=[NODES[0]], zram={"disksize": 1}, vendor_hooks={"m": {}},
                           boot_params=[BOOT[0]], precondition={"mode": "once", "restart": True}, rounds=3)
        for k in ("sysctl_nodes", "zram", "vendor_hooks", "boot_params", "precondition", "rounds"):
            self.assertNotIn(k, new["config"], k)
        self.assertEqual(new["config"]["backend"]["name"], "idle")

    def test_every_registered_platform_declares_what_sample_only_means_for_it(self):
        """新写的平台如果有“默认会改设备”的准备动作，必须覆盖 sample_only_settings；这里至少保证三个内置的都返回 dict 且校验得过。"""
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        for name, cls in PLATFORM_REGISTRY.items():
            with self.subTest(platform=name):
                settings = cls.sample_only_settings()
                self.assertIsInstance(settings, dict)
                if settings:
                    unknown = set(settings) - set(cls.declared_params() or settings)
                    self.assertEqual(unknown, set(), "sample_only_settings 里的键必须是该平台声明过的设置")


class ManifestCheckTest(Base):
    def pkg(self, root, name, manifest, kind="sampler", files=("run.sh",)):
        d = Path(root) / name
        d.mkdir(parents=True, exist_ok=True)
        for f in files:
            (d / f).write_text("#!/bin/sh\n")
        (d / f"{kind}.json").write_text(manifest)
        return d

    def test_standard_roots_all_valid(self):
        rc, out, _ = self.run_mode(modes.run_manifest_check, [], None)
        self.assertEqual(rc, 0, out)
        self.assertIn("buddyinfo", out)
        self.assertIn("无参数，写任何字段都会报错", out)

    def test_reports_each_failure_and_continues(self):
        self.pkg(self.tmp / "s", "good", "")
        self.pkg(self.tmp / "s", "bad", '{"runs_onn": "host"}')
        rc, out, _ = self.run_mode(modes.run_manifest_check, [str(self.tmp / "s")], "sampler")
        self.assertEqual(rc, 1)
        self.assertIn("OK    sampler  good", out)
        self.assertIn("FAIL  sampler", out)
        self.assertIn("runs_onn", out)
        self.assertIn("1 个有效（清单型包 1，Python 插件 0）, 1 个失败", out)

    def test_single_package_dir_and_backend_kind(self):
        d = self.pkg(self.tmp, "bk", "", kind="backend")
        rc, out, _ = self.run_mode(modes.run_manifest_check, [str(d)], None)
        self.assertEqual(rc, 0)
        self.assertIn("backend  bk", out)
        self.assertIn("未声明，透传成命令行", out)

    def test_a_param_without_a_description_is_a_warning_not_a_failure(self):
        """没有 description 的参数，`expf explain` 和 UI 提示就没东西可显示：警告，但不改变退出码。"""
        d = self.pkg(self.tmp, "nodesc", '{"params": {"depth": {"type": "integer"}, "mode": {"type": "string", '
                                         '"description": "有说明"}}}', kind="backend")
        rc, out, _ = self.run_mode(modes.run_manifest_check, [str(d)], None)
        self.assertEqual(rc, 0, out)
        self.assertIn("WARN  backend nodesc  参数缺说明: depth", out)
        self.assertNotIn("mode（", out.split("WARN")[1], "有说明的参数不该被点名")
        self.assertIn("1 个有警告（参数缺说明）", out)

    def test_no_warning_when_every_param_is_described(self):
        d = self.pkg(self.tmp, "described", '{"params": {"depth": {"type": "integer", "description": "深度"}}}', kind="backend")
        rc, out, _ = self.run_mode(modes.run_manifest_check, [str(d)], None)
        self.assertEqual(rc, 0)
        self.assertNotIn("WARN", out)
        self.assertNotIn("有警告", out)

    def test_nothing_found_is_an_error(self):
        rc, _, err = self.run_mode(modes.run_manifest_check, [str(self.tmp)], None)
        self.assertEqual(rc, 2)
        self.assertIn("没有找到任何插件", err)

    def test_duplicate_names_fail(self):
        self.pkg(self.tmp / "a", "dup", "")
        self.pkg(self.tmp / "b", "dup", "")
        rc, out, _ = self.run_mode(modes.run_manifest_check,
                                   [str(self.tmp / "a"), str(self.tmp / "b")], "sampler")
        self.assertEqual(rc, 1)
        self.assertIn("重名", out)


class EnqueueConfigRefactorTest(Base):
    def test_enqueue_config_returns_code_id_and_dir(self):
        with mock.patch("exp_framework.cli._ensure") as ens, \
                mock.patch.object(cli, "SPEC_ROOT", self.tmp / "specs"):
            rc, exp_id, run_dir = cli.enqueue_config(_cfg(), S, ensure=True)
        self.assertEqual(rc, 0)
        self.assertTrue(exp_id.startswith("t_"))
        self.assertTrue(run_dir.endswith(exp_id))
        ens.assert_called_once()

    def test_enqueue_fills_missing_platform_from_device_product(self):
        cfg = _cfg()
        del cfg["config"]["exp_ctx"]["platform"]
        cfg["config"]["platform"] = {}
        with mock.patch("exp_framework.device_platform.infer_platform",
                        return_value=("pixel", "product")), \
                mock.patch("exp_framework.cli._ensure"), \
                mock.patch.object(cli, "SPEC_ROOT", self.tmp / "specs"):
            rc, exp_id, _ = cli.enqueue_config(cfg, S, ensure=True)
        self.assertEqual(rc, 0)
        self.assertTrue(exp_id.startswith("t_"))
        rows = lockmod.exp_lock_iter_runs(device=S)
        self.assertEqual({r["platform"] for r in rows}, {"pixel"})

    def test_enqueue_rejects_platform_mismatch(self):
        err = io.StringIO()
        with mock.patch("exp_framework.device_platform.infer_platform",
                        return_value=("linux", "product")), \
                mock.patch.object(cli, "SPEC_ROOT", self.tmp / "specs"), \
                contextlib.redirect_stderr(err):
            rc, exp_id, _ = cli.enqueue_config(_cfg(), S, ensure=False)
        self.assertEqual((rc, exp_id), (2, None))
        self.assertIn("不匹配", err.getvalue())

    def test_invalid_returns_2_none_none(self):
        self.assertEqual(cli.enqueue_config({"config": {}}, S), (2, None, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
