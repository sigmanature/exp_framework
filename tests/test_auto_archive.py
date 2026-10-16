"""调度器自动归档：终态项超过每设备 ARCHIVE_KEEP 个就滚动归档到 history。

背景：文档（state-machine.md / protocol.md）早就写了“终态项按设备滚动归档”，但
exp_lock_archive 在 src 里没有任何调用方——历史文件从未被创建，cursor 无限增长
（热路径：调度器每 5 秒整读整写一次）。
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import exp_framework.scheduler as sched  # noqa: E402
import exp_framework.utils.exp_lock as lockmod  # noqa: E402
from exp_framework import cli, queue_control  # noqa: E402

P, D = "pixel", "arch-dev"
KEY = f"{P}:{D}"


def _spec(i):
    return {"exp_id": f"exp-{i:03d}", "out_base": "/o", "run_dir": f"/o/exp-{i:03d}",
            "config_path": f"/specs/exp-{i:03d}.json"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="arch_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "run_cursor_history.json"
        sched.PIDFILE = self.tmp / "sched.pid"
        sched._fail_counts.clear()

    def finish(self, n, state="done"):
        """造 n 个终态项（按序号递增的提交时间）。"""
        for i in range(n):
            lockmod.exp_lock_enqueue(P, D, _spec(i))
            lockmod.exp_lock_stamp_head(P, D, 4242)
            lockmod.exp_lock_claim_head_stamped(P, D, stamp=4242)
            lockmod.exp_lock_release(P, D, f"exp-{i:03d}", state)

    def runs(self):
        return (lockmod.exp_lock_get(P, D) or {}).get("runs", [])

    def tick(self):
        err = io.StringIO()
        with mock.patch.object(sched, "_spawn_runner"), contextlib.redirect_stderr(err):
            return sched.tick()


class AutoArchiveTest(Base):
    def test_tick_archives_when_terminal_items_exceed_keep(self):
        self.finish(sched.ARCHIVE_KEEP + 5)
        acts = self.tick()
        self.assertEqual(len(self.runs()), sched.ARCHIVE_KEEP)
        self.assertTrue(any("archived 5" in a for a in acts.get(KEY, [])), acts)
        hist = lockmod.read_history()["archived"]
        self.assertEqual(len(hist), 5)
        self.assertEqual({h["key"] for h in hist}, {KEY})

    def test_oldest_are_archived_and_newest_kept(self):
        self.finish(sched.ARCHIVE_KEEP + 3)
        self.tick()
        kept = sorted(r["exp_id"] for r in self.runs())
        archived = sorted(h["exp_id"] for h in lockmod.read_history()["archived"])
        self.assertEqual(archived, ["exp-000", "exp-001", "exp-002"])
        self.assertEqual(kept[0], "exp-003")
        self.assertEqual(kept[-1], f"exp-{sched.ARCHIVE_KEEP + 2:03d}")

    def test_nothing_happens_at_or_below_keep(self):
        self.finish(sched.ARCHIVE_KEEP)
        acts = self.tick()
        self.assertEqual(len(self.runs()), sched.ARCHIVE_KEEP)
        self.assertFalse(any("archiv" in a for a in acts.get(KEY, [])))
        self.assertFalse(lockmod.HISTORY_FILE.exists(), "没归档就不该创建历史文件")

    def test_queued_and_running_are_never_archived(self):
        self.finish(sched.ARCHIVE_KEEP + 4)
        lockmod.exp_lock_enqueue(P, D, _spec(900))               # queued
        lockmod.exp_lock_enqueue(P, D, _spec(901))               # queued
        lockmod.exp_lock_stamp_head(P, D, 4242)
        lockmod.exp_lock_claim_head_stamped(P, D, stamp=4242)    # exp-900 → running
        self.tick()
        states = {r["exp_id"]: r["state"] for r in self.runs()}
        self.assertEqual(states["exp-900"], "running")
        self.assertEqual(states["exp-901"], "queued")
        archived_states = {h["state"] for h in lockmod.read_history()["archived"]}
        self.assertTrue(archived_states <= {"done", "failed", "stopped", "cleanup_failed"}, archived_states)

    def test_all_terminal_states_are_archivable(self):
        for st in ("done", "failed", "stopped"):
            with self.subTest(state=st):
                for f in (lockmod.CURSOR_FILE, lockmod.HISTORY_FILE):
                    f.unlink(missing_ok=True)
                self.finish(sched.ARCHIVE_KEEP + 1, state=st)
                self.tick()
                self.assertEqual(len(lockmod.read_history()["archived"]), 1)

    def test_idempotent_second_tick_moves_nothing(self):
        self.finish(sched.ARCHIVE_KEEP + 5)
        self.tick()
        acts = self.tick()
        self.assertFalse(any("archiv" in a for a in acts.get(KEY, [])), acts)
        self.assertEqual(len(lockmod.read_history()["archived"]), 5)

    def test_archives_accumulate_across_ticks(self):
        self.finish(sched.ARCHIVE_KEEP + 2)
        self.tick()
        for i in range(100, 103):
            lockmod.exp_lock_enqueue(P, D, _spec(i))
            lockmod.exp_lock_stamp_head(P, D, 4242)
            lockmod.exp_lock_claim_head_stamped(P, D, stamp=4242)
            lockmod.exp_lock_release(P, D, f"exp-{i:03d}", "done")
        self.tick()
        self.assertEqual(len(lockmod.read_history()["archived"]), 5, "历史是追加，不是覆盖")

    def test_devices_are_archived_independently(self):
        self.finish(sched.ARCHIVE_KEEP + 1)
        for i in range(3):
            lockmod.exp_lock_enqueue(P, "other-dev", {**_spec(500 + i), "exp_id": f"o-{i}"})
            lockmod.exp_lock_stamp_head(P, "other-dev", 4242)
            lockmod.exp_lock_claim_head_stamped(P, "other-dev", stamp=4242)
            lockmod.exp_lock_release(P, "other-dev", f"o-{i}", "done")
        self.tick()
        self.assertEqual(len(lockmod.exp_lock_get(P, "other-dev")["runs"]), 3, "没超量的设备不动")
        self.assertEqual(len(lockmod.read_history()["archived"]), 1)


class ArchiveFailureTest(Base):
    def test_corrupt_history_is_not_overwritten_and_failure_is_visible(self):
        self.finish(sched.ARCHIVE_KEEP + 2)
        lockmod.HISTORY_FILE.write_text("{ corrupt", encoding="utf-8")
        acts = self.tick()
        self.assertEqual(lockmod.HISTORY_FILE.read_text(encoding="utf-8"), "{ corrupt",
                         "损坏的历史不能被静默覆盖成只剩本次条目")
        msgs = [a for a in acts.get(KEY, []) if a.startswith("archive failed")]
        self.assertTrue(msgs and "CursorFormatError" in msgs[0], acts)
        self.assertEqual(len(self.runs()), sched.ARCHIVE_KEEP + 2, "归档失败时 cursor 不能被改动")

    def test_archive_failure_does_not_stop_scheduling(self):
        """归档只是附带职责：它坏了，队首照样要被拉起。"""
        self.finish(sched.ARCHIVE_KEEP + 2)
        lockmod.HISTORY_FILE.write_text("{ corrupt", encoding="utf-8")
        lockmod.exp_lock_enqueue(P, D, _spec(777))
        fake = mock.Mock(pid=4321)
        with mock.patch.object(sched, "_spawn_runner", return_value=fake) as spawn, \
                contextlib.redirect_stderr(io.StringIO()):
            acts = sched.tick()
        spawn.assert_called_once()
        self.assertTrue(any(a.startswith("launched exp-777") for a in acts[KEY]), acts)
        self.assertTrue(any(a.startswith("archive failed") for a in acts[KEY]), acts)

    def test_write_history_refuses_to_clobber_a_corrupt_file(self):
        lockmod.HISTORY_FILE.write_text("not json", encoding="utf-8")
        with self.assertRaises(lockmod.CursorFormatError):
            lockmod._write_history([{"key": KEY, "exp_id": "x"}])
        self.assertEqual(lockmod.HISTORY_FILE.read_text(encoding="utf-8"), "not json")

    def test_read_history_missing_is_empty_but_wrong_shape_is_an_error(self):
        self.assertEqual(lockmod.read_history(), {"archived": []})
        lockmod.HISTORY_FILE.write_text(json.dumps({"archived": "nope"}), encoding="utf-8")
        with self.assertRaises(lockmod.CursorFormatError):
            lockmod.read_history()


class ReadSideTest(Base):
    def _list(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["list", *argv])
        return rc, out.getvalue()

    def test_list_all_mentions_archived_instead_of_silently_hiding_them(self):
        self.finish(sched.ARCHIVE_KEEP + 4)
        self.tick()
        rc, out = self._list("--all", "--serial", D)
        self.assertEqual(rc, 0)
        self.assertIn("另有 4 条更早的终态项已归档", out)
        self.assertIn("expf list --archived", out)

    def test_list_archived_shows_the_history_with_platform_and_device(self):
        self.finish(sched.ARCHIVE_KEEP + 4)
        self.tick()
        rc, out = self._list("--archived")
        self.assertEqual(rc, 0)
        for i in range(4):
            self.assertIn(f"exp-{i:03d}", out)
        self.assertIn(P, out)
        self.assertIn(D, out)
        self.assertNotIn(f"exp-{sched.ARCHIVE_KEEP + 3:03d}", out, "仍在 cursor 里的不属于历史")

    def test_list_archived_json_is_structured(self):
        self.finish(sched.ARCHIVE_KEEP + 2)
        self.tick()
        rc, out = self._list("--archived", "--json")
        rows = json.loads(out)
        self.assertEqual([r["exp_id"] for r in rows], ["exp-000", "exp-001"])
        self.assertTrue(all(r["platform"] == P and r["device"] == D and "key" not in r for r in rows))

    def test_list_archived_filters_by_serial(self):
        self.finish(sched.ARCHIVE_KEEP + 2)
        self.tick()
        self.assertEqual(json.loads(self._list("--archived", "--json", "--serial", "nope")[1]), [])

    def test_list_archived_when_nothing_archived_yet(self):
        rc, out = self._list("--archived")
        self.assertEqual(rc, 0)
        self.assertIn("(空)", out)

    def test_cancel_of_an_archived_item_says_so_instead_of_not_found(self):
        self.finish(sched.ARCHIVE_KEEP + 2)
        self.tick()
        self.assertIn("already-finished-and-archived", queue_control.cancel("exp-000"))
        self.assertEqual(queue_control.cancel("never-existed"), "error:not-found")
        self.assertIn("already-finished-and-archived", queue_control.start_now("exp-001"))

    def test_cancel_with_unreadable_history_reports_that_not_just_not_found(self):
        lockmod.HISTORY_FILE.write_text("{ bad", encoding="utf-8")
        res = queue_control.cancel("ghost")
        self.assertTrue(res.startswith("error:not-found"))
        self.assertIn("归档历史读取失败", res)


if __name__ == "__main__":
    unittest.main()
