#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""expf ui 验收驱动：offscreen 下跑通 UI 主路径 + 截图（供视觉检查）。

隔离：模板用临时目录副本；cursor/run_specs 指向临时文件（EXP_CURSOR_FILE /
EXP_SPEC_ROOT，必须在 import exp_framework 前设置）；ensure_scheduler 打桩
为 no-op（否则会拉起一个指向临时 cursor 的常驻调度器）。
覆盖：
  1. 选模板 -> 树渲染（运行时字段隐藏、name 抽成标题）
  2. 主开关 gated 语义；采样器取消勾选 = 键不存在且导出可入队；包 params 的 enum → 下拉
  3. 过滤
  4. 分区导航（setRootIndex 收窄 / 切回全部）
  5. 250 项长列表展开/滚动压测
  6. 磁盘优先重载（值更新、勾选态保留）
  7. Ctrl+单击 -> 编辑器
  8. 配置面板浮出成独立窗口再停靠回去 -> 模型状态保留
  9. 后台新增/删除模板 -> 列表自动刷新
 10. 队列面板：刷新后展开状态保留；含冒号的设备名身份不被拆错
"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="expf_ui_driver_"))
os.environ["EXP_CURSOR_FILE"] = str(_TMP / "run_cursor.json")
os.environ["EXP_SPEC_ROOT"] = str(_TMP / "run_specs")
os.environ["EXP_HISTORY_FILE"] = str(_TMP / "history.json")
# 窗口 closeEvent 会把布局写进 QSettings（~/.config/expf/ui.conf）；驱动必须用临时配置目录，不能动用户真实的窗口布局。
# 必须在 PySide6 被使用前设置（Qt 在第一次构造 QSettings 时解析路径并缓存）。
os.environ["XDG_CONFIG_HOME"] = str(_TMP / "config")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import exp_framework.scheduler as _sched  # noqa: E402
_sched.ensure_scheduler = lambda *a, **k: True

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from exp_framework.ui.main_window import LAYOUT_VERSION, MainWindow  # noqa: E402
from exp_framework.ui.theme import apply_theme  # noqa: E402
from exp_framework.utils import exp_lock  # noqa: E402

OUT = Path("/tmp/opencode/expf_ui")
OUT.mkdir(parents=True, exist_ok=True)
REPO_TPL = Path(__file__).resolve().parents[1] / "config"
failures = []


