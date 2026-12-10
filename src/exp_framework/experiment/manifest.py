"""采样器/后端清单（sampler.json / backend.json）的加载、校验与发现。

规范见 docs/spec/manifest.md。要点：

- 一个包 = 一个目录 + 一份清单。清单文件**存在**才算包（显式打标）；内容为空
  （0 字节/只有空白/`{}`）等价于 `{}`，全部取默认值。
- 词汇复用 JSON Schema：参数用 type/enum/default/items/description，另有我们的
  扩展 flag（把参数映射成命令行 flag）。未知字段一律报错（`x-` 前缀的注释字段、
  `$schema` 除外），拼写错误当场发现。
- 清单二选一：`entry`（运行一个程序）或 `source`（声明式内核文件/命令源，仅采样器）。
  `entry` 缺省时按约定推断：包里与目录同名的文件，其次 run.sh；两者都有或都没有
  就报错，不猜。
- `params` 未声明 = 不校验、用户写的字段全部透传；声明了就严格校验（类型/枚举/
  未知键）。
- 发现阶段的单个包加载失败不会拖垮框架，但**不静默**：错误随结果一并返回，
  使用该包时报出原因。
"""
from __future__ import annotations

import difflib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
KINDS = ("sampler", "backend")
RUNS_ON = ("device", "host")
PARAM_TYPES = ("boolean", "integer", "number", "string", "array", "object")
SCALAR_TYPES = ("boolean", "integer", "number", "string")
FORMATS = ("kv", "rows")
STAGES = ("start", "stop")

_COMMON_KEYS = ("$schema", "schema", "description", "runs_on", "requires_root",
                "requires_os", "params", "entry")
