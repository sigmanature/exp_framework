"""最终 JSON 预览面板：显示"提交即此内容"的配置（只读）。"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel,
                               QPlainTextEdit, QPushButton, QVBoxLayout,
                               QWidget)


class PreviewPanel(QWidget):
    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)
        row = QHBoxLayout()
        hint = QLabel("提交即此内容（已注入工具栏的设备 / 平台 / 实验名）")
        hint.setObjectName("hint")
        row.addWidget(hint, 1)
        copy = QPushButton("复制")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(
            self.text.toPlainText()))
        row.addWidget(copy)
        lay.addLayout(row)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setObjectName("code")
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        lay.addWidget(self.text, 1)

    def show_config(self, cfg: Dict[str, Any]) -> int:
        """渲染配置；返回键数（给配置面板显示计数）。"""
        try:
            text = json.dumps(cfg, ensure_ascii=False, indent=2)
        except (TypeError, ValueError) as e:
            text = f"(预览序列化失败: {e})"
        # 保留滚动位置：编辑时预览不跳回顶部
        bar = self.text.verticalScrollBar()
        pos = bar.value()
        self.text.setPlainText(text)
        bar.setValue(pos)
        return text.count('":')
