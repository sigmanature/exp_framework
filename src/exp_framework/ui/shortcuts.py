"""Configurable UI shortcuts (VSCode-like action -> key list).

Only the UI reads this file. Experiments never depend on it.
Storage: ~/.worklog/expf/ui_shortcuts.json
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout,
                               QLineEdit, QMessageBox, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

STORE = Path.home() / ".worklog" / "expf" / "ui_shortcuts.json"

DEFAULTS: Dict[str, Dict] = {
    "reset_layout": {"label": "恢复默认布局", "keys": ["Ctrl+Shift+R"],
                     "editable": True},
    "run_experiment": {"label": "入队运行", "keys": ["Ctrl+Return"],
                       "editable": True},
    "mode_config": {"label": "视图: 配置模式", "keys": ["Ctrl+1"],
                    "editable": True},
    "mode_run": {"label": "视图: 运行模式", "keys": ["Ctrl+2"],
                 "editable": True},
    "mode_audit": {"label": "视图: 审计模式", "keys": ["Ctrl+3"],
                   "editable": True},
    "show_preview": {"label": "视图: 最终 JSON", "keys": ["Ctrl+J"],
                     "editable": True},
    "toggle_templates": {"label": "视图: 模板库", "keys": ["Ctrl+B"],
                         "editable": True},
    "reload_audit": {"label": "重新载入审计", "keys": ["F5"],
                     "editable": True},
    "preferences": {"label": "首选项（编辑器 / 目录）", "keys": ["Ctrl+,"],
                    "editable": True},
    "open_in_editor": {"label": "在编辑器中打开（鼠标）",
                       "keys": ["Ctrl+Click"], "editable": False},
}


def _read_user() -> Dict[str, List[str]]:
    try:
        data = json.load(open(STORE, encoding="utf-8"))
        return {k: list(v) for k, v in data.items() if isinstance(v, list)}
    except (OSError, json.JSONDecodeError):
        return {}


def load() -> Dict[str, Dict]:
    user = _read_user()
    out: Dict[str, Dict] = {}
    for action, spec in DEFAULTS.items():
        out[action] = {**spec,
                       "default": list(spec["keys"]),
                       "keys": list(user.get(action, spec["keys"]))}
    return out


def save(keys: Dict[str, List[str]]) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    json.dump(keys, open(STORE, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)


def primary(action: str) -> str:
    keys = load()[action]["keys"]
    return keys[0] if keys else ""


class ShortcutDialog(QDialog):
    """编辑快捷键；鼠标绑定只展示不可改。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("快捷键设置")
        self.resize(560, 320)
        self.data = load()
        lay = QVBoxLayout(self)
        self.table = QTableWidget(len(self.data), 3)
        self.table.setHorizontalHeaderLabels(["功能", "快捷键（逗号分隔）", "默认"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self._edits: Dict[str, QLineEdit] = {}
        for row, (action, spec) in enumerate(self.data.items()):
            self.table.setItem(row, 0, QTableWidgetItem(spec["label"]))
            edit = QLineEdit(", ".join(spec["keys"]))
            edit.setEnabled(spec["editable"])
            self.table.setCellWidget(row, 1, edit)
            self._edits[action] = edit
            self.table.setItem(row, 2, QTableWidgetItem(
                ", ".join(spec["default"])))
        self.table.resizeColumnsToContents()
        lay.addWidget(self.table)
        btns = QHBoxLayout()
        reset = QPushButton("恢复默认")
        reset.clicked.connect(self._reset)
        btns.addWidget(reset)
        btns.addStretch(1)
        box = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        box.accepted.connect(self._accept)
        box.rejected.connect(self.reject)
        btns.addWidget(box)
        lay.addLayout(btns)

    def _reset(self) -> None:
        for action, spec in self.data.items():
            self._edits[action].setText(", ".join(spec["default"]))

    def _accept(self) -> None:
        values: Dict[str, List[str]] = {}
        for action, spec in self.data.items():
            text = self._edits[action].text().strip()
            keys = [k.strip() for k in text.split(",") if k.strip()]
            if not keys:
                keys = list(spec["default"])
            if spec["editable"]:
                for k in keys:
                    if QKeySequence(k).isEmpty():
                        QMessageBox.warning(self, "快捷键",
                                            f"无法识别: {k}")
                        return
            values[action] = keys
        flat = [k for a, ks in values.items() for k in ks
                if self.data[a]["editable"]]
        dup = sorted({k for k in flat if flat.count(k) > 1})
        if dup:
            QMessageBox.warning(self, "快捷键", "重复绑定: " + ", ".join(dup))
            return
        save(values)
        self.accept()
