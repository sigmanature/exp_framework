"""模板库面板：config/*.json 列表 + 搜索 + 按后端过滤 + 目录热刷新。

- 只负责"列出/筛选/选中"，不负责载入：选中时发 template_selected(path)，
  由主窗交给配置面板载入；Ctrl+单击发 open_in_editor(path)。
- 目录由 set_directory() 注入（主窗从 QSettings 读），本面板不碰设置。
- 重建列表全程 blockSignals：后台目录刷新不会触发重新载入、丢勾选态。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout,
                               QLineEdit, QListWidget, QListWidgetItem,
                               QVBoxLayout, QWidget)

from exp_framework.ui.registry import backend_registry

_META_ROLE = Qt.UserRole + 1


class TemplatePanel(QWidget):
    template_selected = Signal(str)
    open_in_editor = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._dir = Path(".")
        self._dir_sig: Optional[tuple] = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索文件名 / exp_name")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.apply_filter)
        lay.addWidget(self.search_edit)
        row = QHBoxLayout()
        self.backend_combo = QComboBox()
        self.backend_combo.addItem("全部后端", "")
        self.backend_combo.currentIndexChanged.connect(self.apply_filter)
        row.addWidget(self.backend_combo, 1)
        lay.addLayout(row)

        self.list = QListWidget()
        self.list.setObjectName("nav")
        self.list.setToolTip("单击载入；Ctrl+单击 = 用编辑器打开")
        self.list.currentRowChanged.connect(self._on_row)
        self.list.itemClicked.connect(self._on_clicked)
        lay.addWidget(self.list, 1)

    # ---------------- 对外 ----------------

    def set_directory(self, d: Path) -> None:
        self._dir = Path(d)
        self.reload()

    def directory(self) -> Path:
        return self._dir

    def current_path(self) -> Optional[str]:
        it = self.list.currentItem()
        return str(it.data(Qt.UserRole)) if it is not None else None

    def select_path(self, path: str) -> bool:
        """选中并触发载入（信号照常发出）。"""
        for i in range(self.list.count()):
            if self.list.item(i).data(Qt.UserRole) == str(path):
                self.list.setCurrentRow(i)
                return True
        return False

    def select_name(self, name: str) -> bool:
        for i in range(self.list.count()):
            if Path(self.list.item(i).data(Qt.UserRole)).name == name:
                self.list.setCurrentRow(i)
                return True
        return False

    def poll(self) -> bool:
        """目录指纹变化（后台新增/修改/删除模板）→ 重建列表。返回是否刷新。"""
        if self._signature() == self._dir_sig:
            return False
        self.reload()
        return True

    # ---------------- 列表 ----------------

    def reload(self) -> None:
        cur_path = self.current_path()
        backends: List[str] = []
        reg = backend_registry()
        self.list.blockSignals(True)
        try:
            self.list.clear()
            for p in sorted(self._dir.glob("*.json")):
                meta = self._describe(p, reg)
                if meta["backend"] and meta["backend"] not in backends:
                    backends.append(meta["backend"])
                item = QListWidgetItem(p.stem)
                item.setToolTip(f"{p.name}  · {meta['badge']}\n{meta['tip']}")
                item.setData(Qt.UserRole, str(p))
                item.setData(_META_ROLE, meta)
                if not meta["ok"]:
                    item.setForeground(Qt.gray)
                self.list.addItem(item)
            if cur_path:  # 原选中项仍存在则恢复高亮（不触发载入）
                for i in range(self.list.count()):
                    if self.list.item(i).data(Qt.UserRole) == cur_path:
                        self.list.setCurrentRow(i)
                        break
        finally:
            self.list.blockSignals(False)
        self._sync_backends(backends)
        self.apply_filter()
        self._dir_sig = self._signature()

    @staticmethod
    def _describe(p: Path, reg: Dict[str, Any]) -> Dict[str, Any]:
        meta = {"backend": "", "exp_name": "", "badge": "", "tip": "",
                "ok": False}
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as e:
            meta.update(badge="✗ 解析失败", tip=str(e))
            return meta
        if not isinstance(data, dict):
            meta.update(badge="✗ 非对象 JSON",
                        tip=f"顶层类型: {type(data).__name__}")
            return meta
        # name 是权威键；_template 是改名前的旧键
        meta["tip"] = str(data.get("name") or data.get("_template") or "")[:300]
        if "config" not in data:
            meta["badge"] = "片段（非独立模板）"
            return meta
        conf = data.get("config") or {}
        backend = str((conf.get("backend") or {}).get("name") or "")
        meta["backend"] = backend
        meta["exp_name"] = str((conf.get("exp_ctx") or {}).get("exp_name", ""))
        if backend in reg:
            meta.update(badge=f"✓ {backend}", ok=True)
        elif reg:
            meta["badge"] = f"✗ 后端未注册({backend or '?'})"
        else:
            meta["badge"] = f"? {backend}"
        return meta

    def _sync_backends(self, backends: List[str]) -> None:
        cur = self.backend_combo.currentData()
        self.backend_combo.blockSignals(True)
        try:
            self.backend_combo.clear()
            self.backend_combo.addItem("全部后端", "")
            for b in sorted(backends):
                self.backend_combo.addItem(b, b)
            idx = self.backend_combo.findData(cur or "")
            self.backend_combo.setCurrentIndex(max(idx, 0))
        finally:
            self.backend_combo.blockSignals(False)

    def apply_filter(self) -> None:
        """搜索词 + 后端 AND 组合；纯前端隐藏，不重新读盘。"""
        needle = self.search_edit.text().strip().lower()
        want = self.backend_combo.currentData() or ""
        for i in range(self.list.count()):
            item = self.list.item(i)
            meta = item.data(_META_ROLE) or {}
            hay = f"{Path(item.data(Qt.UserRole)).name} " \
                  f"{meta.get('exp_name', '')}".lower()
            visible = (not needle or needle in hay) and \
                (not want or meta.get("backend") == want)
            item.setHidden(not visible)

    def _signature(self) -> tuple:
        sig = []
        try:
            for p in self._dir.glob("*.json"):
                try:
                    sig.append((p.name, p.stat().st_mtime))
                except OSError:
                    sig.append((p.name, -1.0))
        except OSError:
            pass
        return tuple(sorted(sig))

    # ---------------- 交互 ----------------

    def _on_row(self, row: int) -> None:
        item = self.list.item(row)
        if item is not None:
            self.template_selected.emit(str(item.data(Qt.UserRole)))

    def _on_clicked(self, item: QListWidgetItem) -> None:
        if QApplication.keyboardModifiers() & Qt.ControlModifier:
            self.open_in_editor.emit(str(item.data(Qt.UserRole)))
