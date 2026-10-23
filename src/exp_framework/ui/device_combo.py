"""设备下拉框（Qt 控件）：可编辑，候选 = 当前探测到的设备 + 历史用过的设备。

数据来自 `device_logic.py`（纯逻辑、只读 queue 存储），本控件只负责：
  - 绿点 = 正在探测到的设备；灰圈 = 历史设备（来源是 run_cursor，见 tooltip）
  - 换传输时记住各传输上次用的设备标识（adb 的序列号不会带到 ssh 输入框里）
  - 数据刷新时保留用户正在输入/已选择的值，不清空
  - 用户展开下拉时发 `refresh_requested`，由主窗决定要不要重新探测/重读历史

文本始终就是设备标识本身（没有“（在线）”这种后缀），因为 `currentText()` 直接进 `exp_ctx.serial`。
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QComboBox, QWidget

from exp_framework.ui.device_logic import DeviceChoice

_ONLINE = "#1b7f3b"
_HISTORY = "#8b93a1"
_ICONS: Dict[bool, QIcon] = {}


def _dot_icon(online: bool) -> QIcon:
    """在线=实心绿点；历史=灰色空心圈。不用外部图片，缩放下都清楚。"""
    if online in _ICONS:
        return _ICONS[online]
    dpr = 2.0
    pm = QPixmap(int(10 * dpr), int(10 * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    if online:
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(_ONLINE))
    else:
        p.setPen(QPen(QColor(_HISTORY), 1.4))
        p.setBrush(Qt.NoBrush)
    p.drawEllipse(QRectF(1.6, 1.6, 6.8, 6.8))
    p.end()
    icon = QIcon(pm)
    _ICONS[online] = icon
    return icon


class DeviceCombo(QComboBox):
    """设备标识输入框。可直接打字（任意 adb 序列号 / user@host），也可从下拉里挑。"""

    refresh_requested = Signal()          # 用户展开下拉：主窗可以顺手更新候选
    device_committed = Signal(str)        # 用户从下拉选中，或手输后回车/失焦

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)   # 手打的临时值不污染候选列表
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(18)
        self.setAccessibleName("设备标识")
        self._transport = ""
        self._choices: List[DeviceChoice] = []
        self._remembered: Dict[str, str] = {}      # 传输 → 上次用的设备标识（会话内）
        self._signature: tuple = ()
        self.activated.connect(lambda _idx: self.device_committed.emit(self.currentText().strip()))
        self.lineEdit().editingFinished.connect(
            lambda: self.device_committed.emit(self.currentText().strip()))

    def showPopup(self) -> None:                   # noqa: N802 (Qt override)
        """展开前先发信号：主窗可以顺手刷新历史/探测设备，不阻塞弹窗。"""
        self.refresh_requested.emit()
        super().showPopup()

    # ---------------- 数据 ----------------

    def set_candidates(self, transport: str, choices: Sequence[DeviceChoice]) -> None:
        """更新候选。换传输时自动切到该传输上次的设备（没有就取第一个候选）。"""
        transport = str(transport or "")
        current = self.currentText().strip()
        switched = bool(self._transport) and transport != self._transport
        if switched and current:
            self._remembered[self._transport] = current
        self._transport = transport
        self._choices = list(choices)
        self._rebuild(switched=switched)

    def choices(self) -> List[DeviceChoice]:
        return list(self._choices)

    def current_choice(self) -> Optional[DeviceChoice]:
        text = self.currentText().strip()
        return next((c for c in self._choices if c.serial == text), None)

    # ---------------- 绘制 ----------------

    def _rebuild(self, *, switched: bool) -> None:
        signature = (self._transport,
                     tuple((c.serial, c.online, c.runs, c.last_ts) for c in self._choices))
        if not switched and signature == self._signature:
            return
        current = self.currentText().strip()      # clear() 之前保存，刷新后照原样放回
        had_items = self.count() > 0
        self._signature = signature

        self.blockSignals(True)
        try:
            self.clear()
            for choice in self._choices:
                self.addItem(_dot_icon(choice.online), choice.serial)
                idx = self.count() - 1
                self.setItemData(idx, choice.detail, Qt.ToolTipRole)
        finally:
            self.blockSignals(False)

        target = self._remembered.get(self._transport, "").strip() if switched else current
        if not target and (switched or not had_items) and self.count():
            target = self.itemText(0)             # 首次有候选 / 换传输：给个默认；用户主动清空则不覆盖
        self.setCurrentText(target)               # 解阻塞后再写，textChanged 正常发出去
