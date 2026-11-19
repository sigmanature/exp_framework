"""expf explain：把框架里已有的声明打印出来，让人和 AI 查而不是猜、翻文档。

它**不存任何信息**，只读已有的声明并排版：
  - 核心配置键 → experiment/schema.py（含义、子字段、注意事项、示例）
  - 采样器 / 后端 / 平台 / 传输 → 各自的 `params` 声明（清单型包读 sampler.json / backend.json，Python 类读类属性）
  - 默认值 → 分层合并后的真实值（采样器声明 < config/default_sample_config.json），并标出来自哪一层
  - 通用规则 → 只在这里写一次（例如“数组类参数写了就是整表替换默认值”）

用法见 `expf explain --help`；输出结构见 `entry()`（`--json` 就是它）。
"""
from __future__ import annotations

import difflib
import json
from typing import Any, Dict, List, Optional, Tuple

from exp_framework.experiment import schema

KIND_LABEL = {"core": "配置键", "sampler": "采样器", "backend": "后端", "platform": "平台", "transport": "传输"}
ARRAY_RULE = "数组类参数写了就是**整表替换**默认值，不是追加（要在默认基础上加几项，需把默认项一并写上）。"
UNDECLARED = "（未声明 params：写任何键都不会被校验，也没有说明可查）"


class ExplainError(Exception):
    """查不到 / 有歧义：消息里带候选，直接打印给用户。"""


# ---------------------------------------------------------------------------------------------
# 取数：把四类插件统一成同一种 entry
# ---------------------------------------------------------------------------------------------

def _load_registries() -> None:
    import exp_framework.backend  # noqa: F401
    import exp_framework.platform  # noqa: F401
    import exp_framework.experiment.samplers  # noqa: F401


def _plain(text: str) -> str:
    """说明里的 markdown 加粗标记在终端里是原样显示的，去掉。"""
    return (text or "").replace("**", "")


def _first_line(text: str) -> str:
    for ln in (text or "").strip().splitlines():
        ln = ln.strip().strip("`")
        if ln:
            return ln
    return ""


def _class_desc(cls: Any) -> str:
    m = getattr(cls, "manifest", None)
    return (getattr(m, "description", "") or getattr(cls, "description", "") or _first_line(cls.__doc__ or "")).strip()


def _params_of(cls: Any) -> Optional[Dict[str, Dict[str, Any]]]:
    """规范化后的 params；None = 未声明。清单型包的 params 在 manifest 上，Python 类在类属性上。"""
    m = getattr(cls, "manifest", None)
    if m is not None:
        return m.params
    return cls.declared_params()


def _plugin_names() -> Dict[str, Dict[str, Any]]:
    """kind -> {name: cls 或 [cls]}"""
    _load_registries()
    from exp_framework.experiment.config import sampler_config_keys
    from exp_framework.experiment.experiment import REGISTRY
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    from exp_framework.transport import TRANSPORT_REGISTRY
    return {"sampler": dict(sampler_config_keys()), "backend": dict(REGISTRY),
            "platform": dict(PLATFORM_REGISTRY), "transport": dict(TRANSPORT_REGISTRY)}


def _field_rows(params: Dict[str, Dict[str, Any]], defaults: Optional[Dict[str, Tuple[Any, str]]] = None) -> List[Dict[str, Any]]:
    rows = []
    for name, p in params.items():
        row: Dict[str, Any] = {"name": name, "type": p.get("type", ""), "required": bool(p.get("required")),
                               "description": (p.get("description") or "").strip()}
        if p.get("enum"):
            row["enum"] = list(p["enum"])
        if p.get("type") == "array" and p.get("items"):
            row["items"] = p["items"].get("type")
        d = (defaults or {}).get(name)
        if d is not None:
            row["default"], row["default_source"] = d
        elif "default" in p:
            row["default"], row["default_source"] = p["default"], "声明"
        rows.append(row)
    return rows


