"""设备下拉：在线设备（adb）+ 历史设备（run_cursor / 归档）的合并、过滤、记忆与 UI 呈现。

纯逻辑在 ui/device_logic.py（可单测）；Qt 部分在 ui/device_combo.py 与主窗工具栏。
"""
from __future__ import annotations

import json
import os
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
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False

from exp_framework.ui import device_logic as dl  # noqa: E402

from exp_framework.experiment.platform import (Cap, PLATFORM_REGISTRY,  # noqa: E402
                                               Platform)
from exp_framework.platform.linux import LinuxHost  # noqa: E402
from exp_framework.platform.pixel import Pixel  # noqa: E402


class LabBox(Platform):
    """测试用“本机 adb 代理”平台：无 product 时靠 Cap.ADB_LOOPBACK 兜底。"""
    transports = ("adb",)
    device_products = ("labbox", "aosp_labbox")
    capabilities = {Cap.ADB_LOOPBACK}


class PhoneX(Platform):
    transports = ("adb",)
    device_products = ("phonex",)


class Tabletx(Platform):
    transports = ("adb",)


def _registry():
    return mock.patch.dict(PLATFORM_REGISTRY,
                           {"pixel": Pixel, "linux": LinuxHost,
                            "labbox": LabBox, "phonex": PhoneX, "tabletx": Tabletx},
                           clear=True)


class FakeRegistryCase(unittest.TestCase):
    def setUp(self):
        self._reg = _registry()
        self._reg.start()
        self.addCleanup(self._reg.stop)


def _run(state="done", submitted="2026-10-20T01:00:00+00:00",
         finished="2026-10-20T02:00:00+00:00", config_path=""):
    return {"state": state, "submitted_at": submitted, "finished_at": finished,
            "config_path": config_path}


def cursor_fixture():
    return {"version": 2, "entries": {
        "pixel:S1": {"platform": "pixel", "device": "S1", "runs": [
            _run("done", "2026-10-20T01:00:00+00:00", "2026-10-20T02:00:00+00:00"),
            _run("failed", "2026-10-21T01:00:00+00:00", "2026-10-21T02:00:00+00:00")]},
        "labbox:127.0.0.1:16533": {"platform": "labbox",
                                      "device": "127.0.0.1:16533",
                                      "runs": [_run("done", "2026-09-25T01:00:00+00:00")]},
        "linux:u@h": {"platform": "linux", "device": "u@h", "runs": [
            _run("stopped", "2026-10-16T01:00:00+00:00", "2026-10-16T02:00:00+00:00",
                 "/specs/ssh.json")]},
        "linux:local": {"platform": "linux", "device": "local", "runs": [
            _run("done", "2026-10-17T01:00:00+00:00", config_path="/specs/local.json")]},
    }}


def history_fixture():
    return {"archived": [{"key": "pixel:S2", "state": "done", "exp_id": "old",
                          "submitted_at": "2026-10-01T01:00:00+00:00",
                          "finished_at": "2026-10-01T02:00:00+00:00"}]}


def resolve_transport(_platform, config_path):
    return {"ssh.json": "ssh", "local.json": "local"}.get(Path(config_path).name, "adb")


