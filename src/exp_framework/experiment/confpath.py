"""配置路径引擎：用一条路径读 / 改 / 删 / 追加配置里的一个值。`expf edit`、`expf diff`、`expf matrix` 共用。

路径写法（和 `expf explain` 打印的“配置位置”一致）::

    config.zram.disksize                          点号逐层往下
    config.sysctl_nodes[param=mthp_16k].expected  列表元素按“字段=值”选，不用下标（下标会随增删变化）
    config.sysctl_nodes[0].expected               也允许下标，但只用于“读”和“改已有项”，不推荐
    sample_config.vmstat.keys                     数组
    config.backend.config.pattern

值的写法（命令行里的 `键=值`）：按 JSON 解析；解析不了就当字符串。所以 `1` 是整数、`true` 是布尔、`"1"` 是字符串、
`[always]` 解析不了是字符串 `[always]`（这正是 sysfs 的“选中项”写法）、`["a","b"]` 是数组。

操作：
    set     设置一个值，路径中间缺的对象自动创建；选择器匹配不到列表元素时报错（要新增元素用 append）
    unset   删除一个键（或匹配的列表元素）；不存在就报错，不静默
    append  往数组末尾追加一项；路径不存在则创建一个只含该项的数组。追加到列表元素（对象）时，值须是对象
    get     读一个值；不存在报错

所有操作都**不改入参**，返回新对象；出错抛 PathError，消息里指出是哪一段。
"""
from __future__ import annotations

import copy
import difflib
import json
import re
from typing import Any, Dict, Iterator, List, Tuple, Union

_SEG = re.compile(r"""^(?P<key>[^.\[\]]+)?(?P<sels>(?:\[[^\[\]]+\])*)$""")
_SEL = re.compile(r"\[([^\[\]]+)\]")


class PathError(ValueError):
    """路径写错 / 路径下没有这个东西 / 类型不符。"""


Step = Union[str, Tuple[str, str]]       # 键名 | ("sel", "param=mthp_16k") | ("idx", "0")


def parse_value(text: str) -> Any:
    """命令行里的值：按 JSON 解析，解析不了就是字符串。"""
    t = text.strip()
    try:
        return json.loads(t)
    except ValueError:
        return text


def parse(path: str) -> List[Step]:
    """路径 -> 步骤列表。键是 str；选择器是 ("sel", "字段=值")；下标是 ("idx", "0")。"""
    if not path or not path.strip():
        raise PathError("路径不能为空")
    steps: List[Step] = []
    # 点号分段，但方括号里的点不算（选择器的值可以含 `.`，如 param=a.b）
    segs, buf, depth = [], "", 0
    for ch in path.strip():
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "." and depth == 0:
            segs.append(buf)
            buf = ""
        else:
            buf += ch
    segs.append(buf)
    for n, seg in enumerate(segs):
        m = _SEG.match(seg)
        # 选择器只能跟在键后面（a[x=1]、a[x=1][y=2]），不能单独成段（a.[x=1]）；只有路径开头的第一段可以没有键（根是数组时）
        if not m or (not m.group("key") and not (n == 0 and m.group("sels"))):
            raise PathError(f"路径 {path!r} 里的 {seg!r} 写法不对（应是 键 或 键[字段=值]）")
        if m.group("key"):
            steps.append(m.group("key"))
        for sel in _SEL.findall(m.group("sels") or ""):
            steps.append(("idx", sel) if sel.isdigit() else ("sel", sel))
    for st in steps:
        if isinstance(st, tuple) and st[0] == "sel" and "=" not in st[1]:
            raise PathError(f"选择器 [{st[1]}] 应写成 [字段=值]，如 [param=mthp_16k]")
    return steps


def _show(steps: List[Step]) -> str:
    out = ""
    for st in steps:
        if isinstance(st, tuple):
            out += f"[{st[1]}]"
        else:
            out += ("." if out else "") + st
    return out


def _match(el: Any, sel: str) -> bool:
    k, _, v = sel.partition("=")
    return isinstance(el, dict) and k in el and str(el[k]) == v


def _find(lst: List[Any], st: Tuple[str, str], where: str) -> List[int]:
    kind, val = st
    if kind == "idx":
        i = int(val)
        if not 0 <= i < len(lst):
            raise PathError(f"{where}[{i}] 越界（共 {len(lst)} 项）")
        return [i]
    hit = [i for i, el in enumerate(lst) if _match(el, val)]
    return hit


