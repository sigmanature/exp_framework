"""runner.main 集成测试：真实 exp_lock（临时游标文件）+ 真实 runner 流程，
只 mock 触碰 adb 的几个点。

覆盖调度器视角的完整约定：
- 配置有误 → 退出码 2；该队列项落 failed(config_invalid)，从未 running，
  队列不被堵住（下一项成为队首）
- 只做准备、什么都不跑的配置（prepare_only + 采样关闭）走完整个生命周期并放锁
- 认领之后任何出错 → 队列项终态 failed，不会卡 running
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

import exp_framework.utils.exp_lock as lockmod  # noqa: E402
from exp_framework.experiment import runner  # noqa: E402

P, D = "pixel", "integ-dev"


def _cfg(**conf):
    base = {"exp_ctx": {"exp_name": "t", "platform": P},
            "backend": {"name": "prepare_only", "config": {}}}
    base.update(conf)
    return {"config_version": 2, "config": base, "sample_config": {"enabled": False}}


class RunnerMainIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_integ_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "hist.json"

    def _enqueue(self, exp_id, cfg, stamp=True):
        spec = self.tmp / "specs" / f"{exp_id}.json"
        spec.parent.mkdir(exist_ok=True)
        spec.write_text(json.dumps(cfg), encoding="utf-8")
        lockmod.exp_lock_enqueue(P, D, {
            "exp_id": exp_id, "out_base": str(self.tmp / "runs"),
            "run_dir": str(self.tmp / "runs" / exp_id),
            "config_path": str(spec)})
        if stamp:   # 模拟调度器：给队首盖"本 runner 进程"的印记
            lockmod.exp_lock_stamp_head(P, D, os.getpid())

    def _main(self):
        with mock.patch("exp_framework.transport.adb.AdbTransport.ensure_available"), \
                mock.patch.object(runner.signal, "signal"), \
                mock.patch("exp_framework.transport.ensure_privilege"), \
                mock.patch("exp_framework.transport.wait_online", return_value=True), \
                mock.patch.object(runner, "_device_online", return_value=True), \
                mock.patch.object(runner, "_device_residual_check",
                                  return_value=[]), \
                mock.patch.object(runner, "sample_cleanup_remote"), \
                mock.patch("exp_framework.utils.android_device.keep_screen_on"):
            return runner.main(["--serial", D, "--claim-key", f"{P}:{D}"])

    def _item(self, exp_id):
        runs = lockmod.exp_lock_get(P, D)["runs"]
        return next(r for r in runs if r["exp_id"] == exp_id)

    def test_invalid_config_exit_2_item_failed_queue_not_blocked(self):
        self._enqueue("bad", _cfg(rounds=0))
        self._enqueue("next", _cfg(), stamp=False)
        self.assertEqual(self._main(), 2)

        bad = self._item("bad")
        self.assertEqual(bad["state"], "failed")
        self.assertEqual(bad["outcome"]["reason_code"], "config_invalid")
        self.assertIn("rounds", bad["outcome"]["reason_detail"])
        self.assertIsNone(bad.get("claimed_at"), "从未 running / 从未认领")
        self.assertFalse((self.tmp / "runs" / "bad" / "run_manifest.json").exists())
        # 队列不被堵住：下一项成为队首
        self.assertEqual(lockmod.exp_lock_peek(P, D)["exp_id"], "next")

    def test_unreadable_spec_exit_2_item_failed(self):
        self._enqueue("gone", _cfg())
        (self.tmp / "specs" / "gone.json").unlink()
        self.assertEqual(self._main(), 2)
        item = self._item("gone")
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["outcome"]["reason_code"], "config_invalid")

    def test_prepare_only_runs_whole_lifecycle_and_releases(self):
        """"只设置/准备、什么都不跑"：完整生命周期走完，manifest finished，锁放为 done。"""
        self._enqueue("ok", _cfg())
        self.assertEqual(self._main(), 0)

        item = self._item("ok")
        self.assertEqual(item["state"], "done")
        self.assertEqual(item["outcome"]["reason_code"], "ok")
        manifest = json.loads(
            (self.tmp / "runs" / "ok" / "run_manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["status"], "finished")
        self.assertEqual(manifest["prepare_only"], True)
        self.assertEqual(manifest["workload_started"], False)
        self.assertEqual(manifest["sampling"], "disabled")
        self.assertEqual(manifest["config"]["exp_ctx"]["serial"], D)

    def test_failure_after_claim_leaves_item_failed_not_running(self):
        self._enqueue("boom", _cfg())
        with mock.patch.object(runner, "create_experiment",
                               side_effect=RuntimeError("cannot create")):
            with self.assertRaises(RuntimeError):
                self._main()
        item = self._item("boom")
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["outcome"]["reason_code"], "crash")
        self.assertIsNone(lockmod.exp_lock_peek(P, D))

    def test_unstamped_head_is_not_rejected_by_a_stray_runner(self):
        """手动误起的 runner（队首没有本进程的印记）：配置再坏也不能替别人拒绝队首。"""
        self._enqueue("bad", _cfg(rounds=0), stamp=False)
        self.assertEqual(self._main(), 2)
        self.assertEqual(self._item("bad")["state"], "queued")


if __name__ == "__main__":
    unittest.main(verbosity=2)