class CollectTest(unittest.TestCase):
    def records(self):
        return dl.collect(cursor_fixture(), history_fixture(), resolve_transport=resolve_transport)

    def test_merges_cursor_and_archive_by_device_and_keeps_the_latest_run(self):
        by_device = {r.device: r for r in self.records()}
        self.assertEqual(set(by_device), {"S1", "S2", "127.0.0.1:16533", "u@h", "local"})
        s1 = by_device["S1"]
        self.assertEqual((s1.platforms, s1.transports, s1.runs, s1.last_state),
                         (("pixel",), ("adb",), 2, "failed"))
        self.assertEqual(s1.last_ts, "2026-10-21T02:00:00+00:00")
        self.assertEqual(by_device["S2"].runs, 1, "归档里的设备也要算历史")
        self.assertEqual(by_device["127.0.0.1:16533"].device, "127.0.0.1:16533",
                         "设备名里的冒号不能被当成平台分隔符")

    def test_a_run_with_its_own_transport_is_not_misattributed_to_the_platform_default(self):
        by_device = {r.device: r for r in self.records()}
        self.assertEqual(by_device["u@h"].transports, ("ssh",))
        self.assertEqual(by_device["local"].transports, ("local",))

    def test_choices_use_the_resolved_transport_and_skip_the_local_identity_for_ssh(self):
        records = self.records()
        ssh = dl.choices(records, "ssh")
        self.assertEqual([c.serial for c in ssh], ["u@h"])
        self.assertTrue(ssh[0].detail.startswith("历史设备"))
        adb = dl.choices(records, "adb")
        self.assertEqual([c.serial for c in adb], ["S1", "127.0.0.1:16533", "S2"])

    def test_records_without_a_resolved_transport_fall_back_to_platform_support(self):
        records = dl.collect(cursor_fixture(), {}, resolve_transport=lambda *_: "")
        ssh = dl.choices(records, "ssh", exclude=("local",))
        self.assertEqual([c.serial for c in ssh], ["u@h"])
        # 没有 spec 时只能按平台判断，linux 同时支持 ssh/local —— 所以 local 列表也会看到 u@h；
        # 真正会误伤的 `local` 已由调用方 exclude 排除（UI 里对 ssh 就是这样）。
        self.assertEqual({c.serial for c in dl.choices(records, "local")}, {"local", "u@h"})

    def test_live_devices_come_first_are_marked_online_and_are_not_duplicated(self):
        choices = dl.choices(self.records(), "adb", live=["S2", "S1"])
        self.assertEqual([c.serial for c in choices], ["S2", "S1", "127.0.0.1:16533"])
        self.assertEqual([c.online for c in choices], [True, True, False])
        self.assertIn("在线", choices[0].detail)
        self.assertEqual(choices[0].runs, 1, "在线行也要带上它的历史信息")

    def test_history_is_ordered_by_recency(self):
        choices = dl.choices(self.records(), "adb")
        self.assertEqual([c.serial for c in choices], ["S1", "127.0.0.1:16533", "S2"])

    def test_broken_store_is_reported_not_raised(self):
        from exp_framework.utils import exp_lock
        with mock.patch.object(exp_lock, "exp_lock_list", side_effect=RuntimeError("坏文件")), \
                mock.patch.object(exp_lock, "read_history", return_value=history_fixture()):
            records, warnings = dl.load()
        self.assertEqual([r.device for r in records], ["S2"])
        self.assertTrue(any("坏文件" in w for w in warnings), warnings)


class PlatformHintTest(FakeRegistryCase):
    def test_product_maps_to_the_platforms_own_declaration(self):
        self.assertEqual(dl.platform_hint("SER", "adb", product="oriole"), ("pixel", "product"))
        self.assertEqual(dl.platform_hint("SER", "adb", product="labbox"),
                         ("labbox", "product"))
        self.assertEqual(dl.platform_hint("SER", "adb", product="aosp_labbox"),
                         ("labbox", "product"))

    def test_declared_xiaomi_product_maps_to_its_platform(self):
        self.assertEqual(dl.platform_hint("SERIAL_PLACEHOLDER", "adb", product="phonex"),
                         ("phonex", "product"))

    def test_undeclared_xiaomi_product_is_unknown(self):
        self.assertEqual(dl.platform_hint("SERIAL_PLACEHOLDER", "adb", product="unknown_board"),
                         ("", "product"))

    def test_without_product_only_loopback_or_history_can_decide(self):
        self.assertEqual(dl.platform_hint("127.0.0.1:16533", "adb"), ("labbox", "loopback"))
        self.assertEqual(dl.platform_hint("SER", "adb", ("pixel",)), ("pixel", "history"))
        self.assertEqual(dl.platform_hint("SER", "adb"), ("", ""))

    def test_ssh_and_local_are_structural(self):
        self.assertEqual(dl.platform_hint("u@h", "ssh"), ("linux", "ssh"))
        self.assertEqual(dl.platform_hint("local", "local"), ("linux", "local"))

    def test_choices_filter_by_platform_but_keep_unknown_devices(self):
        records = [dl.DeviceRecord("P", ("pixel",), ("adb",), 1)]
        live = [{"serial": "P2", "product": "oriole"},
                {"serial": "C", "product": "labbox"},
                {"serial": "X", "product": "unknown_board"}]
        pixel = dl.choices(records, "adb", live=live, platform="pixel")
        self.assertEqual([c.serial for c in pixel], ["P2", "X", "P"],
                         "pixel 设备保留，labbox 排除，小米未知保留")
        cuttle = dl.choices(records, "adb", live=live, platform="labbox")
        self.assertEqual([c.serial for c in cuttle], ["C", "X"])
        xiaomi = next(c for c in pixel if c.serial == "X")
        self.assertEqual((xiaomi.platform_hint, xiaomi.product), ("", "unknown_board"))

    def test_offline_history_is_still_filtered_by_its_recorded_platform(self):
        records = [dl.DeviceRecord("P", ("pixel",), ("adb",), 1),
                   dl.DeviceRecord("C", ("labbox",), ("adb",), 1)]
        self.assertEqual([c.serial for c in dl.choices(records, "adb", platform="pixel")], ["P"])
        self.assertEqual([c.serial for c in dl.choices(records, "adb", platform="labbox")], ["C"])


class TransportOfSpecTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_devspec_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))

    def write(self, data):
        p = self.tmp / "spec.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)

    def test_reads_config_transport_and_falls_back_to_the_platform_default(self):
        self.assertEqual(dl.transport_of_spec("pixel", ""), "adb")
        p = self.write({"config": {"transport": {"name": "ssh", "port": 2200}}})
        self.assertEqual(dl.transport_of_spec("linux", p), "ssh")
        p2 = self.write({"config": {"exp_ctx": {"platform": "pixel"}}})
        self.assertEqual(dl.transport_of_spec("pixel", p2), "adb")

    def test_a_missing_or_broken_spec_falls_back_to_the_platform_default(self):
        self.assertEqual(dl.transport_of_spec("linux", str(self.tmp / "nope.json")), "ssh")
        p = self.tmp / "broken.json"
        p.write_text("{oops")
        self.assertEqual(dl.transport_of_spec("pixel", str(p)), "adb")


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class DeviceComboTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def combo(self):
        from exp_framework.ui.device_combo import DeviceCombo
        c = DeviceCombo()
        self.addCleanup(c.deleteLater)
        return c

    def test_renders_online_and_history_rows_with_explanations(self):
        c = self.combo()
        c.set_candidates("adb", [
            dl.DeviceChoice("S1", True, ("pixel",), ("adb",), 3,
                            "2026-10-21T01:00:00+00:00", "done"),
            dl.DeviceChoice("S2", False, ("pixel",), ("adb",), 1, "", "failed")])
        self.assertEqual([c.itemText(i) for i in range(c.count())], ["S1", "S2"])
        self.assertEqual(c.currentText(), "S1")
        self.assertIn("在线", c.itemData(0, Qt.ToolTipRole))
        self.assertIn("历史设备", c.itemData(1, Qt.ToolTipRole))

    def test_refresh_keeps_what_the_user_typed(self):
        c = self.combo()
        c.set_candidates("adb", [dl.DeviceChoice("S1", True)])
        c.setCurrentText("TYPED-SERIAL")
        c.set_candidates("adb", [dl.DeviceChoice("S1", True), dl.DeviceChoice("S2", False)])
        self.assertEqual(c.currentText(), "TYPED-SERIAL")

    def test_switching_transport_remembers_each_transports_last_device(self):
        c = self.combo()
        c.set_candidates("adb", [dl.DeviceChoice("S1", True)])
        c.setCurrentText("MY-PHONE")
        c.set_candidates("ssh", [dl.DeviceChoice("u@h", False)])
        self.assertEqual(c.currentText(), "u@h", "adb 序列号不能带进 ssh 输入框")
        c.set_candidates("adb", [dl.DeviceChoice("S1", True)])
        self.assertEqual(c.currentText(), "MY-PHONE")

    def test_opening_the_popup_asks_the_window_to_refresh(self):
        c = self.combo()
        got = []
        c.refresh_requested.connect(lambda: got.append(1))
        c.showPopup()
        c.hidePopup()
        self.assertEqual(got, [1])


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class MainWindowDeviceTest(FakeRegistryCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        from test_ui_export import _make_window
        self.win = _make_window(self)

    def load(self, records):
        with mock.patch("exp_framework.ui.device_logic.load", return_value=(records, [])):
            self.win._reload_device_history(force=True)

    def test_adb_shows_live_first_then_history(self):
        self.load([dl.DeviceRecord("S1", ("pixel",), ("adb",), 3,
                                   "2026-10-21T01:00:00+00:00", "done")])
        self.win._on_devices(["LIVE1"], "", False)
        self.assertEqual([self.win.serial_combo.itemText(i)
                          for i in range(self.win.serial_combo.count())], ["LIVE1", "S1"])
        self.assertIn("在线", self.win.serial_combo.itemData(0, Qt.ToolTipRole))

    def test_switching_to_ssh_lists_linux_history_and_switching_back_restores_the_adb_choice(self):
        records = [
            dl.DeviceRecord("u@h", ("linux",), ("ssh",), 9,
                            "2026-10-16T02:00:00+00:00", "stopped"),
            dl.DeviceRecord("S1", ("pixel",), ("adb",), 3,
                            "2026-10-21T02:00:00+00:00", "done"),
        ]
        self.load(records)
        self.win._on_devices([], "", False)
        self.win.serial_combo.setCurrentText("S1")
        self.win._on_transport_chosen("ssh")
        self.assertEqual(self.win._transport_name, "ssh")
        self.assertEqual([self.win.serial_combo.itemText(i)
                          for i in range(self.win.serial_combo.count())], ["u@h"])
        self.assertEqual(self.win.serial_combo.currentText(), "u@h")
        self.win._on_transport_chosen("adb")
        self.assertEqual([self.win.serial_combo.itemText(i)
                          for i in range(self.win.serial_combo.count())], ["S1"])
        self.assertEqual(self.win.serial_combo.currentText(), "S1")

    def test_a_typed_device_survives_an_adb_probe(self):
        self.win.serial_combo.setCurrentText("TYPED")
        self.win._on_devices(["LIVE1"], "", False)
        self.assertEqual(self.win.serial_combo.currentText(), "TYPED")

    def test_platform_change_replaces_a_known_mismatched_device_and_keeps_unknown(self):
        live = [{"serial": "P1", "product": "oriole", "model": "Pixel_6"},
                {"serial": "C1", "product": "labbox", "model": "LabBox"},
                {"serial": "X1", "product": "unknown_board", "model": "Unknown_Model"}]
        self.win._on_devices(live, "", False)
        self.assertEqual(self.win.serial_combo.currentText(), "P1")
        self.win.platform_combo.setCurrentText("labbox")
        self.app.processEvents()
        self.assertEqual(self.win.serial_combo.currentText(), "C1",
                         "labbox 平台不能留着 Pixel 序列号")
        self.assertEqual([self.win.serial_combo.itemText(i)
                          for i in range(self.win.serial_combo.count())], ["C1", "X1"],
                         "小米 product 判不了，保留给用户")
        self.win.platform_combo.setCurrentText("pixel")
        self.app.processEvents()
        self.assertEqual(self.win.serial_combo.currentText(), "P1")

    def test_committing_a_labbox_address_switches_the_platform(self):
        self.assertEqual(self.win.platform_combo.currentText(), "pixel")
        self.win._on_device_committed("127.0.0.1:16533")
        self.assertEqual(self.win.platform_combo.currentText(), "labbox")

    def test_committing_a_xiaomi_device_does_not_guess_and_says_so(self):
        self.win._on_devices([{"serial": "X1", "product": "unknown_board", "model": "Unknown_Model"}], "", False)
        self.win._on_device_committed("X1")
        self.assertEqual(self.win.platform_combo.currentText(), "pixel")
        self.assertIn("无法从设备信息判断平台", self.win.statusBar().currentMessage())

    def test_device_platform_hint_uses_live_product_and_leaves_unknown_empty(self):
        self.win._on_devices([
            {"serial": "P", "product": "oriole"},
            {"serial": "C", "product": "labbox"},
            {"serial": "X", "product": "unknown_board"}], "", False)
        self.assertEqual(self.win._device_platform_hint("P"), "pixel")
        self.assertEqual(self.win._device_platform_hint("C"), "labbox")
        self.assertEqual(self.win._device_platform_hint("X"), "")

    def test_a_variant_plugin_sharing_the_product_still_switches_to_the_base_platform(self):
        """装了继承 pixel 的刷机插件（pixel_boot_image 也声明 oriole）时，选 Pixel 仍要切到 pixel。

        用户实际遇到的形态：设备下拉是本机 Pixel 6，平台却停在 tabletx，状态栏说
        “无法从设备信息判断平台（…），保留 tabletx，请自行确认”。"""
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        from exp_framework.platform.pixel import Pixel

        class PixelVariant(Pixel):
            pass

        with mock.patch.dict(PLATFORM_REGISTRY, dict(PLATFORM_REGISTRY,
                                                    pixel_variant=PixelVariant)):
            self.win._on_devices([{"serial": "SERIAL_PLACEHOLDER", "product": "oriole",
                                   "model": "Pixel_6"}], "", False)
            self.win.platform_combo.setCurrentText("tabletx")
            self.win.serial_combo.setCurrentText("SERIAL_PLACEHOLDER")
            self.win._on_device_committed("SERIAL_PLACEHOLDER")
        self.assertEqual(self.win.platform_combo.currentText(), "pixel")
        self.assertIn("推断为 pixel", self.win.statusBar().currentMessage())
        self.assertNotIn("无法从设备信息判断平台", self.win.statusBar().currentMessage())

    def test_preferences_are_reachable_from_a_menu_and_the_toolbar(self):
        from exp_framework.ui import main_window as mw
        menus = {}
        for action in self.win.menuBar().actions():
            if action.menu() is not None:
                menus[action.text()] = action.menu()
        self.assertIn("设置", menus)
        texts = [a.text() for a in menus["设置"].actions()]
        self.assertIn("首选项…", texts, "以前只有工具栏一个“设置”，用户找不到")
        self.assertEqual(self.win.act_preferences.shortcut().toString(), "Ctrl+,")
        calls = []

        class FakeDialog:
            def __init__(self, *a, **k):
                calls.append((a, k))

            def exec(self):
                calls.append(("exec", None))
                return False
        with mock.patch.object(mw, "SettingsDialog", FakeDialog):
            self.win.act_preferences.trigger()
        self.assertEqual(len(calls), 2, "tray/menu QAction 触发后应打开同一个首选项对话框")


if __name__ == "__main__":
    unittest.main()
