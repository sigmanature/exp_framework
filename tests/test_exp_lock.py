"""exp_lock v2 单测：runs[] 状态机 / 严格 FIFO / 原子性 / 迁移 / v1 垫片。

隔离测试环境：CURSOR_FILE 指向临时目录，测试后清理（沿用旧约定：
直接 patch 模块级文件路径常量）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.utils.exp_lock as lockmod

DOMAIN, DEVICE = "pixel", "test-device-001"


def _spec(exp_id: str, out_base: str = "/out", run_dir: str = "",
          config_path: str = "") -> dict:
    return {"exp_id": exp_id,
            "out_base": out_base,
            "run_dir": run_dir or f"{out_base}/{exp_id}",
            "config_path": config_path or f"/specs/{exp_id}.json",
            "session_id": "s", "agent_tool": "test"}


def _claim(domain, device, exp_id, stamp=4242):
    """盖印 + 认领（新印记语义的测试帮手）。"""
    r = lockmod.exp_lock_stamp_head(domain, device, stamp)
    assert r == "ok", r
    status, item = lockmod.exp_lock_claim_head_stamped(domain, device, stamp)
    assert status == "running", status
    return item


class ExpLockV2TestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="exp_lock_v2_test_")
        lockmod.CURSOR_FILE = Path(self._tmp) / "run_cursor.json"
        lockmod.LOCK_FILE = Path(self._tmp) / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = Path(self._tmp) / "run_cursor_history.json"

    def tearDown(self):
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ---------- enqueue / FIFO ----------

    def test_enqueue_three_fifo(self):
        for i, eid in enumerate(("exp-a", "exp-b", "exp-c")):
            r = lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec(eid))
            self.assertEqual(r, f"queued:{i + 1}")
        entry = lockmod.exp_lock_get(DOMAIN, DEVICE)
        queued = [r["exp_id"] for r in entry["runs"]
                  if r["state"] == "queued"]
        self.assertEqual(queued, ["exp-a", "exp-b", "exp-c"])
        self.assertEqual(lockmod.exp_lock_peek(DOMAIN, DEVICE)["exp_id"],
                         "exp-a")

    def test_enqueue_duplicate_rejected(self):
        self.assertTrue(lockmod.exp_lock_enqueue(
            DOMAIN, DEVICE, _spec("exp-a")).startswith("queued:"))
        self.assertEqual(lockmod.exp_lock_enqueue(
            DOMAIN, DEVICE, _spec("exp-a")), "rejected:duplicate-exp-id")

    def test_claim_only_head(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-b"))
        # exp-b 不是队首：盖印被拒/认领 stamp 不匹配
        self.assertEqual(lockmod.exp_lock_stamp_head(
            DOMAIN, DEVICE, 9999), "ok")  # 印盖在队首 exp-a 上
        status, item = lockmod.exp_lock_claim_head_stamped(
            DOMAIN, DEVICE, 9999)
        self.assertEqual(status, "running")
        self.assertEqual(item["exp_id"], "exp-a")
        # 再认领 same stamp → 无队首可认
        status, _ = lockmod.exp_lock_claim_head_stamped(DOMAIN, DEVICE, 9999)
        self.assertTrue(status.startswith("rejected"), status)
        entry = lockmod.exp_lock_get(DOMAIN, DEVICE)
        states = {r["exp_id"]: r["state"] for r in entry["runs"]}
        self.assertEqual(states, {"exp-a": "running", "exp-b": "queued"})

    def test_claim_stamp_mismatch(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        self.assertEqual(lockmod.exp_lock_stamp_head(
            DOMAIN, DEVICE, 1111), "ok")
        # runner 用不同 stamp 认领 → 拒绝（项被撤/错位场景）
        status, item = lockmod.exp_lock_claim_head_stamped(DOMAIN, DEVICE,
                                                           2222)
        self.assertTrue(status.startswith("rejected"), status)
        self.assertIsNone(item)
        # 正确 stamp 仍可认领（印未动）
        status, item = lockmod.exp_lock_claim_head_stamped(DOMAIN, DEVICE,
                                                           1111)
        self.assertEqual(status, "running")

    def test_claim_no_queued(self):
        status, item = lockmod.exp_lock_claim_head_stamped(DOMAIN, DEVICE,
                                                           4242)
        self.assertEqual(status, "rejected:no-queued")

    def test_claim_writes_pid_and_clears_launch(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        item = _claim(DOMAIN, DEVICE, "exp-a")
        self.assertEqual(item["exp_id"], "exp-a")
        item = [x for x in lockmod.exp_lock_get(
            DOMAIN, DEVICE)["runs"] if x["exp_id"] == "exp-a"][0]
        self.assertIsNotNone(item["pid"])
        self.assertIsNone(item["launch_pid"])
        self.assertIsNotNone(item["claimed_at"])
        self.assertIsNotNone(item["heartbeat_ts"])

    # ---------- running 期 / 终态 ----------

    def test_progress_and_heartbeat(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        _claim(DOMAIN, DEVICE, "exp-a")
        self.assertEqual(lockmod.exp_lock_heartbeat(
            DOMAIN, DEVICE, "exp-a"), "ok")
        self.assertEqual(lockmod.exp_lock_progress(
            DOMAIN, DEVICE, "exp-a", "cycle=3/15"), "ok")
        item = [x for x in lockmod.exp_lock_get(
            DOMAIN, DEVICE)["runs"] if x["exp_id"] == "exp-a"][0]
        self.assertEqual(item["progress_detail"], "cycle=3/15")

    def test_release_with_outcome(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        _claim(DOMAIN, DEVICE, "exp-a")
        outcome = {"reason_code": "progress_timeout",
                   "reason_detail": "stalled 900s at cycle=5/15; see "
                                    "round_3/evidence/hang_snapshot.log",
                   "run_dir": "/out/exp-a"}
        self.assertEqual(lockmod.exp_lock_release(
            DOMAIN, DEVICE, "exp-a", "failed",
            outcome=outcome), "ok:failed")
        item = [x for x in lockmod.exp_lock_get(
            DOMAIN, DEVICE)["runs"] if x["exp_id"] == "exp-a"][0]
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["outcome"]["reason_code"], "progress_timeout")
        self.assertIsNotNone(item["finished_at"])
        self.assertIsNone(item["pid"])

    def test_release_wrong_expid_noop(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        self.assertEqual(lockmod.exp_lock_release(
            DOMAIN, DEVICE, "exp-b", "done", "x"), "warn:no-entry")

    def test_cancel_queued(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-a"))
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("exp-b"))
        self.assertEqual(lockmod.exp_lock_cancel(
            DOMAIN, DEVICE, "exp-a"), "ok:cancelled")
        self.assertEqual(lockmod.exp_lock_peek(DOMAIN, DEVICE)["exp_id"],
                         "exp-b")
        item = [x for x in lockmod.exp_lock_get(
            DOMAIN, DEVICE)["runs"] if x["exp_id"] == "exp-a"][0]
        self.assertEqual(item["state"], "stopped")
        self.assertEqual(item["outcome"]["reason_code"], "user_stop")

    def test_archive_keeps_latest(self):
        # 6 个终态项 + keep=3 → 前 3 个进 history
        for i in range(6):
            lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec(f"exp-{i}"))
            _claim(DOMAIN, DEVICE, f"exp-{i}")
            lockmod.exp_lock_release(DOMAIN, DEVICE, f"exp-{i}", "done")
        r = lockmod.exp_lock_archive(DOMAIN, DEVICE, keep=3)
        self.assertTrue(r.startswith("ok:moved=3"), r)
        entry = lockmod.exp_lock_get(DOMAIN, DEVICE)
        self.assertEqual(len(entry["runs"]), 3)
        hist = json.loads(lockmod.HISTORY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(len(hist["archived"]), 3)

    # ---------- 并发：唯一 running ----------

    def test_concurrent_enqueue_single_running_after_claims(self):
        """并发入队 10 个 + 只能一个 running 的先决由 claim 保证：
        串行 claim 队首即可。这里验证并发 enqueue 不丢项、无重复。"""
        results: dict = {}
        rl = threading.Lock()

        def worker(i: int):
            r = lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec(f"exp-{i}"))
            with rl:
                results[f"exp-{i}"] = r

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 10)
        ids = [x["exp_id"] for x in lockmod.exp_lock_get(
            DOMAIN, DEVICE)["runs"]]
        self.assertEqual(len(ids), len(set(ids)))
        # 逐个盖印+认领队首 → 全部 running/done（印记语义）
        stamp = 5000
        entry = lockmod.exp_lock_get(DOMAIN, DEVICE)
        queued = [x["exp_id"] for x in entry["runs"]
                  if x["state"] == "queued"]
        while queued:
            stamp += 1
            self.assertEqual(lockmod.exp_lock_stamp_head(
                DOMAIN, DEVICE, stamp), "ok")
            status, item = lockmod.exp_lock_claim_head_stamped(
                DOMAIN, DEVICE, stamp)
            self.assertEqual(status, "running")
            self.assertEqual(item["exp_id"], queued[0])
            lockmod.exp_lock_release(DOMAIN, DEVICE, queued[0], "done")
            queued = queued[1:]

    def test_v1_writer_merging_into_v2_file(self):
        """旧进程在 v2 文件上混写 v1 顶层字段 → 读取时合并回 runs 项。"""
        # 构造带 runs 的 v2 文件 + 顶层残留 v1 字段（模拟旧进程写入）
        d = {"version": 2, "entries": {
            f"{DOMAIN}:{DEVICE}": {
                "domain": DOMAIN, "device": DEVICE,
                "runs": [{
                    "exp_id": "old-exp", "state": "queued",
                    "out_base": "", "run_dir": "/run/old",
                    "config_path": None, "session_id": "",
                    "agent_tool": "", "tmux_session": "",
                    "pid": None, "claimed_at": None, "heartbeat_ts": None,
                    "progress_ts": None, "progress_detail": "",
                    "launch_pid": None, "launch_ts": None,
                    "submitted_at": "2026-01-01T00:00:00+00:00",
                    "finished_at": None, "outcome": None}]}}}
        lockmod.CURSOR_FILE.write_text(json.dumps(d) + "\n",
                                       encoding="utf-8")
        # 模拟旧进程写入：直接改文件顶层字段为 v1 形状（不经 API）
        raw = json.loads(lockmod.CURSOR_FILE.read_text(encoding="utf-8"))
        e = raw["entries"][f"{DOMAIN}:{DEVICE}"]
        e["exp_id"] = "old-exp"
        e["state"] = "running"
        e["pid"] = 777
        e["heartbeat_ts"] = "2026-02-02T00:00:00+00:00"
        lockmod.CURSOR_FILE.write_text(json.dumps(raw) + "\n",
                                       encoding="utf-8")
        entry = lockmod.exp_lock_get(DOMAIN, DEVICE)
        r = entry["runs"][0]
        self.assertEqual(r["state"], "running")
        self.assertEqual(r["pid"], 777)
        self.assertEqual(r["heartbeat_ts"], "2026-02-02T00:00:00+00:00")

    # ---------- v1 迁移 ----------

    def test_migrate_v1_file_to_v2(self):
        v1 = {"entries": {
            f"{DOMAIN}:{DEVICE}": {
                "domain": DOMAIN, "device": DEVICE, "state": "running",
                "exp_id": "old-exp", "run_dir": "/run/old",
                "tmux_session": "sess-1", "session_id": "s",
                "agent_tool": "bash", "pid": 123,
                "heartbeat_ts": "2026-01-01T00:00:00+00:00",
                "claimed_at": "2026-01-01T00:00:00+00:00",
                "queue": [{"exp_id": "old-q", "run_dir": "/run/q",
                           "enqueued_at": "2026-01-01T00:01:00+00:00"}]}}}
        lockmod.CURSOR_FILE.write_text(
            json.dumps(v1, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
        d = lockmod.migrate_v1_to_v2()
        entry = d["entries"][f"{DOMAIN}:{DEVICE}"]
        runs = entry["runs"]
        self.assertEqual(runs[0]["exp_id"], "old-exp")
        self.assertEqual(runs[0]["state"], "running")
        self.assertEqual(runs[0]["tmux_session"], "sess-1")
        self.assertEqual(runs[0]["pid"], 123)
        self.assertEqual(runs[1]["exp_id"], "old-q")
        self.assertEqual(runs[1]["state"], "queued")
        # 读侧也归一化
        entry2 = lockmod.exp_lock_get(DOMAIN, DEVICE)
        self.assertEqual(entry2["runs"][0]["exp_id"], "old-exp")

    # ---------- v1 垫片（旧 runner 过渡期） ----------


if __name__ == "__main__":
    unittest.main(verbosity=2)