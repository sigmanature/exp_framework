"""Scheduler 单测：tick 决策（spawn/device_lost/sched_failed/占位防重）。

隔离：EXP_CURSOR_FILE/EXP_SCHED_PIDFILE 指向临时目录；tick() 的 spawn
用 mock 替换（不真起进程）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

os.environ["EXP_CURSOR_FILE"] = "/tmp/expf_sched_test_cursor.json"
os.environ["EXP_SCHED_PIDFILE"] = "/tmp/expf_sched_test.pid"

import exp_framework.utils.exp_lock as lockmod
import exp_framework.scheduler as sched

DOMAIN, DEVICE = "pixel", "sched-dev"


def _spec(exp_id: str):
    return {"exp_id": exp_id, "out_base": "/out",
            "run_dir": f"/out/{exp_id}",
            "config_path": f"/specs/{exp_id}.json"}


class SchedTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="expf_sched_")
        lockmod.CURSOR_FILE = Path(self._tmp) / "run_cursor.json"
        lockmod.LOCK_FILE = lockmod.CURSOR_FILE.with_name("run_cursor.json.lock")
        sched.PIDFILE = Path(self._tmp) / "sched.pid"
        # 设备掉线后的冷却记在调度器模块的进程级字典里，key 就是本文件所有测试共用的 "pixel:sched-dev"：
        # 前一个触发“自愈”的测试写进去的冷却，会让后一个测试被 wait_device(cooldown) 挡住（顺序相关的偶发失败）。
        sched._cooldown.clear()

    def tearDown(self):
        import shutil
        sched._cooldown.clear()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_launch_head_when_idle(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-b"))
        fake = mock.Mock()
        fake.pid = 4242
        with mock.patch.object(sched, "_spawn_runner",
                               return_value=fake) as spawn:
            acts = sched.tick()
        launched = [a for a in acts.get(f"{DOMAIN}:{DEVICE}", [])
                    if a.startswith("launched exp-a")]
        self.assertEqual(len(launched), 1, acts)
        spawn.assert_called_once()
        # 占位已写：同一拍再 tick 不重复 spawn
        with mock.patch.object(sched, "_spawn_runner",
                               return_value=fake) as spawn2:
            sched.tick()
        self.assertEqual(spawn2.call_count, 0)

    def test_no_spawn_when_running(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        lockmod.exp_lock_stamp_head(DOMAIN, DEVICE, 12345)
        lockmod.exp_lock_claim_head_stamped(DOMAIN, DEVICE, 12345)
        with mock.patch.object(sched, "_spawn_runner") as sp:
            sched.tick()
        sp.assert_not_called()

    def test_device_lost_self_heal(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        lockmod.exp_lock_stamp_head(DOMAIN, DEVICE, 99999999)
        status, item = lockmod.exp_lock_claim_head_stamped(DOMAIN, DEVICE,
                                                           99999999)
        self.assertEqual(status, "running")
        # 认领后进程死亡（模拟）：pid 置为不存在的 pid + 心跳陈旧
        lockmod._write_cursor  # noqa
        d = lockmod._read_cursor()
        for r in d["entries"][f"{DOMAIN}:{DEVICE}"]["runs"]:
            if r["exp_id"] == "exp-a":
                r["pid"] = 99999999
                r["heartbeat_ts"] = "2020-01-01T00:00:00+00:00"
        lockmod._write_cursor(d)
        with mock.patch.object(sched, "_spawn_runner") as sp:
            sched.tick()
        item = lockmod.exp_lock_get(DOMAIN, DEVICE)["runs"][0]
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["outcome"]["reason_code"], "device_lost")
        sp.assert_not_called()

    def test_sched_failed_after_retries(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        sched._fail_counts["exp-a"] = sched.RETRY_MAX - 1
        with mock.patch.object(sched, "_spawn_runner",
                               side_effect=OSError("boom")):
            sched.tick()
        item = lockmod.exp_lock_get(DOMAIN, DEVICE)["runs"][0]
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["outcome"]["reason_code"], "sched_failed")

    def test_parallel_across_keys(self):
        """异 (domain,device) 无串行依赖：一拍内两个 key 各 spawn 队首。"""
        lockmod.exp_lock_enqueue("pixel", "dev-a", _spec("exp-aa"))
        lockmod.exp_lock_enqueue("pixel", "dev-b", _spec("exp-bb"))
        fake = mock.Mock()
        fake.pid = 4242
        with mock.patch.object(sched, "_spawn_runner",
                               return_value=fake) as spawn:
            acts = sched.tick()
        self.assertEqual(spawn.call_count, 2)
        a = [x for x in acts.get("pixel:dev-a", [])
             if x.startswith("launched exp-aa")]
        b = [x for x in acts.get("pixel:dev-b", [])
             if x.startswith("launched exp-bb")]
        self.assertEqual(len(a), 1, acts)
        self.assertEqual(len(b), 1, acts)

    def test_singleton_lock(self):
        self.assertTrue(sched._acquire_singleton())
        self.assertFalse(sched._acquire_singleton())
        sched.PIDFILE.unlink(missing_ok=True)



class ProcessHygieneTest(unittest.TestCase):
    def test_zombie_is_dead_and_reaped(self):
        import subprocess
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        # 等它退出但不 wait → 僵尸
        for _ in range(100):
            try:
                if Path(f"/proc/{p.pid}/stat").read_text().split(") ")[1][0] == "Z":
                    break
            except OSError:
                break
            time.sleep(0.05)
        self.assertFalse(sched._pid_alive(p.pid))       # 僵尸视为已死
        self.assertIn(p.pid, sched._reap_children())    # 被回收
        self.assertFalse(Path(f"/proc/{p.pid}").exists())
        p.returncode = 0                                # 防 Popen.__del__ 告警

    def test_live_process_alive(self):
        self.assertTrue(sched._pid_alive(os.getpid()))
        self.assertFalse(sched._pid_alive(None))

    def test_src_hash_content_based(self):
        from exp_framework.utils.code_version import src_hash
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.py"
            f.write_text("x = 1\n")
            h1 = src_hash(Path(d))
            os.utime(f, (1, 1))                          # 只改 mtime 不算变更
            self.assertEqual(src_hash(Path(d)), h1)
            f.write_text("x = 2\n")
            self.assertNotEqual(src_hash(Path(d)), h1)

    def test_ensure_noop_when_running(self):
        with tempfile.TemporaryDirectory() as d:
            sched.PIDFILE = Path(d) / "sched.pid"
            sched.PIDFILE.write_text(str(os.getpid()))
            with mock.patch.object(sched, "_spawn_scheduler_daemon") as sp:
                self.assertTrue(sched.ensure_scheduler())
                sp.assert_not_called()

if __name__ == "__main__":
    unittest.main(verbosity=2)