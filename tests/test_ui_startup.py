"""启动路径：Qt 预检缓存、调度器后台化、首帧后 warmup。

这些都是“冷启动速度”的回归护栏：不是测绝对毫秒，而是测**顺序与次数**——
预检成功不再重复付 385ms；调度器 spawn 的 0.5s 不在首帧前；历史设备/队列首拍不在构造期。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False

from exp_framework.ui import qt_preflight as qp  # noqa: E402


class PreflightCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_preflight_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.saved = {k: os.environ.get(k) for k in
                      ("EXPF_QT_PREFLIGHT_CACHE", "EXPF_QT_PREFLIGHT_TTL_S", "DISPLAY")}
        self.addCleanup(self._restore)
        os.environ["EXPF_QT_PREFLIGHT_CACHE"] = str(self.tmp / "cache.json")
        os.environ.pop("EXPF_QT_PREFLIGHT_TTL_S", None)
        os.environ.setdefault("DISPLAY", ":99")

    def _restore(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    @staticmethod
    def ok_run(*_a, **_k):
        return subprocess.CompletedProcess([], 0, stdout="xcb\n", stderr="")

    @staticmethod
    def bad_run(*_a, **_k):
        return subprocess.CompletedProcess([], 1, stdout="", stderr="could not load xcb")

    def test_a_successful_probe_is_cached_and_the_second_start_skips_the_subprocess(self):
        with mock.patch.object(qp.subprocess, "run", side_effect=self.ok_run) as run:
            qp.preflight("xcb")
            self.assertEqual(run.call_count, 1)
            self.assertTrue(qp.is_cached("xcb"))
            qp.preflight("xcb")
            self.assertEqual(run.call_count, 1, "成功缓存后不应再起 PySide6 预检子进程")
            qp.preflight("xcb", force=True)
            self.assertEqual(run.call_count, 2, "--force-preflight 必须真的重检")

    def test_a_failed_probe_is_not_cached_and_exits_with_the_fix_hint(self):
        with mock.patch.object(qp.subprocess, "run", side_effect=self.bad_run):
            with self.assertRaises(SystemExit) as cm:
                qp.preflight("xcb")
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse(qp.cache_path().exists())
        self.assertFalse(qp.is_cached("xcb"))

    def test_a_corrupt_cache_is_ignored(self):
        qp.cache_path().parent.mkdir(parents=True, exist_ok=True)
        qp.cache_path().write_text("{oops", encoding="utf-8")
        with mock.patch.object(qp.subprocess, "run", side_effect=self.ok_run) as run:
            qp.preflight("xcb")
        self.assertEqual(run.call_count, 1)

    def test_changing_the_display_or_platform_invalidates_the_cache(self):
        with mock.patch.object(qp.subprocess, "run", side_effect=self.ok_run) as run:
            qp.preflight("xcb")
            self.assertEqual(run.call_count, 1)
            os.environ["DISPLAY"] = ":100"
            qp.preflight("xcb")
            self.assertEqual(run.call_count, 2, "换显示环境必须重检")
            qp.preflight("wayland")
            self.assertEqual(run.call_count, 3, "换 Qt 平台必须重检")

    def test_ttl_expiry_or_disabling_forces_a_new_probe(self):
        with mock.patch.object(qp.subprocess, "run", side_effect=self.ok_run) as run:
            qp.preflight("xcb")
            os.environ["EXPF_QT_PREFLIGHT_TTL_S"] = "0"
            qp.preflight("xcb")
        self.assertEqual(run.call_count, 2, "TTL<=0 = 不走缓存")

    def test_the_cache_record_is_json_native_and_has_the_environment_signature(self):
        with mock.patch.object(qp.subprocess, "run", side_effect=self.ok_run):
            qp.preflight("xcb")
        data = json.loads(qp.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["signature"], qp.signature("xcb"))
        self.assertIn("pyside6", data["signature"])
        self.assertIn("display", data["signature"])


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class StartupBehaviorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_window(self):
        """与 test_ui_export._make_window 同样的隔离，但这里要观察 warmup 定时器本体。"""
        from exp_framework.ui.main_window import MainWindow
        p1 = mock.patch("exp_framework.scheduler.ensure_scheduler", return_value=True)
        p1.start()
        self.addCleanup(p1.stop)
        p2 = mock.patch("exp_framework.ui.device_logic.load", return_value=([], []))
        p2.start()
        self.addCleanup(p2.stop)
        p3 = mock.patch.object(MainWindow, "_probe_devices_async", return_value=None)
        p3.start()
        self.addCleanup(p3.stop)
        win = MainWindow()
        self.addCleanup(win.close)
        self.addCleanup(win.deleteLater)
        return win

    def test_scheduler_spawn_runs_in_the_background_and_does_not_hold_the_window(self):
        """构造窗口不能同步等调度器 spawn。

        证明方式是事件，不是墙钟阈值：slow_ensure 阻塞在一个只有测试才会放行的 Event 上，所以窗口构造返回时它一定还没结束——
        如果构造在同步等它，MainWindow() 会一直卡到 release.wait 的上限。以前断言 `elapsed < 0.6`：独占机器时只要约 0.06 秒，
        但并行跑（pytest -n 4）时偶尔被拖到 10 倍以上而误报。绝对耗时阈值放在测量值的正常波动里本来就脆。"""
        import threading
        from exp_framework.ui.main_window import MainWindow
        started = []
        seen_thread = []
        release = threading.Event()
        finished = threading.Event()

        def slow_ensure(*_a, **_k):
            seen_thread.append(threading.current_thread().name)
            started.append(1)
            release.wait(10)                    # 只有测试放行（或 10 秒兜底）才会返回
            finished.set()
            return True

        self.addCleanup(release.set)            # 断言失败时也要放行，别把后台线程留着
        with mock.patch("exp_framework.scheduler.ensure_scheduler", side_effect=slow_ensure), \
                mock.patch("exp_framework.ui.device_logic.load", return_value=([], [])), \
                mock.patch.object(MainWindow, "_probe_devices_async", return_value=None):
            t0 = time.perf_counter()
            win = MainWindow()
            elapsed = time.perf_counter() - t0
            self.addCleanup(win.close)
            self.addCleanup(win.deleteLater)
            end = time.monotonic() + 3
            while not started and time.monotonic() < end:
                self.app.processEvents()
                time.sleep(0.01)
            self.assertTrue(started, "后台线程应已开始 ensure_scheduler")
            self.assertFalse(finished.is_set(), "窗口构造返回时 ensure_scheduler 还没结束；若已结束，说明构造在同步等它")
            self.assertLess(elapsed, 5, "只是防挂死的上界：构造卡在 ensure_scheduler 上会一直等到 release.wait 的 10 秒兜底")
            self.assertNotEqual(seen_thread[0], "MainThread")
            self.assertTrue(win._scheduler_thread.daemon)
            release.set()
            win._scheduler_thread.join(2)
            self.assertTrue(finished.is_set())

    def test_history_and_first_monitor_tick_are_deferred_until_after_construction(self):
        win = self.make_window()
        self.assertFalse(win._warmup_done, "构造期不该读历史设备/刷队列")
        self.assertEqual(win._device_store_stamp, ())
        with mock.patch.object(win, "_monitor_tick") as tick:
            self.app.processEvents()
            tick.assert_called_once()
        self.assertTrue(win._warmup_done)

    def test_warmup_happens_exactly_once_even_if_events_are_pumped_repeatedly(self):
        win = self.make_window()
        with mock.patch.object(win, "_monitor_tick") as tick:
            for _ in range(3):
                self.app.processEvents()
            self.assertEqual(tick.call_count, 1)


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class CliUiPassThroughTest(unittest.TestCase):
    def test_ui_options_after_the_subcommand_are_left_to_the_ui_parser(self):
        from exp_framework.cli import _split_ui_argv
        self.assertEqual(_split_ui_argv(["ui", "--screenshot", "x.png", "--force-preflight"]),
                         ([], ["--screenshot", "x.png", "--force-preflight"]))
        self.assertEqual(_split_ui_argv(["-c", "editor.command=x", "ui", "--reset-layout"]),
                         (["-c", "editor.command=x"], ["--reset-layout"]))
        self.assertIsNone(_split_ui_argv(["enqueue", "cfg", "--serial", "ui"]),
                         "别的子命令里出现字符串 ui 不能误切")

    def test_main_dispatches_ui_with_the_raw_arguments(self):
        from exp_framework import cli
        calls = []
        with mock.patch("exp_framework.ui.main_window.main",
                        side_effect=lambda argv: calls.append(list(argv)) or 0):
            self.assertEqual(cli.main(["ui", "--force-preflight"]), 0)
        self.assertEqual(calls, [["--force-preflight"]])


if __name__ == "__main__":
    unittest.main()
