"""“测试目标”区域：先选怎么到达设备（卡片），再填设备、选平台。参照 Perfetto 的 Record 页——每个目标一张卡，
图标 + 名字 + 下面一行小字说明。卡片由已注册的传输生成（内置 ADB / SSH / 本机，插件传输自动多一张）。

纯逻辑在 target_logic.py（可单测）；这里只管画和交互。图标用 QPainter 画的矢量图（不依赖外部图片，缩放清晰）。
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QSpinBox, QVBoxLayout, QWidget)

from exp_framework.ui import target_logic as tl
from exp_framework.ui.theme import ACCENT, MUTED

ICON_PX = 44


# ---------------------------------------------------------------- 矢量图标（48×48 的坐标系）

def _pen(color: QColor, width: float = 2.4) -> QPen:
    pen = QPen(color, width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    return pen


def _draw_adb(p: QPainter, c: QColor) -> None:
    """手机 + 安卓机器人（半圆头、两根天线、两只眼睛），自己画的几何图形。"""
    p.setPen(_pen(c, 2.4))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(QRectF(11, 3, 26, 42), 5, 5)               # 机身
    p.drawLine(QPointF(20, 7.5), QPointF(28, 7.5))               # 听筒
    p.drawLine(QPointF(21, 41), QPointF(27, 41))                 # 底部横条
    head = QPainterPath()
    head.moveTo(15.5, 28)
    head.arcTo(QRectF(15.5, 17, 17, 22), 180, -180)              # 上半圆（头）
    head.closeSubpath()
    p.setBrush(c)
    p.setPen(Qt.NoPen)
    p.drawPath(head)
    p.setBrush(Qt.white)
    p.drawEllipse(QPointF(21.3, 24.5), 1.25, 1.25)               # 眼睛
    p.drawEllipse(QPointF(26.7, 24.5), 1.25, 1.25)
    p.setPen(_pen(c, 1.8))
    p.drawLine(QPointF(20, 19.2), QPointF(18.2, 16.2))           # 天线
    p.drawLine(QPointF(28, 19.2), QPointF(29.8, 16.2))


def _draw_ssh(p: QPainter, c: QColor) -> None:
    """终端窗口 + 提示符 >_"""
    p.setPen(_pen(c, 2.4))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(QRectF(4, 8, 40, 32), 5, 5)
    p.drawLine(QPointF(4, 16), QPointF(44, 16))                  # 标题栏
    p.drawPoint(QPointF(9, 12))
    p.drawPoint(QPointF(13.5, 12))
    path = QPainterPath(QPointF(11, 22.5))
    path.lineTo(18, 28)
    path.lineTo(11, 33.5)
    p.drawPath(path)                                             # >
    p.drawLine(QPointF(22, 33.5), QPointF(32, 33.5))             # _


def _draw_local(p: QPainter, c: QColor) -> None:
    """显示器 + 支架（这台机器）"""
    p.setPen(_pen(c, 2.4))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(QRectF(5, 6, 38, 26), 4, 4)
    p.drawLine(QPointF(24, 32), QPointF(24, 40))
    p.drawLine(QPointF(15, 41), QPointF(33, 41))
    p.drawLine(QPointF(11, 12), QPointF(16, 12))                 # 屏幕上一点内容


def _draw_plugin(p: QPainter, c: QColor) -> None:
    """插头（插件传输的通用图标）"""
    p.setPen(_pen(c, 2.4))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(QRectF(13, 17, 22, 15), 5, 5)
    p.drawLine(QPointF(19, 8), QPointF(19, 17))
    p.drawLine(QPointF(29, 8), QPointF(29, 17))
    p.drawLine(QPointF(24, 32), QPointF(24, 42))


_DRAWERS = {"adb": _draw_adb, "ssh": _draw_ssh, "local": _draw_local}


def make_pixmap(kind: str, color: str = ACCENT, size: int = ICON_PX, dpr: float = 2.0) -> QPixmap:
    pm = QPixmap(int(size * dpr), int(size * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.scale(size / 48.0, size / 48.0)
    _DRAWERS.get(kind, _draw_plugin)(p, QColor(color))
    p.end()
    return pm


def make_icon(kind: str, color: str = ACCENT, size: int = ICON_PX) -> QIcon:
    return QIcon(make_pixmap(kind, color, size))


# ---------------------------------------------------------------- 卡片

class TransportCard(QFrame):
    clicked = Signal(str)

    def __init__(self, info: tl.CardInfo, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.info = info
        self.setObjectName("transportCard")
        self.setProperty("selected", False)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFixedWidth(250)
        self.setAccessibleName(f"{info.title}：{info.caption}")
        self.setToolTip(info.caption + (f"\n{tl.NO_PLATFORM_HINT}" if info.note else ""))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(10)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(ICON_PX, ICON_PX)
        lay.addWidget(self.icon_label)
        col = QVBoxLayout()
        col.setSpacing(1)
        self.title_label = QLabel(info.title)
        self.title_label.setObjectName("cardTitle")
        self.caption_label = QLabel(info.caption)
        self.caption_label.setObjectName("cardCaption")
        self.caption_label.setWordWrap(True)
        col.addWidget(self.title_label)
        col.addWidget(self.caption_label)
        if info.note:
            self.note_label = QLabel(info.note)
            self.note_label.setObjectName("cardNote")
            self.note_label.setWordWrap(True)
            col.addWidget(self.note_label)
        col.addStretch(1)                       # 文字贴着上沿，不被拉高的卡片撑开
        lay.addLayout(col, 1)
        self.set_selected(False)

    def set_selected(self, on: bool) -> None:
        self.setProperty("selected", on)
        self.icon_label.setPixmap(make_pixmap(self.info.name if self.info.name in _DRAWERS else "plugin",
                                              ACCENT if on else MUTED))
        self.style().unpolish(self)
        self.style().polish(self)

    def is_selected(self) -> bool:
        return bool(self.property("selected"))

    def mousePressEvent(self, event) -> None:       # noqa: N802
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.info.name)
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:         # noqa: N802
        if event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            self.clicked.emit(self.info.name)
        else:
            super().keyPressEvent(event)


class _Bridge(QObject):
    """后台线程 → 界面线程的结果通道。挂在进程级对象上而不是对话框上：对话框先关掉了，线程再发信号也安全。"""
    done = Signal(object, bool, str)         # (token, ok, text)


_bridge: Optional[_Bridge] = None


def bridge() -> _Bridge:
    global _bridge
    if _bridge is None:
        _bridge = _Bridge()
    return _bridge


def run_connection_test(token: object, name: str, settings: Dict[str, Any], serial: str) -> None:
    """后台线程跑只读的连接自检，结果经 bridge().done 回到界面线程（token 用来认领自己的那一次）。"""
    def work():
        ok, text = tl.connection_test(name, settings, serial)
        bridge().done.emit(token, ok, text)
    threading.Thread(target=work, daemon=True, name="expf_connection_test").start()


class TargetStrip(QWidget):
    """一排传输卡片（互斥）+ “连接选项…”和“测试连接”。"""
    transport_chosen = Signal(str)           # 用户点了某张卡
    options_requested = Signal()
    test_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("targetStrip")
        self._cards: Dict[str, TransportCard] = {}
        self._current = ""
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        cap = QLabel("测试目标")
        cap.setObjectName("navCaption")
        lay.addWidget(cap)
        self.cards_layout = QHBoxLayout()
        self.cards_layout.setSpacing(8)
        lay.addLayout(self.cards_layout)
        self.options_btn = QPushButton("连接选项…")
        self.options_btn.clicked.connect(self.options_requested)
        self.test_btn = QPushButton("测试连接")
        self.test_btn.clicked.connect(self.test_requested)
        self.result_label = QLabel("")
        self.result_label.setObjectName("testResult")
        self.result_label.setWordWrap(True)
        self.result_label.setMinimumWidth(260)
        self.result_label.setMaximumWidth(520)
        side = QVBoxLayout()
        side.setSpacing(2)
        row = QHBoxLayout()
        row.addWidget(self.options_btn)
        row.addWidget(self.test_btn)
        row.addStretch(1)
        side.addLayout(row)
        side.addWidget(self.result_label)
        lay.addLayout(side)
        lay.addStretch(1)
        self.reload_cards()

    def reload_cards(self) -> None:
        for card in self._cards.values():
            card.setParent(None)
            card.deleteLater()
        self._cards = {}
        for info in tl.cards():
            card = TransportCard(info)
            card.clicked.connect(self.transport_chosen)
            self.cards_layout.addWidget(card)
            self._cards[info.name] = card
        if self._current:
            self.set_transport(self._current)

    def card_names(self) -> List[str]:
        return list(self._cards)

    def card(self, name: str) -> TransportCard:
        return self._cards[name]

    def transport(self) -> str:
        return self._current

    def set_transport(self, name: str) -> None:
        """只改显示的选中态，不发 transport_chosen（那是用户点击才发的）。"""
        self._current = name
        for n, card in self._cards.items():
            card.set_selected(n == name)

    def set_options_enabled(self, enabled: bool, tooltip: str = "") -> None:
        self.options_btn.setEnabled(enabled)
        self.options_btn.setToolTip(tooltip)

    def show_result(self, ok: Optional[bool], text: str) -> None:
        self.result_label.setText(text)
        self.result_label.setProperty("state", "" if ok is None else ("ok" if ok else "fail"))
        self.result_label.style().unpolish(self.result_label)
        self.result_label.style().polish(self.result_label)


# ---------------------------------------------------------------- 连接选项（由传输声明生成）

class ConnectionOptionsDialog(QDialog):
    """字段完全来自 `TRANSPORT_REGISTRY[name].declared_params()`：类型决定控件，说明做提示，默认值做占位符；
    只返回和默认值不同的设置，所以选默认不会在配置里留下一堆多余的键。插件传输自动有自己的选项。"""

    def __init__(self, parent, transport_name: str, settings: Dict[str, Any], serial_getter):
        super().__init__(parent)
        self.setWindowTitle(f"连接选项 — {transport_name}")
        self.setMinimumWidth(560)
        self.transport_name = transport_name
        self._serial_getter = serial_getter
        self._token = object()
        self._editors: Dict[str, Any] = {}
        form = QFormLayout()
        fields = tl.option_fields(transport_name)
        if not fields:
            form.addRow(QLabel("这种传输没有可调的选项。"))
        for f in fields:
            editor = self._make_editor(f, settings.get(f.key))
            self._editors[f.key] = (f, editor)
            label = QLabel(f.key)
            label.setToolTip(f.description)
            editor.setToolTip(f.description)
            form.addRow(label, editor)
            if f.description:
                hint = QLabel(f.description)
                hint.setObjectName("hint")
                hint.setWordWrap(True)
                form.addRow("", hint)
        self.problem_label = QLabel("")
        self.problem_label.setObjectName("testResult")
        self.problem_label.setProperty("state", "fail")
        self.problem_label.setWordWrap(True)
        self.test_btn = QPushButton("测试连接")
        self.test_btn.clicked.connect(self._test)
        self.result_label = QLabel("")
        self.result_label.setObjectName("testResult")
        self.result_label.setWordWrap(True)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.problem_label)
        row = QHBoxLayout()
        row.addWidget(self.test_btn)
        row.addWidget(self.result_label, 1)
        lay.addLayout(row)
        lay.addWidget(buttons)
        bridge().done.connect(self._on_result)

    def _make_editor(self, f: tl.OptionField, value: Any):
        if f.type == "boolean":
            box = QCheckBox()
            box.setChecked(bool(value if value is not None else f.default))
            return box
        if f.type == "integer":
            spin = QSpinBox()
            spin.setRange(0, 1_000_000)
            spin.setValue(int(value if value is not None else (f.default or 0)))
            return spin
        edit = QLineEdit("" if value is None else str(value))
        edit.setPlaceholderText("" if f.default in (None, "") else f"默认 {f.default}")
        if f.secret_path:
            edit.setPlaceholderText("密码文件的路径（权限 600）——这里填路径，不是密码本身")
        return edit

    def settings(self) -> Dict[str, Any]:
        """和默认值不同的设置。"""
        out: Dict[str, Any] = {}
        for key, (f, editor) in self._editors.items():
            if isinstance(editor, QCheckBox):
                if editor.isChecked() != bool(f.default):
                    out[key] = editor.isChecked()
            elif isinstance(editor, QSpinBox):
                if editor.value() != int(f.default if f.default is not None else 0):
                    out[key] = editor.value()
            else:
                text = editor.text().strip()
                if text and text != (f.default or ""):
                    out[key] = text
        return out

    def accept(self) -> None:
        problems = tl.validate_options(self.transport_name, self.settings())
        if problems:                                           # 和 expf validate 同一份校验，不合法不关窗
            self.problem_label.setText("; ".join(problems))
            return
        super().accept()

    def _test(self) -> None:
        self.test_btn.setEnabled(False)
        self.result_label.setProperty("state", "")
        self.result_label.setText("测试中…")
        run_connection_test(self._token, self.transport_name, self.settings(), self._serial_getter())

    def _on_result(self, token: object, ok: bool, text: str) -> None:
        if token is not self._token:
            return
        self.test_btn.setEnabled(True)
        self.result_label.setText(("✓ " if ok else "✗ ") + text)
        self.result_label.setProperty("state", "ok" if ok else "fail")
        self.result_label.style().unpolish(self.result_label)
        self.result_label.style().polish(self.result_label)