def _sampler_defaults(key: str, classes: List[Any]) -> Dict[str, Tuple[Any, str]]:
    """采样器参数的有效默认值与来源：采样器声明 < config/default_sample_config.json。"""
    from exp_framework.experiment.config import load_default_sample_config
    out: Dict[str, Tuple[Any, str]] = {}
    for cls in classes:
        for k, v in (cls.param_defaults() or {}).items():
            out[k] = (v, "声明")
    layer = load_default_sample_config().get(key) or {}
    for k, v in layer.items():
        if k != "enabled":
            out[k] = (v, "config/default_sample_config.json")
    return out


def _core_entry(key: str) -> Dict[str, Any]:
    s = schema.spec(key)
    where = f"config.{key}" if s["where"] == "config" else (
        f"sample_config.{key}" if s["where"] == "sample" else key)
    e: Dict[str, Any] = {"kind": "core", "name": key, "path": where, "description": s["description"], "facts": [],
                         "declared": True, "kind_of_value": s["kind"]}
    if "type" in s:
        e["type"] = s["type"]
        if "default" in s:
            e["default"] = s["default"]
    fields = schema.fields_of(key)
    if fields:
        e["fields"] = _field_rows(fields)
        e["fields_title"] = {"list": "每一项的字段", "map": "每个模块的字段", "object": "字段"}.get(s["kind"], "字段")
    if s["kind"] == "list":
        e["facts"].append(("形状", "数组，每项一个对象"))
    elif s["kind"] == "map":
        e["facts"].append(("形状", "以名字为键的对象"))
    if s.get("note"):
        e["notes"] = [s["note"]]
    if "example" in s:
        e["example"] = {where.split(".")[0] if s["where"] == "config" else key: s["example"]} if s["where"] != "config" \
            else {key: s["example"]}
    # 容器类的键顺带列出可选项
    names = _plugin_names()
    if key == "backend":
        e["choices"] = [(n, _class_desc(c)) for n, c in sorted(names["backend"].items())]
    elif key == "platform":
        e["choices"] = [(n, _class_desc(c)) for n, c in sorted(names["platform"].items())]
    elif key == "transport":
        e["choices"] = [(n, _class_desc(c)) for n, c in sorted(names["transport"].items())]
    elif key == "sample_config":
        e["choices"] = [(n, _first_desc(cs)) for n, cs in sorted(names["sampler"].items())]
    return e


def _first_desc(classes: List[Any]) -> str:
    for c in classes:
        d = _class_desc(c)
        if d:
            return d
    return ""


def _sampler_entry(key: str, classes: List[Any]) -> Dict[str, Any]:
    merged: Dict[str, Dict[str, Any]] = {}
    declared = False
    for cls in classes:
        p = _params_of(cls)
        if p is not None:
            declared = True
            merged.update(p)
    mans = [c.manifest for c in classes if getattr(c, "manifest", None) is not None]
    e: Dict[str, Any] = {"kind": "sampler", "name": key, "path": f"sample_config.{key}",
                         "description": (mans[0].description if mans else "") or _first_desc(classes), "facts": [],
                         "declared": declared}
    if mans:
        e["facts"].append(("运行位置", {"device": "设备侧", "host": "宿主机侧"}.get(mans[0].runs_on, mans[0].runs_on)))
    need = sorted({o for c in classes for o in (getattr(c, "requires_os", None) or ())})
    e["facts"].append(("目标系统", "、".join(need) if need else "不限"))
    if len(classes) > 1:
        e["facts"].append(("实现", f"{len(classes)} 个采样器共用本键：" + "、".join(
            f"{c.name}（{'周期采样' if getattr(c, 'periodic', False) else '起止快照/其它'}）" for c in classes)))
    e["facts"].append(("启用方式", "键存在即启用（写 `{}` 用默认参数）；`enabled: false` 显式关闭"))
    if any(getattr(c, "light", False) for c in classes):
        e["facts"].append(("轻采样", "保留（sample_config.mode=light 时仍然启动）"))
    if declared:
        e["fields"] = _field_rows(merged, _sampler_defaults(key, classes))
        e["fields_title"] = "参数"
        if any(r["type"] == "array" for r in e["fields"]):
            e["notes"] = [ARRAY_RULE]
            names = {r["name"] for r in e["fields"]}
            extra = sorted(n for n in names if n.startswith("extra_") and n[6:] in names)
            if extra:
                e["notes"].append("要在默认基础上多采几项，用 " + " / ".join(extra) + "（追加），不要改 "
                                  + " / ".join(n[6:] for n in extra) + "（整表替换）。")
    else:
        e["notes"] = [UNDECLARED]
    outs: Dict[str, str] = {}
    for c in classes:
        outs.update(c.declared_outputs())
    if outs:
        e["outputs"] = outs
    e["example"] = {"sample_config": {key: {}}}
    return e


