"""运行审计面板：一眼看结论，再往下看结果文件，最后才是配置和过程。

数据全部来自产物文件（只读），不做任何推断：
  - state/outcome.json（权威）→ 顶部结论条：结局原因码、一句话说明、退出码、用时
  - run_manifest.json → 摘要（开始 / 结束 / 样本数 / 发起者）和配置摘要
  - artifacts.json → 文件按角色分组（结果最先），没有就都归“其它”，不按名字猜
  - state/restart_ledger.tsv → 重启台账（如有）

每件事只出现一次：结局只在结论条里（不再另列 outcome / stop_reason.json / exit_code 几行），
manifest 里的 exp_lock（claim 几乎恒为 running、platform 与配置里的重复）不单列，只有发起会话 / 工具非空时才在摘要里留一行。
大文件（> audit_logic.PREVIEW_MAX_BYTES）只留路径和大小，点选时不读内容。
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame, QHBoxLayout,
                               QHeaderView, QLabel, QPlainTextEdit,
                               QPushButton, QSplitter, QStackedWidget,
                               QTableWidget, QTableWidgetItem, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from exp_framework.ui import audit_logic as al
from exp_framework.ui import palette

_PREVIEW_LINES = 200            # 文本预览最多显示的行数
_TABLE_ROWS = 300               # 表格预览最多显示的行数
_READ_BYTES = 256 * 1024        # 预览最多读这么多字节（文件本身不大于 PREVIEW_MAX_BYTES 才会读）
_MUTED = QBrush(QColor(palette.fg("muted")))
_PAGE_TEXT, _PAGE_TABLE, _PAGE_NOTE = 0, 1, 2


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _label(text: str, name: str, tone: Optional[str] = None, wrap: bool = False) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName(name)
    if tone:
        lab.setProperty("tone", tone)
    lab.setWordWrap(wrap)
    lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lab


class AuditPanel(QWidget):
    """审计面板。open_editor_requested -> 主窗用编辑器打开所选文件。"""

    open_editor_requested = Signal(str)
    open_path_requested = Signal(str)
    config_key_activated = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(8)

        top = QHBoxLayout()
        top.addWidget(QLabel("实验目录:"))
        self.dir_combo = QComboBox()
        self.dir_combo.setEditable(True)
        top.addWidget(self.dir_combo, 1)
        self.btn_load = QPushButton("载入")
        self.btn_open_dir = QPushButton("打开目录")
        self.btn_editor = QPushButton("用编辑器打开所选文件")
        top.addWidget(self.btn_load)
        top.addWidget(self.btn_open_dir)
        top.addWidget(self.btn_editor)
        lay.addLayout(top)

        # ---- 结论条 ----
        self.banner = QFrame()
        self.banner.setObjectName("auditBanner")
        self.banner.setProperty("tone", "muted")
        blay = QVBoxLayout(self.banner)
        blay.setContentsMargins(14, 10, 14, 10)
        blay.setSpacing(4)
        head = QHBoxLayout()
        self.headline = _label("还没有载入实验", "auditHeadline", "muted")
        head.addWidget(self.headline)
        self.badge_row = QHBoxLayout()
        self.badge_row.setSpacing(6)
        head.addLayout(self.badge_row)
        head.addStretch(1)
        self.duration = _label("", "auditMeta")
        head.addWidget(self.duration)
        blay.addLayout(head)
        self.detail = _label("在上方填 / 选实验目录再载入", "auditDetail", wrap=True)
        blay.addWidget(self.detail)
        self.identity = _label("", "auditMeta")
        blay.addWidget(self.identity)
        lay.addWidget(self.banner)

        # ---- 下面：左边文件和信息，右边预览 ----
        split = QSplitter(Qt.Horizontal)
        self.info_tree = QTreeWidget()
        self.info_tree.setHeaderLabels(["项目", "内容"])
        self.info_tree.setHeaderHidden(True)                  # “项目 / 内容”两个字没有信息量，还在右边空出一截灰
        self.info_tree.setUniformRowHeights(False)
        self.info_tree.setTextElideMode(Qt.ElideNone)
        self.info_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        hdr = self.info_tree.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)     # 标签列按内容撑开，不再 “cuttl…”
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        split.addWidget(self.info_tree)

        right = QWidget()
        rlay = QVBoxLayout(right)
        rlay.setContentsMargins(0, 0, 0, 0)
        self.preview_label = _label("文件预览（左侧点选文件）", "auditSection")
        rlay.addWidget(self.preview_label)
        self.stack = QStackedWidget()
        self.preview = QPlainTextEdit()
        self.preview.setObjectName("auditPreview")
        self.preview.setReadOnly(True)
        self.preview.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.stack.addWidget(self.preview)
        self.table = QTableWidget()
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.stack.addWidget(self.table)
        self.note = _label("", "auditFileNote", wrap=True)
        self.note.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.stack.addWidget(self.note)
        rlay.addWidget(self.stack, 1)
        split.addWidget(right)
        split.setSizes([520, 520])
        lay.addWidget(split, 1)

        self.btn_load.clicked.connect(lambda: self.load_run(self.dir_combo.currentText().strip()))
        self.btn_open_dir.clicked.connect(lambda: self.open_path_requested.emit(self.dir_combo.currentText().strip()))
        self.btn_editor.clicked.connect(self._emit_editor)
        self.info_tree.currentItemChanged.connect(self._on_selection)
        self.info_tree.itemClicked.connect(self._on_item_clicked)

        self._file_items: List[QTreeWidgetItem] = []
        self._current_dir = ""
        self._table_total = 0

    # ---------------- 候选目录 ----------------

    def update_candidates(self, dirs: List[str]) -> None:
        """刷新目录候选（保留当前文本）。"""
        cur = self.dir_combo.currentText()
        seen: List[str] = []
        for d in [cur] + list(dirs):
            if d and d not in seen:
                seen.append(d)
        self.dir_combo.blockSignals(True)
        self.dir_combo.clear()
        self.dir_combo.addItems(seen)
        self.dir_combo.setCurrentText(cur)
        self.dir_combo.blockSignals(False)

    # ---------------- 载入 ----------------

    def _reset(self) -> None:
        self.info_tree.clear()
        self._file_items = []
        self.preview.clear()
        self.preview_label.setText("文件预览（左侧点选文件）")
        self.stack.setCurrentIndex(_PAGE_TEXT)

    def _set_banner(self, tone: str, headline: str, detail: str, badges: List[Tuple[str, str]],
                    duration: str, identity: str) -> None:
        self.banner.setProperty("tone", tone)
        self.headline.setProperty("tone", tone)
        self.headline.setText(headline)
        self.detail.setText(detail)
        self.duration.setText(f"用时 {duration}" if duration not in ("", "-") else "")
        self.identity.setText(identity)
        while self.badge_row.count():
            w = self.badge_row.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        for text, btone in badges:
            self.badge_row.addWidget(_label(text, "auditBadge", btone))
        for w in (self.banner, self.headline):                   # 动态属性变了，让样式重新计算
            w.style().unpolish(w)
            w.style().polish(w)

    def load_run(self, run_dir: str) -> None:
        self._reset()
        run_dir = str(run_dir or "").strip()
        if not run_dir:
            self._set_banner("muted", "还没有载入实验", "在上方填 / 选实验目录再载入", [], "", "")
            return
        root = Path(run_dir)
        if not root.is_dir():
            self._set_banner("bad", "目录不存在", run_dir, [], "", "")
            return
        self._current_dir = run_dir
        manifest = _read_json(root / "run_manifest.json") or {}
        state_dir = root / "state"
        outcome = _read_json(state_dir / "outcome.json") or {}
        exit_code: Optional[str] = None
        try:
            exit_code = (state_dir / "exit_code").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        artifacts = _read_json(root / "artifacts.json") or {}
        roles = {str(e.get("path")): str(e.get("role")) for e in artifacts.get("files", []) if isinstance(e, dict)}

        c = al.conclusion(manifest, outcome, exit_code)
        exp_id = (manifest.get("exp_lock") or {}).get("exp_id") or root.name
        started = al.human_ts(manifest.get("start_host_ts"))
        self._set_banner(c["tone"], c["headline"], c["detail"], c["badges"], c["duration"],
                         f"{exp_id}" + (f"  ·  开始于 {started}" if started != "-" else ""))

        self._add_files(root, roles)
        self._add_summary(manifest)
        self._add_config(manifest)
        self._add_ledger(state_dir / "restart_ledger.tsv")

    # ---------------- 各分区 ----------------

    def _add_files(self, root: Path, roles: Dict[str, str]) -> None:
        files = self._list_files(root)
        if not files:
            return
        buckets: Dict[str, List[Tuple[str, int]]] = {}
        for rel, size in files:
            buckets.setdefault(al.role_of(rel, roles), []).append((rel, size))
        for role in sorted(buckets, key=al.role_rank):
            rows = sorted(buckets[role])
            # 次要的（日志 / 脚本 / 结局证据）默认折叠；但只有一个分组时（老目录没有 artifacts.json，全落在“其它”）一定展开，
            # 否则用户最想看的文件区被藏起来了
            group = self._group(f"{al.role_name(role)}（{len(rows)}）",
                                expanded=role not in ("log", "script", "evidence") or len(buckets) == 1)
            for rel, size in rows:
                big = not al.can_preview(size)
                item = QTreeWidgetItem([rel, al.human_size(size) + ("  · 太大，不加载" if big else "")])
                item.setData(0, Qt.UserRole, str(root / rel))
                item.setData(0, Qt.UserRole + 2, size)
                if role == "result":
                    f = item.font(0)
                    f.setBold(True)
                    item.setFont(0, f)
                item.setForeground(1, _MUTED)
                group.addChild(item)
                self._file_items.append(item)

    def _add_summary(self, manifest: Dict[str, Any]) -> None:
        rows: List[Tuple[str, Any]] = []
        if manifest:
            rows += [("样本数", manifest.get("samples", "-")), ("采样错误", manifest.get("sample_errors", "-")),
                     ("开始", al.human_ts(manifest.get("start_host_ts"))), ("结束", al.human_ts(manifest.get("end_host_ts")))]
            lk = manifest.get("exp_lock") or {}
            tool, sess = str(lk.get("agent_tool") or ""), str(lk.get("session_id") or "")
            if tool or sess:                               # 都为空（人在命令行里直接发起）就整行不出现
                # 只有一串会话号时，单写“发起”读起来像乱码，要说明那是什么
                rows.append(("发起", f"{tool} · {sess}" if tool and sess else tool) if tool else ("发起会话", sess))
        if rows:
            self._group("摘要", rows, expanded=True)

    def _add_config(self, manifest: Dict[str, Any]) -> None:
        cfg = manifest.get("config") or {}
        if not cfg:
            return
        backend = cfg.get("backend") or {}
        ec = cfg.get("exp_ctx") or {}
        sc = manifest.get("sample_config") or {}
        mode = sc.get("mode") or ("off" if sc.get("enabled") is False else "full")
        rows = [("后端", backend.get("name", "-")),
                ("实验", f"{ec.get('exp_name', '-')} @ {ec.get('platform', '-')}  设备 {ec.get('serial', '-')}"),
                ("采样模式", mode),
                ("采样间隔", f"{cfg.get('interval_s')} 秒" if cfg.get("interval_s") is not None else "-"),
                ("sysctl 节点", len(cfg.get("sysctl_nodes") or [])),
                ("启动参数", len(cfg.get("boot_params") or [])),
                ("采样器", ", ".join(sorted(k for k, v in sc.items()
                                            if isinstance(v, dict) and k != "cycle_sample"
                                            and v.get("enabled"))) or "-")]
        keys = ["config.backend.name", "config.exp_ctx", "config.sample_config.cycle_sample.interval_s",
                "config.sysctl_nodes", "config.boot_params", "config.sample_config"]
        self._group("配置摘要", rows, keys=keys, expanded=False)

    def _add_ledger(self, ledger: Path) -> None:
        if not ledger.exists():
            return
        head = [ln for ln in ledger.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][:6]
        self._group("重启台账", [(f"行 {i + 1}", ln[:220]) for i, ln in enumerate(head)], expanded=False)

    # ---------------- 渲染辅助 ----------------

    def _group(self, title: str, rows=(), keys=None, expanded: bool = True) -> QTreeWidgetItem:
        group = QTreeWidgetItem([title, ""])
        f = group.font(0)
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() + 1.0)
        group.setFont(0, f)
        group.setFlags(group.flags() & ~Qt.ItemIsSelectable)
        self.info_tree.addTopLevelItem(group)
        for i, (k, v) in enumerate(rows):
            text = al.scalar_text(v)
            child = QTreeWidgetItem([str(k), text])
            if text in ("缺失", "-", ""):
                child.setForeground(1, _MUTED)
            if keys is not None and i < len(keys) and keys[i]:
                child.setData(0, Qt.UserRole + 1, keys[i])
            group.addChild(child)
        group.setExpanded(expanded)
        return group

    @staticmethod
    def _list_files(root: Path) -> List[Tuple[str, int]]:
        out: List[Tuple[str, int]] = []
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            if len(rel.parts) > 2 or not p.is_file():
                continue
            try:
                out.append((str(rel), p.stat().st_size))
            except OSError:
                continue
        return out

    # ---------------- 交互 ----------------

    def _on_item_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        key = item.data(0, Qt.UserRole + 1)
        if key:
            self.config_key_activated.emit(str(key))
        path = item.data(0, Qt.UserRole)
        if path and (QApplication.keyboardModifiers() & Qt.ControlModifier):
            self.open_editor_requested.emit(str(path))

    def _show_note(self, title: str, text: str) -> None:
        self.preview_label.setText(title)
        self.note.setText(text)
        self.stack.setCurrentIndex(_PAGE_NOTE)

    def _on_selection(self, cur: Optional[QTreeWidgetItem], _prev: Optional[QTreeWidgetItem]) -> None:
        if cur is None:
            return
        path = cur.data(0, Qt.UserRole)
        if not path:
            return
        p = Path(path)
        size = cur.data(0, Qt.UserRole + 2)
        if size is None:
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
        if not al.can_preview(int(size)):
            self._show_note(f"{p.name}  ·  {al.human_size(size)}",
                            f"文件有 {al.human_size(size)}，超过 {al.human_size(al.PREVIEW_MAX_BYTES)}，不在这里加载。\n\n"
                            f"路径：\n{p}\n\n用「用编辑器打开所选文件」，或在终端里查看。")
            return
        try:
            with p.open("rb") as f:
                raw = f.read(_READ_BYTES)
        except OSError as e:
            self._show_note(p.name, f"读取失败: {e}")
            return
        text = raw.decode("utf-8", errors="replace")
        sep = al.looks_tabular(p.name)
        if sep and self._fill_table(text, sep):
            more = f"  ·  只显示前 {_TABLE_ROWS} 行，共 {self._table_total} 行" if self._table_total > _TABLE_ROWS else \
                f"  ·  {self._table_total} 行"
            self.preview_label.setText(f"{p.name}  ·  {al.human_size(size)}{more}")
            self.stack.setCurrentIndex(_PAGE_TABLE)
            return
        lines = text.splitlines()
        shown = "\n".join(lines[:_PREVIEW_LINES])
        if len(lines) > _PREVIEW_LINES or len(raw) == _READ_BYTES:
            shown += f"\n… 只显示开头 {min(len(lines), _PREVIEW_LINES)} 行"
        self.preview.setPlainText(shown)
        self.preview_label.setText(f"{p.name}  ·  {al.human_size(size)}")
        self.stack.setCurrentIndex(_PAGE_TEXT)

    def _fill_table(self, text: str, sep: str) -> bool:
        """csv / tsv 填进表格；解析不出像样的表就返回 False（回退成文本）。"""
        try:
            rows = list(csv.reader(io.StringIO(text), delimiter=sep))
        except csv.Error:
            return False
        rows = [r for r in rows if r]
        if len(rows) < 1 or max(len(r) for r in rows) < 2:
            return False
        header, body = rows[0], rows[1:_TABLE_ROWS + 1]
        ncol = max(len(r) for r in rows[:_TABLE_ROWS + 1])
        self.table.clear()
        self.table.setColumnCount(ncol)
        self.table.setRowCount(len(body))
        self.table.setHorizontalHeaderLabels([header[i] if i < len(header) else "" for i in range(ncol)])
        mono = QFont("DejaVu Sans Mono")
        mono.setPointSize(10)
        for r, row in enumerate(body):
            for c, val in enumerate(row):
                it = QTableWidgetItem(val)
                it.setFont(mono)
                if _is_number(val):
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(r, c, it)
        self._table_total = len(rows) - 1          # 数据行总数（不含表头），标题里要说清是不是只显示了一部分
        return True

    def _emit_editor(self) -> None:
        it = self.info_tree.currentItem()
        path = it.data(0, Qt.UserRole) if it is not None else None
        if path:
            self.open_editor_requested.emit(str(path))


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False