def _walk_to_parent(root: Any, steps: List[Step], create: bool) -> Tuple[Any, Step]:
    """走到倒数第二步，返回 (父容器, 最后一步)。create=True 时缺的中间对象自动建。"""
    cur = root
    for n, st in enumerate(steps[:-1]):
        where = _show(steps[:n + 1])
        if isinstance(st, tuple):
            if not isinstance(cur, list):
                raise PathError(f"{_show(steps[:n])} 不是数组，不能用 [{st[1]}] 选元素（它是 {type(cur).__name__}）")
            hit = _find(cur, st, _show(steps[:n]))
            if not hit:
                raise PathError(f"{_show(steps[:n])} 里找不到 {st[1]} 的元素；现有: {_labels(cur, st[1].partition('=')[0])}"
                                f"。要新增一项请用 append（--append {_show(steps[:n])}=<整个对象>）")
            if len(hit) > 1:
                raise PathError(f"{where} 匹配到 {len(hit)} 个元素，选择器不唯一")
            cur = cur[hit[0]]
            continue
        if not isinstance(cur, dict):
            raise PathError(f"{_show(steps[:n])} 不是对象，不能再往下取 {st!r}（它是 {type(cur).__name__}）")
        if st not in cur or cur[st] is None:
            if not create:
                raise PathError(f"{where} 不存在" + _near(cur, st))
            nxt = steps[n + 1]
            cur[st] = [] if isinstance(nxt, tuple) else {}
        cur = cur[st]
    return cur, steps[-1]


def _labels(lst: List[Any], key: str) -> List[str]:
    return [str(el.get(key)) for el in lst if isinstance(el, dict) and key in el][:12]


def _near(obj: Dict[str, Any], key: str) -> str:
    hint = difflib.get_close_matches(key, list(obj), n=1)
    return f"（是不是 {hint[0]!r}？）" if hint else f"；现有键: {sorted(obj)[:12]}"


def get(root: Any, path: str) -> Any:
    steps = parse(path)
    cur = root
    for n, st in enumerate(steps):
        where = _show(steps[:n + 1])
        if isinstance(st, tuple):
            if not isinstance(cur, list):
                raise PathError(f"{_show(steps[:n])} 不是数组，不能用 [{st[1]}] 选元素")
            hit = _find(cur, st, _show(steps[:n]))
            if not hit:
                raise PathError(f"{where} 找不到；现有: {_labels(cur, st[1].partition('=')[0])}")
            if len(hit) > 1:
                raise PathError(f"{where} 匹配到 {len(hit)} 个元素，选择器不唯一")
            cur = cur[hit[0]]
        else:
            if not isinstance(cur, dict):
                raise PathError(f"{_show(steps[:n])} 不是对象，不能再往下取 {st!r}")
            if st not in cur:
                raise PathError(f"{where} 不存在" + _near(cur, st))
            cur = cur[st]
    return cur


def set_value(root: Any, path: str, value: Any) -> Any:
    steps = parse(path)
    new = copy.deepcopy(root)
    parent, last = _walk_to_parent(new, steps, create=True)
    if isinstance(last, tuple):
        if not isinstance(parent, list):
            raise PathError(f"{_show(steps[:-1])} 不是数组，不能用 [{last[1]}] 选元素")
        hit = _find(parent, last, _show(steps[:-1]))
        if len(hit) != 1:
            raise PathError(f"{_show(steps)} " + ("匹配不到任何元素；要新增元素请用 append" if not hit else
                                                 f"匹配到 {len(hit)} 个元素，选择器不唯一"))
        parent[hit[0]] = value
    else:
        if not isinstance(parent, dict):
            raise PathError(f"{_show(steps[:-1])} 不是对象，不能设置 {last!r}（它是 {type(parent).__name__}）")
        parent[last] = value
    return new


def unset(root: Any, path: str) -> Any:
    steps = parse(path)
    new = copy.deepcopy(root)
    parent, last = _walk_to_parent(new, steps, create=False)
    if isinstance(last, tuple):
        if not isinstance(parent, list):
            raise PathError(f"{_show(steps[:-1])} 不是数组，不能用 [{last[1]}] 选元素")
        hit = _find(parent, last, _show(steps[:-1]))
        if not hit:
            raise PathError(f"{_show(steps)} 找不到，没有可删的；现有: {_labels(parent, last[1].partition('=')[0])}")
        for i in sorted(hit, reverse=True):
            del parent[i]
    else:
        if not isinstance(parent, dict):
            raise PathError(f"{_show(steps[:-1])} 不是对象，不能删除 {last!r}")
        if last not in parent:
            raise PathError(f"{_show(steps)} 不存在，没有可删的" + _near(parent, last))
        del parent[last]
    return new


