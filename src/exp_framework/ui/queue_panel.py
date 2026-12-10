"""队列面板：单一看板 = exp_lock 权威游标（docs/queue/protocol.md §5）。

- 每 (platform, device) 一个顶层行（带摘要：运行中/排队数），下面 runs[]
  每项一行（状态 + outcome 原因 + 进展/心跳 + 会话 + 目录）。
- 每 2s 由主窗调用 refresh()；内容与心跳分桶都未变化时跳过重建。
- 重建会 clear() 整棵树，所以视图状态（展开/选中/滚动）必须按稳定身份
  显式保留：设备行以 (platform, device) 为键，run 行以 exp_id 为键。
  用户显式展开/收起优先；未操作过的设备默认"有活跃项则展开"。
- 行身份以结构化 dict 传出（platform/device/exp_id 分字段），不用冒号
  拼串——adb 代理设备名形如 127.0.0.1:16533，本身含冒号。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Set, Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QCheckBox, QHBoxLayout, QHeaderView, QLabel,
                               QPushButton, QTreeWidget, QTreeWidgetItem,
                               QTreeWidgetItemIterator, QVBoxLayout, QWidget)

from exp_framework.ui import palette
from exp_framework.utils.exp_lock import CURSOR_FILE, exp_lock_list, is_delayed

_HEARTBEAT_STALE_S = 120
_ACTIVE = ("queued", "running")

_STATE_TEXT = {
    "queued": "排队中", "running": "运行中", "done": "完成", "failed": "失败",
    "stopped": "已停止", "cleanup_failed": "清理失败(锁占用)",
}
_REASON_TEXT = {
    "ok": "正常", "user_stop": "用户停止", "launch_gate": "启动门禁失败",
    "progress_timeout": "进展停滞后强杀", "device_lost": "设备丢失",
    "crash": "异常", "signal": "信号停止", "cleanup_failed": "清理失败",
    "sched_failed": "调度失败",
}
# 颜色统一读 ui/palette.py（成败配色的唯一来源，审计面板读同一张）。只列出原来就上色的几个状态：
# 不认识的状态保持默认前景，不要突然变灰（palette.tone_of_state 对未知状态返回 muted，这里不用它）。
_STATE_COLOR = {s: QColor(palette.fg(palette.STATE_TONE[s]))
                for s in ("running", "queued", "done", "stopped", "failed", "cleanup_failed")}
_RED = QBrush(QColor(palette.fg("bad")))
_GRAY = QBrush(QColor(palette.fg("muted")))

_COLS = ["设备 / 实验", "状态", "原因", "进展 · 心跳", "会话 / 工具", "实验目录"]
_ROLE = Qt.UserRole


def _parse_ts(ts: Optional[str]) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(ts or "")
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


DeviceKey = Tuple[str, str]  # (platform, device)


class QueuePanel(QWidget):
    """队列看板（唯一数据源 = cursor；v2 runs[] 结构）。

    信号携带结构化身份，主窗不再解析字符串：
      stop_requested(platform, device, exp_id)
      open_path_requested(run_dir) / audit_requested(run_dir)
    """

    stop_requested = Signal(str, str, str)
    start_now_requested = Signal(str, str, str)
    open_path_requested = Signal(str)
    audit_requested = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        head = QHBoxLayout()
        src = QLabel(f"数据源 {CURSOR_FILE}")
        src.setObjectName("hint")
        head.addWidget(src, 1)
        self.hide_terminal = QCheckBox("隐藏终态")
        self.hide_terminal.setToolTip("只看排队中/运行中（终态项仍在 cursor 里）")
        self.hide_terminal.toggled.connect(self._force_refresh)
        head.addWidget(self.hide_terminal)
        lay.addLayout(head)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(_COLS)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        # 不用 Stretch：面板窄时 Stretch 列只分到剩余宽度，会被挤成 0
        # （只剩展开箭头）。固定初宽可拖拽，末列拉伸。
        hdr = self.tree.header()
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setStretchLastSection(True)
        for col, w in enumerate((300, 80, 110, 170, 130)):
            hdr.resizeSection(col, w)
        self.tree.itemExpanded.connect(self._on_expanded)
        self.tree.itemCollapsed.connect(self._on_collapsed)
        self.tree.itemDoubleClicked.connect(self._on_double_clicked)
        lay.addWidget(self.tree, 1)

        btns = QHBoxLayout()
        self.btn_stop = QPushButton("停止 / 撤队")
        self.btn_stop.setObjectName("danger")
        self.btn_start_now = QPushButton("立即执行")
        self.btn_start_now.setToolTip("延时中的排队项：取消剩余延时（不插队）")
        self.btn_open = QPushButton("打开实验目录")
        self.btn_audit = QPushButton("查看审计")
        for b in (self.btn_stop, self.btn_start_now, self.btn_open,
                  self.btn_audit):
            btns.addWidget(b)
        btns.addStretch(1)
        lay.addLayout(btns)
        self.btn_stop.clicked.connect(self._emit_stop)
        self.btn_start_now.clicked.connect(self._emit_start_now)
        self.btn_open.clicked.connect(
            lambda: self._emit_path(self.open_path_requested))
        self.btn_audit.clicked.connect(
            lambda: self._emit_path(self.audit_requested))

        self._last_blob = ""
        self._user_expanded: Set[DeviceKey] = set()
        self._user_collapsed: Set[DeviceKey] = set()
        self._rebuilding = False

    # ---------------- 视图状态记忆 ----------------

    def _on_expanded(self, item: QTreeWidgetItem) -> None:
        key = self._device_key(item)
        if self._rebuilding or key is None:
            return
        self._user_expanded.add(key)
        self._user_collapsed.discard(key)

    def _on_collapsed(self, item: QTreeWidgetItem) -> None:
        key = self._device_key(item)
        if self._rebuilding or key is None:
            return
        self._user_collapsed.add(key)
        self._user_expanded.discard(key)

    @staticmethod
    def _device_key(item: QTreeWidgetItem) -> Optional[DeviceKey]:
        info = item.data(0, _ROLE) or {}
        if info.get("kind") != "device":
            return None
        return (info["platform"], info["device"])

    @staticmethod
    def _identity(item: Optional[QTreeWidgetItem]) -> Optional[tuple]:
        if item is None:
            return None
        info = item.data(0, _ROLE) or {}
        if info.get("kind") == "run":
            return ("run", info["platform"], info["device"], info["exp_id"])
        if info.get("kind") == "device":
            return ("device", info["platform"], info["device"])
        return None

    # ---------------- 刷新 ----------------

    def _force_refresh(self) -> None:
        self._last_blob = ""
        self.refresh()

    def refresh(self) -> None:
        try:
            data = exp_lock_list()
            err = ""
        except Exception as exc:
            data = {"entries": {}}
            err = f"游标读取失败: {exc}"
        now = datetime.now(timezone.utc)
        # 哈希带心跳时间分桶：JSON 不变时陈旧度随时间推进仍能触发重建
        freshness = []
        for key, e in sorted((data.get("entries") or {}).items()):
            for r in (e.get("runs") or []):
                ts = _parse_ts(r.get("heartbeat_ts"))
                age = (now - ts).total_seconds() if ts else -1.0
                freshness.append(f"{key}:{r.get('exp_id')}:"
                                 f"{int(max(age, 0) // 30)}")
        blob = (json.dumps(data, sort_keys=True, ensure_ascii=False) + "|"
                + "|".join(freshness) + f"|err={err}"
                + f"|hide={self.hide_terminal.isChecked()}")
        if blob == self._last_blob:
            return
        self._last_blob = blob

        sel = self._identity(self.tree.currentItem())
        scroll = self.tree.verticalScrollBar().value()
        self._rebuilding = True
        try:
            self._rebuild(data, now, err)
            self._restore_selection(sel)
        finally:
            self._rebuilding = False
        self.tree.verticalScrollBar().setValue(scroll)

    def _rebuild(self, data: Dict[str, Any], now: datetime, err: str) -> None:
        tree = self.tree
        tree.clear()
        if err:
            it = QTreeWidgetItem(["(错误)", err])
            it.setForeground(1, _RED)
            tree.addTopLevelItem(it)
        hide = self.hide_terminal.isChecked()
        for key, e in sorted((data.get("entries") or {}).items()):
            platform = e.get("platform", key.split(":", 1)[0])
            device = e.get("device", key.split(":", 1)[-1])
            runs = e.get("runs") or []
            shown = [r for r in runs
                     if not hide or r.get("state") in _ACTIVE]
            running = [r for r in runs if r.get("state") == "running"]
            queued = [r for r in runs if r.get("state") == "queued"]
            if running:
                summary, color = "运行中", _STATE_COLOR["running"]
            elif queued:
                summary, color = "排队中", _STATE_COLOR["queued"]
            else:
                summary, color = "空闲", QColor(palette.fg("muted"))
            detail = (f"运行 {len(running)} · 排队 {len(queued)} · "
                      f"历史 {len(runs) - len(running) - len(queued)}")
            dev = QTreeWidgetItem([f"{platform} : {device}", summary, "",
                                   detail])
            dev.setData(0, _ROLE, {"kind": "device", "platform": platform,
                                   "device": device})
            font = dev.font(0)
            font.setBold(True)
            dev.setFont(0, font)
            dev.setForeground(1, QBrush(color))
            tree.addTopLevelItem(dev)
            for r in shown:
                dev.addChild(self._run_item(platform, device, r, now))
            dkey = (platform, device)
            if dkey in self._user_collapsed:
                expand = False
            elif dkey in self._user_expanded:
                expand = True
            else:
                expand = bool(running or queued)
            dev.setExpanded(expand)

    @staticmethod
    def _run_item(platform: str, device: str, r: Dict[str, Any],
                  now: datetime) -> QTreeWidgetItem:
        state = r.get("state", "?")
        outcome = r.get("outcome") or {}
        code = outcome.get("reason_code", "")
        reason = _REASON_TEXT.get(code, code or "-")
        hb = _parse_ts(r.get("heartbeat_ts"))
        age = int(max((now - hb).total_seconds(), 0)) if hb else -1
        stale = hb is not None and age > _HEARTBEAT_STALE_S \
            and state == "running"
        prog = r.get("progress_detail") or "-"
        delayed = is_delayed(r, now.timestamp())
        if state == "running":
            hb_txt = f"⚠ 心跳 {age}s 未更新" if stale else f"心跳 {age}s 前"
            prog_txt = f"{prog} · {hb_txt}"
        elif delayed:
            nb = _parse_ts(r.get("not_before"))
            left = int(max((nb - now).total_seconds(), 0)) if nb else 0
            at = nb.astimezone().strftime("%H:%M") if nb else "?"
            prog_txt = f"⏳ 延时，{at} 开始（剩 {left // 60}m{left % 60:02d}s）"
        else:
            prog_txt = prog
        it = QTreeWidgetItem([
            r.get("exp_id", ""), _STATE_TEXT.get(state, state), reason,
            prog_txt,
            f"{r.get('session_id') or 'manual'} / {r.get('agent_tool') or '-'}",
            r.get("run_dir", "")])
        it.setData(0, _ROLE, {"kind": "run", "platform": platform,
                              "device": device,
                              "exp_id": r.get("exp_id", ""),
                              "state": state,
                              "run_dir": r.get("run_dir") or ""})
        color = _STATE_COLOR.get(state)
        if color is not None:
            it.setForeground(1, QBrush(color))
        if code and code != "ok":
            it.setForeground(2, _RED)
        if stale:
            it.setForeground(3, _RED)
        tip = outcome.get("reason_detail")
        if tip:
            it.setToolTip(2, tip)
        it.setToolTip(0, r.get("exp_id", ""))
        return it

    def _restore_selection(self, ident: Optional[tuple]) -> None:
        if ident is None:
            return
        it = QTreeWidgetItemIterator(self.tree)
        while it.value():
            if self._identity(it.value()) == ident:
                self.tree.setCurrentItem(it.value())
                return
            it += 1

    # ---------------- 按钮 ----------------

    def _current_run(self) -> Optional[Dict[str, Any]]:
        it = self.tree.currentItem()
        info = (it.data(0, _ROLE) or {}) if it is not None else {}
        return info if info.get("kind") == "run" else None

    def _emit_stop(self) -> None:
        info = self._current_run()
        if info:
            self.stop_requested.emit(info["platform"], info["device"],
                                     info["exp_id"])

    def _emit_start_now(self) -> None:
        info = self._current_run()
        if info:
            self.start_now_requested.emit(info["platform"], info["device"],
                                          info["exp_id"])

    def _emit_path(self, sig) -> None:
        info = self._current_run()
        if info and info.get("run_dir"):
            sig.emit(info["run_dir"])

    def _on_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        info = item.data(0, _ROLE) or {}
        if info.get("kind") == "run" and info.get("run_dir"):
            self.audit_requested.emit(info["run_dir"])
