"""“测试目标”区域（expf ui）：传输卡片、设备输入随传输变化、平台过滤、config.transport 的写入与读回、连接选项、测试连接。"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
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
    from PySide6.QtCore import Qt, QSettings
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication, QSpinBox
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False

import exp_framework.platform  # noqa: E402,F401
from fake_bins import make_fake_bin_dir, with_path  # noqa: E402
from exp_framework.experiment.platform import PLATFORM_REGISTRY  # noqa: E402


@contextlib.contextmanager
def without_platform(name):
    """临时摘掉一个已注册的平台（模拟“没有任何平台支持这种传输”），出来时原样放回。"""
    saved = PLATFORM_REGISTRY.pop(name)
    try:
        yield
    finally:
        PLATFORM_REGISTRY[name] = saved


def pump(app, cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class IconAndCardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_every_icon_draws_something_visible_and_they_differ(self):
        from exp_framework.ui.target_panel import make_pixmap
        imgs = {}
        for kind in ("adb", "ssh", "local", "plugin"):
            img = make_pixmap(kind, "#3d5a8d", 44, 2.0).toImage().convertToFormat(QImage.Format_ARGB32)
            alphas = [img.pixelColor(x, y).alpha() for x in range(0, img.width(), 2) for y in range(0, img.height(), 2)]
            self.assertGreater(sum(a > 0 for a in alphas), 40, kind)               # 不是空图
            self.assertLess(sum(a > 0 for a in alphas), len(alphas) * 0.8, kind)   # 也不是满涂的色块
            imgs[kind] = img
        pairs = [(a, b) for a in imgs for b in imgs if a < b]
        for a, b in pairs:
            self.assertNotEqual(imgs[a], imgs[b], f"{a} 与 {b} 的图标不该一样")

    def test_icons_scale_to_the_requested_size(self):
        from exp_framework.ui.target_panel import make_pixmap
        for size in (24, 44, 64):
            pm = make_pixmap("adb", "#000000", size, 2.0)
            self.assertEqual((pm.width(), pm.height()), (size * 2, size * 2))

    def test_the_selected_icon_uses_the_accent_color_and_the_others_the_muted_one(self):
        from exp_framework.ui.target_panel import TargetStrip
        from exp_framework.ui.theme import ACCENT, MUTED
        strip = TargetStrip()
        strip.set_transport("ssh")

        def dominant(name):
            img = strip.card(name).icon_label.pixmap().toImage().convertToFormat(QImage.Format_ARGB32)
            colors = {}
            for x in range(img.width()):
                for y in range(img.height()):
                    c = img.pixelColor(x, y)
                    if c.alpha() > 200:
                        colors[c.name()] = colors.get(c.name(), 0) + 1
            return max(colors, key=colors.get)
        self.assertEqual(dominant("ssh"), ACCENT.lower())
        self.assertEqual(dominant("adb"), MUTED.lower())

    def test_cards_are_built_from_the_registry_with_the_transports_own_caption(self):
        from exp_framework.transport import TRANSPORT_REGISTRY
        from exp_framework.ui.target_panel import TargetStrip
        strip = TargetStrip()
        self.assertEqual(strip.card_names(), ["adb", "ssh", "local"])
        for name in strip.card_names():
            card = strip.card(name)
            self.assertEqual(card.caption_label.text(), TRANSPORT_REGISTRY[name].description)
            self.assertIn(card.title_label.text(), ("ADB", "SSH", "本机"))
            self.assertIn(card.caption_label.text(), card.accessibleName())
            self.assertEqual(card.cursor().shape(), Qt.PointingHandCursor)

    def test_selection_is_exclusive_and_clicking_emits_without_selecting_by_itself(self):
        from exp_framework.ui.target_panel import TargetStrip
        strip = TargetStrip()
        got = []
        strip.transport_chosen.connect(got.append)
        strip.set_transport("adb")
        self.assertEqual([n for n in strip.card_names() if strip.card(n).is_selected()], ["adb"])
        from PySide6.QtTest import QTest
        QTest.mouseClick(strip.card("ssh"), Qt.LeftButton)
        self.assertEqual(got, ["ssh"])
        self.assertTrue(strip.card("adb").is_selected(), "点击只发信号，选中态由窗口决定（可能被拒绝）")
        self.assertFalse(strip.card("ssh").is_selected(), "被点的卡片也不能自己抢先选中")
        strip.set_transport("ssh")
        self.assertEqual([n for n in strip.card_names() if strip.card(n).is_selected()], ["ssh"])

    def test_cards_work_from_the_keyboard(self):
        from PySide6.QtTest import QTest
        from exp_framework.ui.target_panel import TargetStrip
        strip = TargetStrip()
        got = []
        strip.transport_chosen.connect(got.append)
        for key in (Qt.Key_Space, Qt.Key_Return):
            QTest.keyClick(strip.card("local"), key)
        self.assertEqual(got, ["local", "local"])

    def test_a_transport_with_no_platform_shows_the_orange_note(self):
        from exp_framework.ui.target_panel import TargetStrip
        with without_platform("linux"):
            strip = TargetStrip()
            self.assertFalse(hasattr(strip.card("adb"), "note_label"))
            self.assertEqual(strip.card("ssh").note_label.text(), "暂无平台支持")
        self.assertFalse(hasattr(TargetStrip().card("ssh"), "note_label"), "有平台支持时不显示")

    def test_settings_are_isolated_from_the_users_real_config(self):
        """窗口 closeEvent 会写布局；测试绝不能碰 ~/.config/expf/ui.conf（以前每次跑 UI 测试都在覆盖它）。"""
        path = QSettings("expf", "ui").fileName()
        self.assertFalse(path.startswith(str(Path.home() / ".config")), path)
        self.assertIn("expf_test_cfg_", path)


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class WindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from test_ui_export import _make_window
        self.win = _make_window(self)
        self.win.template_panel.select_name("default_memstress_manifest.json")
        self.app.processEvents()

    def cards_selected(self):
        s = self.win.target_strip
        return [n for n in s.card_names() if s.card(n).is_selected()]

    def platforms(self):
        c = self.win.platform_combo
        return [c.itemText(i) for i in range(c.count())]

    def cfg(self):
        return self.win.build_submit_config()["config"]

    # ---------------- 默认与自动跟随 ----------------

    def test_a_fresh_window_with_no_template_already_has_a_selected_transport(self):
        from test_ui_export import _make_window
        win = _make_window(self)                                        # 不选模板
        s = win.target_strip
        self.assertEqual([n for n in s.card_names() if s.card(n).is_selected()], ["adb"])
        self.assertEqual((win._transport_name, win._transport_explicit), ("adb", False))
        self.assertIn("ip:端口", win.serial_combo.lineEdit().placeholderText())
        self.assertNotIn("transport", win.build_submit_config()["config"])

    def test_a_template_without_transport_follows_the_platform_default(self):
        self.assertEqual((self.win._transport_name, self.win._transport_explicit), ("adb", False))
        self.assertEqual(self.cards_selected(), ["adb"])
        self.assertIn("pixel", self.platforms())
        self.assertIn("linux", self.platforms(), "没明确选传输之前列出全部平台")
        self.assertNotIn("transport", self.cfg(), "默认传输不写进配置，模板保持干净")

    def test_changing_the_platform_changes_the_transport_until_the_user_chooses(self):
        self.win.platform_combo.setCurrentText("linux")
        self.assertEqual((self.win._transport_name, self.win._transport_explicit), ("ssh", False))
        self.assertEqual(self.cards_selected(), ["ssh"])
        self.assertEqual(self.win.serial_combo.lineEdit().placeholderText(), "user@host")
        self.assertNotIn("transport", self.cfg())                       # ssh 就是这个平台的默认
        self.win.platform_combo.setCurrentText("pixel")
        self.assertEqual(self.cards_selected(), ["adb"])

    # ---------------- 第一个模板就决定平台 ----------------

    def test_the_first_template_loaded_decides_the_platform_and_so_the_transport(self):
        """以前平台下拉启动时就显示 pixel，而“用户有没有改过”要和上一个模板的默认比较——第一个模板前没有可比的值，
        所以打开 cvd / linux 模板仍停在 pixel（导出时工具栏又覆盖了模板的 exp_ctx.platform）。"""
        from test_ui_export import _make_window
        for tpl, platform, tname, hint in (("linux_host_sample.json", "linux", "ssh", "user@host"),
                                            ("cvd_prepare_only.json", "cvd", "adb", "ip:端口")):
            with self.subTest(template=tpl):
                win = _make_window(self)
                win.template_panel.select_name(tpl)
                self.app.processEvents()
                self.assertEqual(win.platform_combo.currentText(), platform)
                self.assertEqual((win._transport_name, win._transport_explicit), (tname, False))
                self.assertIn(hint, win.serial_combo.lineEdit().placeholderText())
                self.assertEqual(win.build_submit_config()["config"]["exp_ctx"]["platform"], platform)

    def test_a_platform_the_user_picked_before_loading_any_template_is_kept(self):
        from test_ui_export import _make_window
        win = _make_window(self)
        win.platform_combo.setCurrentText("cvd")
        win.template_panel.select_name("linux_host_sample.json")
        self.app.processEvents()
        self.assertEqual(win.platform_combo.currentText(), "cvd", "用户亲手选的不被模板覆盖")

    def test_loading_a_second_template_still_follows_it_while_the_user_has_not_touched_the_platform(self):
        from test_ui_export import _make_window
        win = _make_window(self)
        win.template_panel.select_name("linux_host_sample.json")
        win.template_panel.select_name("cvd_prepare_only.json")
        self.app.processEvents()
        self.assertEqual(win.platform_combo.currentText(), "cvd")

    # ---------------- 点卡片 ----------------

    def test_choosing_a_transport_filters_platforms_and_says_when_it_switches_one(self):
        self.win.platform_combo.setCurrentText("pixel")
        self.win._on_transport_chosen("ssh")
        self.assertEqual(self.platforms(), ["linux"])
        self.assertEqual(self.win.platform_combo.currentText(), "linux")
        self.assertIn("平台已换成 linux：pixel 不支持 ssh 传输", self.win.statusBar().currentMessage())
        self.assertTrue(self.win._transport_explicit)
        self.assertEqual(self.cards_selected(), ["ssh"])

    def test_choosing_a_transport_nobody_supports_keeps_the_platform_and_explains(self):
        with without_platform("linux"):
            self.win._on_transport_chosen("ssh")
            self.assertEqual(self.win.platform_combo.currentText(), "pixel")
            self.assertIn("没有已注册的平台支持 ssh 传输", self.win.statusBar().currentMessage())
            self.assertIn("不支持传输 'ssh'", self._enqueue_error())               # 提交会被校验拦下，原因明确

    def _enqueue_error(self):
        from exp_framework.ui.registry import validate_case_platform
        return validate_case_platform(self.win.build_submit_config()) or ""

    def test_the_device_input_changes_shape_with_the_transport(self):
        w = self.win
        w.serial_combo.setCurrentText("SER123")
        w._on_transport_chosen("local")
        self.assertEqual((w.serial_combo.currentText(), w.serial_combo.isEnabled()), ("local", False))
        self.assertFalse(w._refresh_action.isVisible() or w._refresh_action.isVisible())
        self.assertEqual(self.cfg()["exp_ctx"]["serial"], "local")
        w._on_transport_chosen("ssh")
        self.assertEqual((w.serial_combo.currentText(), w.serial_combo.isEnabled()), ("", True),
                         "离开“本机”时不能把固定的 local 带到 ssh 的输入框里")
        self.assertEqual(w.serial_combo.lineEdit().placeholderText(), "user@host")
        self.assertFalse(w._refresh_action.isVisible())
        w._on_transport_chosen("adb")
        self.assertIn("ip:端口", w.serial_combo.lineEdit().placeholderText())

    def test_leaving_adb_hides_the_device_refresh_button_and_coming_back_shows_it(self):
        self.win.show()
        self.app.processEvents()
        self.assertTrue(self.win._refresh_action.isVisible())
        self.win._on_transport_chosen("local")
        self.assertFalse(self.win._refresh_action.isVisible())
        self.win._on_transport_chosen("adb")
        self.assertTrue(self.win._refresh_action.isVisible())

    def test_a_non_default_choice_is_written_to_the_config_and_validates(self):
        w = self.win
        w._on_transport_chosen("local")              # 平台被换成 linux（支持 ssh/local），ssh 是默认 → local 要写
        self.assertEqual(w.platform_combo.currentText(), "linux")
        self.assertEqual(self.cfg()["transport"], {"name": "local"})
        w._refresh_preview()                                              # “最终 JSON”预览里能看到它
        self.assertIn('"transport"', w.preview_panel.text.toPlainText())
        self.assertIn('"local"', w.preview_panel.text.toPlainText())
        self.assertEqual(self._enqueue_error().count("transport"), 0, self._enqueue_error())   # 通过入队校验

    # ---------------- 模板读写 ----------------

    def write_template(self, transport_block):
        tpl = json.loads((ROOT / "config" / "default_memstress_manifest.json").read_text(encoding="utf-8"))
        tpl["config"]["exp_ctx"]["platform"] = "linux"
        tpl["config"]["backend"] = {"name": "idle", "config": {}}
        tpl["sample_config"] = {}
        tpl["config"]["transport"] = transport_block
        d = Path(tempfile.mkdtemp(prefix="expf_tpl_"))
        self.addCleanup(shutil.rmtree, d, True)
        p = d / "t.json"
        p.write_text(json.dumps(tpl), encoding="utf-8")
        return p

    def test_a_template_with_transport_fills_the_target_area_and_leaves_the_tree_alone(self):
        p = self.write_template({"name": "ssh", "port": 2200, "password_file": "~/pw"})
        self.win._load_template(str(p))
        self.app.processEvents()
        self.assertEqual((self.win._transport_name, self.win._transport_settings, self.win._transport_explicit),
                         ("ssh", {"port": 2200, "password_file": "~/pw"}, True))
        self.assertEqual(self.cards_selected(), ["ssh"])
        self.assertIsNone(self.win.model.find_path("config.transport"), "配置树里没有会和它打架的拷贝")
        self.assertEqual(self.cfg()["transport"], {"name": "ssh", "port": 2200, "password_file": "~/pw"})

    def test_save_as_template_keeps_the_transport_and_it_round_trips(self):
        p = self.write_template({"name": "local"})
        self.win._load_template(str(p))
        d = Path(tempfile.mkdtemp(prefix="expf_tpl_out_"))
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch("exp_framework.ui.main_window.QInputDialog.getText", return_value=("rt", True)), \
                mock.patch.object(type(self.win), "_template_dir", return_value=d):
            self.win._save_as_template()
        saved = json.loads((d / "rt.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["config"]["transport"], {"name": "local"})
        self.win._on_transport_chosen("ssh")                             # 弄乱状态后重新载入存好的模板
        self.win._load_template(str(d / "rt.json"))
        self.assertEqual((self.win._transport_name, self.cards_selected()), ("local", ["local"]))

    def test_reloading_a_template_without_transport_goes_back_to_following_the_platform(self):
        self.win._on_transport_chosen("ssh")
        self.win.template_panel.select_name("default_memstress_manifest.json")
        self.win._load_template(str(ROOT / "config" / "default_memstress_manifest.json"))
        # 用户改过的平台不会被新模板覆盖（既有规则），所以平台仍是点 SSH 时换成的那个；传输则回到“跟着平台默认走”
        self.assertEqual(self.win.platform_combo.currentText(), "linux")
        self.assertEqual((self.win._transport_name, self.win._transport_explicit), ("ssh", False))
        self.win.platform_combo.setCurrentText("pixel")                     # 不再被明确选择锁住：换平台，传输跟着换
        self.assertEqual((self.win._transport_name, self.win._transport_explicit), ("adb", False))

    # ---------------- 连接选项 / 测试连接 ----------------

    def test_options_dialog_is_generated_from_the_declaration_and_returns_only_non_defaults(self):
        from exp_framework.ui.target_panel import ConnectionOptionsDialog
        dlg = ConnectionOptionsDialog(self.win, "ssh", {}, lambda: "u@h")
        self.addCleanup(dlg.close)
        editors = {k: e for k, (f, e) in dlg._editors.items()}
        self.assertEqual(set(editors), {"port", "identity_file", "password_file", "connect_timeout_s", "control_persist_s",
                                        "ssh_bin", "scp_bin"})
        self.assertIsInstance(editors["port"], QSpinBox)
        self.assertEqual(editors["port"].value(), 22)
        self.assertEqual(editors["ssh_bin"].placeholderText(), "默认 ssh")
        self.assertIn("路径", editors["password_file"].placeholderText())
        self.assertEqual(dlg.settings(), {}, "什么都没改 = 全是默认 = 不产生任何设置")
        editors["port"].setValue(2200)
        editors["password_file"].setText("~/pw")
        editors["ssh_bin"].setText("ssh")                                 # 和默认一样 → 不算设置
        self.assertEqual(dlg.settings(), {"port": 2200, "password_file": "~/pw"})

    def test_options_dialog_shows_existing_settings_and_adb_has_just_the_binary(self):
        from exp_framework.ui.target_panel import ConnectionOptionsDialog
        dlg = ConnectionOptionsDialog(self.win, "adb", {"adb_bin": "/opt/adb"}, lambda: "S")
        self.addCleanup(dlg.close)
        self.assertEqual(list(dlg._editors), ["adb_bin"])
        self.assertEqual(dlg._editors["adb_bin"][1].text(), "/opt/adb")
        self.assertEqual(dlg.settings(), {"adb_bin": "/opt/adb"})

    def test_options_button_is_disabled_for_a_transport_with_nothing_to_set(self):
        self.win._on_transport_chosen("local")
        self.assertFalse(self.win.target_strip.options_btn.isEnabled())
        self.assertIn("没有可调的选项", self.win.target_strip.options_btn.toolTip())
        self.win._on_transport_chosen("ssh")
        self.assertTrue(self.win.target_strip.options_btn.isEnabled())

    def test_accepting_the_options_dialog_stores_the_settings_and_marks_the_choice_explicit(self):
        from exp_framework.ui import main_window as mw
        w = self.win
        w.platform_combo.setCurrentText("linux")                    # 自动跟随到 ssh
        self.assertFalse(w._transport_explicit)

        class FakeDialog:
            def __init__(self, *a, **k): pass
            def exec(self): return True
            def settings(self): return {"port": 2200}
        with mock.patch.object(mw, "ConnectionOptionsDialog", FakeDialog):
            w._open_connection_options()
        self.assertEqual((w._transport_settings, w._transport_explicit), ({"port": 2200}, True))
        self.assertEqual(self.cfg()["transport"], {"name": "ssh", "port": 2200})

    def test_cancelling_the_options_dialog_changes_nothing(self):
        from exp_framework.ui import main_window as mw
        w = self.win

        class FakeDialog:
            def __init__(self, *a, **k): pass
            def exec(self): return False
            def settings(self): raise AssertionError("取消不该读设置")
        with mock.patch.object(mw, "ConnectionOptionsDialog", FakeDialog):
            w._open_connection_options()
        self.assertEqual((w._transport_settings, w._transport_explicit), ({}, False))

    def test_test_connection_runs_in_the_background_and_shows_the_result(self):
        tmp = Path(tempfile.mkdtemp(prefix="expf_uitest_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        fake = make_fake_bin_dir(tmp)
        env = with_path(fake, {"FAKE_SUDO_NOPASSWD": "1", "XDG_CACHE_HOME": str(tmp / "cache")})
        with mock.patch.dict(os.environ, env):
            self.win._on_transport_chosen("local")
            self.win._test_connection()
            self.assertEqual(self.win.target_strip.result_label.text(), "测试中…")
            self.assertTrue(pump(self.app, lambda: self.win.target_strip.result_label.text().startswith(("✓", "✗"))))
        text = self.win.target_strip.result_label.text()
        self.assertTrue(text.startswith("✓ 本机"), text)
        self.assertEqual(self.win.target_strip.result_label.property("state"), "ok")

    def test_a_failed_test_shows_the_reason_in_red(self):
        self.win._on_transport_chosen("ssh")
        self.win.serial_combo.setCurrentText("")
        self.win._test_connection()
        self.assertTrue(pump(self.app, lambda: self.win.target_strip.result_label.text().startswith("✗")))
        self.assertIn("设备标识为空", self.win.target_strip.result_label.text())
        self.assertEqual(self.win.target_strip.result_label.property("state"), "fail")

    def test_a_stale_result_from_an_older_test_is_ignored(self):
        old = self.win._test_token
        self.win._test_connection()
        new = self.win._test_token
        self.assertIsNot(old, new)
        self.win._on_connection_result(old, True, "过期的结果")
        self.assertNotIn("过期", self.win.target_strip.result_label.text())

    def test_options_dialog_test_button_uses_the_dialogs_current_settings(self):
        from exp_framework.ui.target_panel import ConnectionOptionsDialog
        dlg = ConnectionOptionsDialog(self.win, "ssh", {}, lambda: "")
        self.addCleanup(dlg.close)
        dlg._test()
        self.assertTrue(pump(self.app, lambda: dlg.result_label.text().startswith("✗")))
        self.assertIn("设备标识为空", dlg.result_label.text())
        self.assertTrue(dlg.test_btn.isEnabled())

    def test_options_dialog_refuses_to_close_on_invalid_settings(self):
        from exp_framework.ui.target_panel import ConnectionOptionsDialog
        dlg = ConnectionOptionsDialog(self.win, "ssh", {}, lambda: "u@h")
        self.addCleanup(dlg.close)
        with mock.patch("exp_framework.ui.target_logic.validate_options", return_value=["config.transport(ssh): 未知参数 'x'"]):
            dlg.accept()
        self.assertEqual(dlg.result(), 0)
        self.assertIn("未知参数", dlg.problem_label.text())

    # ---------------- 布局 ----------------

    def test_the_target_toolbar_sits_on_its_own_row_above_the_run_parameters(self):
        self.win.resize(1680, 980)
        self.win.show()
        self.app.processEvents()
        from PySide6.QtWidgets import QToolBar
        bars = {t.objectName(): t for t in self.win.findChildren(QToolBar)}
        self.assertLess(bars["toolbar_target"].geometry().bottom(), bars["toolbar_main"].geometry().top() + 2)
        self.assertEqual(self.win.toolBarBreak(bars["toolbar_main"]), True)

    def test_an_old_saved_layout_is_discarded_so_the_new_toolbar_row_is_not_squeezed(self):
        from exp_framework.ui.main_window import LAYOUT_VERSION
        self.assertGreaterEqual(LAYOUT_VERSION, 2)


if __name__ == "__main__":
    unittest.main()