def _backend_entry(name: str, cls: Any) -> Dict[str, Any]:
    p = _params_of(cls)
    m = getattr(cls, "manifest", None)
    e: Dict[str, Any] = {"kind": "backend", "name": name, "path": "config.backend", "description": _class_desc(cls),
                         "facts": [], "declared": p is not None}
    if m is not None:
        e["facts"].append(("运行位置", {"device": "设备侧", "host": "宿主机侧"}.get(m.runs_on, m.runs_on)))
    need = getattr(cls, "requires_os", None)
    e["facts"].append(("目标系统", "、".join(need) if need else "不限"))
    if p is not None:
        e["fields"] = _field_rows(p)
        e["fields_title"] = "参数（写在 config.backend.config 下）"
        if any(r["type"] == "array" for r in e["fields"]):
            e["notes"] = [ARRAY_RULE]
    else:
        e["notes"] = [UNDECLARED]
    outs = cls.declared_outputs()
    if outs:
        e["outputs"] = outs
    e["example"] = {"config": {"backend": {"name": name, "config": {}}}}
    return e


def _platform_entry(name: str, cls: Any) -> Dict[str, Any]:
    p = _params_of(cls)
    trs = list(getattr(cls, "transports", ()) or ())
    e: Dict[str, Any] = {"kind": "platform", "name": name, "path": "config.exp_ctx.platform", "description": _class_desc(cls),
                         "facts": [("目标系统", getattr(cls, "target_os", "android")),
                                   ("支持的传输", "、".join(trs) + f"（默认 {trs[0]}）" if trs else "—"),
                                   ("支持重启", "是" if getattr(cls, "supports_restart", False) else "否")],
                         "declared": p is not None}
    if p is not None:
        e["fields"] = _field_rows(p)
        e["fields_title"] = "设置（写在 config.platform 下）"
    else:
        e["notes"] = [UNDECLARED]
    e["example"] = {"config": {"exp_ctx": {"platform": name}}}
    return e


def _transport_entry(name: str, cls: Any) -> Dict[str, Any]:
    p = _params_of(cls)
    e: Dict[str, Any] = {"kind": "transport", "name": name, "path": "config.transport", "description": _class_desc(cls),
                         "facts": [("设备侧暂存目录", getattr(cls, "scratch_dir", "/tmp"))], "declared": p is not None}
    if p is not None:
        e["fields"] = _field_rows(p)
        e["fields_title"] = "参数（写在 config.transport 下，和 name 并列）"
    else:
        e["notes"] = [UNDECLARED]
    e["example"] = {"config": {"transport": {"name": name}}}
    return e


# ---------------------------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------------------------

