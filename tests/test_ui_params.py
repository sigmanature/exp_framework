"""UI：包清单 params 里声明的 enum 变成下拉，description/default/候选变成提示。

规格唯一来源是包清单（校验器用同一份），UI 不硬编码候选值。仓库内置的 11 个采样器包都没有 enum，
所以这里用**合成包**——并且走真实的发现/注册路径（EXPF_PLUGIN_DIRS + load_packages），
不是在测试里直接往 MANIFESTS 里塞。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit
    HAVE_QT = True
except Exception:                                        # pragma: no cover
    HAVE_QT = False

from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

SAMPLER_MANIFEST = {
    "description": "合成采样器（UI enum 测试）",
    "runs_on": "host",
    "params": {
        "mode": {"type": "string", "enum": ["fast", "full"], "default": "fast",
                 "description": "采集模式：fast 只采计数器，full 含栈"},
        "level": {"type": "integer", "enum": [1, 2, 4], "default": 2},
        "procs": {"type": "array", "items": {"type": "string", "enum": ["kswapd0", "kcompactd0"]},
                  "description": "要采样的内核线程"},
        "interval_s": {"type": "integer", "default": 5, "description": "采样间隔（秒）"},
    },
}
BACKEND_MANIFEST = {"runs_on": "host", "params": {
    "profile": {"type": "string", "enum": ["light", "heavy"], "description": "负载强度"},
    "rounds": {"type": "integer", "default": 1}}}


def _write_pkg(root: Path, kind: str, name: str, manifest: dict):
    d = root / ("samplers" if kind == "sampler" else "backends") / name
    d.mkdir(parents=True)
    (d / "run.sh").write_text("#!/bin/sh\n")
    (d / "run.sh").chmod(0o755)
    (d / f"{kind}.json").write_text(json.dumps(manifest))


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class UiParamSpecTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ui_params_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        _write_pkg(self.tmp, "sampler", "tsm_ui", SAMPLER_MANIFEST)
        _write_pkg(self.tmp, "backend", "tbk_ui", BACKEND_MANIFEST)
        p = mock.patch.dict(os.environ, {"EXPF_PLUGIN_DIRS": str(self.tmp)})
        p.start()
        self.addCleanup(p.stop)
        self._reload()
        self.addCleanup(self._reload_real)

    def _reload(self):
        from exp_framework.backend import packaged as bp
        from exp_framework.experiment.samplers import packaged as sp
        sp.load_packages()
        bp.load_packages()

    def _reload_real(self):
        os.environ.pop("EXPF_PLUGIN_DIRS", None)
        self._reload()
        from exp_framework.experiment.experiment import REGISTRY
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY
        REGISTRY.pop("tbk_ui", None)
        SAMPLER_REGISTRY.pop("tsm_ui", None)

    def model(self, sample_config=None, backend=None):
        from exp_framework.ui import config_model as cm
        data = {"config_version": 2, "name": "t",
                "config": {"exp_ctx": {"exp_name": "t", "platform": "pixel"},
                           "backend": backend or {"name": "prepare_only", "config": {}}},
                "sample_config": sample_config if sample_config is not None else {}}
        m = cm.ConfigTreeModel()
        m.load(data)
        return m

    def node(self, m, path):
        n = m.find_path(path)
        self.assertIsNotNone(n, path)
        return n

    def editor(self, m, path):
        from exp_framework.ui import config_model as cm
        node = self.node(m, path)
        d = cm.ConfigDelegate()
        idx = m.createIndex(node.row, m.COL_VALUE, node)
        ed = d.createEditor(None, None, idx)
        return d, ed, idx

    # ---------------- 规格查找 ----------------

    def test_spec_is_attached_to_sampler_params_from_the_manifest(self):
        m = self.model({"tsm_ui": {"mode": "fast", "level": 2, "interval_s": 5}})
        self.assertEqual(self.node(m, "sample_config.tsm_ui.mode").spec["enum"], ["fast", "full"])
        self.assertEqual(self.node(m, "sample_config.tsm_ui.level").spec["enum"], [1, 2, 4])
        self.assertIsNone(self.node(m, "sample_config.tsm_ui.interval_s").spec.get("enum"))

    def test_spec_is_attached_to_array_and_its_elements_use_items(self):
        m = self.model({"tsm_ui": {"procs": ["kswapd0", "kcompactd0"]}})
        arr = self.node(m, "sample_config.tsm_ui.procs")
        self.assertEqual(arr.spec["type"], "array")
        el = self.node(m, "sample_config.tsm_ui.procs.[0]")
        self.assertEqual(el.spec["enum"], ["kswapd0", "kcompactd0"], "元素拿 items 的候选")

    def test_backend_package_params_are_found_via_the_backend_name(self):
        m = self.model(backend={"name": "tbk_ui", "config": {"profile": "light", "rounds": 3}})
        self.assertEqual(self.node(m, "config.backend.config.profile").spec["enum"], ["light", "heavy"])
        self.assertIsNone(self.node(m, "config.backend.config.rounds").spec.get("enum"))

    def test_same_param_name_under_a_different_backend_gets_nothing(self):
        m = self.model(backend={"name": "prepare_only", "config": {"profile": "light"}})
        self.assertIsNone(self.node(m, "config.backend.config.profile").spec)

    def test_builtin_samplers_and_unknown_params_have_no_spec(self):
        m = self.model({"trace": {"captures": []}, "tsm_ui": {"not_declared": 1}})
        self.assertIsNone(self.node(m, "sample_config.tsm_ui.not_declared").spec)

    def test_package_without_params_declared_gets_no_spec(self):
        m = self.model({"vmstat": {"interval_s": 3}})     # 仓库里的 vmstat 包声明了 params 但无 enum
        self.assertIsNone(self.node(m, "sample_config.vmstat.interval_s").spec.get("enum"))

    # ---------------- 委托：下拉 ----------------

    def test_enum_param_gets_a_combobox_with_exactly_the_manifest_choices(self):
        m = self.model({"tsm_ui": {"mode": "fast"}})
        _, ed, _ = self.editor(m, "sample_config.tsm_ui.mode")
        self.assertIsInstance(ed, QComboBox)
        self.assertEqual([ed.itemText(i) for i in range(ed.count())], ["fast", "full"])

    def test_non_enum_param_still_gets_a_line_edit(self):
        m = self.model({"tsm_ui": {"interval_s": 5}})
        _, ed, _ = self.editor(m, "sample_config.tsm_ui.interval_s")
        self.assertIsInstance(ed, QLineEdit)

    def test_builtin_bool_still_gets_the_true_false_combo(self):
        m = self.model({"tsm_ui": {"flag": True}})
        _, ed, _ = self.editor(m, "sample_config.tsm_ui.flag")
        self.assertEqual([ed.itemText(i) for i in range(ed.count())], ["false", "true"])

    def test_current_value_is_shown_in_the_combo(self):
        m = self.model({"tsm_ui": {"mode": "full"}})
        d, ed, idx = self.editor(m, "sample_config.tsm_ui.mode")
        d.setEditorData(ed, idx)
        self.assertEqual(ed.currentText(), "full")

    def test_a_value_outside_the_enum_is_kept_visible_not_silently_changed(self):
        m = self.model({"tsm_ui": {"mode": "turbo"}})      # 旧模板/手写：不在候选里
        d, ed, idx = self.editor(m, "sample_config.tsm_ui.mode")
        d.setEditorData(ed, idx)
        self.assertEqual(ed.currentText(), "turbo", "不能悄悄替用户改成 fast")
        self.assertEqual([ed.itemText(i) for i in range(ed.count())], ["turbo", "fast", "full"])
        # 且校验器仍会在入队前拒绝它——UI 不替校验器放行
        cfg = m.prune_to_config()
        cfg["config"]["exp_ctx"]["serial"] = "S"
        with self.assertRaisesRegex(ConfigError, "turbo"):
            validate_config(cfg)

    def test_choosing_an_integer_choice_writes_an_int_not_a_string(self):
        m = self.model({"tsm_ui": {"level": 2}})
        d, ed, idx = self.editor(m, "sample_config.tsm_ui.level")
        d.setEditorData(ed, idx)
        ed.setCurrentIndex(ed.findText("4"))
        d.setModelData(ed, m, idx)
        n = self.node(m, "sample_config.tsm_ui.level")
        self.assertEqual(n.value, 4)
        self.assertIs(type(n.value), int)
        self.assertEqual(m.prune_to_config()["sample_config"]["tsm_ui"]["level"], 4)

    def test_choosing_a_string_choice_updates_the_exported_config(self):
        m = self.model({"tsm_ui": {"mode": "fast"}})
        d, ed, idx = self.editor(m, "sample_config.tsm_ui.mode")
        d.setEditorData(ed, idx)
        ed.setCurrentIndex(ed.findText("full"))
        d.setModelData(ed, m, idx)
        self.assertEqual(m.prune_to_config()["sample_config"]["tsm_ui"]["mode"], "full")

    def test_array_elements_get_the_items_enum_dropdown(self):
        m = self.model({"tsm_ui": {"procs": ["kswapd0"]}})
        _, ed, _ = self.editor(m, "sample_config.tsm_ui.procs.[0]")
        self.assertIsInstance(ed, QComboBox)
        self.assertEqual([ed.itemText(i) for i in range(ed.count())], ["kswapd0", "kcompactd0"])

    def test_backend_enum_param_gets_a_combobox(self):
        m = self.model(backend={"name": "tbk_ui", "config": {"profile": "heavy"}})
        _, ed, _ = self.editor(m, "config.backend.config.profile")
        self.assertEqual([ed.itemText(i) for i in range(ed.count())], ["light", "heavy"])


    def test_appending_to_an_enum_array_defaults_to_the_first_choice_and_keeps_the_dropdown(self):
        m = self.model({"tsm_ui": {"procs": ["kswapd0"]}})
        arr = self.node(m, "sample_config.tsm_ui.procs")
        m.add_list_item(arr)
        new = self.node(m, "sample_config.tsm_ui.procs.[1]")
        self.assertEqual(new.value, "kswapd0", "新元素默认第一个候选，而不是一加就违反 enum 的空串")
        self.assertEqual(new.spec["enum"], ["kswapd0", "kcompactd0"], "新建的元素也要有规格")
        _, ed, _ = self.editor(m, "sample_config.tsm_ui.procs.[1]")
        self.assertIsInstance(ed, QComboBox)
        cfg = m.prune_to_config()
        cfg["config"]["exp_ctx"]["serial"] = "S"
        validate_config(cfg)                                  # 追加后的配置依然合法

    def test_appending_to_a_plain_array_is_unchanged(self):
        m = self.model({"tsm_ui": {"interval_s": 5}, "vmstat": {"keys": ["a"]}})
        arr = self.node(m, "sample_config.vmstat.keys")
        m.add_list_item(arr)
        self.assertEqual(self.node(m, "sample_config.vmstat.keys.[1]").value, "")

    # ---------------- 提示 ----------------

    def _tip(self, m, path):
        node = self.node(m, path)
        idx = m.createIndex(node.row, m.COL_KEY, node)
        return m.data(idx, Qt.ToolTipRole)

    def test_tooltip_shows_description_type_default_and_choices(self):
        m = self.model({"tsm_ui": {"mode": "fast"}})
        tip = self._tip(m, "sample_config.tsm_ui.mode")
        self.assertIn("sample_config.tsm_ui.mode", tip)           # 原有路径提示仍在
        self.assertIn("采集模式：fast 只采计数器", tip)
        self.assertIn("类型 string", tip)
        self.assertIn('默认 "fast"', tip)
        self.assertIn('候选 ["fast", "full"]', tip)

    def test_tooltip_of_array_mentions_element_choices(self):
        m = self.model({"tsm_ui": {"procs": ["kswapd0"]}})
        tip = self._tip(m, "sample_config.tsm_ui.procs")
        self.assertIn("要采样的内核线程", tip)
        self.assertIn("元素候选", tip)

    def test_tooltip_without_a_spec_is_unchanged(self):
        m = self.model({"trace": {"captures": []}})
        tip = self._tip(m, "sample_config.trace")
        self.assertEqual(tip, "sample_config.trace")

    # ---------------- 与现有行为共存 ----------------

    def test_loading_a_real_template_still_works_and_exports_valid_config(self):
        from exp_framework.ui import config_model as cm
        data = json.loads((ROOT / "tests" / "fixtures" / "configs" / "default_memstress_manifest.json").read_text())
        m = cm.ConfigTreeModel()
        m.load(data)
        cfg = m.prune_to_config()
        cfg["config"]["exp_ctx"]["serial"] = "S"
        validate_config(cfg)


@unittest.skipUnless(HAVE_QT, "未安装 PySide6")
class UiPlatformSettingsTest(unittest.TestCase):
    """平台设置也是声明驱动：config.platform.<键> 的提示来自平台自己的 params 声明。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def model(self, platform, settings):
        from exp_framework.ui import config_model as cm
        data = {"config_version": 2, "name": "t",
                "config": {"exp_ctx": {"exp_name": "t", "platform": platform},
                           "backend": {"name": "prepare_only", "config": {}}, "platform": settings},
                "sample_config": {}}
        m = cm.ConfigTreeModel()
        m.load(data)
        return m

    def tip(self, m, path):
        node = m.find_path(path)
        return m.data(m.createIndex(node.row, m.COL_KEY, node), Qt.ToolTipRole)

    def test_pixel_settings_show_their_declared_description(self):
        m = self.model("pixel", {"cooldown": True, "lock_freq": False})
        self.assertIn("冷却", self.tip(m, "config.platform.cooldown"))
        self.assertIn("类型 boolean", self.tip(m, "config.platform.cooldown"))
        self.assertIn("默认 false", self.tip(m, "config.platform.lock_freq"))

    def test_linux_settings_use_the_linux_declaration_not_pixels(self):
        m = self.model("linux", {"cpu_governor": "powersave", "no_turbo": "0"})
        self.assertIn("no_turbo", self.tip(m, "config.platform.no_turbo"))
        self.assertIsNone(m.find_path("config.platform.no_turbo").spec.get("enum"))

    def test_switching_the_platform_in_the_toolbar_swaps_the_declaration(self):
        m = self.model("pixel", {"no_turbo": "1"})
        self.assertIsNone(m.find_path("config.platform.no_turbo").spec, "pixel 没有 no_turbo 这个设置")
        m.sync_runtime_params("S", "linux", "t")
        self.assertIn("no_turbo", self.tip(m, "config.platform.no_turbo"))

    def test_undeclared_key_gets_no_spec(self):
        m = self.model("pixel", {"cooldwon": True})
        self.assertIsNone(m.find_path("config.platform.cooldwon").spec)


