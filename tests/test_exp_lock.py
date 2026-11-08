"""exp_lock v2 单测：runs[] 状态机 / 严格 FIFO / 原子性 / 旧形态显式报错。

隔离测试环境：CURSOR_FILE 指向临时目录，测试后清理（沿用旧约定：
直接 patch 模块级文件路径常量）。
"""
from __future__ import annotations

import json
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


    # ---------- move：任意位置调整 ----------

    def _queued(self):
        return [r["exp_id"] for r in lockmod.exp_lock_get(DOMAIN, DEVICE)["runs"]
                if r["state"] == "queued"]

    def test_move_default_head_jumps_delayed_head(self):
        for eid in ("old-a", "old-b", "old-c"):
            lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec(eid))
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("new"))
        self.assertEqual(self._queued(), ["old-a", "old-b", "old-c", "new"])
        r = lockmod.exp_lock_move(DOMAIN, DEVICE, "new")
        self.assertTrue(r.startswith("ok:moved-to-head"), r)
        self.assertEqual(self._queued(), ["new", "old-a", "old-b", "old-c"])
        # 队首就是它，claim 拿到的也是它
        self.assertEqual(lockmod.exp_lock_peek(DOMAIN, DEVICE)["exp_id"], "new")

    def test_move_before_after_index_tail(self):
        for eid in ("a", "b", "c", "d"):
            lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec(eid))
        self.assertTrue(lockmod.exp_lock_move(
            DOMAIN, DEVICE, "d", position="before", anchor="b").startswith("ok"))
        self.assertEqual(self._queued(), ["a", "d", "b", "c"])
        self.assertTrue(lockmod.exp_lock_move(
            DOMAIN, DEVICE, "a", position="after", anchor="c").startswith("ok"))
        self.assertEqual(self._queued(), ["d", "b", "c", "a"])
        self.assertTrue(lockmod.exp_lock_move(
            DOMAIN, DEVICE, "a", position="index", index=1).startswith("ok"))
        self.assertEqual(self._queued(), ["d", "a", "b", "c"])
        self.assertTrue(lockmod.exp_lock_move(
            DOMAIN, DEVICE, "d", position="tail").startswith("ok"))
        self.assertEqual(self._queued(), ["a", "b", "c", "d"])

    def test_move_keeps_display_order_matching_queue(self):
        for eid in ("a", "b", "c"):
            lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec(eid))
        lockmod.exp_lock_move(DOMAIN, DEVICE, "c")
        runs = [r for r in lockmod.exp_lock_get(DOMAIN, DEVICE)["runs"]
                if r["state"] == "queued"]
        stamps = [r["submitted_at"] for r in runs]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual([r["exp_id"] for r in runs], ["c", "a", "b"])

    def test_move_rejects_running_and_bad_anchor(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("run"))
        _claim(DOMAIN, DEVICE, "run")
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec("q"))
        r = lockmod.exp_lock_move(DOMAIN, DEVICE, "run")
        self.assertTrue(r.startswith("rejected:state(running)"), r)
        r = lockmod.exp_lock_move(DOMAIN, DEVICE, "q", position="before",
                                  anchor="nope")
        self.assertTrue(r.startswith("rejected:anchor-not-queued"), r)
        r = lockmod.exp_lock_move(DOMAIN, DEVICE, "q", position="index", index=9)
        self.assertTrue(r.startswith("rejected:index-out-of-range"), r)
        r = lockmod.exp_lock_move(DOMAIN, DEVICE, "no-such-exp")
        self.assertEqual(r, "warn:no-entry")


    def test_requeue_head_and_retry_limit(self):
        for eid in ("a", "b", "c"):
            lockmod.exp_lock_enqueue(DOMAIN, DEVICE, _spec(eid))
        _claim(DOMAIN, DEVICE, "a")
        self.assertEqual(lockmod.exp_lock_requeue(DOMAIN, DEVICE, "a"), "ok:requeued(retry=1/3)")
        entry = lockmod.exp_lock_get(DOMAIN, DEVICE)
        self.assertEqual([x["exp_id"] for x in entry["runs"] if x["state"] == "queued"],
                         ["a", "b", "c"])
        for k in (2, 3):
            _claim(DOMAIN, DEVICE, "a")
            self.assertEqual(lockmod.exp_lock_requeue(DOMAIN, DEVICE, "a"),
                             f"ok:requeued(retry={k}/3)")
        _claim(DOMAIN, DEVICE, "a")
        self.assertEqual(lockmod.exp_lock_requeue(DOMAIN, DEVICE, "a"),
                         "rejected:retry-limit(3/3)")
        self.assertEqual(lockmod.exp_lock_get(DOMAIN, DEVICE)["runs"][0]["exp_id"], "a")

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

    # ---------- 旧形态：不兼容，显式报错 ----------

    def _write_raw(self, obj):
        lockmod.CURSOR_FILE.write_text(json.dumps(obj) + "\n", encoding="utf-8")

    def test_v1_top_level_fields_are_rejected_not_merged(self):
        """旧进程混写 v1 顶层字段：以前静默合并进 runs，现在显式报错（有旧进程在写旧格式是要人知道的事）。"""
        self._write_raw({"version": 2, "entries": {f"{DOMAIN}:{DEVICE}": {
            "platform": DOMAIN, "device": DEVICE, "runs": [],
            "exp_id": "old-exp", "state": "running", "pid": 777}}})
        with self.assertRaisesRegex(lockmod.CursorFormatError, "旧形态.*exp_id.*pid.*state"):
            lockmod.exp_lock_get(DOMAIN, DEVICE)

    def test_v1_file_without_runs_is_rejected(self):
        self._write_raw({"entries": {f"{DOMAIN}:{DEVICE}": {
            "platform": DOMAIN, "device": DEVICE, "state": "running", "exp_id": "old",
            "queue": [{"exp_id": "q"}]}}})
        with self.assertRaisesRegex(lockmod.CursorFormatError, "version"):
            lockmod.exp_lock_get(DOMAIN, DEVICE)

    def test_old_field_name_domain_is_rejected(self):
        self._write_raw({"version": 2, "entries": {f"{DOMAIN}:{DEVICE}": {
            "domain": DOMAIN, "device": DEVICE, "runs": []}}})
        with self.assertRaisesRegex(lockmod.CursorFormatError, "domain"):
            lockmod.exp_lock_get(DOMAIN, DEVICE)

    def test_legacy_queue_key_is_rejected_even_when_empty(self):
        self._write_raw({"version": 2, "entries": {f"{DOMAIN}:{DEVICE}": {
            "platform": DOMAIN, "device": DEVICE, "runs": [], "queue": []}}})
        with self.assertRaisesRegex(lockmod.CursorFormatError, "queue"):
            lockmod.exp_lock_get(DOMAIN, DEVICE)

    def test_unreadable_json_is_an_error_not_an_empty_queue(self):
        """损坏的 cursor 以前被当成空队列，下一次写入会把整个队列历史覆盖成空。"""
        lockmod.CURSOR_FILE.write_text("{ not json", encoding="utf-8")
        with self.assertRaisesRegex(lockmod.CursorFormatError, "无法读取或不是合法 JSON"):
            lockmod.exp_lock_get(DOMAIN, DEVICE)
        with self.assertRaises(lockmod.CursorFormatError):
            lockmod.exp_lock_enqueue(DOMAIN, DEVICE, {"exp_id": "x", "out_base": "/o",
                                                       "run_dir": "/o/x", "config_path": "/c"})
        self.assertEqual(lockmod.CURSOR_FILE.read_text(encoding="utf-8"), "{ not json",
                         "报错时不能动文件")

    def test_missing_file_is_still_a_valid_empty_queue(self):
        if lockmod.CURSOR_FILE.exists():
            lockmod.CURSOR_FILE.unlink()
        self.assertIsNone(lockmod.exp_lock_get(DOMAIN, DEVICE))

    def test_valid_v2_file_round_trips(self):
        lockmod.exp_lock_enqueue(DOMAIN, DEVICE, {"exp_id": "ok1", "out_base": "/o",
                                                  "run_dir": "/o/ok1", "config_path": "/c"})
        entry = lockmod.exp_lock_get(DOMAIN, DEVICE)
        self.assertEqual([r["exp_id"] for r in entry["runs"]], ["ok1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)