def check(name: str, cond: bool, detail: str = ""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        failures.append(name)


app = QApplication.instance() or QApplication([])
apply_theme(app)

# 设备候选的“在线”部分来自真实 adb；验收驱动不碰真实设备，历史部分用临时 cursor 种子。
MainWindow._probe_devices_async = lambda self, manual=False: None
for _platform, _device in (("pixel", "HIST_ADB_1"), ("linux", "hist@host")):
    exp_lock.exp_lock_enqueue(_platform, _device, {
        "exp_id": f"seed_{_platform}", "out_base": str(_TMP),
        "run_dir": str(_TMP / f"seed_{_platform}"), "config_path": "",
        "agent_tool": "driver"})

win = MainWindow()
win.resize(1680, 980)
win._default_layout()  # 不受真实用户保存的布局影响
win.show()
app.processEvents()

# 0. 设备下拉：历史设备从 run_cursor 自动出现，换传输会记住各自的设备
check("device dropdown lists adb history from run_cursor",
      "HIST_ADB_1" in [win.serial_combo.itemText(i)
                       for i in range(win.serial_combo.count())])
check("adb history is selected when nothing was probed",
      win.serial_combo.currentText() == "HIST_ADB_1",
      win.serial_combo.currentText())
win._on_transport_chosen("ssh")
app.processEvents()
check("switching to ssh lists linux history and picks it",
      [win.serial_combo.itemText(i) for i in range(win.serial_combo.count())] == ["hist@host"]
      and win.serial_combo.currentText() == "hist@host",
      f"{win.serial_combo.currentText()} / {[win.serial_combo.itemText(i) for i in range(win.serial_combo.count())]}")
win._on_transport_chosen("adb")
app.processEvents()
check("switching back restores the adb device",
      win.serial_combo.currentText() == "HIST_ADB_1", win.serial_combo.currentText())

tp, cp, m = win.template_panel, win.config_panel, win.model
tpl_dir = _TMP / "templates"
tpl_dir.mkdir()
shutil.copy(REPO_TPL / "default_memstress_manifest.json", tpl_dir)
shutil.copy(REPO_TPL / "default_sample_config.json", tpl_dir)
tp.set_directory(tpl_dir)
app.processEvents()


def select_template(name: str) -> int:
    for i in range(tp.list.count()):
        if Path(tp.list.item(i).data(Qt.UserRole)).name == name:
            tp.list.setCurrentRow(i)
            app.processEvents()
            return i
    return -1


# 1. 选模板 + 运行时字段隐藏 + 标题
row = select_template("default_memstress_manifest.json")
check("template listed", row >= 0)
check("template loaded", win.current_template_path is not None and
      m.rowCount() > 0, f"rows={m.rowCount()}")
QTest.qWait(400)
tops = [m.index(i, 1).data() for i in range(m.rowCount())]
check("no legacy/runtime keys in the template", not ({"status", "samples", "start_host_ts",
      "end_host_ts", "packages_resolved", "sample_errors", "_template", "serial"} & set(tops)),
      f"tops={tops}")
check("name extracted as title", "name" not in tops and m.name() != ""
      and cp.title_label.text() == m.name(), f"title={m.name()[:40]!r}")
check("preview carries name", win.build_submit_config().get("name") == m.name())
win.capture_screenshot(str(OUT / "stage1_default.png"))

# 2. 主开关 / 子域
sc = m.find_path("sample_config")
check("master gated", sc is not None and sc.gated)
m.set_checked(sc, Qt.Unchecked)
check("master off = enabled:false",
      win.build_submit_config()["sample_config"] == {"enabled": False})
m.set_checked(sc, Qt.Checked)
check("master on",
      win.build_submit_config()["sample_config"].get("enabled") is True)


def dig(d, path):
    for seg in path.split("."):
        d = d[seg]
    return d


# 采样器没有各自的 enabled 开关：键存在才启用 → 取消勾选 = 导出里没有该键，
# 且导出结果必须仍能通过入队校验（回归：曾给 cycle_sample 注入 enabled 被校验器拒绝）。
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

sub = next((c for c in sc.children if c.key not in ("enabled", "cycle_sample") and c.children), None)
if sub is None:
    check("sampler uncheck (skip)", True, "模板无采样器")
else:
    m.set_checked(sub, Qt.Unchecked)
    out_cfg = win.build_submit_config()
    check("sampler off = key absent", sub.key not in out_cfg["sample_config"],
          f"{sub.key}")
    check("master unaffected by sampler off", out_cfg["sample_config"].get("enabled") is True)
    try:
        validate_config(out_cfg)
        ok_v, why = True, ""
    except ConfigError as exc:
        ok_v, why = False, str(exc)[:200]
    check("export after uncheck passes enqueue validation", ok_v, why)
    m.set_checked(sub, Qt.Checked)
    try:
        validate_config(win.build_submit_config())
        ok_v, why = True, ""
    except ConfigError as exc:
        ok_v, why = False, str(exc)[:200]
    check("export untouched passes enqueue validation", ok_v, why)
    check("no injected enabled in sampler sections",
          all("enabled" not in v for k, v in win.build_submit_config()["sample_config"].items()
              if isinstance(v, dict)))

# 2b. 包清单 params 的 enum → 下拉（合成包走真实发现路径；仓库内置包都没有 enum）
import json as _json  # noqa: E402
from PySide6.QtWidgets import QComboBox  # noqa: E402
from exp_framework.ui.config_model import ConfigDelegate  # noqa: E402

_plug = _TMP / "plugins" / "samplers" / "drv_enum"
_plug.mkdir(parents=True)
(_plug / "run.sh").write_text("#!/bin/sh\n")
(_plug / "sampler.json").write_text(_json.dumps({"runs_on": "host", "params": {
    "mode": {"type": "string", "enum": ["fast", "full"], "description": "采集模式"}}}))
os.environ["EXPF_PLUGIN_DIRS"] = str(_TMP / "plugins")
from exp_framework.experiment.samplers import packaged as _sp  # noqa: E402
_sp.load_packages()
_data = _json.loads((tpl_dir / "default_memstress_manifest.json").read_text())
_data["sample_config"]["drv_enum"] = {"mode": "fast"}
m.load(_data)
_node = m.find_path("sample_config.drv_enum.mode")
check("enum spec attached from the manifest", _node is not None and _node.spec
      and _node.spec.get("enum") == ["fast", "full"])
_ed = ConfigDelegate().createEditor(None, None, m.createIndex(_node.row, m.COL_VALUE, _node))
check("enum param edits with a dropdown of exactly the manifest choices",
      isinstance(_ed, QComboBox) and [_ed.itemText(i) for i in range(_ed.count())] == ["fast", "full"])
_tip = m.data(m.createIndex(_node.row, m.COL_KEY, _node), Qt.ToolTipRole)
check("tooltip carries the description and choices", "采集模式" in _tip and "候选" in _tip, _tip.replace("\n", " | ")[:80])
del os.environ["EXPF_PLUGIN_DIRS"]
_sp.load_packages()
from exp_framework.experiment.sampler import SAMPLER_REGISTRY as _SR  # noqa: E402
_SR.pop("drv_enum", None)
m.load(_json.loads((tpl_dir / "default_memstress_manifest.json").read_text()))   # 还原给后续步骤

# 3. 过滤
cp.filter_edit.setText("burst")
QTest.qWait(300)
check("filter hits", cp.proxy.rowCount() >= 1)
win.capture_screenshot(str(OUT / "stage2_filter.png"))
cp.filter_edit.setText("")
QTest.qWait(250)

# 4. 分区导航
labels = [cp.section_list.item(i).text() for i in range(cp.section_list.count())]
check("sections listed", labels[0] == "全部字段" and
      any(s.startswith("backend") for s in labels), f"{labels}")
check("absent sections omitted", not any(
    s.startswith(p) for s in labels
    for p in ("precondition", "sysctl_nodes", "boot_params")), f"{labels}")
full_root = cp.tree.rootIndex()
cp.select_section("backend")
app.processEvents()
node = m.node_from_index(cp.proxy.mapToSource(cp.tree.rootIndex()))
check("tree narrowed to backend", node is not None and
      node.path() == "config.backend")
check("section subtitle", "config.backend" in cp.section_label.text())
win.capture_screenshot(str(OUT / "stage2b_section.png"))
cp.select_section("全部字段")
app.processEvents()
check("back to full tree", cp.tree.rootIndex() == full_root)

# 5. 长列表压测
big = tpl_dir / "zz_biglist_tmp.json"
big.write_text(json.dumps({
    "name": "perf fixture", "serial": None,
    "config": {"backend": {"name": "memstress", "config": {}},
               "exp_ctx": {"platform": "pixel"}},
    "sample_config": {},
    "biglist": [f"k{i}" for i in range(250)]}, ensure_ascii=False))
tp.poll()
app.processEvents()
check("big template listed", select_template("zz_biglist_tmp.json") >= 0)
bl = m.find_path("biglist")
check("biglist found", bl is not None and len(bl.children) == 250)
t0 = time.perf_counter()
cp.tree.expandAll()
app.processEvents()
check("expand 250 rows", time.perf_counter() - t0 < 1.0)
sb = cp.tree.verticalScrollBar()
t2 = time.perf_counter()
sb.setValue(sb.maximum()); app.processEvents()
sb.setValue(0); app.processEvents()
check("scroll roundtrip cheap", time.perf_counter() - t2 < 0.3)

# 6. 磁盘优先重载
tpl_path = Path(win.current_template_path)
data = json.loads(tpl_path.read_text(encoding="utf-8"))
data["biglist"][7] = "CHANGED_ON_DISK"
data["new_top"] = {"a": 1}
tpl_path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
m.set_checked(m.find_path("biglist").children[0], Qt.Unchecked)
os.utime(tpl_path, (win._tpl_mtime + 5, win._tpl_mtime + 5))
win._poll_template_mtime()
cfg_bl = win.build_submit_config()["biglist"]
check("disk-first reload value", "CHANGED_ON_DISK" in cfg_bl
      and "new_top" in win.build_submit_config() and len(cfg_bl) == 249)
check("reload keeps checks",
      m.find_path("biglist").children[0].checked == Qt.Unchecked)
big.unlink()
tp.poll()
app.processEvents()

# 7. Ctrl+单击 -> 编辑器
opened = []
tp.open_in_editor.disconnect()
tp.open_in_editor.connect(opened.append)
row = select_template("default_memstress_manifest.json")
QTest.mouseClick(tp.list.viewport(), Qt.LeftButton, Qt.ControlModifier,
                 tp.list.visualItemRect(tp.list.item(row)).center())
app.processEvents()
check("ctrl+click opens editor",
      opened == [str(tpl_dir / "default_memstress_manifest.json")],
      f"{opened}")

# 8. 配置面板浮出 / 停靠
probe_before = m.find_path("config.backend.config.burst_size").checked
win.dock_config.setFloating(True)
app.processEvents()
check("config floats as own window", win.dock_config.isFloating()
      and win.dock_config.isVisible())
win.dock_config.resize(1100, 900)
app.processEvents()
win.dock_config.grab().save(str(OUT / "stage4_floating.png"))
win.dock_config.setFloating(False)
app.processEvents()
check("config docked back", not win.dock_config.isFloating())
check("state kept after float",
      m.find_path("config.backend.config.burst_size").checked == probe_before)
win.dock_queue.close()
app.processEvents()
check("closed panel restorable from 视图 menu",
      not win.dock_queue.isVisible()
      and win.dock_queue.toggleViewAction().isCheckable())
win.dock_queue.toggleViewAction().trigger()
app.processEvents()
check("panel restored", win.dock_queue.isVisible())

# 9. 后台新增/删除模板
before = tp.list.count()
new_tpl = tpl_dir / "zz_backend_new_config.json"
new_tpl.write_text(json.dumps({
    "name": "后台由模型写入的模板", "serial": None,
    "config": {"backend": {"name": "memstress", "config": {}},
               "exp_ctx": {"exp_name": "backend_new", "platform": "pixel"}},
    "sample_config": {}}, ensure_ascii=False))
os.utime(new_tpl, (time.time() + 3, time.time() + 3))
tp.poll()
app.processEvents()
check("dir poll adds template", tp.list.count() == before + 1)
check("selection preserved", (tp.current_path() or "").endswith(
    "default_memstress_manifest.json"))
check("new item has backend badge", any(
    "✓ memstress" in tp.list.item(i).toolTip()
    and tp.list.item(i).text() == "zz_backend_new_config"
    for i in range(tp.list.count())))
tp.backend_combo.setCurrentIndex(tp.backend_combo.findData("memstress"))
check("backend filter hides fragments", all(
    tp.list.item(i).isHidden() for i in range(tp.list.count())
    if tp.list.item(i).text() == "default_sample_config"))
tp.backend_combo.setCurrentIndex(0)
new_tpl.unlink()
tp.poll()
check("dir poll removes template", tp.list.count() == before)

# 10. 队列面板：展开状态跨刷新保留 + 含冒号设备名
qp = win.queue_panel
dev = "127.0.0.1:16533"
for i in range(2):
    exp_lock.exp_lock_enqueue("cvd", dev, {
        "exp_id": f"q{i}", "out_base": str(_TMP), "run_dir": str(_TMP / f"q{i}"),
        "config_path": "", "agent_tool": "driver"})
qp.refresh()
dev_item = qp.tree.topLevelItem(0)
check("device row with colon", dev_item is not None and
      dev in dev_item.text(0), dev_item.text(0) if dev_item else "")
check("active device expanded by default", dev_item.isExpanded()
      and dev_item.childCount() == 2)
dev_item.setExpanded(False)          # 用户收起
exp_lock.exp_lock_enqueue("cvd", dev, {
    "exp_id": "q2", "out_base": str(_TMP), "run_dir": str(_TMP / "q2"),
    "config_path": "", "agent_tool": "driver"})
qp.refresh()                          # 数据变化 -> 整树重建
dev_item = qp.tree.topLevelItem(0)
check("user collapse survives rebuild", not dev_item.isExpanded()
      and dev_item.childCount() == 3)
dev_item.setExpanded(True)            # 用户展开
qp.tree.setCurrentItem(dev_item.child(1))
exp_lock.exp_lock_cancel("cvd", dev, "q0")
qp.refresh()
dev_item = qp.tree.topLevelItem(0)
check("user expand survives rebuild", dev_item.isExpanded())
cur = qp.tree.currentItem()
check("selection survives rebuild",
      cur is not None and cur.text(0) == "q1", cur.text(0) if cur else "")
stops = []
qp.stop_requested.disconnect()
qp.stop_requested.connect(lambda *a: stops.append(a))
qp.btn_stop.click()
check("stop identity not split on colon",
      stops == [("cvd", dev, "q1")], f"{stops}")
dock = win.dock_queue
dock.show(); dock.raise_(); app.processEvents()
win.capture_screenshot(str(OUT / "stage5_queue.png"))

# 11. 误关全部面板：出现空状态恢复入口；存档全关时重启自动回默认；重置恢复
check("empty state hidden normally", not win._empty_state.isVisible())
for d in win._docks:
    d.close()
app.processEvents()
check("empty state shown when all closed", win._empty_state.isVisible())
win.capture_screenshot(str(OUT / "stage6_empty.png"))
saved_state = win.settings.value("layout/state")
win.settings.setValue("layout/state", win.saveState(LAYOUT_VERSION))  # 模拟全关后退出
win2 = MainWindow()
app.processEvents()
check("restart with all-closed state falls back to default",
      all(not d.isHidden() for d in win2._docks))
win2.deleteLater()
if saved_state is None:
    win.settings.remove("layout/state")
else:
    win.settings.setValue("layout/state", saved_state)
win.act_reset_layout.trigger()
app.processEvents()
check("reset layout restores all panels",
      all(d.isVisible() for d in win._docks if d is not win.dock_audit)
      and not win._empty_state.isVisible())
check("reset has shortcut",
      win.act_reset_layout.shortcut().toString() == "Ctrl+Shift+R")

shutil.rmtree(_TMP, ignore_errors=True)
print("=" * 50)
if failures:
    print(f"DRIVER FAILED: {failures}")
    sys.exit(1)
print("DRIVER ALL PASS")
