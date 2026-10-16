"""queue_control：expf cancel / clear 的语义测试（真实 cursor 文件 + 假 runner 进程）。"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.utils.exp_lock as lockmod
from exp_framework import queue_control as qc

P, D1, D2 = "pixel", "dev-1", "dev-2"

# argv 里带 runner 模块名 → /proc/<pid>/cmdline 能被 _is_our_runner 识别
FAKE_RUNNER = [sys.executable, "-c",
               "import signal,sys,time;"
               "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0));"
               "time.sleep(60)",
               qc.RUNNER_MODULE]


def _spec(exp_id):
    return {"exp_id": exp_id, "out_base": "/out", "run_dir": f"/out/{exp_id}",
            "config_path": f"/specs/{exp_id}.json"}


class QueueControlTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="qc_test_")
        lockmod.CURSOR_FILE = Path(self._tmp) / "run_cursor.json"
        lockmod.LOCK_FILE = Path(self._tmp) / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = Path(self._tmp) / "hist.json"
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _make_running(self, device, exp_id, pid):
        lockmod.exp_lock_enqueue(P, device, _spec(exp_id))
        lockmod.exp_lock_stamp_head(P, device, 1)
        lockmod.exp_lock_claim_head_stamped(P, device, 1)
        d = lockmod._read_cursor()
        lockmod._find_item(d, f"{P}:{device}", exp_id)["pid"] = pid
        lockmod._write_cursor(d)

    def _fake_runner(self):
        p = subprocess.Popen(FAKE_RUNNER)
        self.procs.append(p)
        time.sleep(0.2)
        return p

    def _states(self, device):
        return [(r["exp_id"], r["state"])
                for r in lockmod.exp_lock_get(P, device)["runs"]]

    def test_cancel_middle_keeps_order(self):
        for e in ("a", "b", "c"):
            lockmod.exp_lock_enqueue(P, D1, _spec(e))
        self.assertEqual(qc.cancel("b"), "cancelled")
        self.assertEqual(self._states(D1),
                         [("a", "queued"), ("b", "stopped"), ("c", "queued")])
        self.assertEqual(lockmod.exp_lock_peek(P, D1)["exp_id"], "a")

    def test_cancel_running_signals_runner(self):
        runner = self._fake_runner()
        self._make_running(D1, "r", runner.pid)
        self.assertEqual(qc.cancel("r"), f"signaled:{runner.pid}")
        self.assertEqual(runner.wait(timeout=5), 0)
        # 状态由 runner 自己收尾时写，控制层不越权改
        self.assertEqual(self._states(D1), [("r", "running")])

    def test_cancel_refuses_foreign_pid(self):
        other = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(60)"])
        self.procs.append(other)
        self._make_running(D1, "r", other.pid)
        self.assertTrue(qc.cancel("r").startswith("skip:runner-not-alive"))
        self.assertIsNone(other.poll())   # 没被误杀

    def test_cancel_terminal_and_missing(self):
        lockmod.exp_lock_enqueue(P, D1, _spec("a"))
        qc.cancel("a")
        self.assertTrue(qc.cancel("a").startswith("skip:terminal"))
        self.assertEqual(qc.cancel("nope"), "error:not-found")

    def test_clear_scoped_to_device(self):
        runner = self._fake_runner()
        self._make_running(D1, "r1", runner.pid)
        lockmod.exp_lock_enqueue(P, D1, _spec("q1"))
        lockmod.exp_lock_enqueue(P, D1, _spec("q2"))
        lockmod.exp_lock_enqueue(P, D2, _spec("other"))
        rows = qc.clear(platform=P, device=D1)
        # queued 先撤，running 后停（防调度器在收尾间隙拉起下一个）
        self.assertEqual([r["exp_id"] for r in rows], ["q1", "q2", "r1"])
        self.assertEqual([r["action"] for r in rows],
                         ["cancelled", "cancelled", f"signaled:{runner.pid}"])
        self.assertEqual(runner.wait(timeout=5), 0)
        self.assertEqual(lockmod.exp_lock_peek(P, D1), None)
        self.assertEqual(lockmod.exp_lock_peek(P, D2)["exp_id"], "other")

    def test_clear_skip_stopping_does_not_resignal_a_runner_that_is_already_winding_down(self):
        """前台 Ctrl-C 阶梯：第二下已取消本实验，第三下清设备时不能再给它发一次 SIGTERM
        （runner 每收一次信号就多起一个设备清理线程）。"""
        runner = self._fake_runner()
        self._make_running(D1, "mine", runner.pid)
        lockmod.exp_lock_enqueue(P, D1, _spec("other-q"))
        got = {r["exp_id"]: r["action"] for r in qc.clear(P, D1, skip_stopping=["mine"])}
        self.assertEqual(got["mine"], "skip:already-stopping")
        self.assertEqual(got["other-q"], "cancelled", "跳过只针对已在收尾的 running 项，其余照清")
        time.sleep(0.2)
        self.assertIsNone(runner.poll(), "被跳过的 runner 不应收到信号")

    def test_clear_skip_only_applies_to_running_items(self):
        lockmod.exp_lock_enqueue(P, D1, _spec("q1"))
        got = {r["exp_id"]: r["action"] for r in qc.clear(P, D1, skip_stopping=["q1"])}
        self.assertEqual(got["q1"], "cancelled", "排队中的项即使被列入也要撤销（它没有在收尾）")

    def test_clear_all(self):
        lockmod.exp_lock_enqueue(P, D1, _spec("a"))
        lockmod.exp_lock_enqueue(P, D2, _spec("b"))
        rows = qc.clear()
        self.assertEqual(sorted(r["action"] for r in rows),
                         ["cancelled", "cancelled"])

    def test_cli_clear_requires_scope(self):
        from exp_framework.cli import main
        self.assertEqual(main(["clear"]), 2)


if __name__ == "__main__":
    unittest.main()