def catalog() -> List[Tuple[str, List[Tuple[str, str]]]]:
    """目录：分组 -> [(名字, 一句话)]。"""
    names = _plugin_names()
    one = lambda t: _plain(t.split("。")[0] if t else "")[:80]      # noqa: E731
    out = [("配置文件顶层键", [(k, one(schema.spec(k)["description"])) for k in schema.keys("file")]),
           ("config 里的键", [(k, one(schema.spec(k)["description"])) for k in schema.keys("config")]),
           ("采样器（sample_config 里的键）", [("mode", one(schema.spec("mode")["description"])),
                                     ("cycle_sample", one(schema.spec("cycle_sample")["description"]))] +
            [(n, one(_first_desc(cs))) for n, cs in sorted(names["sampler"].items())]),
           ("后端", [(n, one(_class_desc(c))) for n, c in sorted(names["backend"].items())]),
           ("平台", [(n, one(_class_desc(c))) for n, c in sorted(names["platform"].items())]),
           ("传输", [(n, one(_class_desc(c))) for n, c in sorted(names["transport"].items())])]
    return out


def _all_candidates() -> Dict[str, List[Tuple[str, str]]]:
    """名字 -> [(kind, name)]；同名跨类时用来报歧义。"""
    names = _plugin_names()
    c: Dict[str, List[Tuple[str, str]]] = {}
    for k in schema.keys():
        c.setdefault(k, []).append(("core", k))
    for kind, reg in names.items():
        for n in reg:
            c.setdefault(n, []).append((kind, n))
    return c


def _entry_of(kind: str, name: str) -> Dict[str, Any]:
    names = _plugin_names()
    if kind == "core":
        return _core_entry(name)
    if kind == "sampler":
        return _sampler_entry(name, names["sampler"][name])
    if kind == "backend":
        return _backend_entry(name, names["backend"][name])
    if kind == "platform":
        return _platform_entry(name, names["platform"][name])
    return _transport_entry(name, names["transport"][name])


def entry(query: str) -> Dict[str, Any]:
    """按名字（或 `kind:name`，或 `键.字段` 路径）取一个条目；查不到 / 歧义抛 ExplainError。"""
    q = (query or "").strip()
    if not q:
        raise ExplainError("请给出要查的名字；不带参数运行 `expf explain` 看目录")
    forced = None
    if ":" in q and q.split(":", 1)[0] in KIND_LABEL:
        forced, q = q.split(":", 1)
    parts = [p for p in q.split(".") if p]
    if parts and parts[0] == "config" and len(parts) > 1:
        parts = parts[1:]
    if len(parts) > 1 and parts[0] == "sample_config":
        parts = parts[1:]
    if len(parts) > 1 and parts[0] == "backend" and parts[1] != "name":
        pass            # backend.<后端名>... 或 backend.config.<参数> 都落到 backend 条目的字段里
    head = parts[0]
    cands = _all_candidates()
    if head not in cands:
        hint = difflib.get_close_matches(head, list(cands), n=3)
        raise ExplainError(f"查不到 {head!r}" + (f"。是不是 {' / '.join(repr(h) for h in hint)}？" if hint else "。")
                           + " 不带参数运行 `expf explain` 看目录")
    options = [c for c in cands[head] if forced is None or c[0] == forced]
    if len(options) > 1:
        raise ExplainError(f"{head!r} 有多个含义，请加类型前缀：" + "  ".join(f"{k}:{n}" for k, n in options))
    if not options:
        raise ExplainError(f"{head!r} 不是{KIND_LABEL.get(forced, forced)}")
    e = _entry_of(*options[0])
    if len(parts) == 1:
        return e
    return _field_view(e, parts[1:])


