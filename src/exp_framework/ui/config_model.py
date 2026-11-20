"""配置树模型：模板 JSON <-> 勾选/编辑三态工作台（Qt Model/View）。

角色与语义：
- 每个叶子一行：勾选(包含/排除) + 键名 + 值；容器行：三态勾选 + 折叠
- 最终配置 = 修剪树：只保留勾选节点（顶层 "_" 开头的元数据键提交时剔除）
- 工具栏联动字段(serial, config.exp_ctx.{platform,exp_name,serial})：值列只读，随工具栏刷新

性能约定（展开滚动是压测大头）：
- QAbstractItemModel + internalPointer 直接持 Node，index()/parent()/rowCount() 全 O(1)
- 不用 QTreeWidget.setItemWidget；委托只负责编辑器，绘制走默认（无自绘）
- 视图侧 setUniformRowHeights(True)（main_window 负责），滚动时模型零信号
- dataChanged 按"受影响子树/祖先链"精确发射，不做全模型信号
- path()/tooltip 惰性缓存；列表重编号时子树缓存与元素级编辑记录整体失效
- find_path 贪心匹配含 "." 的键（如 sysctl 参数名做键）
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import (QAbstractItemModel, QModelIndex, QObject,
                            QRegularExpression, QLocale,
                            QSortFilterProxyModel, Qt, Signal)
from PySide6.QtGui import QBrush, QColor, QDoubleValidator
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QLabel,
                               QLineEdit, QPlainTextEdit,
                               QStyledItemDelegate, QVBoxLayout)

# ---- 标题字段：不建树节点，独立存到 model._name，UI 顶部单独大标题显示。----
# 旧键 `_template`、顶层 `serial`、run_manifest 复制来的运行结果键已从全部模板清掉，
# 校验器（validation.TOP_LEVEL_KEYS）也会拒绝它们——UI 不再替它们兜底，否则 UI 里看到的
# 和实际提交/校验的就不是同一份东西。
NAME_KEY = "name"

# ---- Perfetto 风格分区列表：固定分区 -> 树里的路径。
# 左侧分区列表的每一项对应树上的一个（可能不存在的）子树根；main_window
# 用 setRootIndex 把视图临时钉到该子树，不需要另建模型/另存数据。
# "其它" 分区（键 "_other"）没有固定路径，是 config 下不属于任何已知
# 子键的剩余字段的合成容器，由 list_sections() 现算。----
SECTIONS: List[Tuple[str, str]] = [
    ("backend", "config.backend"),
    ("platform", "config.platform"),
    ("exp_ctx", "config.exp_ctx"),
    ("precondition", "config.precondition"),
    ("sysctl_nodes", "config.sysctl_nodes"),
    ("boot_params", "config.boot_params"),
    ("sample_config", "sample_config"),
]
_SECTION_CHILD_KEYS = {"backend", "platform", "exp_ctx", "precondition",
                       "sysctl_nodes", "boot_params"}

# ---- 采样主开关路径：取消勾选 = 输出 {"enabled": false}（框架级关断）----
MASTER_GATE_PATH = "sample_config"

# ---- 采样模式：sample_config.mode = full / light / off（与 expf sampling 命令同一语义）----
SAMPLE_MODE_PATH = "sample_config.mode"
SAMPLE_MODES = ("full", "light", "off")

# ---- 工具栏联动字段：path -> 说明 ----
SYNC_PATHS = {
    "config.exp_ctx.platform": "实验平台/队列域（工具栏管理）",
    "config.exp_ctx.exp_name": "实验名（工具栏管理）",
    "config.exp_ctx.serial": "exp_ctx.serial（工具栏管理）",
}

_TYPE_LABEL = {"dict": "对象", "list_scalar": "列表", "list_obj": "对象列表",
               "bool": "布尔", "int": "整数", "float": "浮点", "str": "字符串",
               "null": "空"}

_SKIP = object()  # 修剪时表示"剔除"


class Node:
    """树节点：key/值/类型/勾选态；row=在父 children 中的序号（O(1) parent）。"""
    __slots__ = ("key", "value", "ntype", "parent", "children", "checked",
                 "sync", "gated", "is_element", "row", "_path", "spec")

    def __init__(self, key: str, value: Any, ntype: str, parent: "Node",
                 is_element: bool = False):
        self.key = key
        self.value = value
        self.ntype = ntype
        self.parent = parent
        self.children: List["Node"] = []
        self.checked = Qt.Checked
        self.sync = ""
        self.gated = False  # 开关型容器：勾选态 ↔ enabled 值联动（sample_config 域）
        self.is_element = is_element
        self.row = 0
        self._path: Optional[str] = None
        # 包清单 params 里这个参数的规格（type/enum/default/description/items/flag），非包参数为 None。
        # 来源只读 manifest.params——UI 不自己硬编码候选值，否则和校验器的口径会分叉。
        self.spec: Optional[Dict[str, Any]] = None

    def path(self) -> str:
        if self._path is None:
            if self.parent is None or self.parent.key == "\0root":
                self._path = self.key
            else:
                self._path = f"{self.parent.path()}.{self.key}"
        return self._path

    def invalidate_paths(self) -> None:
        self._path = None
        for c in self.children:
            c.invalidate_paths()

    def leaf_count(self) -> int:
        if not self.children:
            return 1
        return sum(c.leaf_count() for c in self.children)


def package_param_specs() -> Dict[str, Dict[str, Dict[str, Any]]]:
    """各插件声明的参数规格：{"sampler:<名>"|"backend:<名>"|"platform:<名>": {参数名: 规格}}。

    唯一来源是插件自己的 `params` 声明（校验器用的是同一份），UI 不自己编候选值。
    没声明 params 的插件不出现（未声明 = 不校验，没有可提示的东西）。"""
    import exp_framework.backend  # noqa: F401  (注册副作用)
    import exp_framework.platform  # noqa: F401  (注册副作用)
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    from exp_framework.backend import packaged as backend_pkgs
    from exp_framework.experiment import samplers  # noqa: F401  (注册副作用)
    from exp_framework.experiment.samplers import packaged as sampler_pkgs
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for kind, table in (("sampler", sampler_pkgs.MANIFESTS), ("backend", backend_pkgs.MANIFESTS)):
        for name, m in table.items():
            if m.params:
                out[f"{kind}:{name}"] = m.params
    for name, cls in PLATFORM_REGISTRY.items():
        specs = cls.declared_params()
        if specs:
            out[f"platform:{name}"] = specs
    return out


def _sampling_mode_spec() -> Dict[str, Any]:
    """采样模式字段的规格（枚举与说明都来自核心声明，UI 不另写一份）。"""
    from exp_framework.experiment import schema
    s = schema.spec("mode") or {}
    return {"type": "string", "enum": list(s.get("enum") or SAMPLE_MODES),
            "description": s.get("description", "")}


def param_spec_for_path(path: str, specs: Dict[str, Dict[str, Dict[str, Any]]],
                        backend_name: str = "", platform_name: str = "") -> Optional[Dict[str, Any]]:
    """配置树路径 → 该节点对应的包参数规格（数组元素 `[i]` → 数组 items 的规格，含 enum）。

    sample_config.mode                      → 采样模式的固定枚举（full/light/off）
    sample_config.<采样器>.<参数>[.[i]]       → sampler:<采样器> 的 params
    config.backend.config.<参数>[.[i]]        → backend:<backend_name> 的 params
    config.platform.<参数>[.[i]]              → platform:<platform_name> 的 params
    后端名/平台名不在路径里（在 config.backend.name / config.exp_ctx.platform），所以由调用方传入。"""
    if path == SAMPLE_MODE_PATH:
        return _sampling_mode_spec()
    segs = path.split(".")
    elem = bool(segs) and segs[-1].startswith("[") and segs[-1].endswith("]")
    if elem:
        segs = segs[:-1]
    if len(segs) == 3 and segs[0] == "sample_config":
        table = specs.get(f"sampler:{segs[1]}")
    elif len(segs) == 4 and segs[:3] == ["config", "backend", "config"] and backend_name:
        table = specs.get(f"backend:{backend_name}")
    elif len(segs) == 3 and segs[:2] == ["config", "platform"] and platform_name:
        table = specs.get(f"platform:{platform_name}")
    else:
        return None
    spec = (table or {}).get(segs[-1])
    if spec is None:
        return None
    if elem:
        return spec.get("items") if spec.get("type") == "array" else None
    return spec


def _spec_tip(spec: Optional[Dict[str, Any]]) -> str:
    """包参数规格 → tooltip 追加文本（空规格返回空串）。"""
    if not spec:
        return ""
    lines = []
    if spec.get("description"):
        lines.append(str(spec["description"]))
    bits = []
    if spec.get("type"):
        bits.append(f"类型 {spec['type']}")
    if "default" in spec:
        bits.append(f"默认 {json.dumps(spec['default'], ensure_ascii=False)}")
    if "enum" in spec:
        bits.append(f"候选 {json.dumps(spec['enum'], ensure_ascii=False)}")
    if spec.get("items") and spec["items"].get("enum"):
        bits.append(f"元素候选 {json.dumps(spec['items']['enum'], ensure_ascii=False)}")
    if bits:
        lines.append("；".join(bits))
    return ("\n[参数] " + "\n       ".join(lines)) if lines else ""


def _detect_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return "null"


def build_node(key: str, value: Any, parent: Optional[Node],
               is_element: bool = False) -> Node:
    """JSON 值 -> 节点（dict/list 递归；列表元素 key="[i]"，is_element 全程传递）。"""
    if isinstance(value, dict):
        node = Node(key, None, "dict", parent, is_element=is_element)
        for i, (k, v) in enumerate(value.items()):
            child = build_node(str(k), v, node)
            child.row = i
            node.children.append(child)
        return node
    if isinstance(value, list):
        scalar = all(not isinstance(v, (dict, list)) for v in value)
        node = Node(key, None, "list_scalar" if scalar else "list_obj",
                    parent, is_element=is_element)
        for i, v in enumerate(value):
            child = build_node(f"[{i}]", v, node, is_element=True)
            child.row = i
            node.children.append(child)
        return node
    return Node(key, value, _detect_type(value), parent, is_element=is_element)


class ConfigTreeModel(QAbstractItemModel):
    """配置树模型。列：0=包含 1=键/路径 2=值 3=类型。"""

    COL_CHECK, COL_KEY, COL_VALUE, COL_TYPE = range(4)
    edited = Signal()  # 任何勾选/编辑/结构变化（供 JSON 预览防抖刷新）

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._root = Node("\0root", None, "dict", None)
        self._edits: Dict[str, Any] = {}
        self._name: str = ""  # name：独立大标题，不建树节点
        self._last_mode: str = "full"  # 主开关 关→开 时恢复到的模式
        self._gray = QBrush(QColor(120, 120, 120))
        self._blue = QBrush(QColor(40, 90, 160))

    # ---------------- 装载 ----------------

    def load(self, data: Dict[str, Any]) -> None:
        """整棵模板重建（模板切换/外部编辑器保存后调用）。"""
        self.beginResetModel()
        self._root = Node("\0root", None, "dict", None)
        self._name = ""
        if data.get(NAME_KEY):
            self._name = str(data[NAME_KEY])
        children = []
        for k, v in data.items():
            if k == NAME_KEY:
                continue  # 标题字段不进工作台树
            child = build_node(str(k), v, self._root)
            child.row = len(children)
            children.append(child)
        self._root.children = children
        self._mark_sync(self._root, "")
        self._mark_gated(self._root, "")
        self._mark_params()
        self._last_mode = self.sampling_mode()
        self._edits = {}
        self.endResetModel()

    def name(self) -> str:
        """标题文案（name）；无则空串。"""
        return self._name

    def list_sections(self) -> List[Tuple[str, str, int]]:
        """Perfetto 风格分区枚举：[(label, path, field_count), ...]。

        只列模板里实际存在的固定分区 + 合成的"其它"分区（config 下不属于
        任何已知子键的剩余字段，没有就不出现）。field_count = 该子树叶子数，
        供左侧列表显示"sysctl_nodes (12)"这种计数。main_window 用 path 找
        到对应 Node 后 setRootIndex 局部显示，本方法不改变树结构。
        """
        out: List[Tuple[str, str, int]] = []
        for label, path in SECTIONS:
            node = self.find_path(path)
            if node is not None:
                out.append((label, path, node.leaf_count()))
        config_node = self.find_path("config")
        if config_node is not None:
            other_leaf = sum(
                c.leaf_count() for c in config_node.children
                if c.key not in _SECTION_CHILD_KEYS)
            if other_leaf:
                out.append(("其它 (config.*)", "config", other_leaf))
        return out

    def _mark_params(self) -> None:
        """把包清单 params 的规格挂到对应节点（枚举下拉与提示的数据源）。

        参数节点本身（含整个数组，用于提示）和数组元素（拿 items 规格，用于下拉）都挂。
        值不在 enum 里也照常显示——UI 不替校验器拒绝，入队前 validate_config 会按同一份清单报错。"""
        specs = package_param_specs()
        if not specs:
            return
        bn = self.find_path("config.backend.name")
        backend_name = str(bn.value) if bn is not None and bn.value else ""
        pn = self.find_path("config.exp_ctx.platform")
        platform_name = str(pn.value) if pn is not None and pn.value else ""
        stack = list(self._root.children)
        while stack:
            n = stack.pop()
            if n.children:
                stack.extend(n.children)
            n.spec = param_spec_for_path(n.path(), specs, backend_name, platform_name)

    def _mark_gated(self, node: Node, prefix: str) -> None:
        """标记开关型容器：**只有** sample_config 本体（采样总开关）。

        采样器没有各自的 enabled 开关——“键存在才启用”：取消勾选 = 导出里没有该键
        （_prune 对未勾节点的默认行为），不需要也不应该往里注入 enabled:false
        （校验器会拒绝 cycle_sample.enabled 之类的注入）。模板里用户自己写的
        `enabled` 布尔只是普通字段，可编辑。
        `mode`（full/light/off）是采样模式，由配置面板顶部的下拉统一管理。
        """
        for c in node.children:
            path = f"{prefix}.{c.key}" if prefix else c.key
            if path == MASTER_GATE_PATH and c.ntype == "dict" and c.children \
                    and not c.is_element:
                c.gated = True
                for x in c.children:
                    if x.key == "enabled" and x.ntype == "bool":
                        x.sync = "enabled（随容器勾选联动，勿手改）"
                    elif x.key == "mode":
                        x.sync = "采样模式（用配置面板顶部的下拉切换）"
                c.checked = (Qt.Unchecked if self._mode_of_section(c) == "off"
                             else Qt.Checked)

    def _sample_config_node(self) -> Optional[Node]:
        sc = self.find_path("sample_config")
        return sc if sc is not None and sc.ntype == "dict" else None

    @staticmethod
    def _child(node: Node, key: str) -> Optional[Node]:
        return next((c for c in node.children if c.key == key), None)

    def _mode_of_section(self, sc: Node) -> str:
        """一个 sample_config 段的有效模式：主开关关 > enabled=false > mode > full。"""
        if sc.gated and sc.checked == Qt.Unchecked:
            return "off"
        en = self._child(sc, "enabled")
        if en is not None and en.ntype == "bool" and en.value is False:
            return "off"
        md = self._child(sc, "mode")
        mode = str(md.value or "") if md is not None else "full"
        return mode if mode in SAMPLE_MODES else "full"

    def sampling_mode(self) -> str:
        """当前有效采样模式；语义与框架 resolve_sample_config 一致。"""
        sc = self._sample_config_node()
        return "full" if sc is None else self._mode_of_section(sc)

    def set_sampling_mode(self, mode: str) -> bool:
        """切换采样模式：只动 sample_config.mode（必要时新建），并同步老 enabled。

        full=全采、light=只采声明轻量的采样器、off=不采样。配置里没列任何
        采样器时也允许切换；切到 light/off 会建出 sample_config.mode，切回
        full 时若本来没有 mode 就不再写多余的键。
        """
        if mode not in SAMPLE_MODES:
            return False
        sc = self._sample_config_node()
        if sc is None:
            if self.find_path("sample_config") is not None:
                return False          # 不是对象：不猜，交校验器报错
            sc = self._insert_dict_child(self._root, "sample_config", {})
        # 空 section 在 load 时不会被 _mark_gated 标到；一旦用模式开关动它，
        # 就按 gated 语义导出（off 时保留 {"enabled": false, "mode": "off"}）。
        sc.gated = True
        if mode != "off":
            self._last_mode = mode
        self._apply_sampling_mode(
            sc, mode,
            create_mode=(mode != "full" or self._child(sc, "mode") is not None))
        self.edited.emit()
        return True

    def _apply_sampling_mode(self, sc: Node, mode: str, *,
                             create_mode: bool) -> None:
        md = self._child(sc, "mode")
        if md is None and create_mode:
            md = self._insert_dict_child(sc, "mode", mode)
            md.spec = _sampling_mode_spec()
        if md is not None:
            md.sync = "采样模式（用配置面板顶部的下拉切换）"
            if md.checked != Qt.Checked:
                md.checked = Qt.Checked
                self._emit_node(md)
            if md.value != mode:
                md.value = mode
                self._emit_node(md)
        en = self._child(sc, "enabled")
        if en is not None and en.ntype == "bool":
            want = mode != "off"
            if en.value != want:
                en.value = want
                self._emit_node(en)
        want_check = Qt.Checked if mode != "off" else Qt.Unchecked
        if sc.checked != want_check:
            sc.checked = want_check
            self._emit_node(sc)
        self._emit_ancestors(sc)

    def _insert_dict_child(self, parent: Node, key: str, value: Any) -> Node:
        """运行时给对象加一个子键（只用于采样模式这种 UI 级开关）。"""
        row = len(parent.children)
        self.beginInsertRows(self._container_idx(parent), row, row)
        child = build_node(key, value, parent)
        child.row = row
        child.checked = (Qt.Unchecked if parent.checked == Qt.Unchecked
                         else Qt.Checked)
        parent.children.append(child)
        self.endInsertRows()
        self._rederive_up(parent)
        return child

    def _set_gated_check(self, sc: Node, state: Qt.CheckState) -> None:
        """主开关：只切自己，不把子项全部打开/关闭（否则重新打开会悄悄全采）。"""
        if state == Qt.Unchecked:
            cur = self._mode_of_section(sc)
            if cur != "off":
                self._last_mode = cur
            self._apply_sampling_mode(sc, "off", create_mode=False)
        else:
            mode = self._last_mode if self._last_mode in SAMPLE_MODES else "full"
            self._apply_sampling_mode(sc, "full" if mode == "off" else mode,
                                      create_mode=False)
        self.edited.emit()

    def _gated_enabled_value(self, node: Node) -> Any:
        """gated 容器输出用 enabled 值：未勾=必 false；勾了=用模板/联动值。"""
        if node.checked == Qt.Unchecked:
            return False
        for x in node.children:
            if x.key == "enabled" and x.ntype == "bool":
                return x.value
        return True  # 模板未携带 enabled 的合成场景（勾选=开）

    def _sync_gated_values(self, node: Node) -> None:
        """用户切换勾选后，把子树内 gated 容器的 enabled 叶子值对齐新状态。"""
        stack = [node]
        while stack:
            n = stack.pop()
            if n.gated:
                val = n.checked != Qt.Unchecked
                for x in n.children:
                    if x.key == "enabled" and x.ntype == "bool":
                        x.value = val
            stack.extend(n.children)

    def can_remove(self, node: Node) -> bool:
        """右键菜单用：gated/runtime/sync 子树不可删（关断语义走取消勾选）。"""
        p = node.parent
        if p is None or node.sync or node.gated \
                or (p is self._root and node.key in ("config", "sample_config")) \
                or self._subtree_has_locked(node):
            return False
        return True

    def _mark_sync(self, node: Node, prefix: str) -> None:
        """递归标记联动字段；沿传路径串，不预缓存全树 path()。"""
        for c in node.children:
            path = f"{prefix}.{c.key}" if prefix else c.key
            if path in SYNC_PATHS:
                c.sync = SYNC_PATHS[path]
            if c.children:
                self._mark_sync(c, path)

    def node_from_index(self, index: QModelIndex) -> Optional[Node]:
        if not index.isValid():
            return None
        return index.internalPointer()

    def find_path(self, path: str) -> Optional[Node]:
        """按 "." 分段贪心匹配（兼容键名本身含 "." 的情况）。"""
        return self._find(self._root, path.split("."))

    def _find(self, node: Node, segs: List[str]) -> Optional[Node]:
        if not segs:
            return None
        for take in range(len(segs), 0, -1):
            cand = ".".join(segs[:take])
            for c in node.children:
                if c.key == cand:
                    if take == len(segs):
                        return c
                    hit = self._find(c, segs[take:])
                    if hit is not None:
                        return hit
        return None

    # ---------------- QAbstractItemModel 基本面（全部 O(1)）----------------

    def index(self, row: int, col: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        pnode = parent.internalPointer() if parent.isValid() else self._root
        if 0 <= row < len(pnode.children):
            return self.createIndex(row, col, pnode.children[row])
        return QModelIndex()

    def parent(self, index: QModelIndex) -> QModelIndex:
        node = index.internalPointer() if index.isValid() else None
        if node is None or node.parent is None or node.parent is self._root:
            return QModelIndex()
        return self.createIndex(node.parent.row, 0, node.parent)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        node = parent.internalPointer() if parent.isValid() else self._root
        return len(node.children)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 4

    def hasChildren(self, parent: QModelIndex = QModelIndex()) -> bool:
        node = parent.internalPointer() if parent.isValid() else self._root
        return bool(node.children)

    def headerData(self, section: int, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return ("包含", "键 / 路径", "值", "类型")[section]
        return None

    def flags(self, index: QModelIndex):
        base = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        node = self.node_from_index(index)
        if index.column() == self.COL_CHECK:
            if node is not None and node.sync:
                return base  # 联动字段：勾选框锁定（开关语义在容器行）
            return base | Qt.ItemIsUserCheckable
        if (index.column() == self.COL_VALUE and node is not None
                and not node.children and not node.sync
                and node.ntype not in ("dict", "list_scalar", "list_obj")):
            return base | Qt.ItemIsEditable
        return base

    # ---------------- data ----------------

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        node = self.node_from_index(index)
        if node is None:
            return None
        col = index.column()
        if role == Qt.CheckStateRole:
            return node.checked if col == self.COL_CHECK else None
        if role == Qt.EditRole and col == self.COL_VALUE:
            return node.value
        if role == Qt.ToolTipRole:
            if col == self.COL_KEY:
                tip = node.path()
                if node.sync:
                    tip += f"\n[联动] {node.sync}"
                tip += _spec_tip(node.spec)
                return tip
            if col == self.COL_VALUE and isinstance(node.value, str):
                return node.value[:400]
            return None
        if role == Qt.ForegroundRole:
            if col == self.COL_VALUE and node.sync:
                return self._blue  # 联动字段值=工具栏镜像，蓝显
            if node.checked == Qt.Unchecked:
                return self._gray
            return None
        if role != Qt.DisplayRole:
            return None
        if col == self.COL_KEY:
            return node.key
        if col == self.COL_TYPE:
            return _TYPE_LABEL.get(node.ntype, node.ntype)
        if col == self.COL_VALUE:
            if node.sync:
                return str(node.value) if node.value is not None else "(空)"
            if node.ntype == "dict":
                tip = "· ◉开关" if node.gated else ""
                return f"〔对象 · {len(node.children)} 项{tip}〕"
            if node.ntype in ("list_scalar", "list_obj"):
                return f"〔列表 {len(node.children)} 项〕"
            if node.ntype == "bool":
                return "true" if node.value else "false"
            if node.ntype == "null":
                return "null"
            return str(node.value)
        return None

    def setData(self, index: QModelIndex, value, role=Qt.EditRole) -> bool:
        node = self.node_from_index(index)
        if node is None:
            return False
        if index.column() == self.COL_CHECK and role == Qt.CheckStateRole:
            self.set_checked(node, Qt.CheckState(value))
            self.edited.emit()
            return True
        if index.column() == self.COL_VALUE and role == Qt.EditRole:
            if not self._set_leaf_value(node, value):
                return False
            self._edits[node.path()] = node.value
            self._emit_node(node)
            self._emit_ancestors(node)
            self.edited.emit()
            return True
        return False

    def _set_leaf_value(self, node: Node, value) -> bool:
        if node.children or node.sync \
                or node.ntype in ("dict", "list_scalar", "list_obj"):
            return False
        try:
            if node.ntype == "bool":
                node.value = bool(value) if isinstance(value, bool) \
                    else str(value).strip().lower() in ("true", "1", "yes")
            elif node.ntype == "int":
                node.value = int(str(value).strip())
            elif node.ntype == "float":
                node.value = float(str(value).strip())
            elif node.ntype == "null":
                s = str(value)
                node.value = None if s == "" else s
                if node.value is not None:
                    node.ntype = "str"  # null 编辑为文本后类型随之升级
            else:
                node.value = str(value)
        except (TypeError, ValueError):
            return False
        return True

    # ---------------- 勾选传播 ----------------

    def set_checked(self, node: Node, state: Qt.CheckState) -> None:
        """勾选/取消：向下传播到全部后代，向上重算三态；按受影响范围发信号。

        采样总开关（gated）例外：只切自己，不传播到采样器子树——否则
        “关掉再打开”会把用户单独取消勾选的采样器悄悄全部打开。
        """
        if node.gated:
            self._set_gated_check(node, state)
            return
        self._set_subtree(node, state)
        p = node.parent
        while p is not None and p is not self._root:
            p.checked = self._derive(p)
            p = p.parent
        self._sync_gated_values(node)  # 用户切换 = 开关意图，联动 enabled 值
        if node.children:
            self._emit_node(node)
            self._emit_subtree(node)
        else:
            self._emit_node(node)
        self._emit_ancestors(node)
        self.edited.emit()  # 勾选即编辑：JSON 预览必须刷新

    def _set_subtree(self, node: Node, state: Qt.CheckState) -> None:
        node.checked = state
        for c in node.children:
            self._set_subtree(c, state)

    def _derive(self, node: Node) -> Qt.CheckState:
        if node.gated:
            # 开关型容器的勾选是用户直接控制的独立开关，
            # 不从子项派生（否则"唯一子域被关"会把主开关连带翻转）
            return node.checked
        states = [c.checked for c in node.children]
        if not states:
            return node.checked
        if all(s == Qt.Checked for s in states):
            return Qt.Checked
        if all(s == Qt.Unchecked for s in states):
            return Qt.Unchecked
        return Qt.PartiallyChecked

    def _rederive_all(self) -> None:
        """自底向上重算全部容器三态（reapply 批量回放后调用一次）。"""
        def rec(node: Node) -> None:
            for c in node.children:
                rec(c)
            if node.children:
                node.checked = self._derive(node)
        rec(self._root)

    def _rederive_up(self, node: Node) -> None:
        """结构编辑后：自 node 向上重算容器三态并刷新对应行。"""
        p = node
        while p is not None and p is not self._root:
            if p.children:
                p.checked = self._derive(p)
            self._emit_node(p)
            p = p.parent

    # ---------------- 信号发射（精确范围）----------------

    def _idx(self, node: Node, col: int = 0) -> QModelIndex:
        return self.createIndex(node.row, col, node)

    def _emit_node(self, node: Node) -> None:
        if node.parent is None:
            return
        idx = self._idx(node, 0)
        self.dataChanged.emit(idx, self._idx(node, 3))

    def _emit_subtree(self, node: Node) -> None:
        for c in node.children:
            self._emit_node(c)
            if c.children:
                self._emit_subtree(c)

    def _emit_ancestors(self, node: Node) -> None:
        p = node.parent
        while p is not None and p is not self._root:
            self._emit_node(p)
            p = p.parent

    # ---------------- 修剪导出 / 状态导出回放 ----------------

    def prune_to_config(self, strip_underscore: bool = True) -> Dict[str, Any]:
        """勾选语义 -> 最终配置（dict 部分勾选=保留勾选子项；空容器剔除）。

        name 单独存于 self._name，不在树里，这里用 "name" 键回填到导出结果最前。
        """
        out: Dict[str, Any] = {}
        if self._name:
            out["name"] = self._name
        for c in self._root.children:
            if strip_underscore and c.key.startswith("_"):
                continue
            v = self._prune(c)
            if v is not _SKIP:
                out[c.key] = v
        return out

    def _prune(self, node: Node) -> Any:
        if node.gated:
            # 开关型容器：永不因自身未勾而剔除（深合并回落默认=违背关断意图）。
            # 未勾 = 框架级关断，只留 {"enabled": false} 骨架（有 mode 时一并写 off）；
            # 勾选 = enabled 用模板/联动值，子项按各自勾选输出。
            d: Dict[str, Any] = {"enabled": self._gated_enabled_value(node)}
            if node.checked == Qt.Unchecked:
                if self._child(node, "mode") is not None:
                    d["mode"] = "off"
                return d
            for c in node.children:
                if c.key == "enabled" and c.ntype == "bool":
                    continue  # 值已显式输出
                v = self._prune(c)
                if v is not _SKIP:
                    d[c.key] = v
            return d
        if node.checked == Qt.Unchecked:
            return _SKIP
        if node.ntype == "dict":
            d = {}
            for c in node.children:
                v = self._prune(c)
                if v is not _SKIP:
                    d[c.key] = v
            # 整组显式勾选 -> 保留（含空对象）；部分勾选且无命中 -> 剔除
            return d if (d or node.checked == Qt.Checked) else _SKIP
        if node.ntype in ("list_scalar", "list_obj"):
            items = [v for c in node.children if (v := self._prune(c)) is not _SKIP]
            return items if (items or node.checked == Qt.Checked) else _SKIP
        return node.value

    def export_state(self) -> Tuple[Dict[str, int], Dict[str, Any]]:
        """(checks: path->state, edits: path->value)；外部编辑器保存后回放用。"""
        checks: Dict[str, int] = {}
        stack = list(self._root.children)
        while stack:
            n = stack.pop()
            checks[n.path()] = int(n.checked.value)
            stack.extend(n.children)
        return checks, dict(self._edits)

    def reapply_state(self, checks: Dict[str, int], edits: Dict[str, Any]) -> None:
        """回放勾选与编辑（外部重载后恢复工作台状态）。"""
        self._edits = {}
        # 按路径深度升序回放：父先于子，set_subtree 不会覆盖已回放的子状态
        for path in sorted(checks, key=lambda p: p.count(".")):
            state = checks[path]
            node = self.find_path(path)
            if node is not None:
                self._set_subtree(node, Qt.CheckState(state))
        self._rederive_all()
        for path, value in edits.items():
            node = self.find_path(path)
            if node is None:
                continue
            if node.ntype in ("list_scalar", "list_obj") and isinstance(value, list):
                self._rebuild_list(node, value)
            elif not node.children:
                self._set_leaf_value(node, value)
                self._edits[path] = node.value
        self._rederive_all()
        self._emit_subtree(self._root)
        self.edited.emit()

    # ---------------- 工具栏联动 ----------------

    def sync_runtime_params(self, serial: str, platform: str, exp_name: str) -> None:
        """工具栏值写入联动节点（只改已存在节点；缺节点由提交注入兜底）。"""
        mapping = {"config.exp_ctx.serial": serial,
                   "config.exp_ctx.platform": platform,
                   "config.exp_ctx.exp_name": exp_name}
        for path, val in mapping.items():
            if not val:
                continue
            node = self.find_path(path)
            if node is not None and node.value != val:
                node.value = val
                self._emit_node(node)
                if path == "config.exp_ctx.platform":
                    self._mark_params()          # 换平台 = 换一套设置声明，提示/下拉跟着换

    # ---------------- 结构编辑（右键菜单）----------------

    def add_list_item(self, node: Node) -> None:
        """列表尾部追加一项（标量按旧类型推默认值；对象列表按末项节点克隆结构）。"""
        elem_spec = (node.spec or {}).get("items") if node.spec else None
        if node.ntype == "list_scalar":
            if elem_spec and elem_spec.get("enum"):
                val = elem_spec["enum"][0]        # 包清单声明了候选：新元素默认第一个，别一加就违反 enum
            elif node.children and all(c.ntype == "int" for c in node.children):
                val = 0
            elif node.children and all(c.ntype == "float" for c in node.children):
                val = 0.0
            else:
                val = ""
        else:
            val = self._blank_from_node(node.children[-1]) if node.children else {}
        pidx = self._container_idx(node)
        self.beginInsertRows(pidx, len(node.children), len(node.children))
        child = build_node(f"[{len(node.children)}]", val, node, is_element=True)
        child.row = len(node.children)
        child.spec = elem_spec                    # 新元素同样出下拉/提示（_mark_params 只在 load 时跑一次）
        # 新元素继承父列表勾选态，避免"父未勾、子已勾"的不变量破坏
        child.checked = Qt.Unchecked if node.checked == Qt.Unchecked else Qt.Checked
        node.children.append(child)
        self.endInsertRows()
        self._rederive_up(node)
        self._edits[node.path()] = self._list_values(node)
        self.edited.emit()

    def _blank_from_node(self, node: Node) -> Any:
        """按节点结构生成空白克隆值（dict 结构保留键，标量给类型默认值）。"""
        if node.ntype == "dict":
            return {c.key: self._blank_from_node(c) for c in node.children}
        if node.ntype in ("list_scalar", "list_obj"):
            return [self._blank_from_node(c) for c in node.children]
        if node.ntype == "int":
            return 0
        if node.ntype == "float":
            return 0.0
        if node.ntype == "bool":
            return False
        if node.ntype == "null":
            return None
        return ""

    def remove_path(self, node: Node) -> bool:
        """删除该节点（元素/子树均可；根/顶层骨架/运行时/联动字段防误删）。"""
        p = node.parent
        if p is None or node.sync \
                or (p is self._root and node.key in ("config", "sample_config")) \
                or self._subtree_has_locked(node):
            return False
        removed_prefix = node.path() + "."
        removed_row = node.row
        pidx = self._container_idx(p)
        self.beginRemoveRows(pidx, removed_row, removed_row)
        p.children.pop(removed_row)
        if removed_row < len(p.children):
            self._renumber(p)  # 行号/键必须在 endRemoveRows 前就位（Qt 契约）
            self._drop_child_edits(p)  # 移位后兄弟元素级编辑路径整体失义
        self.endRemoveRows()
        for k in [k for k in self._edits
                  if k == removed_prefix[:-1] or k.startswith(removed_prefix)]:
            del self._edits[k]
        # 祖先链上的列表整体值全部刷新（嵌套列表内删除不能留旧值）
        anc = p
        while anc is not None and anc is not self._root:
            if anc.ntype in ("list_scalar", "list_obj"):
                self._edits[anc.path()] = self._list_values(anc)
            anc = anc.parent
        self._rederive_up(p)
        self.edited.emit()
        return True

    def move_item(self, node: Node, delta: int) -> bool:
        """列表元素上移/下移一格（Qt beginMoveRows 目标行语义已对齐）。"""
        p = node.parent
        if p is None or p.ntype not in ("list_scalar", "list_obj"):
            return False
        new_row = node.row + (1 if delta > 0 else -1)
        if not (0 <= new_row < len(p.children)):
            return False
        pidx = self._container_idx(p)
        dest = new_row + 1 if delta > 0 else new_row
        self.beginMoveRows(pidx, node.row, node.row, pidx, dest)
        item = p.children.pop(node.row)
        p.children.insert(new_row, item)
        self._renumber(p)  # endMoveRows 前行号/键必须就位
        self.endMoveRows()
        self._drop_child_edits(p)
        self._edits[p.path()] = self._list_values(p)
        self.edited.emit()
        return True

    def batch_set_scalar_items(self, node: Node, lines: List[str]) -> bool:
        if node.ntype != "list_scalar":
            return False
        vals: List[Any] = []
        for ln in lines:
            s = ln.rstrip("\n")
            try:
                vals.append(int(s))
            except ValueError:
                try:
                    vals.append(float(s))
                except ValueError:
                    vals.append(s)
        self._rebuild_list(node, vals)
        self._edits[node.path()] = vals
        self.edited.emit()
        return True

    def batch_set_json_items(self, node: Node, text: str) -> bool:
        if node.ntype not in ("list_scalar", "list_obj"):
            return False
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return False
        if not isinstance(data, list):
            return False
        self._rebuild_list(node, data)
        self._edits[node.path()] = data
        self.edited.emit()
        return True

    def _rebuild_list(self, node: Node, values: List[Any]) -> None:
        pidx = self._container_idx(node)
        if node.children:
            self.beginRemoveRows(pidx, 0, len(node.children) - 1)
            node.children = []
            self.endRemoveRows()
        if values:
            self.beginInsertRows(pidx, 0, len(values) - 1)
            for i, v in enumerate(values):
                child = build_node(f"[{i}]", v, node, is_element=True)
                child.row = i
                node.children.append(child)
            self.endInsertRows()
        # JSON 批量替换可能改变 scalar/obj 属性，重算类型
        node.ntype = "list_scalar" if all(
            not isinstance(v, (dict, list)) for v in values) else "list_obj"
        node.invalidate_paths()
        self._drop_child_edits(node)
        self._edits[node.path()] = self._list_values(node)
        self._rederive_up(node)

    def _list_values(self, node: Node) -> List[Any]:
        return [c.value for c in node.children]

    def _renumber(self, node: Node) -> None:
        for i, c in enumerate(node.children):
            c.row = i
            if c.is_element:
                c.key = f"[{i}]"
        node.invalidate_paths()

    def _drop_child_edits(self, node: Node) -> None:
        """列表重编号后，元素级编辑记录路径已失义，整体失效。"""
        prefix = node.path() + ".["
        for k in [k for k in self._edits if k.startswith(prefix)]:
            del self._edits[k]

    def _container_idx(self, node: Node) -> QModelIndex:
        """结构编辑的父容器索引：root -> QModelIndex()（顶层行的合法父）。"""
        if node is self._root or node.parent is None:
            return QModelIndex()
        return self.createIndex(node.row, 0, node)

    def _subtree_has_locked(self, node: Node) -> bool:
        stack = [node]
        while stack:
            n = stack.pop()
            if n.sync:
                return True
            stack.extend(n.children)
        return False


# ---------------- 过滤代理 ----------------

class ConfigFilterProxy(QSortFilterProxyModel):
    """键名/路径/值 子串过滤（Qt 递归过滤：命中叶子的祖先链自动保留）。"""

    def __init__(self, model: ConfigTreeModel):
        super().__init__()
        self.setSourceModel(model)
        self.setRecursiveFilteringEnabled(True)
        self._needle = ""

    def set_needle(self, text: str) -> None:
        self._needle = text.strip().lower()
        self.invalidateFilter()

    def filterAcceptsRow(self, src_row: int, src_parent: QModelIndex) -> bool:
        if not self._needle:
            return True
        m: ConfigTreeModel = self.sourceModel()
        node = m.node_from_index(m.index(src_row, 0, src_parent))
        if node is None:
            return False
        if self._needle in node.key.lower():
            return True
        if self._needle in node.path().lower():
            return True
        return (not node.children and node.value is not None
                and self._needle in str(node.value).lower())


# ---------------- 值编辑委托 ----------------

class _MultiLineEdit(QPlainTextEdit):
    """多行文本编辑器（长字符串/name），失焦即提交。"""


class ConfigDelegate(QStyledItemDelegate):
    """按 ntype 出编辑器：bool=下拉、int/float=校验行编辑、长 str=多行框。"""

    def _node(self, index: QModelIndex) -> Optional[Node]:
        model = index.model()
        src = model.mapToSource(index) if hasattr(model, "mapToSource") else index
        sm = model.sourceModel() if hasattr(model, "sourceModel") else model
        return sm.node_from_index(src)

    def createEditor(self, parent, option, index):
        node = self._node(index)
        if node is None or node.children or node.sync:
            return None
        if node.ntype == "bool":
            combo = QComboBox(parent)
            combo.addItems(["false", "true"])
            combo.currentIndexChanged.connect(
                lambda _i, ed=combo: self.commitData.emit(ed))
            return combo
        enum = (node.spec or {}).get("enum")
        if enum:
            # 包清单声明了候选值：下拉，且只能选候选（可编辑自由输入会绕过 enum）。
            # 当前值若不在候选里（旧模板/手写），setEditorData 会把它作为第一项保留，不静默改值。
            combo = QComboBox(parent)
            combo.addItems([str(e) for e in enum])
            combo.setProperty("is_enum", True)
            combo.currentIndexChanged.connect(
                lambda _i, ed=combo: self.commitData.emit(ed))
            return combo
        if node.ntype == "str" and ("\n" in str(node.value) or len(str(node.value)) > 120):
            return _MultiLineEdit(parent)
        line = QLineEdit(parent)
        if node.ntype == "int":
            line.setValidator(QRegularExpressionValidator(
                QRegularExpression(r"^-?\d+$"), line))
        elif node.ntype == "float":
            dv = QDoubleValidator(line)
            dv.setLocale(QLocale.c())
            line.setValidator(dv)
        return line

    def setEditorData(self, editor, index):
        node = self._node(index)
        value = node.value if node is not None else index.data(Qt.EditRole)
        if isinstance(editor, QComboBox) and editor.property("is_enum"):
            texts = [editor.itemText(i) for i in range(editor.count())]
            cur = "" if value is None else str(value)
            if cur not in texts:
                editor.insertItem(0, cur)          # 保留当前（不合法）值，让用户看见而不是被悄悄改掉
            editor.setCurrentIndex(editor.findText(cur))
        elif isinstance(editor, QComboBox):
            editor.setCurrentIndex(1 if value else 0)
        elif isinstance(editor, _MultiLineEdit):
            editor.setPlainText("" if value is None else str(value))
        elif isinstance(editor, QLineEdit):
            editor.setText("" if value is None else str(value))
        else:
            super().setEditorData(editor, index)

    def setModelData(self, editor, model, index):
        if isinstance(editor, QComboBox) and editor.property("is_enum"):
            # 写回文本即可：_set_leaf_value 按节点已有类型（int/float/str）统一转换，所有编辑共用这一条路径
            model.setData(index, editor.currentText(), Qt.EditRole)
        elif isinstance(editor, QComboBox):
            model.setData(index, editor.currentText() == "true", Qt.EditRole)
        elif isinstance(editor, _MultiLineEdit):
            model.setData(index, editor.toPlainText(), Qt.EditRole)
        elif isinstance(editor, QLineEdit):
            model.setData(index, editor.text(), Qt.EditRole)
        else:
            super().setModelData(editor, model, index)


# ---------------- 批量编辑对话框 ----------------

def run_batch_dialog(parent, title: str, text: str,
                     json_mode: bool = False) -> Optional[str]:
    """返回新文本；取消返回 None。json_mode 时 OK 前做 JSON 数组校验。"""
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(680, 460)
    lay = QVBoxLayout(dlg)
    lay.addWidget(QLabel("逐行一项（可直接粘贴）" if not json_mode
                         else "JSON 数组（保存前校验）"))
    edit = QPlainTextEdit()
    edit.setPlainText(text)
    lay.addWidget(edit, 1)
    err = QLabel("")
    err.setStyleSheet("color: #b00;")
    lay.addWidget(err)
    btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    btns.rejected.connect(dlg.reject)
    lay.addWidget(btns)

    def _accept():
        t = edit.toPlainText()
        if json_mode:
            try:
                data = json.loads(t)
                if not isinstance(data, list):
                    err.setText("需要 JSON 数组，例如 [\"a\",\"b\"]")
                    return
            except json.JSONDecodeError as e:
                err.setText(f"JSON 解析失败: {e}")
                return
        dlg.accept()

    btns.accepted.connect(_accept)
    return edit.toPlainText() if dlg.exec() else None
