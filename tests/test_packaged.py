"""打包采样器（entry 型）/ 打包后端 / idle 后端 —— 用**真实的 host 进程**走完整生命周期。

“用户只想跑一个脚本”的场景：目录里放一个 sh、清单为空，config 里写名字，就能跑，
并且失败、停止、产物回收、残留清理都有明确且不静默的行为。
"""
from __future__ import annotations

import io
import contextlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.backend  # noqa: E402,F401
from exp_framework.backend import packaged as pb  # noqa: E402
from exp_framework.experiment import manifest as mf  # noqa: E402
from exp_framework.experiment import sample as sample_mod  # noqa: E402
from exp_framework.experiment.experiment import REGISTRY, create_experiment  # noqa: E402
from exp_framework.experiment.sampler import SAMPLER_REGISTRY  # noqa: E402
from exp_framework.experiment.samplers import exec_sampler  # noqa: E402
from exp_framework.experiment.samplers.exec_sampler import make_exec_sampler  # noqa: E402
from exp_framework.utils import exec_proc  # noqa: E402


def wait_until(pred, timeout=8.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_packaged_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pkgs = self.tmp / "pkgs"
        self.out = self.tmp / "out"
        self.out.mkdir()
        self._names = []
        self.addCleanup(self._cleanup_procs)
        p = mock.patch.object(exec_sampler, "STARTUP_CHECK_S", 0.4)
        p.start()
        self.addCleanup(p.stop)

    def _cleanup_procs(self):
        # 杀进程，并删掉这些测试启动出来的 host 工作目录（mkdtemp 的 /tmp/expf_xxxx）：
        # 有的用例有意不走 collect（只测 cleanup/residuals/升级到 KILL），不删就泄漏。
        before = dict(exec_proc._HOST_PROCS)
        for n in self._names:
            exec_proc.cleanup("host", "", n)
        for workdir in before:
            if os.path.basename(workdir) in self._names or os.path.basename(workdir).startswith("tsm_"):
                shutil.rmtree(Path(workdir).parent, ignore_errors=True)
                exec_proc._HOST_PROCS.pop(workdir, None)
                exec_proc._HOST_DONE.pop(workdir, None)
        for n in list(REGISTRY):
            if n.startswith("tbk_"):
                REGISTRY.pop(n, None)
        for n in list(SAMPLER_REGISTRY):
            if n.startswith("tsm_"):
                SAMPLER_REGISTRY.pop(n, None)

    def package(self, name, script="#!/bin/sh\n", manifest="", kind="sampler",
                filename="run.sh", extra=None):
        d = self.pkgs / name
        d.mkdir(parents=True, exist_ok=True)
        f = d / filename
        f.write_text(script, encoding="utf-8")
        f.chmod(0o755)
        for fn, text in (extra or {}).items():
            (d / fn).write_text(text, encoding="utf-8")
            (d / fn).chmod(0o755)
        (d / f"{kind}.json").write_text(
            manifest if isinstance(manifest, str) else json.dumps(manifest), encoding="utf-8")
        self._names.append(name)
        return d

    def backend(self, name, script, manifest=None, config=None, files=None, stop=None):
        """建一个 host 端的打包后端实例（各测试类共用）。"""
        d = self.package(name, script, {"runs_on": "host", **(manifest or {})},
                         kind="backend", extra=files)
        m = mf.load_manifest(d, "backend")
        name = "tbk_" + name
        cls = pb.make_packaged_backend(m)
        from exp_framework.experiment.experiment import register
        register(name)(cls)
        stop_event = stop or threading.Event()
        be = create_experiment(name, config or {}, {}, "SER", self.out, stop_event)
        return be, stop_event


GRACEFUL = """#!/bin/sh
trap 'echo got_int > "$EXPF_OUT/result.txt"; exit 0' INT
echo "$@" > "$EXPF_OUT/args.txt"
echo started > "$EXPF_OUT/started.txt"
while true; do sleep 0.1; done
"""


class PackagedSamplerTest(Base):
    def make(self, name, script=GRACEFUL, manifest=None, **kw):
        d = self.package(name, script, {"runs_on": "host", **(manifest or {})}, **kw)
        m = mf.load_manifest(d, "sampler")
        cls = make_exec_sampler(m)
        return cls

    def sess(self, cls, user=None):
        """模拟 resolve_sample_config 的三层合并：采样器声明的默认值 < 用户值，列出即启用。"""
        from exp_framework.experiment.sampler import SampleSession
        cfg = {"enabled": True, "cycle_sample": {},
               cls.name: {"enabled": True, **cls.param_defaults(), **(user or {})}}
        return SampleSession("SER", self.out, cfg, {}, threading.Event())

    def test_empty_manifest_runs_run_sh_with_defaults_and_collects_everything(self):
        cls = self.make("tsm_hello")
        s = self.sess(cls)
        smp = cls(s)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            smp.start()
            self.assertTrue(wait_until(lambda: (Path(smp.handle.workdir) / "started.txt").exists()))
            smp.stop()
        d = self.out / "tsm_hello"
        self.assertEqual((d / "result.txt").read_text().strip(), "got_int")     # 收到了 SIGINT
        self.assertTrue((d / "stdout.log").exists())
        self.assertEqual((d / "exit_code").read_text().strip(), "0")
        self.assertIn("已停止 signal=INT", err.getvalue())
        self.assertIn("产物", err.getvalue())

    def test_user_values_become_command_line_flags(self):
        cls = self.make("tsm_args", manifest={"params": {
            "procs": {"type": "array", "items": {"type": "string"}, "flag": "-p"},
            "interval_s": {"type": "integer", "default": 2},
            "quiet": {"type": "boolean"}}})
        s = self.sess(cls, {"procs": ["a", "b"], "quiet": True})
        smp = cls(s)
        # interval_s=2 来自清单声明的默认值；procs 用 flag 覆盖成 -p；bool 真只带 flag
        self.assertEqual(smp.argv(), ["--interval_s", "2", "-p", "a,b", "--quiet"])
        with contextlib.redirect_stderr(io.StringIO()):
            smp.start()
            self.assertTrue(wait_until(lambda: (Path(smp.handle.workdir) / "args.txt").exists()))
            smp.stop()
        self.assertIn("-p a,b --quiet", (self.out / "tsm_args" / "args.txt").read_text())

    def test_immediate_exit_aborts_start_with_log_and_exit_code(self):
        cls = self.make("tsm_dies", "#!/bin/sh\necho boom >&2\nexit 3\n")
        smp = cls(self.sess(cls))
        with self.assertRaisesRegex(RuntimeError, r"启动后立即退出 \(exit_code=3\)"), \
                contextlib.redirect_stderr(io.StringIO()):
            smp.start()
        self.assertIn("boom", (self.out / "tsm_dies" / "stdout.log").read_text())

    def test_startup_failure_is_soft_through_the_framework_and_recorded(self):
        """required=False：框架记录错误、实验继续；错误不静默（进 sess.errors 并打印）。"""
        cls = self.make("tsm_dies2", "#!/bin/sh\nexit 1\n")
        self.assertFalse(cls.required)
        cfg = {"enabled": True, "cycle_sample": {}, cls.name: {"enabled": True}}
        err = io.StringIO()
        with mock.patch.dict(SAMPLER_REGISTRY, {cls.name: cls}, clear=True), \
                contextlib.redirect_stderr(err):
            sess = sample_mod.sample_start("SER", self.out, cfg, {}, threading.Event())
        self.assertEqual(sess.samplers, [])
        self.assertTrue(any("tsm_dies2.start" in e and "立即退出" in e for e in sess.errors))
        self.assertIn("立即退出", err.getvalue())

    def test_stubborn_process_is_killed_after_escalation(self):
        cls = self.make("tsm_stubborn", """#!/bin/sh
trap '' INT TERM
echo started > "$EXPF_OUT/started.txt"
while true; do sleep 0.1; done
""")
        smp = cls(self.sess(cls))
        with contextlib.redirect_stderr(io.StringIO()):
            smp.start()
        self.assertTrue(wait_until(lambda: (Path(smp.handle.workdir) / "started.txt").exists()))
        res = exec_proc.stop(smp.handle, "INT", timeout_s=0.4, term_wait_s=0.4)
        self.assertEqual((res["signal"], res["exited"]), ("KILL", True))

    def test_cleanup_and_residuals_use_the_package_name(self):
        cls = self.make("tsm_resid")
        smp = cls(self.sess(cls))
        with contextlib.redirect_stderr(io.StringIO()):
            smp.start()
            pid = exec_proc.read_pid(smp.handle)
            self.assertEqual(cls.residuals("SER"), [f"tsm_resid 残留 (pid {pid})"])
            cls.cleanup_remote("SER")
        self.assertTrue(wait_until(lambda: not exec_proc.is_alive(smp.handle)))
        self.assertTrue(Path(smp.handle.workdir).is_dir(), "中断清理只杀进程，不删工作目录")
        self.assertEqual(cls.residuals("SER"), [])

    def test_exec_sampler_starts_before_baseline_snapshots(self):
        cls = self.make("tsm_order")
        self.assertEqual(cls.order, 35)
        self.assertLess(cls.order, SAMPLER_REGISTRY["vmstat_snapshot"].order)
        self.assertGreater(cls.order, SAMPLER_REGISTRY["simpleperf"].order)

    def test_validation_rejects_unknown_and_mistyped_params(self):
        d = self.package("tsm_val", GRACEFUL, {"runs_on": "host", "params": {
            "n": {"type": "integer"}}})
        m = mf.load_manifest(d, "sampler")
        self.assertEqual(mf.validate_values(m, {"n": 3}), [])
        self.assertTrue(mf.validate_values(m, {"n": "3"}))
        self.assertTrue(mf.validate_values(m, {"nn": 3}))


class PackagedBackendTest(Base):
    def test_user_just_wants_to_run_one_script(self):
        """核心场景：目录里一个 run.sh + 空清单，config 里写名字，就能完整跑完。"""
        be, _ = self.backend("one", "#!/bin/sh\necho hello > \"$EXPF_OUT/result.txt\"\necho working\n")
        self.assertEqual(be.prepare(), {})
        with contextlib.redirect_stderr(io.StringIO()):
            res = be.run()
        self.assertEqual(res["backend_exit_code"], 0)
        self.assertIn("result.txt", res["backend_files"])
        self.assertIn("stdout.log", res["backend_files"])
        self.assertEqual(res["backend_runs_on"], "host")
        self.assertTrue(res["workload_started"])
        self.assertEqual((be.work_dir / "one" / "result.txt").read_text().strip(), "hello")
        self.assertIn("working", (be.work_dir / "one" / "stdout.log").read_text())

    def test_nonzero_exit_fails_the_experiment_with_log_location(self):
        be, _ = self.backend("fails", "#!/bin/sh\necho oops >&2\nexit 7\n")
        with self.assertRaisesRegex(RuntimeError, r"退出码 7.*非 0 = 实验失败.*stdout.log"), \
                contextlib.redirect_stderr(io.StringIO()):
            be.run()
        self.assertIn("oops", (be.work_dir / "fails" / "stdout.log").read_text())

    def test_params_become_flags(self):
        be, _ = self.backend("params", "#!/bin/sh\necho \"$@\" > \"$EXPF_OUT/a.txt\"\n",
                             manifest={"params": {"rounds": {"type": "integer"},
                                                  "size_mb": {"type": "integer", "flag": "-s"}}},
                             config={"rounds": 5, "size_mb": 512})
        with contextlib.redirect_stderr(io.StringIO()):
            be.run()
        self.assertEqual((be.work_dir / "params" / "a.txt").read_text().strip(), "--rounds 5 -s 512")

    def test_stop_event_sends_int_and_is_not_a_failure(self):
        be, ev = self.backend("longrun", GRACEFUL)
        out = {}

        def runner():
            with contextlib.redirect_stderr(io.StringIO()):
                out["res"] = be.run()
        t = threading.Thread(target=runner)
        t.start()
        self.assertTrue(wait_until(lambda: be.handle is not None
                                   and (Path(be.handle.workdir) / "started.txt").exists()))
        ev.set()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual((be.work_dir / "longrun" / "result.txt").read_text().strip(), "got_int")
        self.assertEqual(out["res"]["backend_exit_code"], 0)

    def test_prepare_and_cleanup_hooks_run_and_failures_surface(self):
        be, _ = self.backend("hooks", "#!/bin/sh\necho run > \"$EXPF_OUT/r.txt\"\n",
                             manifest={"prepare": "prep.sh", "cleanup": "clean.sh"},
                             files={"prep.sh": "#!/bin/sh\necho prep > \"$EXPF_OUT/p.txt\"\n",
                                    "clean.sh": "#!/bin/sh\necho clean > \"$EXPF_OUT/c.txt\"\n"})
        with contextlib.redirect_stderr(io.StringIO()):
            be.prepare()
            be.run()
            be.cleanup()
        self.assertEqual((be.work_dir / "hooks_prepare" / "p.txt").read_text().strip(), "prep")
        self.assertEqual((be.work_dir / "hooks_cleanup" / "c.txt").read_text().strip(), "clean")

        bad, _ = self.backend("badprep", "#!/bin/sh\n", manifest={"prepare": "prep.sh"},
                              files={"prep.sh": "#!/bin/sh\nexit 4\n"})
        with self.assertRaisesRegex(RuntimeError, "prepare 脚本退出码 4"), \
                contextlib.redirect_stderr(io.StringIO()):
            bad.prepare()

    def test_no_progress_watchdog_only_liveness(self):
        be, _ = self.backend("noprog", "#!/bin/sh\n")
        self.assertIsNone(be.progress())

    def test_residuals_and_force_kill(self):
        be, _ = self.backend("resid2", GRACEFUL)
        be.handle = exec_proc.start("host", "SER", "resid2", Path(be.manifest.entry), [])
        self.assertTrue(be.device_residuals("SER"))
        be.force_kill_device()
        self.assertTrue(wait_until(lambda: not exec_proc.is_alive(be.handle)))
        self.assertEqual(be.device_residuals("SER"), [])

    def test_builtin_name_collision_is_an_error_not_a_silent_override(self):
        d = self.package("memstress", "#!/bin/sh\n", "", kind="backend")
        with mock.patch.object(mf, "discover", return_value=({"memstress": mf.load_manifest(d, "backend")}, {})):
            before = REGISTRY["memstress"]
            pb.load_packages()
        self.assertIs(REGISTRY["memstress"], before)
        self.assertTrue(any("重名" in m for m in pb.DISCOVERY_ERRORS.values()))
        pb.load_packages()          # 恢复真实扫描结果


class SamplerNameCollisionTest(Base):
    """包不能静默顶替内置采样器；保留键不能当包名；包之间重复加载是幂等的。"""

    def load(self, *pkgs):
        from exp_framework.experiment.samplers import packaged as sp
        found = {}
        for name in pkgs:
            d = self.package(name, GRACEFUL, {"runs_on": "host"})
            found[name] = mf.load_manifest(d, "sampler")
        return sp, found

    def test_package_named_like_a_builtin_is_rejected_and_builtin_survives(self):
        sp, found = self.load("trace")                    # trace 是内置采样器
        before = SAMPLER_REGISTRY["trace"]
        with mock.patch.object(mf, "discover", return_value=(found, {})):
            sp.load_packages()
        self.addCleanup(sp.load_packages)                 # 恢复真实扫描结果
        self.assertIs(SAMPLER_REGISTRY["trace"], before)
        self.assertNotIn("trace", sp.MANIFESTS)
        msgs = [m for m in sp.DISCOVERY_ERRORS.values() if "trace" in m]
        self.assertTrue(msgs and "重名" in msgs[0], sp.DISCOVERY_ERRORS)

    def test_reserved_key_cannot_be_a_package_name(self):
        sp, found = self.load("enabled")
        with mock.patch.object(mf, "discover", return_value=(found, {})):
            sp.load_packages()
        self.addCleanup(sp.load_packages)
        self.assertNotIn("enabled", SAMPLER_REGISTRY)
        self.assertTrue(any("保留键" in m for m in sp.DISCOVERY_ERRORS.values()))

    def test_reloading_packages_is_idempotent_not_a_collision(self):
        from exp_framework.experiment.samplers import packaged as sp
        sp.load_packages()
        n = len(SAMPLER_REGISTRY)
        sp.load_packages()                                # 第二次：包已在注册表里，不能自己撞自己
        self.assertEqual(len(SAMPLER_REGISTRY), n)
        self.assertEqual(sp.DISCOVERY_ERRORS, {})

    def test_exec_package_without_collision_registers(self):
        sp, found = self.load("tsm_newone")
        with mock.patch.object(mf, "discover", return_value=(found, {})):
            sp.load_packages()
        self.addCleanup(sp.load_packages)
        self.assertIn("tsm_newone", SAMPLER_REGISTRY)
        self.assertEqual(SAMPLER_REGISTRY["tsm_newone"].order, 35)


class BackendLiveRelayTest(Base):
    """脚本输出实时进 stderr（= runner.log = 前台）：不用等脚本结束。"""

    def _backend(self, name, script):
        d = self.package(name, script, {"runs_on": "host"}, kind="backend")
        m = mf.load_manifest(d, "backend")
        from exp_framework.experiment.experiment import register
        n = "tbk_" + name
        register(n)(pb.make_packaged_backend(m))
        ev = threading.Event()
        return create_experiment(n, {}, {}, "SER", self.out, ev), ev

    def test_output_appears_while_the_script_is_still_running(self):
        be, _ = self._backend("live", "#!/bin/sh\necho first-line\nsleep 2\necho second-line\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            th = threading.Thread(target=be.run)
            th.start()
            try:
                self.assertTrue(wait_until(lambda: "live| first-line" in buf.getvalue(), timeout=1.5),
                                "第一行应在脚本还在 sleep 时就出现（不是等结束）")
                self.assertTrue(th.is_alive(), "此刻脚本还没结束——这才证明是“实时”")
                self.assertNotIn("second-line", buf.getvalue())
            finally:
                th.join(15)
        self.assertIn("[SER] live| second-line", buf.getvalue())

    def test_unterminated_last_line_is_flushed_at_exit(self):
        be, _ = self._backend("nolf", "#!/bin/sh\nprintf 'no newline at end'\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            be.run()
        self.assertIn("nolf| no newline at end", buf.getvalue())

    def test_stderr_of_the_script_is_relayed_too(self):
        be, _ = self._backend("errs", "#!/bin/sh\necho to-err >&2\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            be.run()
        self.assertIn("errs| to-err", buf.getvalue())

    def test_failing_script_still_fails_and_its_last_output_is_visible(self):
        be, _ = self._backend("boom", "#!/bin/sh\necho about-to-fail\nexit 9\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), self.assertRaisesRegex(RuntimeError, "退出码 9"):
            be.run()
        self.assertIn("boom| about-to-fail", buf.getvalue(), "失败前的输出要看得见，不用去翻 stdout.log")

    def test_huge_bursts_are_capped_with_an_explicit_omission_marker(self):
        be, _ = self._backend("flood", "#!/bin/sh\ni=0\nwhile [ $i -lt 1200 ]; do echo line-$i; i=$((i+1)); done\n")
        buf = io.StringIO()
        with mock.patch.object(pb, "RELAY_MAX_LINES", 100), contextlib.redirect_stderr(buf):
            be.run()
        out = buf.getvalue()
        self.assertRegex(out, r"flood\| …… 省略前 \d+ 行（完整输出见 .*stdout\.log）")
        self.assertIn("flood| line-1199", out, "保留的是最新的行")
        self.assertLess(out.count("flood| line-"), 1200)
        self.assertTrue((be.work_dir / "flood" / "stdout.log").read_text().count("line-") == 1200,
                        "完整输出仍然完整地收回到了产物目录")

    def test_device_relay_polls_less_often_than_host(self):
        self.assertGreater(pb.RELAY_S_DEVICE, pb.RELAY_S_HOST)


class NoOutputHintTest(Base):
    """脚本很久没有新输出：只提示（让挂死看得见），绝不自动杀。"""

    def _run(self, script, hint_s):
        d = self.package("quiet", script, {"runs_on": "host"}, kind="backend")
        m = mf.load_manifest(d, "backend")
        from exp_framework.experiment.experiment import register
        register("tbk_quiet")(pb.make_packaged_backend(m))
        be = create_experiment("tbk_quiet", {}, {}, "SER", self.out, threading.Event())
        buf = io.StringIO()
        with mock.patch.object(pb, "NO_OUTPUT_HINT_S", hint_s), contextlib.redirect_stderr(buf):
            res = be.run()
        return res, buf.getvalue()

    def test_silent_script_gets_a_hint_but_is_not_killed(self):
        res, out = self._run("#!/bin/sh\nsleep 2.2\necho finished\n", hint_s=0.8)
        self.assertEqual(res["backend_exit_code"], 0, "只提示，不杀：脚本照常跑完")
        self.assertIn("没有新输出", out)
        self.assertIn("quiet| finished", out)
        self.assertGreaterEqual(out.count("没有新输出"), 2, "沉默持续时隔一段重复提示，而不是只提示一次就忘")

    def test_chatty_script_gets_no_hint(self):
        res, out = self._run("#!/bin/sh\nfor i in 1 2 3 4 5 6; do echo t$i; sleep 0.4; done\n", hint_s=1.0)
        self.assertNotIn("没有新输出", out)

    def test_hint_is_off_the_hot_path_default_is_ten_minutes(self):
        self.assertEqual(pb.NO_OUTPUT_HINT_S, 600.0)


class IdleBackendTest(unittest.TestCase):
    def make(self, cfg=None):
        ev = threading.Event()
        be = create_experiment("idle", cfg or {}, {}, "SER", Path(tempfile.mkdtemp()), ev)
        self.addCleanup(shutil.rmtree, be.out_dir, True)
        return be, ev

    def test_runs_for_duration_then_returns(self):
        be, _ = self.make({"duration_s": 0.3})
        t0 = time.monotonic()
        res = be.run()
        self.assertGreaterEqual(time.monotonic() - t0, 0.25)
        self.assertEqual(res["ended_by"], "duration")
        self.assertFalse(res["workload_started"])

    def test_stop_ends_it_immediately(self):
        be, ev = self.make()                       # 无 duration：一直等到被停止
        threading.Timer(0.2, ev.set).start()
        t0 = time.monotonic()
        res = be.run()
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(res["ended_by"], "stop")

    def test_prepare_marks_idle(self):
        be, _ = self.make()
        self.assertEqual(be.prepare(), {"idle": True})


class BackendRoundContractTest(Base):
    """日志即契约：后端打印的 round i/N ok|FAIL 就是框架解析的那一行。"""

    def test_parser_accepts_community_style_lines(self):
        self.assertEqual(pb.parse_round_line("round1/3 ok"),
                         {"round": 1, "of": 3, "valid": True})
        self.assertEqual(pb.parse_round_line("round 2/3 FAIL rc=2"),
                         {"round": 2, "of": 3, "valid": False, "rc": "2"})
        self.assertEqual(
            pb.parse_round_line("round3/3 ok wall=130.2s allocstall=12"),
            {"round": 3, "of": 3, "valid": True,
             "wall": "130.2s", "allocstall": "12"})

    def test_parser_rejects_everything_else(self):
        for line in ("round1 rc=0", "rounding1/3 ok", "round0/3 ok",
                     "round4/3 ok", "xx round1/3 ok", "", "round1/3 maybe"):
            self.assertIsNone(pb.parse_round_line(line), line)

    def test_roundlog_keeps_first_of_duplicates_and_warns(self):
        log = pb.RoundLog("be", "SER")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            log.feed("round1/2 ok")
            log.feed("round1/2 FAIL")          # 重复轮次：忽略
            log.feed("round2/3 FAIL")          # 总轮数不一致：以第一行为准
        s = log.summary()
        self.assertEqual(s["backend_rounds_planned"], 2)
        self.assertEqual(s["backend_rounds_done"], 2)
        self.assertEqual(s["backend_rounds_valid"], 1)
        self.assertFalse(s["backend_rounds"][1]["valid"])
        self.assertIn("重复的 round 1", err.getvalue())
        self.assertIn("总轮数不一致", err.getvalue())

    def test_roundlog_reports_missing_rounds(self):
        log = pb.RoundLog("be", "SER")
        log.feed("round1/3 ok")
        s = log.summary()
        self.assertEqual(s["backend_rounds_done"], 1)
        self.assertEqual(s["backend_rounds_missing"], 2)

    def test_backend_run_surfaces_rounds_without_touching_the_log(self):
        be, _ = self.backend("rounds", (
            "#!/bin/sh\n"
            "echo 'round1/2 ok rc=0 wall=100.0s'\n"
            "echo 'round2/2 FAIL rc=2 reason=oom wall=90.0s'\n"
        ))
        with contextlib.redirect_stderr(io.StringIO()):
            res = be.run()
        self.assertEqual(res["backend_rounds_done"], 2)
        self.assertEqual(res["backend_rounds_planned"], 2)
        self.assertEqual(res["backend_rounds_valid"], 1)
        self.assertEqual(res["backend_rounds"][1]["reason"], "oom")
        self.assertFalse(res["backend_rounds"][1]["valid"])
        # 日志原样保留，框架没有往里面塞任何前缀
        log = (be.work_dir / "rounds" / "stdout.log").read_text()
        self.assertIn("round2/2 FAIL rc=2 reason=oom", log)
        self.assertNotIn("EXPF_", log)

    def test_backend_without_round_lines_has_no_round_fields(self):
        be, _ = self.backend("norounds", "#!/bin/sh\necho hello\n")
        with contextlib.redirect_stderr(io.StringIO()):
            res = be.run()
        self.assertNotIn("backend_rounds", res)


if __name__ == "__main__":
    unittest.main(verbosity=2)
