"""expf run：入队并前台跟随一个完整实验。

底层部件各有单测（LogTail / 打包后端回显 / clear 跳过）；这里测前台这一层：
  - Ctrl-C 阶梯 InterruptLadder（纯逻辑：第几下做什么、防抖、最后一级重复）
  - follow_run 的阶梯执行（用真实 cursor + 真实 cancel/clear，不是全 mock）
  - 排队位置 / 延时提示 / 长实验摘要 / 退出码
  - run_run 的入口校验
  - 端到端：模拟的调度器+runner 线程真的认领、写 runner.log、释放，前台看到的是真实状态变化
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.platform  # noqa: E402,F401
import exp_framework.utils.exp_lock as lockmod  # noqa: E402
from exp_framework import cli, modes, queue_control as qc  # noqa: E402

P, S, OTHER = "pixel", "run-dev", "other-dev"


def _spec(exp_id, run_dir):
    return {"exp_id": exp_id, "out_base": str(Path(run_dir).parent), "run_dir": str(run_dir),
            "config_path": f"/specs/{exp_id}.json"}


def _cfg():
    return {"config_version": 2,
            "config": {"exp_ctx": {"exp_name": "runtest", "platform": P, "serial": S},
                       "backend": {"name": "prepare_only", "config": {}}},
            "sample_config": {"vmstat": {}}}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run_mode_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "hist.json"
        self.procs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for p in self.procs:
            p.kill()
            p.wait()

    def queued(self, exp_id, device=S):
        rd = self.tmp / "runs" / exp_id
        lockmod.exp_lock_enqueue(P, device, _spec(exp_id, rd))
        return rd

    def make_running(self, exp_id, pid, device=S):
        rd = self.queued(exp_id, device)
        lockmod.exp_lock_stamp_head(P, device, 1)
        lockmod.exp_lock_claim_head_stamped(P, device, 1)
        d = lockmod._read_cursor()
        lockmod._find_item(d, f"{P}:{device}", exp_id)["pid"] = pid
        lockmod._write_cursor(d)
        return rd

    def state(self, exp_id, device=S):
        for r in lockmod.exp_lock_get(P, device)["runs"]:
            if r["exp_id"] == exp_id:
                return r["state"]

    def follow(self, exp_id, run_dir, presses=(), **kw):
        """跑 follow_run；presses = 第几次 sleep 时按 Ctrl-C（1 起）。返回 (rc, stdout)。
        假时钟：每次 sleep 前进 0.1s；press 之间可用 kw['gap'] 指定额外间隔（秒）。"""
        clock = {"t": 1000.0}
        calls = {"n": 0}
        gap = kw.pop("gap", 5.0)
        end_at = kw.pop("end_at", None)       # 第几次 sleep 时从外部把本实验撤掉，让循环能结束

        def fake_sleep(_s):
            calls["n"] += 1
            clock["t"] += 0.1
            if calls["n"] in presses:
                clock["t"] += gap
                raise KeyboardInterrupt
            if end_at is not None and calls["n"] == end_at:
                lockmod.exp_lock_cancel(P, S, exp_id)
            if calls["n"] > 60:
                raise AssertionError("follow_run 没有在预期内结束")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modes.follow_run(exp_id, str(run_dir), 0, fake_sleep, _clock=lambda: clock["t"], **kw)
        return rc, out.getvalue()


class LadderTest(unittest.TestCase):
    def test_actions_follow_the_stages_and_the_last_one_repeats(self):
        t = [0.0]
        lad = modes.InterruptLadder(modes.RUN_STAGES, 1.0, lambda: t[0])
        got = []
        for _ in range(6):
            t[0] += 2.0
            got.append(lad.press())
        self.assertEqual(got, ["hint", "cancel", "clear", "abandon", "abandon", "abandon"])

    def test_presses_within_the_debounce_window_are_ignored_and_do_not_advance(self):
        t = [0.0]
        lad = modes.InterruptLadder(modes.RUN_STAGES, 1.0, lambda: t[0])
        self.assertEqual(lad.press(), "hint")
        t[0] += 0.3
        self.assertEqual(lad.press(), "ignore")
        t[0] += 0.3                                  # 距上次*被计数*的按键 0.6s，仍在窗口内
        self.assertEqual(lad.press(), "ignore")
        self.assertEqual(lad.count, 1, "被忽略的不算数")
        t[0] += 1.0
        self.assertEqual(lad.press(), "cancel", "窗口过后恢复；乱按没有悄悄升级")

    def test_a_mashed_burst_never_escalates_past_hint(self):
        t = [0.0]
        lad = modes.InterruptLadder(modes.RUN_STAGES, 1.0, lambda: t[0])
        acts = []
        for _ in range(10):
            t[0] += 0.05
            acts.append(lad.press())
        self.assertEqual(acts[0], "hint")
        self.assertTrue(all(a == "ignore" for a in acts[1:]))

    def test_sample_stages_keep_the_original_two_step_behaviour(self):
        lad = modes.InterruptLadder(modes.SAMPLE_STAGES, 0.0, lambda: 0.0)
        self.assertEqual([lad.press() for _ in range(3)], ["cancel", "abandon", "abandon"])


class FollowLadderTest(Env):
    """用真实 cursor 和真实 cancel/clear 走阶梯。"""

    def _fake_runner(self, counter_file):
        """假 runner：每收到一次 SIGTERM 往文件里记一行（用来证明第三下没有重发信号）。"""
        code = ("import signal,sys,time;"
                f"f=open({str(counter_file)!r},'a');"
                "signal.signal(signal.SIGTERM, lambda *a: (f.write('T\\n'), f.flush()));"
                "print('ready', flush=True); time.sleep(60)")
        p = subprocess.Popen([sys.executable, "-c", code, qc.RUNNER_MODULE], stdout=subprocess.PIPE, text=True)
        self.procs.append(p)
        p.stdout.readline()                          # 等 handler 装好再返回
        return p

    def test_hint_alone_changes_nothing(self):
        rd = self.queued("mine")
        self.queued("q-other")
        with mock.patch("exp_framework.queue_control.cancel") as c, \
                mock.patch("exp_framework.queue_control.clear") as cl:
            # 只按 1 次；第 3 次 sleep 时由外部把实验撤掉让循环结束（不经过被 mock 的 cancel）
            rc, out = self.follow("mine", rd, presses=(1,), stages=modes.RUN_STAGES, debounce_s=1.0, end_at=3)
        c.assert_not_called()
        cl.assert_not_called()
        self.assertIn("仅提示，什么都没动", out)
        self.assertEqual(self.state("q-other"), "queued")

    def test_second_press_cancels_this_experiment_and_lists_what_the_third_would_clear(self):
        rd = self.queued("mine")
        self.queued("q-other-1")
        self.queued("q-other-2")
        self.queued("elsewhere", device=OTHER)
        rc, out = self.follow("mine", rd, presses=(1, 2), stages=modes.RUN_STAGES, debounce_s=1.0,
                              stopped_rc=130)
        self.assertEqual(self.state("mine"), "stopped")
        self.assertIn("取消本实验: cancelled", out)
        self.assertIn("清空设备 pixel:run-dev 上其余 2 个实验", out)
        self.assertIn("q-other-1", out)
        self.assertIn("q-other-2", out)
        self.assertNotIn("elsewhere", out, "别的设备不在清单里")
        self.assertEqual(self.state("q-other-1"), "queued", "第二下不清别的")
        self.assertEqual(rc, 130, "run 里被取消 = 130")

    def test_third_press_clears_this_device_only_and_does_not_resignal_the_runner(self):
        counter = self.tmp / "sigterms.txt"
        runner = self._fake_runner(counter)
        rd = self.make_running("mine", runner.pid)
        self.queued("q1")
        self.queued("q2")
        self.queued("elsewhere", device=OTHER)
        rc, out = self.follow("mine", rd, presses=(1, 2, 3, 4), stages=modes.RUN_STAGES, debounce_s=1.0,
                              stopped_rc=130)
        time.sleep(0.3)
        self.assertEqual(counter.read_text().count("T"), 1,
                         "SIGTERM 只发过一次（第二下的取消）；第三下的 clear 没有再发")
        self.assertEqual(self.state("q1"), "stopped")
        self.assertEqual(self.state("q2"), "stopped")
        self.assertEqual(self.state("elsewhere", device=OTHER), "queued", "只清本设备")
        self.assertIn("skip:already-stopping", out)
        self.assertIn("清空设备 pixel:run-dev", out)
        self.assertEqual(rc, 130, "第四下放弃等待")
        self.assertIn("不再等待", out)

    def test_mashing_does_not_reach_the_clear_stage(self):
        rd = self.queued("mine")
        self.queued("q1")
        # 4 次按键全部发生在 1 秒窗口内（gap=0）：只有第 1 次被计数
        rc, out = self.follow("mine", rd, presses=(1, 2, 3, 4, 5), stages=modes.RUN_STAGES, debounce_s=1.0,
                              gap=0.0, end_at=8)
        self.assertEqual(self.state("q1"), "queued", "乱按没有升级到清空")
        self.assertIn("仅提示", out, "只有第 1 次被计数")
        self.assertNotIn("取消本实验:", out, "也没有升级到取消（第 8 次 sleep 时的 stopped 是测试从外部撤的）")
        self.assertEqual(out.count("连按已忽略"), 4)

    def test_sample_keeps_its_original_two_step_ladder_and_never_clears(self):
        # 第 1 下 = 取消本实验：排队中的实验立刻 stopped，循环结束；sample 的正常结束 rc=0
        rd = self.queued("mine")
        self.queued("q1")
        rc, out = self.follow("mine", rd, presses=(1,), stages=modes.SAMPLE_STAGES, debounce_s=0.0)
        self.assertEqual(self.state("mine"), "stopped")
        self.assertEqual(self.state("q1"), "queued", "sample 没有“清空设备”这一级")
        self.assertEqual(rc, 0)
        self.assertNotIn("清空设备", out)
        # 运行中的实验取消后还在收尾：第 2 下 = 放弃等待（130）
        runner = subprocess.Popen([sys.executable, "-c", "import signal,sys,time;"
                                   "signal.signal(signal.SIGTERM, lambda *a: None);time.sleep(60)", qc.RUNNER_MODULE])
        self.procs.append(runner)
        time.sleep(0.2)
        rd2 = self.make_running("mine2", runner.pid, device=OTHER)
        rc2, out2 = self.follow("mine2", rd2, presses=(1, 2), stages=modes.SAMPLE_STAGES, debounce_s=0.0)
        self.assertEqual(rc2, 130)
        self.assertIn("不再等待", out2)


class FollowDisplayTest(Env):
    def test_queue_position_is_printed_and_updates(self):
        self.make_running("blocker", 1)
        self.queued("ahead")
        rd = self.queued("mine")

        def step(_s, n=[0]):
            n[0] += 1
            if n[0] == 2:
                lockmod.exp_lock_release(P, S, "blocker", "done")      # 运行中的结束了
            if n[0] == 4:
                lockmod.exp_lock_cancel(P, S, "ahead")                 # 前面排队的被撤了
            if n[0] == 6:
                lockmod.exp_lock_cancel(P, S, "mine")                  # 结束循环
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            modes.follow_run("mine", str(rd), 0, step, stages=modes.RUN_STAGES, debounce_s=1.0)
        o = out.getvalue()
        self.assertIn("前面还有 2 个（运行中 1 / 排队 1）", o)
        self.assertIn("前面还有 1 个（运行中 0 / 排队 1）", o)
        self.assertIn("队首，等待调度器拉起", o)
        self.assertEqual(o.count("前面还有 2 个"), 1, "位置没变就不重复刷")

    def test_delayed_item_says_when_it_will_start(self):
        rd = self.tmp / "runs" / "late"
        spec = _spec("late", rd)
        from datetime import datetime, timedelta, timezone
        spec["not_before"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
        lockmod.exp_lock_enqueue(P, S, spec)

        def step(_s, n=[0]):
            n[0] += 1
            if n[0] == 2:
                lockmod.exp_lock_cancel(P, S, "late")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            modes.follow_run("late", str(rd), 0, step, stages=modes.RUN_STAGES, debounce_s=1.0)
        self.assertIn("延时启动", out.getvalue())
        self.assertEqual(out.getvalue().count("延时启动"), 1)

    def test_exit_codes(self):
        for final, kw, want in (("done", {"stopped_rc": 130}, 0), ("failed", {"stopped_rc": 130}, 1),
                                ("cleanup_failed", {}, 1), ("stopped", {"stopped_rc": 130}, 130),
                                ("stopped", {"stopped_rc": 0}, 0)):
            with self.subTest(final=final, kw=kw):
                with mock.patch.object(modes, "_find_run", return_value={"state": final, "platform": P, "device": S}):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(modes.follow_run("e", str(self.tmp / "none"), 0, lambda s: None, **kw), want)


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run_summary_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_small_dirs_list_every_file(self):
        for n in ("a.csv", "b.json"):
            (self.tmp / n).write_text("x")
        lines = modes._file_summary(self.tmp)
        self.assertEqual(len(lines), 2)
        self.assertTrue(any("a.csv" in ln for ln in lines))

    def test_long_runs_are_grouped_instead_of_flooding(self):
        (self.tmp / "run_manifest.json").write_text("{}")
        (self.tmp / "runner.log").write_text("log")
        for r in range(1, 11):
            d = self.tmp / f"round_{r}"
            d.mkdir()
            for i in range(30):
                (d / f"f{i}.csv").write_text("x" * 100)
        lines = modes._file_summary(self.tmp)
        text = "\n".join(lines)
        self.assertLess(len(lines), 30, f"302 个文件不能刷出 {len(lines)} 行")
        self.assertIn("共 302 个文件", text)
        self.assertIn("run_manifest.json", text)
        self.assertIn("round_1/  30 个文件", text)
        self.assertIn("round_10/  30 个文件", text)

    def test_final_summary_mentions_log_and_cleanup_errors(self):
        (self.tmp / "run_manifest.json").write_text(json.dumps(
            {"status": "finished", "samples": 5, "rounds_done": 3, "cleanup_errors": ["residual: x"]}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            modes._print_final("e1", str(self.tmp), "done", {"outcome": {"reason_code": "ok", "reason_detail": "ok"}})
        o = out.getvalue()
        self.assertIn("终态 done", o)
        self.assertIn("runner.log", o)
        self.assertIn("rounds_done=3", o)
        self.assertIn("cleanup_errors=['residual: x']", o)

    def test_final_summary_shows_the_artifact_index(self):
        from exp_framework.experiment import artifacts
        (self.tmp / "run_manifest.json").write_text("{}")
        (self.tmp / "mystery.dat").write_text("x")
        artifacts.write_index(self.tmp)
        line = modes._artifact_index_line(self.tmp)
        self.assertIn("产物索引:", line)
        self.assertIn("artifacts.json: 2 个文件", line)
        self.assertIn("1 个没有声明者", line)

    def test_index_missing_after_a_finished_run_waits_briefly_then_says_so(self):
        (self.tmp / "state").mkdir()
        (self.tmp / "state" / "outcome.json").write_text("{}")
        slept = []
        line = modes._artifact_index_line(self.tmp, _sleep=slept.append)
        self.assertIn("无（artifacts.json 没有生成", line)
        self.assertAlmostEqual(sum(slept), modes.INDEX_WAIT_S, delta=0.15, msg="终态已出现才等，且只等有限时间")

    def test_index_that_shows_up_while_waiting_is_picked_up(self):
        from exp_framework.experiment import artifacts
        (self.tmp / "state").mkdir()
        (self.tmp / "state" / "outcome.json").write_text("{}")
        calls = []

        def sleeper(dt):
            calls.append(dt)
            if len(calls) == 3:
                artifacts.write_index(self.tmp)       # 模拟 runner 在这时把索引写好
        line = modes._artifact_index_line(self.tmp, _sleep=sleeper)
        self.assertEqual(len(calls), 3)
        self.assertIn("artifacts.json: ", line)

    def test_no_waiting_when_the_run_never_reached_a_terminal_state(self):
        slept = []
        line = modes._artifact_index_line(self.tmp, _sleep=slept.append)
        self.assertEqual(slept, [], "没有 outcome.json 就不是 runner 正常收尾，等也白等")
        self.assertIn("无（", line)


class RunEntryTest(Env):
    def write(self, cfg):
        p = self.tmp / "c.json"
        p.write_text(json.dumps(cfg))
        return str(p)

    def test_invalid_config_returns_2_and_is_not_queued(self):
        bad = _cfg()
        bad["config"]["backend"]["name"] = "no_such_backend"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(modes.run_run(self.write(bad), S), 2)
        self.assertIsNone(lockmod.exp_lock_peek(P, S))

    def test_missing_serial_returns_2(self):
        cfg = _cfg()
        del cfg["config"]["exp_ctx"]["serial"]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(modes.run_run(self.write(cfg), None), 2)

    def test_it_enqueues_then_follows_with_the_run_ladder(self):
        seen = {}

        def fake_follow(exp_id, run_dir, *a, **kw):
            seen.update(exp_id=exp_id, run_dir=run_dir, kw=kw)
            return 0
        out = io.StringIO()
        with mock.patch.object(cli, "SPEC_ROOT", self.tmp / "specs"), mock.patch("exp_framework.cli._ensure"), \
                mock.patch.object(modes, "follow_run", side_effect=fake_follow), contextlib.redirect_stdout(out):
            rc = modes.run_run(self.write(_cfg()), S, out_base=str(self.tmp / "out"))
        self.assertEqual(rc, 0)
        self.assertEqual(seen["kw"]["stages"], modes.RUN_STAGES)
        self.assertEqual(seen["kw"]["debounce_s"], 1.0)
        self.assertEqual(seen["kw"]["stopped_rc"], 130)
        item = lockmod.exp_lock_peek(P, S)
        self.assertEqual(item["exp_id"], seen["exp_id"])
        self.assertEqual(item["agent_tool"], "expf-run", "队列里能看出是谁入队的")
        self.assertIn("runner.log", out.getvalue())
        self.assertIn("第 3 次清空本设备全部实验", out.getvalue())

    def test_cli_wiring(self):
        with mock.patch.object(modes, "run_run", return_value=0) as m:
            cli.main(["run", "cfg.json", "--serial", S, "--out-base", "/o", "--exp-name", "n", "--delay", "5m"])
        m.assert_called_once_with("cfg.json", S, "/o", "n", "5m")


class EndToEndTest(Env):
    """模拟的调度器+runner 线程真的认领、写 runner.log、释放；前台跟随看到真实的状态变化。"""

    def test_queued_behind_another_then_runs_with_live_log_then_done(self):
        self.make_running("blocker", 1)
        log_lines = ["[SER] prepare ok", "[SER] round 1/2 cycle=5", "[SER] round 2/2 cycle=10", "[SER] done. samples=3"]
        run_dir_box = {}

        def sim_runner():
            # 等前台把自己入队
            for _ in range(200):
                if any(r["exp_id"] != "blocker" for r in lockmod.exp_lock_get(P, S)["runs"]):
                    break
                time.sleep(0.02)
            mine = next(r for r in lockmod.exp_lock_get(P, S)["runs"] if r["exp_id"] != "blocker")
            run_dir_box["dir"] = Path(mine["run_dir"])
            time.sleep(0.4)
            lockmod.exp_lock_release(P, S, "blocker", "done")            # 前面的结束 → 轮到我
            lockmod.exp_lock_stamp_head(P, S, 4242)
            lockmod.exp_lock_claim_head_stamped(P, S, 4242)
            rd = Path(mine["run_dir"])
            rd.mkdir(parents=True, exist_ok=True)
            with open(rd / "runner.log", "a") as f:                        # 和真实 runner 一样：写进 run_dir/runner.log
                for ln in log_lines:
                    f.write(ln + "\n")
                    f.flush()
                    time.sleep(0.25)
            (rd / "run_manifest.json").write_text(json.dumps({"status": "finished", "samples": 3, "rounds_done": 2}))
            lockmod.exp_lock_release(P, S, mine["exp_id"], "done",
                                     outcome={"reason_code": "ok", "reason_detail": "ok"})

        th = threading.Thread(target=sim_runner)
        out, err = io.StringIO(), io.StringIO()
        cfgp = self.tmp / "c.json"
        cfgp.write_text(json.dumps(_cfg()))
        th.start()
        with mock.patch.object(cli, "SPEC_ROOT", self.tmp / "specs"), mock.patch("exp_framework.cli._ensure"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = modes.run_run(str(cfgp), S, out_base=str(self.tmp / "out"), poll_s=0.05)
        th.join(10)
        o = out.getvalue()
        self.assertEqual(rc, 0, o)
        # 顺序：先看到排队位置，再看到 running，再看到日志逐行出现，最后终态
        i_q = o.index("前面还有 1 个（运行中 1 / 排队 0）")
        i_run = o.index("状态: running")
        i_l1, i_l4 = o.index("prepare ok"), o.index("samples=3")
        i_done = o.index("终态 done")
        self.assertTrue(i_q < i_run < i_l1 < i_l4 < i_done, o)
        self.assertIn("round 1/2", o)
        # 日志一直留在 run_dir/runner.log（前台只是跟随）
        saved = (run_dir_box["dir"] / "runner.log").read_text()
        self.assertEqual(saved.splitlines(), log_lines)
        self.assertIn("rounds_done=2", o)

    def test_ctrl_c_on_a_queued_run_cancels_it_for_real(self):
        self.make_running("blocker", 1)
        cfgp = self.tmp / "c.json"
        cfgp.write_text(json.dumps(_cfg()))
        n = {"i": 0}

        def sleeper(_s):
            n["i"] += 1
            if n["i"] in (2, 3):
                raise KeyboardInterrupt
            if n["i"] > 40:
                raise AssertionError("没有结束")
        clock = {"t": 0.0}

        def tick():
            clock["t"] += 3.0
            return clock["t"]
        out = io.StringIO()
        with mock.patch.object(cli, "SPEC_ROOT", self.tmp / "specs"), mock.patch("exp_framework.cli._ensure"), \
                contextlib.redirect_stdout(out):
            rc = modes.run_run(str(cfgp), S, out_base=str(self.tmp / "out"), poll_s=0, _sleep=sleeper, _clock=tick)
        mine = [r for r in lockmod.exp_lock_get(P, S)["runs"] if r["exp_id"] != "blocker"][0]
        self.assertEqual(mine["state"], "stopped")
        self.assertEqual(rc, 130)
        self.assertEqual(self.state("blocker"), "running", "取消本实验不能碰排在前面的实验")


if __name__ == "__main__":
    unittest.main()
