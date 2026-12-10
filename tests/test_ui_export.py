"""UI 导出契约：GUI 从任何仓库模板导出的配置，都必须能通过入队校验。

回归背景：UI 曾沿用旧模型，给 sample_config.cycle_sample 与各采样器域注入 `enabled`，
新校验器（正确地）拒绝，导致带 cycle_sample 的模板从 GUI 无法入队，而 CLI 路径正常。
采样器“键存在才启用”：取消勾选 = 导出里没有该键。
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False

from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

TEMPLATES = sorted(p for p in (ROOT / "tests" / "fixtures" / "configs").glob("*.json") if p.name != "default_sample_config.json")


def _make_window(testcase):
    """构造 MainWindow，且**必须**先打桩 ensure_scheduler。

    MainWindow.__init__ 会调 ensure_scheduler()（GUI 打开即确保调度器在跑）。不打桩的话，每跑一次这些测试
    就会真的拉起一个脱离的调度器守护进程（继承测试的 EXP_CURSOR_FILE 等环境变量，一直活着、还跟着代码变更 re-exec）——
    曾因此泄漏过一个常驻进程 7.5 小时。所有构造窗口的测试都走这里，别直接 MainWindow()。

    设备候选也会在启动时读 run_cursor + 探测 adb：测试必须隔离，否则下拉里是运行测试那台机器的真实设备，
    断言（例如“换到 ssh 后设备为空”）会随环境漂移。"""
    from unittest import mock
    p = mock.patch("exp_framework.scheduler.ensure_scheduler", return_value=True)
    p.start()
    testcase.addCleanup(p.stop)
    p2 = mock.patch("exp_framework.ui.device_logic.load", return_value=([], []))
    p2.start()
    testcase.addCleanup(p2.stop)
    p3 = mock.patch("exp_framework.ui.main_window.MainWindow._probe_devices_async",
                    return_value=None)
    p3.start()
    testcase.addCleanup(p3.stop)
    from exp_framework.ui.main_window import MainWindow
    p4 = mock.patch.object(MainWindow, "_ensure_scheduler_async", return_value=None)
    p4.start()
    testcase.addCleanup(p4.stop)
    p5 = mock.patch("exp_framework.ui.main_window._default_template_dir",
                    return_value=ROOT / "tests" / "fixtures" / "configs")
    p5.start()
    testcase.addCleanup(p5.stop)
    win = MainWindow()
    testcase.addCleanup(win.close)
    return win


def _export(model, platform=None):
    """与 MainWindow.build_submit_config 同步的注入（顶层 serial 已不存在；平台由工具栏写入，
    工具栏默认值取模板自己的 exp_ctx.platform——所以这里同样默认取模板的，而不是写死 pixel：
    cvd 模板按 pixel 校验会把它的设置全报成未知键）。
    drift 由 test_export_helper_matches_main_window 守住。"""
    cfg = model.prune_to_config()
    ec = cfg.setdefault("config", {}).setdefault("exp_ctx", {})
    plat = platform if platform is not None else ec.get("platform", "pixel")
    if plat:
        ec["platform"] = plat
    ec["serial"] = "S"
    return cfg


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class UiExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def load(self, path):
        from exp_framework.ui import config_model as cm
        m = cm.ConfigTreeModel()
        m.load(json.loads(path.read_text(encoding="utf-8")))
        return m

    def test_there_are_templates(self):
        self.assertGreaterEqual(len(TEMPLATES), 5)

    def test_every_template_exports_a_valid_config(self):
        for path in TEMPLATES:
            with self.subTest(template=path.name):
                try:
                    validate_config(_export(self.load(path)))
                except ConfigError as exc:
                    self.fail(str(exc)[:300])

    def test_unchecking_a_sampler_removes_the_key_and_stays_valid(self):
        checked = 0
        for path in TEMPLATES:
            m = self.load(path)
            sc = m.find_path("sample_config")
            victims = [c for c in (sc.children if sc else [])
                       if c.children and c.key not in ("enabled", "cycle_sample")]
            if not victims:
                continue
            v = victims[0]
            with self.subTest(template=path.name, sampler=v.key):
                m.set_checked(v, Qt.Unchecked)
                cfg = _export(m)
                self.assertNotIn(v.key, cfg["sample_config"])
                validate_config(cfg)
                checked += 1
        self.assertGreaterEqual(checked, 4)

    def test_no_enabled_is_injected_into_sampler_sections(self):
        for path in TEMPLATES:
            with self.subTest(template=path.name):
                src = json.loads(path.read_text(encoding="utf-8")).get("sample_config", {})
                out = _export(self.load(path)).get("sample_config", {})
                for k, v in out.items():
                    if isinstance(v, dict) and "enabled" in v:
                        self.assertIn("enabled", src.get(k, {}), f"{k}: UI 凭空注入了 enabled")

    def test_master_switch_still_works(self):
        m = self.load(ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json")
        sc = m.find_path("sample_config")
        m.set_checked(sc, Qt.Unchecked)
        self.assertEqual(_export(m)["sample_config"], {"enabled": False})
        m.set_checked(sc, Qt.Checked)
        self.assertIs(_export(m)["sample_config"]["enabled"], True)

    def test_config_version_survives_export(self):
        for path in TEMPLATES[:20]:
            self.assertEqual(_export(self.load(path)).get("config_version"), 2, path.name)


    def test_export_helper_matches_main_window(self):
        """测试里的 _export 是 MainWindow.build_submit_config 的复刻——复刻会漂移（上次就是这样：
        UI 还在写已无作用的顶层 serial，测试里的复刻也跟着写，两边都对、但都是错的）。
        这里用真实的 MainWindow 导出同一模板，两者必须一致。"""
        win = _make_window(self)
        path = ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json"
        win.model.load(json.loads(path.read_text(encoding="utf-8")))
        win.serial_combo.setEditText("S")
        win.platform_combo.setCurrentText("pixel")
        win.exp_name_edit.setText("")
        real = win.build_submit_config()
        mine = _export(self.load(path))
        self.assertEqual(real, mine)
        self.assertNotIn("serial", real, "顶层 serial 不起作用，UI 不应再写")

    def test_empty_platform_is_not_silently_defaulted_to_pixel(self):
        win = _make_window(self)
        path = ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        del data["config"]["exp_ctx"]["platform"]
        win.model.load(data)
        win.serial_combo.setEditText("S")
        win.platform_combo.setCurrentText("")
        cfg = win.build_submit_config()
        self.assertNotIn("platform", cfg["config"]["exp_ctx"])
        with self.assertRaisesRegex(ConfigError, "platform"):
            validate_config(cfg)

    def test_name_is_the_only_title_key(self):
        m = self.load(ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json")
        self.assertTrue(m.name())
        self.assertEqual(_export(m)["name"], m.name())
        from exp_framework.ui import config_model as cm
        self.assertFalse(hasattr(cm, "NAME_KEYS") or hasattr(cm, "RUNTIME_TOP_KEYS"),
                         "旧键兼容常量应已删除")

    # ---------------- 采样模式（full / light / off）----------------

    def test_sampling_mode_roundtrip(self):
        m = self.load(ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json")
        self.assertEqual(m.sampling_mode(), "full")
        self.assertTrue(m.set_sampling_mode("light"))
        sc = _export(m)["sample_config"]
        self.assertEqual(sc["mode"], "light")
        validate_config(_export(m))
        self.assertTrue(m.set_sampling_mode("off"))
        sc = _export(m)["sample_config"]
        self.assertIs(sc["enabled"], False)
        self.assertEqual(sc["mode"], "off")
        validate_config(_export(m))
        self.assertTrue(m.set_sampling_mode("full"))
        self.assertEqual(_export(m)["sample_config"]["mode"], "full")
        validate_config(_export(m))

    def test_master_switch_keeps_individual_sampler_checks(self):
        m = self.load(ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json")
        sc = m.find_path("sample_config")
        victims = [c for c in sc.children
                   if c.children and c.key not in ("enabled", "cycle_sample")]
        self.assertTrue(victims)
        v = victims[0]
        m.set_checked(v, Qt.Unchecked)
        self.assertNotIn(v.key, _export(m)["sample_config"])
        m.set_checked(sc, Qt.Unchecked)
        m.set_checked(sc, Qt.Checked)
        self.assertNotIn(v.key, _export(m)["sample_config"],
                         "重新打开采样总开关不应把单独取消的采样器打开")
        validate_config(_export(m))

    def test_legacy_enabled_false_is_off_and_switching_to_light_clears_it(self):
        cfg = {"config_version": 2,
               "config": {"exp_ctx": {"exp_name": "t", "platform": "pixel"},
                          "backend": {"name": "prepare_only", "config": {}}},
               "sample_config": {"enabled": False, "vmstat": {}}}
        from exp_framework.ui import config_model as cm
        m = cm.ConfigTreeModel()
        m.load(cfg)
        self.assertEqual(m.sampling_mode(), "off")
        self.assertNotEqual(m.find_path("sample_config").checked, Qt.Checked)
        self.assertTrue(m.set_sampling_mode("light"))
        out = _export(m)["sample_config"]
        self.assertIs(out["enabled"], True)
        self.assertEqual(out["mode"], "light")
        validate_config(_export(m))

    def test_a_config_without_sample_config_can_still_get_a_mode(self):
        cfg = {"config_version": 2,
               "config": {"exp_ctx": {"exp_name": "t", "platform": "pixel"},
                          "backend": {"name": "prepare_only", "config": {}}}}
        from exp_framework.ui import config_model as cm
        m = cm.ConfigTreeModel()
        m.load(cfg)
        self.assertEqual(m.sampling_mode(), "full")
        self.assertIsNone(m.find_path("sample_config"))
        self.assertTrue(m.set_sampling_mode("light"))
        self.assertEqual(_export(m)["sample_config"],
                         {"enabled": True, "mode": "light"})
        validate_config(_export(m))


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class ConfigPanelSamplingModeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_combo_reflects_and_sets_the_mode(self):
        from exp_framework.ui.config_panel import ConfigPanel
        path = ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json"
        panel = ConfigPanel()
        self.addCleanup(panel.close)
        panel.load(json.loads(path.read_text(encoding="utf-8")), str(path))
        self.assertEqual(panel.mode_combo.currentText(), "full")
        panel.mode_combo.setCurrentText("light")
        self.assertEqual(panel.model.sampling_mode(), "light")
        self.assertEqual(panel.model.prune_to_config()["sample_config"]["mode"], "light")
        panel.mode_combo.setCurrentText("off")
        self.assertEqual(panel.model.sampling_mode(), "off")


if __name__ == "__main__":
    unittest.main()