def append(root: Any, path: str, value: Any) -> Any:
    steps = parse(path)
    new = copy.deepcopy(root)
    parent, last = _walk_to_parent(new, steps, create=True)
    if isinstance(last, tuple):
        raise PathError(f"append 的路径应指向数组本身（如 config.sysctl_nodes），而不是其中某个元素 [{last[1]}]")
    if not isinstance(parent, dict):
        raise PathError(f"{_show(steps[:-1])} 不是对象，不能往 {last!r} 追加")
    cur = parent.get(last)
    if cur is None:
        parent[last] = [value]
    elif isinstance(cur, list):
        cur.append(value)
    else:
        raise PathError(f"{_show(steps)} 不是数组（它是 {type(cur).__name__}），不能追加；要改它的值请用 set")
    return new


# ---------------------------------------------------------------------------------------------
# 差异
# ---------------------------------------------------------------------------------------------

def _label_for(lst: List[Any], i: int) -> str:
    """列表元素在差异里的名字：优先用 param（sysctl_nodes / boot_params），没有则下标。"""
    el = lst[i]
    if isinstance(el, dict) and isinstance(el.get("param"), str) and sum(
            1 for e in lst if isinstance(e, dict) and e.get("param") == el["param"]) == 1:
        return f"[param={el['param']}]"
    return f"[{i}]"


def _leaves(obj: Any, prefix: str = "") -> Iterator[Tuple[str, Any]]:
    if isinstance(obj, dict):
        if not obj and prefix:
            yield prefix, obj
        for k, v in obj.items():
            yield from _leaves(v, f"{prefix}.{k}" if prefix else k)
    elif isinstance(obj, list):
        if not obj and prefix:
            yield prefix, obj
        # 标量数组（如 vmstat.keys）整体当一个值比较，差异里给出增减；对象数组逐元素展开
        if obj and all(not isinstance(e, (dict, list)) for e in obj):
            yield prefix, obj
            return
        for i in range(len(obj)):
            yield from _leaves(obj[i], f"{prefix}{_label_for(obj, i)}")
    else:
        yield prefix, obj


def diff(a: Any, b: Any) -> List[Dict[str, Any]]:
    """两份配置的差异，按路径排序。每项 {path, kind: added|removed|changed, old, new}。
    标量数组（如 vmstat.keys）给出 added_items / removed_items，不把几百项全展开。"""
    la, lb = dict(_leaves(a)), dict(_leaves(b))

    def _has_descendant(path: str, leaves: Dict[str, Any]) -> bool:
        return any(k.startswith(path + ".") or k.startswith(path + "[") for k in leaves)

    out: List[Dict[str, Any]] = []
    for path in sorted(set(la) | set(lb)):
        # 空容器（`vmstat: {}`）本身只是“这个键存在”的叶子：另一边在它下面长出了内容（或相反）时，容器并没有被删 / 新增，
        # 只有下面的内容变了——不要报成“删了 vmstat、又加了 vmstat.extra_keys”，那会让人担心采样器被删掉。
        if path in la and path not in lb and la[path] in ({}, []) and _has_descendant(path, lb):
            continue
        if path in lb and path not in la and lb[path] in ({}, []) and _has_descendant(path, la):
            continue
        if path not in lb:
            out.append({"path": path, "kind": "removed", "old": la[path], "new": None})
        elif path not in la:
            out.append({"path": path, "kind": "added", "old": None, "new": lb[path]})
        elif la[path] != lb[path]:
            row = {"path": path, "kind": "changed", "old": la[path], "new": lb[path]}
            if isinstance(la[path], list) and isinstance(lb[path], list):
                row["added_items"] = [x for x in lb[path] if x not in la[path]]
                row["removed_items"] = [x for x in la[path] if x not in lb[path]]
            out.append(row)
    return out


def _short(v: Any, n: int = 60) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n - 1] + "…"


def render_diff(rows: List[Dict[str, Any]]) -> List[str]:
    """差异 -> 给人看的行。"""
    lines = []
    for r in rows:
        if r["kind"] == "added":
            lines.append(f"+ {r['path']} = {_short(r['new'])}")
        elif r["kind"] == "removed":
            lines.append(f"- {r['path']}  (原值 {_short(r['old'])})")
        elif "added_items" in r:
            ad, rm = r["added_items"], r["removed_items"]
            lines.append(f"~ {r['path']}  数组 {len(r['old'])} → {len(r['new'])} 项"
                         + (f"；新增 {_short(ad)}" if ad else "") + (f"；去掉 {_short(rm)}" if rm else ""))
        else:
            lines.append(f"~ {r['path']}: {_short(r['old'])} → {_short(r['new'])}")
    return lines
