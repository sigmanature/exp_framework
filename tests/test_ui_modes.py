"""模式舞台：三个模式互斥切换，模板库按模式记忆显隐，跨视图跳转落到正确模式。

回归背景：主窗此前是五个面板同屏、靠 show()/raise() 顶到前面，配置/审计各自只有
三分之一宽度，"切视图"只是把某个挤扁的面板顶出来。这里锁住新的契约：
同一时刻只有一个模式占据舞台，跳转统一走 set_mode()。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication, QToolBar
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False

from exp_framework.ui.main_window import (MODE_AUDIT, MODE_CONFIG, MODE_RUN,
                                          MainWindow)


def _make_window(testcase):
    """构造 MainWindow，并打桩调度器/设备探测（理由见 test_ui_export._make_window）。"""
    from unittest import mock
    p = mock.patch("exp_framework.scheduler.ensure_scheduler", return_value=True)
    p.start()
    testcase.addCleanup(p.stop)
    p2 = mock.patch("exp_framework.ui.device_logic.load", return_value=([], []))
    p2.start()
    testcase.addCleanup(p2.stop)
    p3 = mock.patch.object(MainWindow, "_probe_devices_async", return_value=None)
    p3.start()
    testcase.addCleanup(p3.stop)
    p4 = mock.patch.object(MainWindow, "_ensure_scheduler_async", return_value=None)
    p4.start()
    testcase.addCleanup(p4.stop)
    win = MainWindow()
    win.show()
    QApplication.processEvents()
    testcase.addCleanup(win.close)
    return win


@unittest.skipUnless(HAVE_QT, "PySide6 unavailable")
class ModeStageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_modes_are_exclusive_and_switch_the_stage(self):
        win = _make_window(self)
        self.assertEqual(win.stack.count(), 3)
        self.assertEqual([a.text() for a in win.mode_actions],
                         ["配置", "运行", "审计"])
        for act in win.mode_actions:
            self.assertTrue(act.shortcut().toString(), "模式应带快捷键")

        for mode in (MODE_RUN, MODE_AUDIT, MODE_CONFIG):
            win.set_mode(mode)
            self.assertEqual(win.stack.currentIndex(), mode)
            checked = [i for i, a in enumerate(win.mode_actions)
                       if a.isChecked()]
            self.assertEqual(checked, [mode], "模式必须互斥")

    def test_template_dock_visibility_is_remembered_per_mode(self):
        win = _make_window(self)
        win.set_mode(MODE_CONFIG)
        self.assertFalse(win.dock_templates.isHidden())
        win.set_mode(MODE_RUN)
        self.assertTrue(win.dock_templates.isHidden(),
                        "运行模式不该还占一列模板库")
        win.set_mode(MODE_AUDIT)
        self.assertTrue(win.dock_templates.isHidden())
        win.set_mode(MODE_CONFIG)
        self.assertFalse(win.dock_templates.isHidden(),
                         "回到配置模式应恢复展开")

        # 每个模式各记一份：在运行模式里手动展开，切走再回来仍应展开
        win.set_mode(MODE_RUN)
        win.dock_templates.show()
        win.set_mode(MODE_CONFIG)
        win.set_mode(MODE_RUN)
        self.assertFalse(win.dock_templates.isHidden())

    def test_cross_mode_jumps_land_on_the_right_stage(self):
        win = _make_window(self)
        win._show_preview_tab()
        self.assertEqual(win.current_mode(), MODE_CONFIG)
        self.assertEqual(win.config_tabs.currentIndex(), 1)

        win.set_mode(MODE_AUDIT)
        win._reveal_config_key("config.sample_config.cycle_sample.interval_s")
        self.assertEqual(win.current_mode(), MODE_CONFIG)
        self.assertEqual(win.config_tabs.currentIndex(), 0)

        with tempfile.TemporaryDirectory() as run_dir:
            win._audit_load(run_dir)
            self.assertEqual(win.current_mode(), MODE_AUDIT)

    def test_enqueue_action_stays_visible_when_the_toolbar_narrows(self):
        """入队是主操作，不能被挤进工具栏末尾的“»”溢出菜单。

        回归背景：它原在最右端，窗口窄于约 1240px 就整个消失（Qt 收走工具栏
        末尾的动作），看起来像按钮被删了。放在运行参数之后，先被牺牲的是
        模板文件操作。"""
        win = _make_window(self)
        win.resize(1000, 800)
        QApplication.processEvents()
        toolbar = win.findChild(QToolBar, "toolbar_main")
        btn = toolbar.widgetForAction(win.act_run)
        self.assertIsNotNone(btn)
        self.assertTrue(btn.isVisible(), "窗口 1000px 时入队按钮必须仍可见")
        self.assertEqual(win.act_run.shortcut().toString(), "Ctrl+Return")


if __name__ == "__main__":
    unittest.main()