class PureHelpersTest(unittest.TestCase):
    """不依赖 Qt 的纯函数（也在没装 PySide6 的环境里可跑——但 config_model 本身 import PySide6，
    所以这里同样需要它；没装则整体跳过）。"""

    @unittest.skipUnless(HAVE_QT, "未安装 PySide6")
    def test_spec_tip_formats(self):
        from exp_framework.ui.config_model import _spec_tip
        self.assertEqual(_spec_tip(None), "")
        self.assertEqual(_spec_tip({}), "")
        self.assertIn("候选 [1, 2]", _spec_tip({"type": "integer", "enum": [1, 2]}))
        self.assertIn("默认 3", _spec_tip({"type": "integer", "default": 3}))

    @unittest.skipUnless(HAVE_QT, "未安装 PySide6")
    def test_param_spec_for_path_edges(self):
        from exp_framework.ui.config_model import param_spec_for_path
        specs = {"sampler:x": {"a": {"type": "integer"}, "arr": {"type": "array", "items": {"type": "string"}}}}
        self.assertEqual(param_spec_for_path("sample_config.x.a", specs), {"type": "integer"})
        self.assertIsNone(param_spec_for_path("sample_config.x.zz", specs))
        self.assertIsNone(param_spec_for_path("sample_config.y.a", specs))
        self.assertIsNone(param_spec_for_path("sample_config.x", specs))            # 采样器本身
        self.assertIsNone(param_spec_for_path("sample_config.x.a.[0]", specs))      # 非数组不会有元素规格
        self.assertEqual(param_spec_for_path("sample_config.x.arr.[3]", specs), {"type": "string"})
        self.assertIsNone(param_spec_for_path("config.backend.config.a", specs))   # 没给后端名
        self.assertIsNone(param_spec_for_path("config.exp_ctx.platform", specs))


if __name__ == "__main__":
    unittest.main()
