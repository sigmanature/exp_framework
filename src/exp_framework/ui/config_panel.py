"""配置面板：Perfetto 风格"分区导航 + 字段树"。

布局：左 = 分区导航（全部字段 / backend / platform / exp_ctx / precondition /
sysctl_nodes / boot_params / sample_config / 其它），右 = 标题 + 过滤 + 字段树。
- 分区只是视图根（QTreeView.setRootIndex），所有分区共享同一棵
  ConfigTreeModel：在任何分区里勾选/编辑都进入同一份最终配置。
- 标题 = model.name()（name），独立显示，不在树里。
- 本面板不知道工具栏/队列：对外只暴露 model 与 edited 信号，最终提交
  配置由主窗组装（注入 serial/platform/exp_name）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from PySide6.QtCore import QModelIndex, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QMenu,
                               QMessageBox, QSplitter, QTreeView, QVBoxLayout,
                               QWidget)

from exp_framework.ui.config_model import (ConfigDelegate, ConfigFilterProxy,
                                           ConfigTreeModel, run_batch_dialog)

_COLLAPSE_LEAVES = 20  # 叶数超过该值的分组默认折叠


class ConfigPanel(QWidget):
    edited = Signal()  # 任何勾选/编辑/结构变化

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.model = ConfigTreeModel(self)
        self.proxy = ConfigFilterProxy(self.model)
        self.proxy.setParent(self)
        self.model.edited.connect(self.edited)
        self.model.edited.connect(self._refresh_sampling_mode)
        self.path: Optional[str] = None

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        outer.addWidget(split)

        # ---- 分区导航（Perfetto 左栏）----
        nav = QWidget()
        nav.setObjectName("navPane")
        nlay = QVBoxLayout(nav)
        nlay.setContentsMargins(0, 8, 0, 8)
        nlay.setSpacing(4)
        cap = QLabel("配置分区")
        cap.setObjectName("navCaption")
        nlay.addWidget(cap)
        self.section_list = QListWidget()
        self.section_list.setObjectName("nav")
        self.section_list.currentItemChanged.connect(
            lambda cur, _prev: self._apply_section_root(cur))
        nlay.addWidget(self.section_list, 1)
        split.addWidget(nav)

        # ---- 内容区 ----
        body = QWidget()
        body.setObjectName("content")
        blay = QVBoxLayout(body)
        blay.setContentsMargins(16, 12, 16, 12)
        blay.setSpacing(6)
        self.title_label = QLabel("(未选择模板)")
        self.title_label.setObjectName("title")
        self.title_label.setWordWrap(True)
        self.title_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        blay.addWidget(self.title_label)
        self.section_label = QLabel("全部字段")
        self.section_label.setObjectName("subtitle")
        blay.addWidget(self.section_label)
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("采样模式"))
        self.mode_combo = QComboBox()
        for name in ("full", "light", "off"):
            self.mode_combo.addItem(name)
        self.mode_combo.currentTextChanged.connect(self._on_sampling_mode_changed)
        mode_row.addWidget(self.mode_combo)
        self.mode_hint = QLabel("full=全采 · light=只采 vmstat + 声明轻量的采样器 · off=不采样")
        self.mode_hint.setObjectName("hint")
        mode_row.addWidget(self.mode_hint, 1)
        blay.addLayout(mode_row)
        frow = QHBoxLayout()
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("过滤当前分区字段（键名 / 路径 / 值）")
        self.filter_edit.setClearButtonEnabled(True)
        frow.addWidget(self.filter_edit, 1)
        self.field_count_label = QLabel("")
        self.field_count_label.setObjectName("hint")
        frow.addWidget(self.field_count_label)
        blay.addLayout(frow)

        self.tree = QTreeView()
        self.tree.setModel(self.proxy)
        self.tree.setItemDelegate(ConfigDelegate(self.tree))
        self.tree.setUniformRowHeights(True)   # 展开滚动性能关键
        self.tree.setAnimated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionBehavior(QTreeView.SelectRows)
        self.tree.header().resizeSection(0, 52)
        self.tree.header().resizeSection(1, 300)
        self.tree.header().resizeSection(2, 260)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        blay.addWidget(self.tree, 1)
        split.addWidget(body)
        split.setStretchFactor(1, 1)
        split.setSizes([190, 700])

        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(150)
        self._filter_timer.timeout.connect(self._apply_filter)
        self.filter_edit.textChanged.connect(lambda: self._filter_timer.start())

    # ---------------- 载入 ----------------

    def load(self, data: Dict[str, Any], path: str,
             keep_checks: bool = False) -> None:
        """整棵重建。keep_checks=True（磁盘热重载）：勾选态与当前分区保留。"""
        checks = self.model.export_state()[0] if keep_checks else None
        self.model.load(data)
        if checks:
            self.model.reapply_state(checks, {})
        self.path = path
        name = self.model.name()
        self.title_label.setText(name or Path(path).stem)
        self._refresh_sections(keep_selection=keep_checks)
        self._refresh_sampling_mode()

    def set_field_count(self, n: int) -> None:
        self.field_count_label.setText(f"最终配置 {n} 个键")

    # ---------------- 采样模式 ----------------

    def _refresh_sampling_mode(self) -> None:
        """下拉对齐模型里的有效模式（加载、主开关、树内编辑后都走这里）。"""
        if not hasattr(self, "mode_combo"):
            return
        sc = self.model.find_path("sample_config")
        usable = sc is None or sc.ntype == "dict"
        self.mode_combo.setEnabled(usable)
        if not usable:
            self.mode_combo.setToolTip("config.sample_config 不是对象，无法切换采样模式")
            return
        mode = self.model.sampling_mode()
        self.mode_combo.blockSignals(True)
        try:
            i = self.mode_combo.findText(mode)
            if i >= 0:
                self.mode_combo.setCurrentIndex(i)
        finally:
            self.mode_combo.blockSignals(False)
        self.mode_combo.setToolTip(
            "切换 sample_config.mode：full=按配置全采 · light=只采 vmstat 与"
            "声明 light 的采样器 · off=不采样（工作负载照跑）")

    def _on_sampling_mode_changed(self, mode: str) -> None:
        if not self.model.set_sampling_mode(mode):
            self._refresh_sampling_mode()
            return
        # 没写过 sample_config 的配置，切模式时会建出这个分区——左栏跟着刷新。
        self._refresh_sections(keep_selection=True)

    # ---------------- 分区 ----------------

    def _refresh_sections(self, keep_selection: bool) -> None:
        prev = None
        cur = self.section_list.currentItem()
        if keep_selection and cur is not None:
            prev = cur.data(Qt.UserRole)
        self.section_list.blockSignals(True)
        try:
            self.section_list.clear()
            all_item = QListWidgetItem("全部字段")
            all_item.setData(Qt.UserRole, None)
            self.section_list.addItem(all_item)
            for label, spath, count in self.model.list_sections():
                item = QListWidgetItem(f"{label}   {count}")
                item.setData(Qt.UserRole, spath)
                item.setToolTip(f"{spath} · {count} 个字段")
                self.section_list.addItem(item)
            row = 0
            for i in range(self.section_list.count()):
                if prev is not None and \
                        self.section_list.item(i).data(Qt.UserRole) == prev:
                    row = i
                    break
            self.section_list.setCurrentRow(row)
        finally:
            self.section_list.blockSignals(False)
        self._apply_section_root(self.section_list.currentItem())

    def select_section(self, label_prefix: str) -> bool:
        for i in range(self.section_list.count()):
            if self.section_list.item(i).text().startswith(label_prefix):
                self.section_list.setCurrentRow(i)
                return True
        return False

    def reveal_key(self, path: str) -> bool:
        """选中 path 对应的字段：切换分区、清过滤、展开祖先、蓝色高亮。"""
        if not path:
            return False
        node = self.model.find_path(path)
        if node is None and not path.startswith("config."):
            node = self.model.find_path("config." + path)
        if node is None:
            segs = path.split(".")
            for i in range(len(segs) - 1, 0, -1):
                node = self.model.find_path(".".join(segs[:i]))
                if node is not None:
                    break
        if node is None:
            return False
        npath = node.path()
        chosen = 0
        for i in range(self.section_list.count()):
            spath = self.section_list.item(i).data(Qt.UserRole)
            if spath and (npath == spath or npath.startswith(spath + ".")
                          or spath.startswith(npath + ".")):
                chosen = i
                break
        self.section_list.setCurrentRow(chosen)
        if self.filter_edit.text():
            self.filter_edit.clear()
            self._filter_timer.stop()
            self._apply_filter()
        idx = self.proxy.mapFromSource(self._source_index_of(node))
        if not idx.isValid():
            return False
        parent = idx.parent()
        while parent.isValid():
            self.tree.expand(parent)
            parent = parent.parent()
        self.tree.setCurrentIndex(idx)
        self.tree.scrollTo(idx)
        self.tree.setFocus()
        return True

    def _apply_section_root(self, item: Optional[QListWidgetItem]) -> None:
        path = item.data(Qt.UserRole) if item is not None else None
        node = self.model.find_path(path) if path else None
        if node is None:
            self.tree.setRootIndex(QModelIndex())
            self.section_label.setText("全部字段")
        else:
            self.tree.setRootIndex(
                self.proxy.mapFromSource(self._source_index_of(node)))
            self.section_label.setText(f"{path}  ·  {node.leaf_count()} 个字段")
        self._reexpand()

    # ---------------- 展开 / 过滤 ----------------

    def _reexpand(self) -> None:
        if self.filter_edit.text().strip():
            self.tree.expandAll()
        else:
            self._default_collapse()

    def _default_collapse(self) -> None:
        """只在当前根（分区）内：叶数 > 阈值的分组折叠，其余展开。"""
        self.tree.collapseAll()
        root = self.tree.rootIndex()
        stack = [root]
        while stack:
            pidx = stack.pop()
            for row in range(self.proxy.rowCount(pidx)):
                idx = self.proxy.index(row, 0, pidx)
                node = self.model.node_from_index(self.proxy.mapToSource(idx))
                if node is None or not node.children:
                    continue
                if node.leaf_count() <= _COLLAPSE_LEAVES:
                    self.tree.setExpanded(idx, True)
                    stack.append(idx)

    def _apply_filter(self) -> None:
        self.proxy.set_needle(self.filter_edit.text())
        # 过滤后代理行变化，分区根要按新代理坐标重设
        self._apply_section_root(self.section_list.currentItem())

    def _source_index_of(self, node) -> QModelIndex:
        p = node.parent
        if p is None or p.key == "\0root":
            parent = QModelIndex()
        else:
            parent = self._source_index_of(p)
        return self.model.index(node.row, 0, parent)

    # ---------------- 右键菜单 / 批量编辑 ----------------

    def _context_menu(self, pos) -> None:
        idx = self.tree.indexAt(pos)
        if not idx.isValid():
            return
        node = self.model.node_from_index(self.proxy.mapToSource(idx))
        if node is None:
            return
        m = self.model
        menu = QMenu(self)
        if node.ntype == "list_scalar":
            menu.addAction("批量编辑（逐行）", lambda: self._batch_scalar(node))
        if node.ntype in ("list_scalar", "list_obj"):
            menu.addAction("批量编辑（JSON）", lambda: self._batch_json(node))
            menu.addAction("添加一项", lambda: m.add_list_item(node))
        if node.parent is not None and node.parent.ntype in (
                "list_scalar", "list_obj"):
            menu.addAction("上移", lambda: m.move_item(node, -1))
            menu.addAction("下移", lambda: m.move_item(node, +1))
        if node.parent is not None and m.can_remove(node):
            menu.addAction("删除该节点", lambda: m.remove_path(node))
        menu.addSeparator()
        menu.addAction("全部勾选", lambda: m.set_checked(node, Qt.Checked))
        menu.addAction("全部取消", lambda: m.set_checked(node, Qt.Unchecked))
        if node.children:
            menu.addSeparator()
            menu.addAction("展开子树", lambda: self.tree.expandRecursively(idx))
            menu.addAction("折叠子树", lambda: self.tree.collapse(idx))
        menu.addSeparator()
        menu.addAction("复制路径", lambda: QApplication.clipboard().setText(
            node.path()))
        if not node.children:
            menu.addAction("复制值", lambda: QApplication.clipboard().setText(
                str(node.value)))
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _batch_scalar(self, node) -> None:
        lines = "\n".join(str(c.value) for c in node.children)
        text = run_batch_dialog(self, f"批量编辑: {node.path()}", lines)
        if text is not None:
            self.model.batch_set_scalar_items(node, text.splitlines())

    def _batch_json(self, node) -> None:
        text = run_batch_dialog(
            self, f"批量编辑(JSON): {node.path()}",
            json.dumps([c.value for c in node.children],
                       ensure_ascii=False, indent=1),
            json_mode=True)
        if text is not None and not self.model.batch_set_json_items(node, text):
            QMessageBox.critical(self, "批量编辑", "JSON 非法或不是数组")