_TOP_KEYS = {
    "sampler": _COMMON_KEYS + ("source", "assets", "light"),
    "backend": _COMMON_KEYS + ("prepare", "cleanup"),
}
_PARAM_KEYS = ("type", "default", "enum", "description", "items", "flag", "required")
_ITEM_KEYS = ("type", "enum")
_SOURCE_KEYS = {
    "read": ("read", "format", "labels", "output"),
    "cmd": ("cmd", "stage", "output"),
    "stream": ("stream", "output"),
}
_PLACEHOLDER = re.compile(r"(?<!\$)\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ManifestError(ValueError):
    """清单不合法（消息里带包路径与字段，便于定位）。"""


@dataclass
class Manifest:
    kind: str                      # "sampler" | "backend"
    name: str                      # = 目录名
    dir: Path
    description: str
    runs_on: str
    entry: Optional[Path]          # entry 型：入口文件绝对路径；source 型为 None
    sources: List[Dict[str, Any]]  # source 型：规范化后的源列表；entry 型为 []
    params: Optional[Dict[str, Dict[str, Any]]]   # None = 未声明（透传）
    prepare: Optional[Path] = None
    cleanup: Optional[Path] = None
    assets: List[Path] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def requires_root(self) -> bool:
        """这个包在设备 / 主机上运行时是否需要 root。没写 = 需要（保守默认）。"""
        return bool(self.raw.get("requires_root", True))

    @property
    def light(self) -> bool:
        """采样器是否属于轻采样（sample_config.mode=light 时保留）。没写 = 不是。"""
        return bool(self.raw.get("light", False))

    @property
    def requires_os(self) -> Optional[tuple]:
        """这个包只对哪些目标系统有意义（如 ("android",)）；没写 = 不限。

        与 Python 插件的 Declared.requires_os 同义：校验阶段就拒绝不匹配的平台，
        不要等脚本跑到一半才发现这台机器上没有 adb / 对应节点。
        """
        raw = self.raw.get("requires_os")
        return tuple(raw) if raw else None

    @property
    def manifest_path(self) -> Path:
        return self.dir / f"{self.kind}.json"


# ------------------------------------------------------------------ 解析

def parse_text(text: str, where: str = "<manifest>") -> Dict[str, Any]:
    """空/空白 → {}；否则必须是 JSON 对象。"""
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"{where}: 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"{where}: 顶层必须是对象，得到 {type(data).__name__}")
    return data


def _check_keys(obj: Mapping[str, Any], allowed: Sequence[str], where: str) -> None:
    for key in obj:
        if key in allowed or str(key).startswith("x-"):
            continue
        hint = difflib.get_close_matches(str(key), list(allowed), n=1)
        sugg = f"（是不是 {hint[0]!r}？）" if hint else ""
        raise ManifestError(f"{where}: 未知字段 {key!r}{sugg}；允许: {sorted(allowed)}")


def _infer_type(default: Any) -> Optional[str]:
    if isinstance(default, bool):
        return "boolean"
    if isinstance(default, int):
        return "integer"
    if isinstance(default, float):
        return "number"
    if isinstance(default, str):
        return "string"
    if isinstance(default, list):
        return "array"
    if isinstance(default, dict):
        return "object"
    return None


def _type_ok(value: Any, typ: str) -> bool:
    if typ == "boolean":
        return isinstance(value, bool)
    if typ == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if typ == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if typ == "string":
        return isinstance(value, str)
    if typ == "array":
        return isinstance(value, list)
    if typ == "object":
        return isinstance(value, dict)
    return False


def _normalize_param(key: str, spec: Any, where: str) -> Dict[str, Any]:
    w = f"{where}: params.{key}"
    if not isinstance(spec, dict):
        # 简写：`"interval_s": 5` 等价于 `{"default": 5}`（类型从默认值推断）。
        # null 推断不出类型；对象请用完整写法。
        if spec is None or isinstance(spec, dict):
            raise ManifestError(f"{w}: 必须是对象（完整写法），或一个非 null 的默认值（简写）")
        spec = {"default": spec}
    _check_keys(spec, _PARAM_KEYS, w)
    out = dict(spec)
    typ = out.get("type")
    if typ is None:
        typ = _infer_type(out.get("default")) if "default" in out else None
        if typ is None:
            raise ManifestError(f"{w}: 必须写 type，或写一个可推断类型的 default")
        out["type"] = typ
    if typ not in PARAM_TYPES:
        raise ManifestError(f"{w}: type 必须是 {list(PARAM_TYPES)}，得到 {typ!r}")
    if "items" in out:
        if typ != "array":
            raise ManifestError(f"{w}: items 只能用于 type=array")
        items = out["items"]
        if not isinstance(items, dict):
            raise ManifestError(f"{w}: items 必须是对象")
        _check_keys(items, _ITEM_KEYS, f"{w}.items")
        if items.get("type") not in SCALAR_TYPES:
            raise ManifestError(f"{w}.items: type 必须是 {list(SCALAR_TYPES)}")
        if "enum" in items:
            _check_enum(items["enum"], items["type"], f"{w}.items")
    if "enum" in out:
        if typ == "array":
            raise ManifestError(f"{w}: array 的候选值写在 items.enum 里")
        _check_enum(out["enum"], typ, w)
    if "flag" in out and not (isinstance(out["flag"], str) and out["flag"]):
        raise ManifestError(f"{w}: flag 必须是非空字符串")
    if "required" in out:
        if not isinstance(out["required"], bool):
            raise ManifestError(f"{w}: required 必须是 true/false")
        if out["required"] and "default" in out:
            raise ManifestError(f"{w}: required 与 default 矛盾（有默认值就不会缺失）")
    if "default" in out:
        errs = _value_errors(out["default"], out, f"{w}.default")
        if errs:
            raise ManifestError(errs[0])
    return out


def _check_enum(enum: Any, typ: str, where: str) -> None:
    if not isinstance(enum, list) or not enum:
        raise ManifestError(f"{where}: enum 必须是非空数组")
    for e in enum:
        if not _type_ok(e, typ):
            raise ManifestError(f"{where}: enum 里的 {e!r} 不是 {typ}")


def _value_errors(value: Any, spec: Mapping[str, Any], where: str) -> List[str]:
    """按 params 规格校验一个值，返回错误描述列表（空 = 合法）。"""
    typ = spec["type"]
    if not _type_ok(value, typ):
        return [f"{where}: 应为 {typ}，得到 {type(value).__name__} {value!r}"]
    if typ == "array":
        errs: List[str] = []
        items = spec.get("items")
        for i, e in enumerate(value):
            if items:
                if not _type_ok(e, items["type"]):
                    errs.append(f"{where}[{i}]: 应为 {items['type']}，得到 {e!r}")
                elif "enum" in items and e not in items["enum"]:
                    errs.append(f"{where}[{i}]: {e!r} 不在候选 {items['enum']} 中")
        return errs
    if "enum" in spec and value not in spec["enum"]:
        return [f"{where}: {value!r} 不在候选 {spec['enum']} 中"]
    return []


# ------------------------------------------------------------------ source

def _placeholders(text: str) -> List[str]:
    return _PLACEHOLDER.findall(text)


def _normalize_source(src: Any, idx: int, where: str,
                      params: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    w = f"{where}: source[{idx}]"
    if not isinstance(src, dict):
        raise ManifestError(f"{w}: 必须是对象")
    kinds = [k for k in _SOURCE_KEYS if k in src]
    if len(kinds) != 1:
        raise ManifestError(f"{w}: 判别键 read / cmd / stream 必须且只能写一个，"
                            f"得到 {kinds or '无'}")
    kind = kinds[0]
    _check_keys(src, _SOURCE_KEYS[kind], w)
    out = dict(src)
    out["__kind__"] = kind
    if not isinstance(src[kind], str) or not src[kind].strip():
        raise ManifestError(f"{w}: {kind} 必须是非空字符串")
    output = src.get("output")
    if not isinstance(output, str) or not output or "/" in output:
        raise ManifestError(f"{w}: output 必须是不含 '/' 的文件名")
    if kind == "read":
        fmt = src.get("format", "kv")
        if fmt not in FORMATS:
            raise ManifestError(f"{w}: format 必须是 {list(FORMATS)}，得到 {fmt!r}")
        out["format"] = fmt
        labels = src.get("labels")
        if fmt == "rows":
            if not (isinstance(labels, list) and labels
                    and all(isinstance(x, str) for x in labels)):
                raise ManifestError(f"{w}: format=rows 必须给非空字符串数组 labels")
        elif labels is not None:
            raise ManifestError(f"{w}: labels 只能用于 format=rows")
    if kind == "cmd":
        if src.get("stage") not in STAGES:
            raise ManifestError(f"{w}: cmd 必须写 stage，取值 {list(STAGES)}")
    for ph in _placeholders(src[kind]):
        if ph == "key":
            if kind != "read":
                raise ManifestError(f"{w}: 保留占位符 {{key}} 只能用于 read")
            if params is None or "keys" not in params:
                raise ManifestError(f"{w}: 使用了 {{key}}，须在 params 里声明 keys")
        elif params is None or ph not in params:
            raise ManifestError(
                f"{w}: 占位符 {{{ph}}} 没有对应的 params 声明"
                f"（shell 变量请写成 ${{{ph}}}）")
    return out


# ------------------------------------------------------------------ 加载

def _resolve_in_dir(pkg: Path, rel: str, where: str) -> Path:
    p = (pkg / rel).resolve()
    root = pkg.resolve()
    if root != p and root not in p.parents:
        raise ManifestError(f"{where}: 路径 {rel!r} 越出了包目录")
    if not p.is_file():
        raise ManifestError(f"{where}: 文件不存在: {rel}")
    return p


def _infer_entry(pkg: Path, where: str) -> Path:
    cands = [pkg / pkg.name, pkg / "run.sh"]
    found = [c for c in cands if c.is_file()]
    if len(found) == 1:
        return found[0].resolve()
    if not found:
        raise ManifestError(
            f"{where}: 无法推断入口：包里既没有与目录同名的文件 {pkg.name!r}，"
            f"也没有 run.sh。请在清单里写 entry（运行程序）或 source（声明式源）")
    raise ManifestError(
        f"{where}: 入口有歧义：{pkg.name!r} 和 run.sh 同时存在，请在清单里写 entry")


def load_manifest(pkg_dir: Path, kind: str) -> Manifest:
    if kind not in KINDS:
        raise ValueError(f"kind 必须是 {KINDS}，得到 {kind!r}")
    pkg = Path(pkg_dir)
    path = pkg / f"{kind}.json"
    where = str(path)
    if not path.is_file():
        raise ManifestError(f"{where}: 清单文件不存在")
    raw = parse_text(path.read_text(encoding="utf-8"), where)
    _check_keys(raw, _TOP_KEYS[kind], where)

    if raw.get("schema", SCHEMA_VERSION) != SCHEMA_VERSION:
        raise ManifestError(f"{where}: schema 版本 {raw.get('schema')!r} 不受支持"
                            f"（当前 {SCHEMA_VERSION}）")
    runs_on = raw.get("runs_on", "device")
    if runs_on not in RUNS_ON:
        raise ManifestError(f"{where}: runs_on 必须是 {list(RUNS_ON)}，得到 {runs_on!r}")
    description = raw.get("description", pkg.name)
    if not isinstance(description, str):
        raise ManifestError(f"{where}: description 必须是字符串")
    if "requires_root" in raw and not isinstance(raw["requires_root"], bool):
        raise ManifestError(f"{where}: requires_root 必须是布尔（true / false），得到 {raw['requires_root']!r}")
    if "light" in raw and not isinstance(raw["light"], bool):
        raise ManifestError(f"{where}: light 必须是布尔（true / false），得到 {raw['light']!r}")
    if "requires_os" in raw:
        need = raw["requires_os"]
        if not (isinstance(need, list) and need
                and all(isinstance(x, str) and x for x in need)):
            raise ManifestError(
                f"{where}: requires_os 必须是非空字符串数组（如 [\"android\"]），"
                f"得到 {need!r}")

    params: Optional[Dict[str, Dict[str, Any]]] = None
    if "params" in raw:
        params = normalize_params(raw["params"], where)

    entry: Optional[Path] = None
    sources: List[Dict[str, Any]] = []
    if kind == "sampler" and "source" in raw:
        if "entry" in raw:
            raise ManifestError(f"{where}: entry 与 source 互斥，只能写一个")
        src = raw["source"]
        items = src if isinstance(src, list) else [src]
        if not items:
            raise ManifestError(f"{where}: source 不能是空数组")
        sources = [_normalize_source(s, i, where, params) for i, s in enumerate(items)]
        outs = [s["output"] for s in sources]
        dup = sorted({o for o in outs if outs.count(o) > 1})
        if dup:
            raise ManifestError(f"{where}: output 重名: {dup}")
    elif "entry" in raw:
        if not isinstance(raw["entry"], str) or not raw["entry"]:
            raise ManifestError(f"{where}: entry 必须是非空字符串")
        entry = _resolve_in_dir(pkg, raw["entry"], f"{where}: entry")
    else:
        entry = _infer_entry(pkg, where)

    assets: List[Path] = []
    if "assets" in raw:
        if kind != "sampler":
            raise ManifestError(f"{where}: assets 只用于采样器")
        val = raw["assets"]
        if not (isinstance(val, list) and val
                and all(isinstance(x, str) and x for x in val)):
            raise ManifestError(f"{where}: assets 必须是非空字符串数组")
        assets = [_resolve_in_dir(pkg, x, f"{where}: assets") for x in val]

    prepare = cleanup = None
    for key in ("prepare", "cleanup"):
        if kind == "backend" and key in raw:
            if not isinstance(raw[key], str) or not raw[key]:
                raise ManifestError(f"{where}: {key} 必须是非空字符串")
            p = _resolve_in_dir(pkg, raw[key], f"{where}: {key}")
            prepare, cleanup = (p, cleanup) if key == "prepare" else (prepare, p)

    return Manifest(kind=kind, name=pkg.name, dir=pkg.resolve(),
                    description=description, runs_on=runs_on, entry=entry,
                    sources=sources, params=params, prepare=prepare,
                    cleanup=cleanup, assets=assets, raw=raw)


# ------------------------------------------------------------------ 发现

def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_roots(kind: str) -> List[Path]:
    """插件搜索目录：仓库内置 → 用户目录 → 环境变量 EXPF_PLUGIN_DIRS（pathsep 分隔，
    其下按 samplers/ backends/ platforms/ 分子目录）。清单型包（目录 + sampler.json/backend.json）和
    单文件 Python 插件（*.py，见 pyplugins.py）共用这批目录；平台只有 Python 插件一种形态。"""
    sub = {"sampler": "samplers", "backend": "backends", "platform": "platforms",
           "transport": "transports"}[kind]
    from exp_framework.utils import xdg
    roots = [_repo_root() / sub, xdg.config_home() / sub]
    for extra in filter(None, os.environ.get("EXPF_PLUGIN_DIRS", "").split(os.pathsep)):
        roots.append(Path(extra) / sub)
    return roots


def discover(kind: str, roots: Optional[Sequence[Path]] = None
             ) -> Tuple[Dict[str, Manifest], Dict[str, str]]:
    """扫描 roots 下含 <kind>.json 的子目录。返回 (成功的包, {包路径: 失败原因})。

    重名（跨目录）算失败，两边都不收，避免静默覆盖。单个包坏了不影响其他包。
    """
    found: Dict[str, Manifest] = {}
    errors: Dict[str, str] = {}
    seen: Dict[str, Path] = {}
    for root in (default_roots(kind) if roots is None else roots):
        root = Path(root)
        if not root.is_dir():
            continue
        for pkg in sorted(p for p in root.iterdir() if p.is_dir()):
            if not (pkg / f"{kind}.json").is_file():
                continue
            if pkg.name in seen:
                errors[str(pkg)] = (f"重名: 与 {seen[pkg.name]} 同名，"
                                    f"请重命名其中一个（不静默覆盖）")
                found.pop(pkg.name, None)
                continue
            seen[pkg.name] = pkg
            try:
                found[pkg.name] = load_manifest(pkg, kind)
            except ManifestError as exc:
                errors[str(pkg)] = str(exc)
    return found, errors


# ------------------------------------------------------------------ 参数

def param_defaults(m: Manifest) -> Dict[str, Any]:
    if not m.params:
        return {}
    return {k: v["default"] for k, v in m.params.items() if "default" in v}


def normalize_params(raw: Any, where: str) -> Dict[str, Dict[str, Any]]:
    """把一份 `params` 声明（清单 JSON 里的，或 Python 插件类属性里的）规范化成完整规格。

    清单、Python 插件（采样器/后端/平台）共用这一个入口：词汇、简写、错误信息完全一致。
    """
    if not isinstance(raw, dict):
        raise ManifestError(f"{where}: params 必须是对象")
    out = {k: _normalize_param(k, v, where) for k, v in raw.items()}
    if "enabled" in out:
        raise ManifestError(f"{where}: params 不能声明 enabled（框架保留字段）")
    return out


def check_values(params: Mapping[str, Mapping[str, Any]], values: Mapping[str, Any], where: str,
                 allow_enabled: bool = False) -> List[str]:
    """按**已规范化**的 params 校验用户写的取值：未知键（带近似名提示）、类型、枚举、缺必填项。返回错误列表。"""
    errs: List[str] = []
    for key, val in values.items():
        if key == "enabled" and allow_enabled:
            if not isinstance(val, bool):
                errs.append(f"{where}.enabled: 应为 boolean，得到 {val!r}")
            continue
        if key not in params:
            hint = difflib.get_close_matches(key, list(params), n=1)
            sugg = f"（是不是 {hint[0]!r}？）" if hint else ""
            known = f"已声明: {sorted(params)}" if params else "它没有任何可配置的参数"
            errs.append(f"{where}: 未知参数 {key!r}{sugg}；{known}")
            continue
        errs.extend(_value_errors(val, params[key], f"{where}.{key}"))
    missing = [k for k, spec in params.items() if spec.get("required") and k not in values]
    if missing:
        errs.append(f"{where}: 缺少必填参数 {missing}")
    return errs


def validate_values(m: Manifest, values: Mapping[str, Any],
                    where: Optional[str] = None) -> List[str]:
    """校验用户写的参数值。返回错误描述列表。

    params 已声明 → 严格校验；未声明 → entry 型透传（用户字段原样变成命令行参数），
    source 型视为"没有参数"（任何字段都没有消费者，写了就是写错，报错而不是静默忽略）。
    """
    params = m.params
    if params is None:
        if not m.sources:
            return []
        params = {}
    return check_values(params, values, where or f"{m.kind} {m.name!r}", allow_enabled=True)


# ------------------------------------------------------------------ source → probe

def _subst(text: str, values: Mapping[str, Any], where: str,
           keep_key: bool = False) -> str:
    def repl(mo: "re.Match[str]") -> str:
        name = mo.group(1)
        if name == "key" and keep_key:
            return mo.group(0)
        if name not in values:
            raise ManifestError(f"{where}: 占位符 {{{name}}} 没有取值（既无用户值也无 default）")
        v = values[name]
        if isinstance(v, (list, dict)):
            raise ManifestError(f"{where}: 占位符 {{{name}}} 的值不能是数组/对象")
        return str(v)
    return _PLACEHOLDER.sub(repl, text)


def to_probes(m: Manifest, sampler_name: str, values: Mapping[str, Any]
              ) -> List[Dict[str, Any]]:
    """把 source 声明 + 参数取值翻译成周期采样引擎（utils/cycle_sample）认识的 probe。

    values 应已合并 默认值层 与 用户值。probe 名：单源取采样器名，多源取 <名>_<序号>。
    """
    where = f"采样器 {sampler_name!r}"
    probes: List[Dict[str, Any]] = []
    multi = len(m.sources) > 1
    for i, src in enumerate(m.sources):
        name = f"{sampler_name}_{i}" if multi else sampler_name
        kind = src["__kind__"]
        p: Dict[str, Any] = {"name": name, "enabled": True, "out": src["output"]}
        if kind == "cmd":
            p.update(kind="cmd", stage=src["stage"],
                     cmd=_subst(src["cmd"], values, where))
        elif kind == "stream":
            p.update(kind="stream", path=_subst(src["stream"], values, where))
        else:
            template = src["read"]
            keys = list(values.get("keys") or [])
            if "interval_s" in values and values["interval_s"] is not None:
                p["interval_s"] = int(values["interval_s"])
            if "key" in _placeholders(template):
                p.update(kind="files", parse="kv", keys=keys,
                         cols=list(values.get("cols") or keys),
                         path_template=_subst(template, values, where, keep_key=True))
            elif src["format"] == "rows":
                p.update(kind="file", parse="rows", path=_subst(template, values, where),
                         label_keys=list(src["labels"]))
            else:
                p.update(kind="file", parse="kv", path=_subst(template, values, where),
                         keys=keys, cols=list(values.get("cols") or keys))
        probes.append(p)
    return probes


# ------------------------------------------------------------------ JSON Schema（编辑器补全用）

def json_schema(kind: str) -> Dict[str, Any]:
    """由本模块的词汇常量**生成**的 JSON Schema（draft-07），给编辑器做补全/拼写检查。

    它是子集：入口推断、占位符与 params 的对应、output 重名、文件是否存在这类
    跨字段/跨文件规则 JSON Schema 表达不了，以 `expf manifest check` 为准。
    仓库里提交的 samplers/manifest.schema.json、backends/manifest.schema.json 必须
    等于本函数输出（测试守护，防止词汇改了而 schema 没跟上）。
    """
    if kind not in KINDS:
        raise ValueError(f"kind 必须是 {KINDS}，得到 {kind!r}")
    scalar = list(SCALAR_TYPES)
    param = {
        "type": "object",
        "additionalProperties": False,
        "patternProperties": {"^x-": {}},
        "anyOf": [{"required": ["type"]}, {"required": ["default"]}],
        "properties": {
            "type": {"enum": list(PARAM_TYPES)},
            "default": {},
            "enum": {"type": "array", "minItems": 1},
            "description": {"type": "string"},
            "items": {
                "type": "object", "additionalProperties": False,
                "patternProperties": {"^x-": {}},
                "required": ["type"],
                "properties": {"type": {"enum": scalar},
                               "enum": {"type": "array", "minItems": 1}},
            },
            "flag": {"type": "string", "minLength": 1},
            "required": {"type": "boolean"},
        },
    }
    props: Dict[str, Any] = {
        "$schema": {"type": "string"},
        "schema": {"const": SCHEMA_VERSION},
        "description": {"type": "string"},
        "runs_on": {"enum": list(RUNS_ON)},
        "requires_root": {"type": "boolean"},
        "requires_os": {
            "type": "array", "minItems": 1,
            "items": {"type": "string", "minLength": 1},
        },
        "entry": {"type": "string", "minLength": 1},
        "params": {
            "type": "object",
            "propertyNames": {"not": {"const": "enabled"}},
            # 完整写法（对象）或简写（非 null 的默认值，如 "interval_s": 5）
            "additionalProperties": {"oneOf": [
                {"$ref": "#/definitions/param"},
                {"type": ["string", "number", "boolean", "array"]},
            ]},
        },
    }
    if kind == "sampler":          # 轻采样声明只对采样器有意义
        props["light"] = {"type": "boolean"}
    defs: Dict[str, Any] = {"param": param}
    root: Dict[str, Any] = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": f"expf {kind} manifest（{kind}.json）",
        "type": "object",
        "additionalProperties": False,
        "patternProperties": {"^x-": {}},
        "properties": props,
        "definitions": defs,
    }
    if kind == "sampler":
        def variant(key: str, extra: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
            return {
                "type": "object", "additionalProperties": False,
                "patternProperties": {"^x-": {}},
                "required": [key, "output"] + required,
                "properties": {key: {"type": "string", "minLength": 1},
                               "output": {"type": "string", "pattern": "^[^/]+$"},
                               **extra},
            }
        read = variant("read", {
            "format": {"enum": list(FORMATS)},
            "labels": {"type": "array", "minItems": 1, "items": {"type": "string"}},
        }, [])
        read["if"] = {"properties": {"format": {"const": "rows"}}, "required": ["format"]}
        read["then"] = {"required": ["labels"]}
        defs["source"] = {"oneOf": [
            read,
            variant("cmd", {"stage": {"enum": list(STAGES)}}, ["stage"]),
            variant("stream", {}, []),
        ]}
        props["source"] = {"oneOf": [
            {"$ref": "#/definitions/source"},
            {"type": "array", "minItems": 1, "items": {"$ref": "#/definitions/source"}},
        ]}
        props["assets"] = {"type": "array", "minItems": 1,
                           "items": {"type": "string", "minLength": 1}}
        root["not"] = {"required": ["entry", "source"]}
    else:
        props["prepare"] = {"type": "string", "minLength": 1}
        props["cleanup"] = {"type": "string", "minLength": 1}
    return root


def schema_text(kind: str) -> str:
    """提交到仓库的 schema 文件内容（稳定格式，便于一致性测试逐字比较）。"""
    return json.dumps(json_schema(kind), ensure_ascii=False, indent=2) + "\n"
