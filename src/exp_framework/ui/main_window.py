"""expf ui 主窗：只做组装——工具栏（运行参数 + 动作）+ 五个可停靠面板。

面板（每个都是自包含 QWidget，放进 QDockWidget；可拖动、浮出成独立窗口、
关闭后从"视图"菜单找回；布局随 QSettings 持久化）：
  模板库 TemplatePanel · 配置 ConfigPanel · 最终 JSON PreviewPanel ·
  运行队列 QueuePanel · 运行审计 AuditPanel
面板之间不互相引用，全部经主窗用信号连线。

架构边界（与 runner/exp_lock/调度器的协议，v2）：
- 队列/调度完全由 exp_lock（cursor 纯状态）+ scheduler（唯一 spawn 者）
  负责；GUI 只是消费者：入队 = exp_lock_enqueue，看板 = 只读 exp_lock_list。
- GUI 打开时 ensure_scheduler() 幂等拉起调度器；窗口关闭不影响队列推进。
- 写 run_cursor.json 一律走 exp_lock API（硬规范）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QSettings, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog,
                               QDialogButtonBox, QDockWidget, QFileDialog,
                               QFormLayout, QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QMainWindow, QMessageBox,
                               QPushButton, QSizePolicy, QToolBar,
                               QToolButton, QVBoxLayout, QWidget)

from exp_framework.ui.audit_panel import AuditPanel
from exp_framework.ui.config_panel import ConfigPanel
from exp_framework.ui.shortcuts import ShortcutDialog, load as load_shortcuts, primary as primary_shortcut
from exp_framework.ui.preview_panel import PreviewPanel
from exp_framework.ui.queue_panel import QueuePanel
from exp_framework.ui import target_logic as tl
from exp_framework.ui.target_panel import (ConnectionOptionsDialog, TargetStrip, bridge,
                                           run_connection_test)
from exp_framework.ui.registry import validate_case_platform
from exp_framework.ui.template_panel import TemplatePanel
from exp_framework.ui.theme import apply_theme

REPO_ROOT = Path(__file__).resolve().parents[3]
LAYOUT_VERSION = 2  # 面板集合/objectName 变化时 +1，旧布局自动作废（2：新增 toolbar_target 工具栏）

def sanitize_name(s: str, fallback: str = "run") -> str:
    s = re.sub(r"[^A-Za-z0-9_-]", "", str(s))[:48]
    return s or fallback


class SettingsDialog(QDialog):
    """首选项。编辑器命令存在**共享偏好文件**（~/.config/expf/preferences.json，expf CLI 与 log_view 共用，
    校验/来源/占位符都来自 utils/preferences.SCHEMA）；模板目录/默认输出目录是本界面私有的，存 QSettings。"""

    def __init__(self, parent, settings):
        super().__init__(parent)
        self.setWindowTitle("expf ui 首选项")
        self.settings = settings
        self.setMinimumWidth(720)
        form = QFormLayout(self)
        self._build_editor_rows(form)
        self.tpl_edit = QLineEdit(settings.value(
            "template_dir", str(REPO_ROOT / "config")))
        form.addRow("模板目录", self.tpl_edit)
        self.out_edit = QLineEdit(settings.value(
            "out_base", str(Path.home() / "expf_out")))
        browse = QPushButton("...")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.out_edit, 1)
        row.addWidget(browse)
        form.addRow("默认输出基础目录", row)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        form.addRow(btns)

    # ---- 编辑器（共享偏好）----

    EDITOR_KEYS = (("editor.command", "editor_edit", "打开文件的命令"),
                   ("editor.dir_command", "dir_edit", "打开目录的命令"))

    def _build_editor_rows(self, form) -> None:
        from exp_framework.utils import preferences as P
        self.P = P
        try:
            self._user = dict(P.load_user())
            self._load_error = ""
        except P.PreferencesError as exc:            # 偏好文件坏了：说出来，不假装一切正常
            self._user, self._load_error = {}, str(exc)
        if self._load_error:
            err = QLabel(self._load_error)
            err.setStyleSheet("color:#b00020")
            err.setWordWrap(True)
            form.addRow(err)
        hint = QLabel("占位符 {file} 文件、{line} 行号、{dir} 所在目录；不经 shell。例: code --goto {file}:{line}。"
                      "留空 = 不设置，回退 $VISUAL → $EDITOR → code。同一份文件 expf CLI 与 log_view 也在用。")
        hint.setWordWrap(True)
        form.addRow(hint)
        for key, attr, label in self.EDITOR_KEYS:
            edit = QLineEdit(str(self._user.get(key, "")))
            setattr(self, attr, edit)
            effective, status, btn = QLabel(), QLabel(), QPushButton("测试打开")
            effective.setWordWrap(True)
            status.setWordWrap(True)
            setattr(self, attr.replace("_edit", "_effective"), effective)
            setattr(self, attr.replace("_edit", "_status"), status)
            setattr(self, attr.replace("_edit", "_test_btn"), btn)
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            row.addWidget(btn)
            form.addRow(label, row)
            form.addRow("", effective)
            form.addRow("", status)
            edit.textChanged.connect(self._refresh_editor_preview)
            btn.clicked.connect(lambda _=False, k=key: self._test_open(k))
        self._refresh_editor_preview()

    def _preview_user(self) -> dict:
        """按对话框里当前输入拼出“如果现在保存”的用户层（空 = 不设置）。"""
        user = dict(self._user)
        for key, attr, _ in self.EDITOR_KEYS:
            text = getattr(self, attr).text().strip()
            if text:
                user[key] = text
            else:
                user.pop(key, None)
        return user

    def _refresh_editor_preview(self) -> None:
        P = self.P
        for key, attr, _ in self.EDITOR_KEYS:
            text = getattr(self, attr).text().strip()
            eff_lbl = getattr(self, attr.replace("_edit", "_effective"))
            problem = P.template_problem(text) if text else None
            if problem:
                eff_lbl.setText(f"✗ {problem}")
                eff_lbl.setStyleSheet("color:#b00020")
                continue
            try:
                vals = P.resolve(user=self._preview_user())
                ec = P.effective_dir_editor(vals) if key == "editor.dir_command" else P.effective_editor(vals)
                msg = f"保存后实际使用: {ec.template}    ← {ec.origin}"
                v = vals[key]
                if text and v.origin in ("env", "cli"):
                    msg += f"\n⚠ 这个值会被 {v.where()} 覆盖，保存了也不会生效"
                eff_lbl.setText(msg)
                eff_lbl.setStyleSheet("color:#555")
            except P.PreferencesError as exc:
                eff_lbl.setText(f"✗ {exc}")
                eff_lbl.setStyleSheet("color:#b00020")

    def _test_open(self, key: str) -> None:
        """测试打开：用**对话框里当前输入**（未保存也行）打开一个测试文件/目录，把运行的命令和结果写在下面。"""
        P = self.P
        attr = dict((k, a) for k, a, _ in self.EDITOR_KEYS)[key]
        status = getattr(self, attr.replace("_edit", "_status"))
        text = getattr(self, attr).text().strip()
        problem = P.template_problem(text) if text else None
        if problem:
            status.setText(f"✗ {problem}")
            status.setStyleSheet("color:#b00020")
            return
        target, line = P.open_test_target(directory=(key == "editor.dir_command"))
        vals = P.resolve(user=self._preview_user())
        res = P.open_target(str(target), line, wait_s=2.0, prefs=vals)
        status.setText(res.describe())
        status.setStyleSheet("color:#1b7f3b" if res.ok else "color:#b00020")

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "输出基础目录",
                                             self.out_edit.text())
        if d:
            self.out_edit.setText(d)

    def accept(self):
        P = self.P
        for key, attr, label in self.EDITOR_KEYS:           # 先校验再写，任何一项不合法都不关窗、不写盘
            text = getattr(self, attr).text().strip()
            problem = P.template_problem(text) if text else None
            if problem:
                QMessageBox.critical(self, "首选项", f"{label}: {problem}")
                return
        try:
            for key, attr, _ in self.EDITOR_KEYS:
                text = getattr(self, attr).text().strip()
                if text:
                    P.set_user(key, text)
                elif key in self._user:
                    P.unset_user(key)
        except P.PreferencesError as exc:
            QMessageBox.critical(self, "首选项", str(exc))
            return
        self.settings.setValue("template_dir", self.tpl_edit.text().strip())
        self.settings.setValue("out_base", self.out_edit.text().strip())
        super().accept()


class MainWindow(QMainWindow):
    devices_ready = Signal(list)  # adb devices 刷新完成（子线程 -> 主线程）

    def __init__(self):
        super().__init__()
        self.setWindowTitle("expf — exp_framework 实验工作台")
        self.resize(1680, 980)
        self.settings = QSettings("expf", "ui")
        self._tpl_default: Dict[str, str] = {}
        self._tpl_mtime: Optional[float] = None
        # 测试目标（传输）：由“测试目标”区域独占，不在配置树里；提交/预览/另存为模板时注入 config.transport
        self._transport_name = ""
        self._transport_settings: Dict[str, Any] = {}
        self._transport_explicit = False        # 用户点过卡片或设过选项；否则传输跟着平台的默认走
        self._test_token: object = object()

        # ---- 面板 ----
        self.template_panel = TemplatePanel()
        self.config_panel = ConfigPanel()
        self.preview_panel = PreviewPanel()
        self.queue_panel = QueuePanel()
        self.audit_panel = AuditPanel()
        self.model = self.config_panel.model  # 便捷引用（驱动/测试用）

        self._build_toolbar()
        self._build_docks()
        self._build_menu()
        self._wire()
        self._restore_layout()
        self._apply_shortcuts()

        self.preview_timer = QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.setInterval(200)
        self.preview_timer.timeout.connect(self._refresh_preview)
        # 平台下拉启动时就显示着第一项（pixel）。把它记作“用户没动过的默认”：否则第一个模板的 exp_ctx.platform 永远
        # 比不过任何东西、被当成“用户改过”而忽略（打开 cvd / linux 模板仍停在 pixel，导出时工具栏还会覆盖模板的平台）
        self._tpl_default = {"platform": self.platform_combo.currentText(), "exp_name": ""}
        # 还没载入任何模板时也要有一个选中的传输（跟着当前平台的默认），否则卡片全灰、设备输入没提示
        self._set_transport(tl.default_transport(self.platform_combo.currentText().strip()) or "adb", {}, explicit=False)

        self.template_panel.set_directory(self._template_dir())

        # 打开即确保调度器在跑（幂等；调度器管队列，GUI 只是消费者）
        from exp_framework.scheduler import ensure_scheduler
        ensure_scheduler()

        self.monitor = QTimer(self)
        self.monitor.setInterval(2000)
        self.monitor.timeout.connect(self._monitor_tick)
        self.monitor.start()
        self._monitor_tick()

    @property
    def current_template_path(self) -> Optional[str]:
        return self.config_panel.path

    # ---------------- 构建 ----------------

    def _build_toolbar(self) -> None:
        tbt = QToolBar("测试目标")
        tbt.setObjectName("toolbar_target")
        tbt.setMovable(False)
        self.target_strip = TargetStrip()
        tbt.addWidget(self.target_strip)
        self.addToolBar(tbt)
        self.addToolBarBreak()               # 卡片一整排，运行参数在它下面一排

        tb = QToolBar("运行参数")
        tb.setObjectName("toolbar_main")
        tb.setMovable(False)
        self.addToolBar(tb)

        tb.addWidget(QLabel("设备"))
        self.serial_combo = QComboBox()
        self.serial_combo.setEditable(True)
        self.serial_combo.setMinimumWidth(180)
        tb.addWidget(self.serial_combo)
        refresh_btn = QToolButton()
        refresh_btn.setText("⟳")
        refresh_btn.setToolTip("刷新 adb devices")
        refresh_btn.clicked.connect(self._refresh_devices)
        self._refresh_action = tb.addWidget(refresh_btn)         # 只有 adb 能枚举设备，其它传输隐藏它

        tb.addWidget(QLabel("平台"))
        self.platform_combo = QComboBox()
        self.platform_combo.setEditable(True)
        self.platform_combo.addItems(["pixel", "cvd"])
        self.platform_combo.setMinimumWidth(110)
        tb.addWidget(self.platform_combo)

        tb.addWidget(QLabel("实验名"))
        self.exp_name_edit = QLineEdit()
        self.exp_name_edit.setMinimumWidth(180)
        self.exp_name_edit.setPlaceholderText("exp_id 前缀")
        tb.addWidget(self.exp_name_edit)

        tb.addWidget(QLabel("输出"))
        self.out_edit = QLineEdit(self.settings.value(
            "out_base", str(Path.home() / "expf_out")))
        self.out_edit.setMinimumWidth(220)
        tb.addWidget(self.out_edit)
        browse = QToolButton()
        browse.setText("…")
        browse.clicked.connect(self._browse_out)
        tb.addWidget(browse)

        tb.addSeparator()
        for text, tip, slot in (
                ("用编辑器打开", "用外部编辑器打开当前模板", self._open_editor),
                ("重新加载", "从磁盘重载当前模板（勾选态保留，值以磁盘为准）",
                 self._reload_template_from_disk),
                ("另存为模板", "把当前勾选/编辑结果存为新模板", self._save_as_template),
                ("设置", "编辑器 / 模板目录 / 输出目录", self._open_settings)):
            act = QAction(text, self)
            act.setToolTip(tip)
            act.triggered.connect(slot)
            tb.addAction(act)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        act_run = QAction("入队运行", self)
        self.act_run = act_run
        act_run.setToolTip("按当前最终配置入队（设备空闲时调度器自动拉起）")
        act_run.triggered.connect(self._enqueue)
        tb.addAction(act_run)
        tb.widgetForAction(act_run).setObjectName("primary")

        self.platform_label = QLabel("平台: -")
        self.platform_label.setToolTip(
            "当前选择的平台（exp_ctx.platform）：队列键与平台驱动都由它决定")
        self.statusBar().addPermanentWidget(self.platform_label)

    def _make_dock(self, title: str, name: str, widget: QWidget) -> QDockWidget:
        dock = QDockWidget(title, self)
        dock.setObjectName(name)  # saveState/restoreState 以 objectName 识别
        dock.setWidget(widget)
        dock.setFeatures(QDockWidget.DockWidgetMovable
                         | QDockWidget.DockWidgetFloatable
                         | QDockWidget.DockWidgetClosable)
        return dock

    def _build_docks(self) -> None:
        # 无中央控件：五块全部是停靠面板，任一块都可浮出成独立窗口
        self.setDockNestingEnabled(True)
        self.setDockOptions(QMainWindow.AnimatedDocks
                            | QMainWindow.AllowNestedDocks
                            | QMainWindow.AllowTabbedDocks)
        self.dock_templates = self._make_dock("模板库", "dock_templates",
                                              self.template_panel)
        self.dock_config = self._make_dock("配置", "dock_config",
                                           self.config_panel)
        self.dock_preview = self._make_dock("最终 JSON", "dock_preview",
                                            self.preview_panel)
        self.dock_queue = self._make_dock("运行队列", "dock_queue",
                                          self.queue_panel)
        self.dock_audit = self._make_dock("运行审计", "dock_audit",
                                          self.audit_panel)
        self._docks = [self.dock_templates, self.dock_config,
                       self.dock_preview, self.dock_queue, self.dock_audit]
        self._default_layout()

    def _default_layout(self) -> None:
        """默认布局：模板库 | 配置(上)+JSON(下) | 队列/审计(标签页)。"""
        for d in self._docks:
            d.setFloating(False)
            self.addDockWidget(Qt.LeftDockWidgetArea, d)
            d.show()
        self.splitDockWidget(self.dock_templates, self.dock_config,
                             Qt.Horizontal)
        self.splitDockWidget(self.dock_config, self.dock_queue, Qt.Horizontal)
        self.splitDockWidget(self.dock_config, self.dock_preview, Qt.Vertical)
        self.tabifyDockWidget(self.dock_queue, self.dock_audit)
        self.dock_queue.raise_()
        self.resizeDocks([self.dock_templates, self.dock_config,
                          self.dock_queue], [260, 820, 560], Qt.Horizontal)
        self.resizeDocks([self.dock_config, self.dock_preview], [640, 260],
                         Qt.Vertical)

    def _build_menu(self) -> None:
        view = self.menuBar().addMenu("视图")
        for d in self._docks:
            view.addAction(d.toggleViewAction())
            d.toggleViewAction().toggled.connect(self._update_empty_state)
        view.addSeparator()
        self.act_reset_layout = view.addAction("重置布局", self._reset_layout)
        self.act_reset_layout.setShortcut("Ctrl+Shift+R")
        self.addAction(self.act_reset_layout)  # 菜单栏不可见时快捷键照样生效
        view.addAction("快捷键…", self._edit_shortcuts)

        # 空状态：全部面板被关掉时占据中央，给出恢复入口。平时隐藏——隐藏的
        # 中央控件在 QMainWindow 布局里不占空间，面板照常铺满。
        empty = QWidget()
        elay = QVBoxLayout(empty)
        elay.addStretch(1)
        msg = QLabel("所有面板都已关闭")
        msg.setObjectName("title")
        msg.setAlignment(Qt.AlignCenter)
        elay.addWidget(msg)
        hint = QLabel("可在「视图」菜单单独打开某个面板，或恢复默认布局（Ctrl+Shift+R）")
        hint.setObjectName("hint")
        hint.setAlignment(Qt.AlignCenter)
        elay.addWidget(hint)
        btn = QPushButton("恢复默认布局")
        btn.setObjectName("primary")
        btn.clicked.connect(self._reset_layout)
        brow = QHBoxLayout()
        brow.addStretch(1)
        brow.addWidget(btn)
        brow.addStretch(1)
        elay.addLayout(brow)
        elay.addStretch(2)
        self._empty_state = empty
        self.setCentralWidget(empty)
        empty.hide()

    def _any_panel_open(self) -> bool:
        # 用 isHidden（显式关闭标记）而非 toggleViewAction().isChecked()：
        # 后者在窗口首次 show 之前不同步，启动时会误报"全部关闭"。
        # 标签页里被遮住的面板不算关闭，且同组至少一个非 hidden，判断不受影响。
        return any(not d.isHidden() for d in self._docks)

    def _update_empty_state(self, *_args) -> None:
        self._empty_state.setVisible(not self._any_panel_open())

    def _reset_layout(self) -> None:
        self._default_layout()
        self._update_empty_state()
        self.statusBar().showMessage("已恢复默认布局", 3000)

    def _apply_shortcuts(self) -> None:
        self.act_reset_layout.setShortcut(primary_shortcut("reset_layout"))
        self.act_run.setShortcut(primary_shortcut("run_experiment"))
        self.audit_panel.btn_load.setShortcut(primary_shortcut("reload_audit"))

    def _edit_shortcuts(self) -> None:
        dlg = ShortcutDialog(self)
        if dlg.exec():
            self._apply_shortcuts()
            self.statusBar().showMessage("快捷键已更新", 3000)

    def _reveal_config_key(self, key: str) -> None:
        self.dock_config.show()
        self.dock_config.raise_()
        self.config_panel.reveal_key(key)

    def _wire(self) -> None:
        tp, cp = self.template_panel, self.config_panel
        tp.template_selected.connect(self._load_template)
        tp.open_in_editor.connect(self._open_editor_path)
        cp.edited.connect(lambda: self.preview_timer.start())
        self.queue_panel.stop_requested.connect(self._stop_run)
        self.queue_panel.start_now_requested.connect(self._start_now)
        self.queue_panel.open_path_requested.connect(self._open_path)
        self.queue_panel.audit_requested.connect(self._audit_load)
        self.audit_panel.open_editor_requested.connect(self._open_editor_path)
        self.audit_panel.config_key_activated.connect(self._reveal_config_key)
        self.audit_panel.open_path_requested.connect(self._open_path)
        self.serial_combo.currentTextChanged.connect(self._toolbar_changed)
        self.platform_combo.currentTextChanged.connect(self._toolbar_changed)
        self.exp_name_edit.textChanged.connect(self._toolbar_changed)
        self.out_edit.editingFinished.connect(lambda: self.settings.setValue(
            "out_base", self.out_edit.text().strip()))
        self.devices_ready.connect(self._on_devices)
        self.target_strip.transport_chosen.connect(self._on_transport_chosen)
        self.target_strip.options_requested.connect(self._open_connection_options)
        self.target_strip.test_requested.connect(self._test_connection)
        self.platform_combo.currentTextChanged.connect(self._on_platform_changed)
        bridge().done.connect(self._on_connection_result)

    # ---------------- 布局持久化 ----------------

    def _restore_layout(self) -> None:
        geo = self.settings.value("layout/geometry")
        state = self.settings.value("layout/state")
        if geo is not None:
            self.restoreGeometry(geo)
        if state is not None:
            self.restoreState(state, LAYOUT_VERSION)
        # 存档里一个面板都没开（例如上次把所有面板都关了再退出）→ 不沿用，
        # 回到默认布局，避免每次启动都是一个空窗口
        if not self._any_panel_open():
            self._default_layout()
        self._update_empty_state()

    def reset_saved_layout(self) -> None:
        """丢弃已保存的布局并恢复默认（expf ui --reset-layout 用）。"""
        self.settings.remove("layout/state")
        self.settings.remove("layout/geometry")
        self._reset_layout()

    def closeEvent(self, event) -> None:
        self.settings.setValue("layout/geometry", self.saveGeometry())
        self.settings.setValue("layout/state", self.saveState(LAYOUT_VERSION))
        super().closeEvent(event)

    # ---------------- 模板 ----------------

    def _template_dir(self) -> Path:
        return Path(str(self.settings.value("template_dir",
                                            str(REPO_ROOT / "config"))))

    def _load_template(self, path: str, keep_checks: bool = False) -> None:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as e:
            QMessageBox.critical(self, "模板读取失败", f"{path}\n{e}")
            return
        if not isinstance(data, dict):
            QMessageBox.critical(self, "模板读取失败", f"{path}\n顶层不是对象")
            return
        data, t_name, t_settings = tl.split_template_transport(data)    # config.transport 归“测试目标”区域，不进配置树
        self.config_panel.load(data, path, keep_checks=keep_checks)
        try:
            self._tpl_mtime = os.path.getmtime(path)
        except OSError:
            self._tpl_mtime = None
        self._apply_template_defaults(data)
        if t_name:
            self._set_transport(t_name, t_settings, explicit=True)
        else:                                                           # 模板没写：跟着平台默认走
            self._set_transport(tl.default_transport(self.platform_combo.currentText().strip()) or "adb", {},
                                explicit=False)
        self._toolbar_changed()
        self.statusBar().showMessage(f"已载入模板: {Path(path).name}", 4000)

    def _apply_template_defaults(self, data: Dict[str, Any]) -> None:
        """工具栏默认值 = 模板 exp_ctx；用户改过则不覆盖。"""
        ec = (data.get("config") or {}).get("exp_ctx") or {}
        new_platform = str(ec.get("platform") or "")        # 仅作工具栏初始选中；导出时由工具栏显式写入 exp_ctx.platform
        new_name = str(ec.get("exp_name") or "")
        if self.platform_combo.currentText() in (
                "", self._tpl_default.get("platform", "")):
            self.platform_combo.setCurrentText(new_platform)
        if self.exp_name_edit.text() in ("", self._tpl_default.get("exp_name", "")):
            self.exp_name_edit.setText(new_name)
        self._tpl_default = {"platform": new_platform, "exp_name": new_name}

    def _reload_template_from_disk(self) -> None:
        """磁盘优先重载：勾选态与当前分区保留，值以磁盘为准。"""
        path = self.current_template_path
        if not path:
            return
        self._load_template(path, keep_checks=True)
        self.statusBar().showMessage(
            f"已从磁盘重载（勾选态保留）: {Path(path).name}", 5000)

    def _poll_template_mtime(self) -> None:
        """2s 轮询当前模板 mtime（不依赖 inotify）。"""
        path = self.current_template_path
        if not path:
            return
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return  # 编辑器原子替换瞬间文件暂缺，下轮再查
        if self._tpl_mtime is not None and mtime != self._tpl_mtime:
            self._reload_template_from_disk()
        self._tpl_mtime = mtime

    def _save_as_template(self) -> None:
        if self.model.rowCount() == 0:
            QMessageBox.information(self, "另存为模板", "请先载入一个模板")
            return
        name, ok = QInputDialog.getText(
            self, "另存为模板", "模板名（写入模板目录，[A-Za-z0-9_-]）:")
        if not ok:
            return
        name = sanitize_name(name, "")
        if not name:
            QMessageBox.warning(self, "另存为模板", "名字非法")
            return
        path = self._template_dir() / f"{name}.json"
        if path.exists() and QMessageBox.question(
                self, "另存为模板",
                f"{path.name} 已存在，覆盖？") != QMessageBox.Yes:
            return
        data = self.model.prune_to_config(strip_underscore=False)
        block = self._transport_block(self.platform_combo.currentText().strip())
        if block:
            data.setdefault("config", {})["transport"] = block
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2)
                            + "\n", encoding="utf-8")
        except OSError as e:
            QMessageBox.critical(self, "另存为模板", f"写入失败: {e}")
            return
        self.template_panel.reload()
        self.template_panel.select_path(str(path))
        self.statusBar().showMessage(f"模板已保存: {path.name}", 5000)

    # ---------------- 预览 / 提交 ----------------

    def _toolbar_changed(self) -> None:
        self.model.sync_runtime_params(
            self.serial_combo.currentText().strip(),
            self.platform_combo.currentText().strip(),
            self.exp_name_edit.text().strip())
        self.preview_timer.start()

    def _refresh_preview(self) -> None:
        cfg = self.build_submit_config()
        self.config_panel.set_field_count(self.preview_panel.show_config(cfg))
        pname = ((cfg.get("config") or {}).get("exp_ctx") or {}).get("platform") or "-"
        self.platform_label.setText(f"平台驱动: {pname}")

    def build_submit_config(self) -> Dict[str, Any]:
        """修剪树 + 注入运行参数（exp_ctx.serial/platform/exp_name）。预览与提交共用。

        平台身份必填，没选就**不写**（校验会报“缺 exp_ctx.platform”），而不是默默当成 pixel——
        否则一份 cvd 的配置会被悄悄提交进 pixel 队列。"""
        cfg = self.model.prune_to_config()
        serial = self.serial_combo.currentText().strip()
        platform_key = self.platform_combo.currentText().strip()
        exp_name = self.exp_name_edit.text().strip()
        ec = cfg.setdefault("config", {}).setdefault("exp_ctx", {})
        if platform_key:
            ec["platform"] = platform_key
        ec["serial"] = serial
        if exp_name:
            ec["exp_name"] = exp_name
        block = self._transport_block(platform_key)
        if block:
            cfg["config"]["transport"] = block
        return cfg

    def _enqueue(self) -> None:
        cfg = self.build_submit_config()
        serial = self.serial_combo.currentText().strip()
        out_base = self.out_edit.text().strip()
        if not serial:
            QMessageBox.critical(self, "无法入队", "设备 serial 为空（下拉或手填）")
            return
        if not out_base:
            QMessageBox.critical(self, "无法入队", "输出基础目录为空")
            return
        err = validate_case_platform(cfg)
        if err:
            QMessageBox.critical(self, "无法入队", err)
            return
        platform_key = self.platform_combo.currentText().strip()
        if not platform_key:
            QMessageBox.critical(self, "无法入队", "平台为空：请在工具栏选择平台（pixel / cvd）")
            return
        from exp_framework.cli import _write_spec  # 复用 CLI 的 spec 落盘
        exp_id = (f"{sanitize_name(self.exp_name_edit.text().strip())}_"
                  f"{time.strftime('%Y%m%d_%H%M%S')}")
        spec_path = _write_spec(exp_id, cfg)
        spec = {"exp_id": exp_id, "out_base": out_base,
                "run_dir": str(Path(out_base) / exp_id),
                "config_path": str(spec_path),
                "session_id": "", "agent_tool": "expf_ui"}
        from exp_framework.utils.exp_lock import exp_lock_enqueue
        r = exp_lock_enqueue(platform_key, serial, spec)
        if not r.startswith("queued:") and r != "running":
            QMessageBox.critical(self, "无法入队", f"入队失败: {r}")
            return
        from exp_framework.scheduler import ensure_scheduler
        ensure_scheduler()
        self.dock_queue.show()
        self.dock_queue.raise_()
        self.queue_panel.refresh()
        self.statusBar().showMessage(f"已入队: {exp_id} ({r})", 5000)

    # ---------------- 周期任务 ----------------

    def _monitor_tick(self) -> None:
        """2s：模板热刷新 + 队列看板刷新 + 审计候选。调度由 scheduler 管。"""
        try:
            self._poll_template_mtime()
            if self.template_panel.poll():
                self.statusBar().showMessage(
                    "模板库已刷新（检测到后台配置变更）", 4000)
        finally:
            self.queue_panel.refresh()
            self._update_audit_candidates()

    # ---------------- 队列动作 ----------------

    def _stop_run(self, platform: str, device: str, exp_id: str) -> None:
        """queued → 撤队；running → SIGTERM（runner 自己收尾）。
        与 `expf cancel` 共用 queue_control.stop_item。"""
        from exp_framework.queue_control import stop_item
        from exp_framework.utils.exp_lock import exp_lock_get
        e = exp_lock_get(platform, device) or {}
        run = next((r for r in e.get("runs", [])
                    if r.get("exp_id") == exp_id), None)
        if run is None:
            QMessageBox.warning(self, "停止", "未找到该运行项（可能已归档）")
            return
        action = stop_item({**run, "platform": platform, "device": device})
        if action.startswith("error"):
            QMessageBox.critical(self, "停止失败", action)
        elif action.startswith("skip"):
            QMessageBox.information(self, "停止", action)
        else:
            self.statusBar().showMessage(f"{exp_id}: {action}", 4000)

    def _start_now(self, platform: str, device: str, exp_id: str) -> None:
        """延时项立即执行；与 `expf start-now` 共用 queue_control.start_now。"""
        from exp_framework.queue_control import start_now
        action = start_now(exp_id)
        if action.startswith("error"):
            QMessageBox.critical(self, "立即执行失败", action)
        elif action == "not-delayed":
            QMessageBox.information(self, "立即执行", "该项不在延时中")
        else:
            self.statusBar().showMessage(f"{exp_id}: 已取消延时", 4000)
            self.queue_panel.refresh()

    def _open_path(self, path: str) -> None:
        if path and Path(path).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        elif path:
            self.statusBar().showMessage(f"目录不存在: {path}", 4000)

    def _audit_load(self, run_dir: str) -> None:
        self.audit_panel.update_candidates([run_dir])
        self.audit_panel.dir_combo.setCurrentText(run_dir)
        self.audit_panel.load_run(run_dir)
        self.dock_audit.show()
        self.dock_audit.raise_()

    def _update_audit_candidates(self) -> None:
        from exp_framework.utils.exp_lock import exp_lock_iter_runs
        try:
            dirs = [r["run_dir"] for r in exp_lock_iter_runs()
                    if r.get("run_dir")]
        except Exception:
            dirs = []
        self.audit_panel.update_candidates(dirs)

    # ---------------- 编辑器 / 杂项 ----------------

    def _open_editor(self) -> None:
        if not self.current_template_path:
            QMessageBox.information(self, "用编辑器打开", "请先选择一个模板")
            return
        self._open_editor_path(self.current_template_path)

    def _open_editor_path(self, path: str) -> None:
        """用共享偏好里的编辑器命令打开（模板不经 shell；失败把命令和原因说清楚）。"""
        from exp_framework.utils import preferences as P
        try:
            res = P.open_target(str(path))
        except P.PreferencesError as exc:                  # 偏好文件坏了
            QMessageBox.critical(self, "用编辑器打开", str(exc))
            return
        if not res.ok:
            QMessageBox.critical(self, "用编辑器打开", res.describe())

    def _browse_out(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "输出基础目录", self.out_edit.text() or str(Path.home()))
        if d:
            self.out_edit.setText(d)
            self.settings.setValue("out_base", d)

    def _open_settings(self) -> None:
        if SettingsDialog(self, self.settings).exec():
            self.template_panel.set_directory(self._template_dir())
            self.out_edit.setText(str(self.settings.value("out_base", "")))

    # ---------------- 测试目标（传输） ----------------

    def _transport_block(self, platform: str) -> Optional[Dict[str, Any]]:
        if not self._transport_name:
            return None
        return tl.transport_block(self._transport_name, self._transport_settings, platform)

    def _set_transport(self, name: str, settings: Optional[Dict[str, Any]] = None, explicit: bool = False) -> None:
        """选定传输：更新卡片选中态、设备输入的形态、平台列表（只在用户明确选了传输时才过滤）。"""
        self._transport_name = name
        self._transport_settings = dict(settings or {})
        self._transport_explicit = explicit
        self.target_strip.set_transport(name)
        fields = tl.option_fields(name)
        self.target_strip.set_options_enabled(bool(fields), "" if fields else "这种传输没有可调的选项")
        self.target_strip.show_result(None, "")
        hint = tl.device_hint(name)
        self.serial_combo.lineEdit().setPlaceholderText(hint.placeholder)
        self.serial_combo.setToolTip(hint.tooltip)
        self._refresh_action.setVisible(hint.show_refresh)
        if hint.fixed:
            self.serial_combo.setCurrentText(hint.fixed)
            self.serial_combo.setEnabled(False)
        else:
            if not self.serial_combo.isEnabled() and self.serial_combo.currentText() == "local":
                self.serial_combo.setCurrentText("")                     # 离开“本机”时别把固定的 local 带走
            self.serial_combo.setEnabled(True)
        self._filter_platforms()
        self.preview_timer.start()

    def _filter_platforms(self) -> None:
        """用户明确选了传输 → 平台列表只列支持它的平台；当前平台不支持就换成第一个并说明（不静默）。
        还没明确选（传输跟着平台走）→ 列出全部平台。"""
        all_platforms = list(tl._registries()[0])
        names = tl.platforms_supporting(self._transport_name) if self._transport_explicit else all_platforms
        cur = self.platform_combo.currentText().strip()
        self.platform_combo.blockSignals(True)
        self.platform_combo.clear()
        self.platform_combo.addItems(names or all_platforms)
        self.platform_combo.setCurrentText(cur)
        self.platform_combo.blockSignals(False)
        if self._transport_explicit and names and cur not in names:
            self.platform_combo.setCurrentText(names[0])                 # 触发 _toolbar_changed / _on_platform_changed
            self.statusBar().showMessage(
                f"平台已换成 {names[0]}：{cur or '原平台'} 不支持 {self._transport_name} 传输（支持它的平台: {', '.join(names)}）", 8000)
        elif self._transport_explicit and not names:
            self.statusBar().showMessage(
                f"没有已注册的平台支持 {self._transport_name} 传输：需要一个声明了它的平台（见 docs/spec/transport.md）", 10000)

    def _on_transport_chosen(self, name: str) -> None:
        """用户点了卡片。"""
        if name == self._transport_name and self._transport_explicit:
            return
        keep = self._transport_settings if name == self._transport_name else {}      # 换传输 = 换一套选项
        self._set_transport(name, keep, explicit=True)

    def _on_platform_changed(self, platform: str) -> None:
        """平台变了；传输还没被用户明确选过时，传输跟着新平台的默认走。"""
        if self._transport_explicit:
            return
        dt = tl.default_transport(platform.strip())
        if dt and dt != self._transport_name:
            self._set_transport(dt, {}, explicit=False)

    def _open_connection_options(self) -> None:
        dlg = ConnectionOptionsDialog(self, self._transport_name, self._transport_settings,
                                      lambda: self.serial_combo.currentText().strip())
        if dlg.exec():
            self._transport_settings = dlg.settings()
            self._transport_explicit = True
            self._filter_platforms()
            self.preview_timer.start()

    def _test_connection(self) -> None:
        self._test_token = object()
        self.target_strip.show_result(None, "测试中…")
        run_connection_test(self._test_token, self._transport_name, self._transport_settings,
                            self.serial_combo.currentText().strip())

    def _on_connection_result(self, token: object, ok: bool, text: str) -> None:
        if token is self._test_token:
            self.target_strip.show_result(ok, ("✓ " if ok else "✗ ") + text)

    def _refresh_devices(self) -> None:
        settings = dict(self._transport_settings) if self._transport_name == "adb" else {}

        def work():
            try:
                from exp_framework.transport import create_transport
                serials = create_transport("adb", settings).devices()        # 尊重 adb_bin 设置
            except Exception:
                serials = []
            self.devices_ready.emit(serials)

        threading.Thread(target=work, daemon=True).start()

    def _on_devices(self, serials: List[str]) -> None:
        cur = self.serial_combo.currentText()
        for s in serials:
            if self.serial_combo.findText(s) < 0:
                self.serial_combo.addItem(s)
        if serials and cur not in serials:
            self.serial_combo.setCurrentText(serials[0])

    def capture_screenshot(self, path: str, select_template: str = "") -> None:
        if select_template:
            self.template_panel.select_name(select_template)
        QApplication.processEvents()
        self.grab().save(path)
        self.statusBar().showMessage(f"截图已保存: {path}", 3000)


def _preflight_qt(platform: str) -> None:
    """Qt 平台插件预检：xcb 缺系统库时进程会直接 abort（无法捕获），
    先在子进程探测一次，失败时给出可读修复提示。"""
    env = dict(os.environ)
    if platform:
        env["QT_QPA_PLATFORM"] = platform
    probe = subprocess.run(
        [sys.executable, "-c",
         "from PySide6.QtWidgets import QApplication; "
         "a = QApplication([]); print(a.platformName())"],
        capture_output=True, text=True, timeout=30, env=env)
    if probe.returncode != 0:
        tail = [ln for ln in (probe.stderr or probe.stdout or "")
                .strip().splitlines() if ln.strip()][-3:]
        print("Qt 平台插件初始化失败（预检）：", file=sys.stderr)
        print("\n".join(tail), file=sys.stderr)
        print("常见修复：\n"
              "  sudo apt install libxcb-cursor0     # xcb 提示缺 cursor 库\n"
              "  expf ui --platform offscreen        # 无显示环境\n"
              "  或用 --platform wayland|offscreen 指定平台",
              file=sys.stderr)
        raise SystemExit(2)


def _install_sig_handlers(app: QApplication) -> None:
    """Ctrl+C 立即退出：app.exec() 是单个 C++ 调用，Python 信号处理器只在
    字节码间隙执行。自装 handler 只做 app.quit()；200ms 心跳 QTimer 周期性
    把控制权交还 Python 层，让 handler 得以运行。"""
    def _handler(sig, _frame):
        app.quit()

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    keepalive = QTimer()
    keepalive.timeout.connect(lambda: None)
    keepalive.start(200)
    app._sig_keepalive = keepalive  # 防 GC 回收（无 parent 的 QTimer）


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="expf ui", description="expf 本地 GUI：配置工作台 + 运行队列/审计")
    parser.add_argument("--screenshot", default=None, metavar="PATH",
                        help="渲染主窗保存 PNG 后退出（无头调试用）")
    parser.add_argument("--wait-ms", type=int, default=800)
    parser.add_argument("--select-template", default="", metavar="NAME")
    parser.add_argument("--platform", default="", metavar="NAME",
                        help="Qt 平台（xcb/wayland/offscreen），默认自动")
    parser.add_argument("--reset-layout", action="store_true",
                        help="丢弃已保存的面板布局，以默认布局启动")
    args = parser.parse_args(argv)

    if args.platform:
        os.environ["QT_QPA_PLATFORM"] = args.platform
    if args.screenshot:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        _preflight_qt(os.environ.get("QT_QPA_PLATFORM", ""))

    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    _install_sig_handlers(app)
    win = MainWindow()
    if args.reset_layout:
        win.reset_saved_layout()
    win.show()
    if args.screenshot:
        def _shot():
            win.capture_screenshot(args.screenshot, args.select_template)
            app.quit()
        QTimer.singleShot(args.wait_ms, _shot)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