def _field_view(e: Dict[str, Any], rest: List[str]) -> Dict[str, Any]:
    """`zram.disksize`、`vmstat.keys`、`sysctl_nodes.expected` 这种到字段的路径。"""
    want = rest[0] if rest[0] not in ("config", "name") or e["kind"] != "backend" else rest[-1]
    rows = {r["name"]: r for r in e.get("fields", [])}
    # 采样器 / 平台 / 传输 / 后端的字段可能带 config 前缀（backend.config.xxx）
    if want not in rows and len(rest) > 1:
        want = rest[-1]
    if want not in rows:
        hint = difflib.get_close_matches(want, list(rows), n=3)
        raise ExplainError(f"{e['path']} 下没有字段 {want!r}" + (f"。是不是 {' / '.join(hint)}？" if hint else "")
                           + (f" 已声明: {sorted(rows)}" if rows else "（它没有可查的字段）"))
    r = rows[want]
    out = {"kind": "field", "name": f"{e['name']}.{want}", "path": f"{e['path']}.{want}", "parent": e["name"],
           "description": r["description"], "facts": [], "declared": True, "field": r}
    notes = []
    if r["type"] == "array":
        notes.append(ARRAY_RULE)
    if notes:
        out["notes"] = notes
    return out


# ---------------------------------------------------------------------------------------------
# 排版
# ---------------------------------------------------------------------------------------------

def _show_default(v: Any) -> str:
    if isinstance(v, list):
        return f"{len(v)} 项" if len(v) > 4 else json.dumps(v, ensure_ascii=False)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)[:60]
    return json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else (v if v != "" else '""')


def _field_line(r: Dict[str, Any]) -> List[str]:
    head = f"  {r['name']:<20s}"
    if r.get("required"):
        head += "  必填"
    if "enum" in r:
        head += f"  可选: {' / '.join(str(x) for x in r['enum'])}"
    lines = [head.rstrip()]
    if "default" in r:
        src = r.get("default_source", "")
        lines.append(f"      默认: {_show_default(r['default'])}" + (f"（来自 {src}）" if src and src != "声明" else ""))
    elif not r.get("required"):
        pass
    lines.append(f"      {_plain(r['description']) or '(未说明)'}")
    return lines


def render(e: Dict[str, Any]) -> str:
    kind = KIND_LABEL.get(e["kind"], "字段")
    lines = [f"{e['name']}（{kind}）", f"  配置位置: {e['path']}"]
    if e.get("description"):
        lines.append(f"  {_plain(e['description'])}")
    for label, val in e.get("facts", []):
        lines.append(f"  {label}: {val}")
    if e["kind"] == "field":
        r = dict(e["field"], description="")
        lines += ["", "字段:"] + [ln for ln in _field_line(r) if ln.strip() != "(未说明)"]
    if "default" in e:
        lines.append(f"  默认: {e['default']}")
    if e.get("fields"):
        lines += ["", f"{e.get('fields_title', '字段')}:"]
        for r in e["fields"]:
            lines += _field_line(r)
    if e.get("choices"):
        lines += ["", "可选项:"] + [f"  {n:<22s} {d}" for n, d in e["choices"]]
    for n in e.get("notes", []):
        lines += ["", f"注意: {_plain(n)}"]
    if e.get("example"):
        lines += ["", "写法:", "  " + json.dumps(e["example"], ensure_ascii=False)]
    if e.get("outputs"):
        lines += ["", "产物: " + "  ".join(f"{k}（{v}）" for k, v in e["outputs"].items())]
    return "\n".join(lines)


def render_catalog() -> str:
    lines = ["用 `expf explain <名字>` 看详情；到字段用 `expf explain zram.disksize`；加 --json 给脚本用。", ""]
    for title, items in catalog():
        lines.append(f"{title}:")
        lines += [f"  {n:<22s} {d}" for n, d in items]
        lines.append("")
    return "\n".join(lines).rstrip()


def run(query: Optional[str], as_json: bool = False) -> int:
    """命令入口：成功 0，查不到 / 歧义 2。"""
    import sys
    try:
        if not query:
            if as_json:
                print(json.dumps({"catalog": [{"title": t, "items": [{"name": n, "description": d} for n, d in it]}
                                              for t, it in catalog()]}, ensure_ascii=False))
            else:
                print(render_catalog())
            return 0
        e = entry(query)
    except ExplainError as exc:
        print(f"explain: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(e, ensure_ascii=False, default=list) if as_json else render(e))
    return 0
