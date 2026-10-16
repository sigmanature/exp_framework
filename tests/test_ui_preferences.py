"""expf UI 的首选项对话框与"用编辑器打开"：读写的是共享偏好文件（与 CLI、log_view 同一份）。"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False

from exp_framework.utils import preferences as P  # noqa: E402

ENV_KEYS = ("EXPF_PREFERENCES", "EXPF_EDITOR", "EXPF_EDITOR_DIR", "VISUAL", "EDITOR", "XDG_CACHE_HOME")


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class PreferencesDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_uipref_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["EXPF_PREFERENCES"] = str(self.tmp / "preferences.json")
        os.environ["XDG_CACHE_HOME"] = str(self.tmp / "cache")
        P.set_cli_overrides(None)
        self.addCleanup(self._restore)
        self.settings = QSettings(str(self.tmp / "ui.ini"), QSettings.IniFormat)
        self.addCleanup(self._release_qt)

    def _release_qt(self):
        """Qt 对象要在解释器退出前确定性地销毁，否则退出时的析构顺序会让进程以总线错误结束。"""
        from PySide6.QtCore import QEvent
        for dlg in getattr(self, "_dialogs", []):
            dlg.setParent(None)
            dlg.deleteLater()
        self.settings.sync()
        self.settings.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def _restore(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def dialog(self):
        from exp_framework.ui.main_window import SettingsDialog
        dlg = SettingsDialog(None, self.settings)
        self._dialogs = getattr(self, "_dialogs", []) + [dlg]
        self.addCleanup(dlg.close)
        return dlg

    def fake_editor(self, body="exit 0"):
        script = self.tmp / "fake_editor"
        script.write_text(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a" >> "{self.tmp}/args"; done\n{body}\n')
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    @property
    def pref_file(self):
        return self.tmp / "preferences.json"

    def test_shows_what_is_set_and_where_the_effective_command_comes_from(self):
        P.set_user("editor.command", "mine {file}")
        dlg = self.dialog()
        self.assertEqual(dlg.editor_edit.text(), "mine {file}")
        self.assertIn("保存后实际使用: mine {file}", dlg.editor_effective.text())
        self.assertIn("用户文件", dlg.editor_effective.text())
        self.assertEqual(dlg.dir_edit.text(), "")
        self.assertIn("保存后实际使用: mine", dlg.dir_effective.text())
        self.assertIn("由打开文件的命令推出", dlg.dir_effective.text())

    def test_empty_shows_the_fallback_chain_result(self):
        os.environ["EDITOR"] = "my-ed"
        dlg = self.dialog()
        self.assertIn("保存后实际使用: my-ed", dlg.editor_effective.text())
        self.assertIn("$EDITOR", dlg.editor_effective.text())

    def test_typing_a_bad_template_shows_the_reason_immediately(self):
        dlg = self.dialog()
        dlg.editor_edit.setText("code {nope}")
        self.assertIn("✗ 未知占位符 {nope}", dlg.editor_effective.text())
        dlg.editor_edit.setText("code {file}")
        self.assertNotIn("✗", dlg.editor_effective.text())

    def test_preview_warns_when_an_env_var_would_override_what_you_type(self):
        os.environ["EXPF_EDITOR"] = "from-env"
        dlg = self.dialog()
        dlg.editor_edit.setText("typed {file}")
        self.assertIn("会被 环境变量 EXPF_EDITOR 覆盖", dlg.editor_effective.text())

    def test_accept_writes_the_shared_file_and_empty_unsets(self):
        P.set_user("editor.dir_command", "old-dir {dir}")
        dlg = self.dialog()
        dlg.editor_edit.setText("code --goto {file}:{line}")
        dlg.dir_edit.setText("")
        dlg.accept()
        self.assertEqual(json.loads(self.pref_file.read_text()), {"editor.command": "code --goto {file}:{line}"})
        self.assertEqual(self.settings.value("template_dir"), dlg.tpl_edit.text().strip(), "私有设置仍存 QSettings")
        self.assertNotIn("editor_cmd", self.settings.allKeys(), "编辑器命令不再存 QSettings")

    def test_accept_with_a_bad_template_neither_closes_nor_writes(self):
        dlg = self.dialog()
        dlg.editor_edit.setText("code {nope}")
        with mock.patch.object(QMessageBox, "critical") as crit:
            dlg.accept()
        crit.assert_called_once()
        self.assertIn("未知占位符", crit.call_args[0][2])
        self.assertFalse(self.pref_file.exists())
        self.assertNotEqual(dlg.result(), QDialog.Accepted)

    def test_test_open_uses_the_unsaved_text_and_reports_the_command(self):
        ed = self.fake_editor()
        dlg = self.dialog()
        dlg.editor_edit.setText(f"{ed} --goto {{file}}:{{line}}")
        dlg.editor_test_btn.click()
        self.assertIn("OK", dlg.editor_status.text())
        self.assertIn("命令:", dlg.editor_status.text())
        args = (self.tmp / "args").read_text().splitlines()
        self.assertEqual(args[0], "--goto")
        self.assertEqual(args[1], f"{self.tmp / 'cache' / 'expf' / 'open_test' / 'expf_open_test.txt'}:3")
        self.assertFalse(self.pref_file.exists(), "测试打开不会保存")

    def test_test_open_shows_failure_with_stderr(self):
        ed = self.fake_editor('echo "no such flag" >&2\nexit 4')
        dlg = self.dialog()
        dlg.editor_edit.setText(f"{ed} {{file}}")
        dlg.editor_test_btn.click()
        self.assertIn("失败", dlg.editor_status.text())
        self.assertIn("返回码 4", dlg.editor_status.text())
        self.assertIn("no such flag", dlg.editor_status.text())

    def test_test_open_directory_uses_the_dir_command(self):
        ed = self.fake_editor()
        dlg = self.dialog()
        dlg.editor_edit.setText(f"{ed} --file {{file}}")
        dlg.dir_edit.setText(f"{ed} --dir {{dir}}")
        dlg.dir_test_btn.click()
        self.assertEqual((self.tmp / "args").read_text().splitlines()[0], "--dir")
        self.assertIn("OK", dlg.dir_status.text())

    def test_broken_preferences_file_is_shown_not_hidden(self):
        self.pref_file.write_text("{oops")
        dlg = self.dialog()
        labels = [w.text() for w in dlg.findChildren(type(dlg.editor_status))]
        self.assertTrue(any("读不出来" in t for t in labels), labels)


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class OpenEditorPathTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_uiopen_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["EXPF_PREFERENCES"] = str(self.tmp / "preferences.json")
        P.set_cli_overrides(None)
        self.addCleanup(lambda: [os.environ.__setitem__(k, v) if v is not None else os.environ.pop(k, None)
                                 for k, v in self.saved.items()])

    def window(self):
        from test_ui_export import _make_window
        return _make_window(self)

    def test_opens_through_the_shared_preference(self):
        script = self.tmp / "fake_gui_editor"
        script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{self.tmp}/got"\n')
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        P.set_user("editor.command", f"{script} -n {{file}}")
        win = self.window()
        target = self.tmp / "a b.json"
        target.write_text("{}")
        with mock.patch.object(QMessageBox, "critical") as crit:
            win._open_editor_path(str(target))
            for _ in range(50):
                if (self.tmp / "got").exists():
                    break
                import time
                time.sleep(0.05)
        crit.assert_not_called()
        self.assertEqual((self.tmp / "got").read_text().splitlines(), ["-n", str(target)])

    def test_a_missing_editor_is_reported_with_the_command_and_how_to_fix_it(self):
        P.set_user("editor.command", "no-such-editor-xyz {file}")
        win = self.window()
        with mock.patch.object(QMessageBox, "critical") as crit:
            win._open_editor_path(str(self.tmp))
        crit.assert_called_once()
        text = crit.call_args[0][2]
        self.assertIn("找不到可执行文件 'no-such-editor-xyz'", text)
        self.assertIn("expf config set editor.command", text)


if __name__ == "__main__":
    unittest.main()
