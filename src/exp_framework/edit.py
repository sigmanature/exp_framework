"""expf edit / expf diff：改配置里的键，或比较两份配置。

    expf edit base.json zram.comp_algorithm=lz4 backend.duration_s=60 -o new.json      # 最短写法：有值就改、没有就新增
    expf edit base.json 'sysctl_nodes[param=mthp_16k].expected=[never]' -o new.json
    expf edit t.json vmstat.extra_keys=thp_fault_alloc -i                              # 数组 + 单个元素 = 追加一项
    expf edit t.json --unset sample_config.power                                       # 删除要明确写 --unset
    expf edit t.json --set zram.comp_algorithm=lz4                                     # --set / --append 仍可用，用来明确意图
    expf diff a.json b.json

设计要点：
  - 裸的 `路径=值`：原来有值就改；原来没有就新增；指向数组时单个元素是追加、写成 [...] 才是整体替换（见 resolve_auto）。
    `backend.X` 等于 `backend.config.X`（见 _backend_shorthand）。
  - 操作按顺序执行：裸写的先，其后 --set / --unset / --append 按命令行顺序。
  - **默认只预览**：打印改了什么，不写文件。要写出用 `-o 输出文件`（已存在则拒绝，除非 --force），或 `-i` 原地改。
  - **改完必须通过校验**才写出（和 `expf validate` 同一套）；不通过就拒绝并说清楚，不留半成品。
  - 路径可省略前缀：`zram.disksize` = `config.zram.disksize`，`vmstat.keys` = `sample_config.vmstat.keys`。
  - 写出的格式和仓库模板一致（2 空格缩进、不转义中文、结尾换行），原地改时 git diff 只有真正改动的几行。
路径与值的写法见 experiment/confpath.py。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from exp_framework.experiment import confpath, schema

OPS = ("set", "unset", "append", "auto")


class OpAction(argparse.Action):
    """把 --set / --unset / --append 按出现顺序收进同一个列表（argparse 默认分开存，会丢顺序）。"""

    def __call__(self, parser, namespace, values, option_string=None):
        ops = list(getattr(namespace, "ops", None) or [])
        ops.append((option_string.lstrip("-"), values))
        namespace.ops = ops


def add_edit_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("config", help="要改的配置（JSON）")
    p.add_argument("assign", nargs="*", metavar="路径=值",
                   help="直接写 路径=值：路径上原来有值就改，没有就新增；指向数组时，单个元素是追加、写成 [...] 才是整体替换。"
                        "要明确替换整个数组用 --set，明确追加用 --append")
    p.add_argument("--backend", default=None, metavar="NAME",
                   help="换后端：config.backend.name 改为 NAME，config.backend.config 重置为新后端的默认参数"
                        "（不同后端的参数不通用）；想保留同名参数用 --keep")
    p.add_argument("--keep", default=None, metavar="键1,键2",
                   help="换后端时保留这些参数（只在新后端也声明了同名参数时有效）")
    # 三个操作选项共用 OpAction，按出现顺序写进同一个 namespace.ops；它们自己没有独立的取值（dest=SUPPRESS）
    p.add_argument("--set", dest=argparse.SUPPRESS, action=OpAction, metavar="路径=值", help="设置一个值；值按 JSON 解析，解析不了就是字符串")
    p.add_argument("--unset", dest=argparse.SUPPRESS, action=OpAction, metavar="路径", help="删除一个键（或匹配的列表元素）")
    p.add_argument("--append", dest=argparse.SUPPRESS, action=OpAction, metavar="路径=值", help="往数组末尾追加一项")
    out = p.add_mutually_exclusive_group()
    out.add_argument("-o", "--output", default=None, help="写出到这个文件（已存在则拒绝，除非 --force）")
    out.add_argument("-i", "--in-place", action="store_true", help="原地修改输入文件")
    p.add_argument("--force", action="store_true", help="-o 的目标文件已存在时覆盖")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON（给脚本 / AI）")


def run_from_args(a: argparse.Namespace) -> int:
    """`expf edit` 的入口：参数的声明（add_edit_args）和读取都在本文件，cli.py 只负责注册。"""
    ops = [("auto", t) for t in a.assign] + list(getattr(a, "ops", None) or [])
    return run_edit(a.config, ops, a.output, a.in_place, a.force, a.json,
                    backend=a.backend, keep=a.keep)


def normalize_path(cfg: Dict[str, Any], path: str) -> str:
    """省略前缀的路径补全：核心 config 键 -> config.<...>；采样器键 -> sample_config.<...>。
    头部既不是文件顶层键、config 键，也不是采样器键：拼错了——报错并建议最像的，而不是原样放过
    （放过的话会在配置顶层长出一个莫名其妙的键，到校验才报，还指不出是第几个操作）。"""
    import difflib
    p = path.strip()
    head = p.split(".", 1)[0].split("[", 1)[0]
    if head in schema.keys("file"):
        return _backend_shorthand(p)
    if head in schema.keys("config"):
        return _backend_shorthand("config." + p)
    from exp_framework.explain import _plugin_names
    samplers = _plugin_names()["sampler"]
    if head == "cycle_sample" or head in samplers:
        return "sample_config." + p
    known = list(schema.keys("file")) + list(schema.keys("config")) + ["cycle_sample"] + sorted(samplers)
    hint = difflib.get_close_matches(head, known, n=1)
    raise confpath.PathError(f"路径开头 {head!r} 不是已知的配置键" + (f"（是不是 {hint[0]!r}？）" if hint else "")
                             + "；运行 `expf explain` 看全部键")


_BACKEND_WRAPPER_KEYS = ("name", "config")


def _backend_shorthand(p: str) -> str:
    """`config.backend.duration_s` -> `config.backend.config.duration_s`。

    backend 块只有 `name` 和 `config` 两个键（负载的参数都在 config 里），所以 backend 下第一段不是这两个之一，
    就一定是在说负载的参数，`.config` 可以不写；完整写法照样有效。唯一的例外：负载自己有叫 `name` 或 `config` 的参数
    （内置的都没有），那只能写完整形式 `backend.config.name`。"""
    steps = confpath.parse(p)
    if len(steps) >= 3 and steps[0] == "config" and steps[1] == "backend" and isinstance(steps[2], str) \
            and steps[2] not in _BACKEND_WRAPPER_KEYS:
        head = "config.backend.config."
        rest = p[len("config.backend."):]
        return head + rest
    return p


def _declared_type(path: str) -> Optional[str]:
    """路径指向的字段在声明表里是什么类型（只认 sysctl_nodes / boot_params 元素的字段，以及 config 对象类键的字段）。"""
    steps = confpath.parse(path)
    names = [s for s in steps if isinstance(s, str)]
    if len(names) >= 3 and names[0] == "config" and any(isinstance(s, tuple) for s in steps):
        spec = schema.fields_of(names[1]).get(names[-1])
    elif len(names) == 3 and names[0] == "config":
        spec = schema.fields_of(names[1]).get(names[2])
    else:
        spec = None
    return spec.get("type") if spec else None


def coerce(path: str, value: Any, notes: List[str]) -> Any:
    """命令行里写 `expected=2` 会被当成整数，而 expected 声明是字符串：按声明转成 "2"，并说一声。
    只做无歧义的转换（数字 / 布尔 -> 字符串）；其它类型不符留给校验去拒绝。"""
    want = _declared_type(path)
    if want == "string" and isinstance(value, (bool, int, float)):
        text = json.dumps(value)
        notes.append(f"{path}: 声明是字符串，已把 {text} 当作 \"{text}\"")
        return text
    return value


def _is_bracketed_literal(raw: str) -> bool:
    """值本身以 [ 开头、以 ] 结尾，但其实是 sysctl 这类的期望值（如 `[never]`）。这类值是合法的字符串，不当成数组。
    判定：方括号里没有逗号、没有引号 —— `[never]` / `[always]` 是 THP 开关的真实取值写法。"""
    inner = raw.strip()[1:-1]
    return "," not in inner and '"' not in inner and "'" not in inner


def _declared_array(path: str) -> bool:
    """路径在配置里还不存在时，声明里它是数组吗？（决定 `键=单个值` 是新建数组还是新增标量键。）
    只认 `expf explain` 查得到的：核心顶层键（sysctl_nodes…）和采样器参数（vmstat.extra_keys…）。
    负载的参数不查：它们没有数组类的（内置的没有），写在 backend.config 下的新参数按标量处理。"""
    from exp_framework import explain
    parts = confpath.parse(path)
    names = [x for x in parts if isinstance(x, str)]
    if len(names) == 2 and names[0] == "config":
        key = names[1]
    elif len(names) == 3 and names[0] == "sample_config":
        key = ".".join(names[1:])
    else:
        return False
    try:
        e = explain.entry(key)
    except Exception:                                    # 查不到 = 没声明，当标量
        return False
    return e.get("kind_of_value") == "list" or (e.get("field") or {}).get("type") == "array"


def resolve_auto(cfg: Dict[str, Any], path: str, value: Any, notes: List[str]) -> str:
    """裸的 `路径=值` 是 set 还是 append。path 已经规范化。

      - 路径已有值：数组 + 不是列表的新值 -> append（要整体替换就把值写成 [...]）；其它 -> set
      - 路径没有值：
          * 路径里有 [选择器] 而元素找不到 -> 报错（半截元素过不了校验，请写完整对象）
          * 声明里它是数组、新值不是列表 -> append（新建数组）
          * 其它 -> set（新增键；拼错的键由写后校验拦住）
    """
    try:
        cur = confpath.get(cfg, path)
    except confpath.PathError as exc:
        if any(isinstance(x, tuple) for x in confpath.parse(path)):
            # 路径里有 [选择器] 而 get 失败：多半是元素不存在。不去匹配报错文案（脆弱），提示写得不断言原因
            arr = path[:path.index("[")]
            raise confpath.PathError(f"{exc}。如果是想新增一项：半截元素缺必填字段过不了校验，请把整个对象写出来，"
                                     f"{arr}='{{\"字段\": 值, …}}'（值是对象就是追加一项）") from None
        if _declared_array(path) and not isinstance(value, list):
            notes.append(f"{path}: 它是数组，值是单个元素，已追加一项（要整体替换请写成 [...]）")
            return "append"
        return "set"
    if isinstance(cur, list) and not isinstance(value, list):
        notes.append(f"{path}: 它是数组，值是单个元素，已追加一项（要整体替换请写成 [...]）")
        return "append"
    return "set"


def apply_ops(cfg: Dict[str, Any], ops: Sequence[Tuple[str, str]], notes: Optional[List[str]] = None) -> Dict[str, Any]:
    """按顺序执行；任何一步出错抛 confpath.PathError（带是哪一步）。notes 收集“已自动转换类型”这类提示。"""
    notes = notes if notes is not None else []
    cur = cfg
    for n, (kind, text) in enumerate(ops, 1):
        try:
            if kind == "unset":
                cur = confpath.unset(cur, normalize_path(cur, text))
                continue
            path, sep, raw = _split_set(text)
            if not sep:
                raise confpath.PathError(f"--{kind} 需要 路径=值，得到 {text!r}")
            path = normalize_path(cur, path)
            value = coerce(path, confpath.parse_value(raw), notes)
            if kind == "auto" and isinstance(value, str) and raw.strip().startswith("[") and raw.strip().endswith("]") \
                    and not _is_bracketed_literal(raw):
                raise confpath.PathError(f"值 {raw.strip()} 像是数组，但不是合法 JSON（字符串要加引号），所以不会被当作数组。"
                                         f"写成 '[\"a\",\"b\"]'；如果真的想要这个带方括号的字符串，请用 --set")
            if kind == "auto":
                kind_now = resolve_auto(cur, path, value, notes)
            else:
                kind_now = kind
            cur = confpath.set_value(cur, path, value) if kind_now == "set" else confpath.append(cur, path, value)
        except confpath.PathError as exc:
            shown = text if kind == "auto" else f"--{kind} {text}"
            raise confpath.PathError(f"第 {n} 个操作 {shown}: {exc}") from None
    return cur


def _split_set(text: str) -> Tuple[str, str, str]:
    """`a.b[param=x].c=值`：选择器方括号里有等号，真正的分隔是方括号外的第一个等号。"""
    depth = 0
    for i, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == "=" and depth == 0:
            return text[:i], "=", text[i + 1:]
    return text, "", ""


def shadow_warnings(before: Dict[str, Any], after: Dict[str, Any], ops: Sequence[Tuple[str, str]]) -> List[str]:
    """追加 / 设置了一个“原本没写、但默认层有值”的数组：新值会**整表替换**默认值，不是在默认基础上增减。
    这是 vmstat.keys 最常见的坑（默认 300+ 项，追加 1 项后只剩 1 项）。只对采样器的数组参数提示。"""
    from exp_framework.explain import _plugin_names, _sampler_defaults
    out: List[str] = []
    sampler_cls = _plugin_names()["sampler"]
    for kind, text in ops:
        if kind == "unset":
            continue
        path = normalize_path(before, _split_set(text)[0])
        parts = confpath.parse(path)
        if len(parts) != 3 or parts[0] != "sample_config" or not isinstance(parts[1], str) or parts[1] not in sampler_cls:
            continue
        key, param = parts[1], parts[2]
        try:
            confpath.get(before, path)
            continue                              # 原本就写了这个数组：用户知道自己在改什么
        except confpath.PathError:
            pass
        default = _sampler_defaults(key, sampler_cls[key]).get(param)
        if default is None or not isinstance(default[0], list):
            continue
        try:
            new_n = len(confpath.get(after, path))
        except confpath.PathError:
            continue
        has_extra = f"extra_{param}" in set().union(*(c.param_names() for c in sampler_cls[key]))
        hint = (f"要在默认基础上多采几项，请改用 sample_config.{key}.extra_{param}（追加）。" if has_extra
                else "要在默认基础上加，需要把默认项一并写进来。")
        out.append(f"⚠ {path}：默认值有 {len(default[0])} 项（来自 {default[1]}），你写的这份只有 {new_n} 项，"
                   f"会**整表替换**默认值，不是追加。{hint}")
    return out


def dump(cfg: Any) -> str:
    return json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fail(msg: str, as_json: bool, **extra: Any) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": msg, **extra}, ensure_ascii=False))
    else:
        print(f"edit: {msg}", file=sys.stderr)
    return 2


def backend_declaration(name: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any], List[str]]:
    """新后端的参数声明：(规格, 默认值, 必填但无默认值的键)。

    未注册 / 没有参数声明的后端直接拒绝——没有声明就不知道换过去该给什么配置，
    宁可报错也不要生成一份“看起来合法、运行时全默认”的配置。"""
    import exp_framework.backend  # noqa: F401  注册表由 import 副作用填充
    from exp_framework.experiment.experiment import REGISTRY
    cls = REGISTRY.get(name)
    if cls is None:
        raise confpath.PathError(f"后端 {name!r} 未注册。已注册: {sorted(REGISTRY)}")
    m = getattr(cls, "manifest", None)
    specs = m.params if (m is not None and m.params is not None) else cls.declared_params()
    if specs is None:
        raise confpath.PathError(
            f"后端 {name!r} 没有声明参数（params=None）：换过去不知道该用什么默认配置。"
            "先给它的类补 params 声明（或 backend.json 的 params），再用 --backend")
    defaults = {k: v["default"] for k, v in specs.items() if "default" in v}
    missing = [k for k, v in specs.items() if v.get("required") and "default" not in v]
    return specs, defaults, missing


def switch_backend(cfg: Dict[str, Any], name: str, keep: Sequence[str] = ()) -> Tuple[Dict[str, Any], List[str]]:
    """把 config.backend 换成 name，并把 config 重置为新后端的默认参数。

    不同后端的参数不通用，所以默认整块替换；`keep` 里的键只在新后端也声明了同名参数时保留。
    返回 (新配置, 被丢弃的旧参数名)。"""
    conf = cfg.get("config")
    if not isinstance(conf, dict):
        raise confpath.PathError("配置缺少 config 对象")
    old = conf.get("backend")
    old = old if isinstance(old, dict) else {}
    old_name = old.get("name")
    old_cfg = old.get("config") if isinstance(old.get("config"), dict) else {}
    if old_name == name and not keep:
        return cfg, []
    specs, defaults, missing = backend_declaration(name)
    if missing:
        raise confpath.PathError(
            f"后端 {name!r} 有必填但无默认值的参数 {missing}；换后端后请用 "
            f"--set backend.config.<键>=... 显式给出")
    kept: Dict[str, Any] = {}
    for k in keep:
        if k not in specs:
            raise confpath.PathError(f"--keep {k!r}: 新后端 {name!r} 没有声明这个参数")
        if k in old_cfg:
            kept[k] = old_cfg[k]
    new_cfg = {**defaults, **kept}
    out = dict(cfg)
    out["config"] = {**conf, "backend": {"name": name, "config": new_cfg}}
    dropped = sorted(set(old_cfg) - set(new_cfg))
    return out, dropped


def run_edit(config: str, ops: Optional[Sequence[Tuple[str, str]]], output: Optional[str] = None,
             in_place: bool = False, force: bool = False, as_json: bool = False,
             backend: Optional[str] = None, keep: Optional[str] = None) -> int:
    """成功 0；路径错 / 校验不过 / 无法写出 2。"""
    ops = list(ops or [])
    from exp_framework.utils.xdg import ConfigNotFound, resolve_config
    try:
        src = resolve_config(config)
    except ConfigNotFound as exc:
        return _fail(str(exc), as_json)
    try:
        base = json.loads(src.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return _fail(f"读不了 {config}: {exc}", as_json)
    orig = base
    if not ops and not backend:
        return _fail("没有任何操作：至少给一个 --set / --unset / --append，或用 --backend 换后端", as_json)
    notes: List[str] = []
    try:
        if backend:
            keep_list = [s.strip() for s in (keep or "").split(",") if s.strip()]
            base, dropped = switch_backend(base, backend, keep_list)
            note = f"backend → {backend}: backend.config 已重置为新后端的默认参数"
            if keep_list:
                note += f"，保留 {keep_list}"
            if dropped:
                note += f"；丢弃旧参数 {dropped}"
            notes.append(note)
        new = apply_ops(base, ops, notes)
    except confpath.PathError as exc:
        return _fail(str(exc), as_json)
    # 校验：和 expf validate 同一套。不通过不写出
    from exp_framework.experiment.validation import ConfigError, validate_config
    try:
        validate_config(new)
    except ConfigError as exc:
        return _fail(f"改完之后的配置不合法，未写出:\n{exc}", as_json)
    rows = confpath.diff(orig, new)
    warns = notes + shadow_warnings(orig, new, ops)
    target: Optional[Path] = src if in_place else (Path(output) if output else None)
    if target is not None and not in_place and target.exists() and not force:
        return _fail(f"{target} 已存在；换个名字，或加 --force 覆盖", as_json)
    if target is not None:
        if not target.parent.is_dir():
            return _fail(f"输出目录不存在: {target.parent}", as_json)
        _atomic_write(target, dump(new))
    if as_json:
        print(json.dumps({"ok": True, "changes": rows, "warnings": warns, "output": str(target) if target else None,
                          "written": target is not None, "validated": True}, ensure_ascii=False))
        return 0
    if not rows:
        print("没有任何变化（改完和原来一样）")
    for ln in confpath.render_diff(rows):
        print(ln)
    for w in warns:
        print(w.replace("**", ""))
    print("校验通过。" + (f"已写出 {target}" if target else "未写出（预览）：加 -o 输出文件 或 -i 原地修改"))
    return 0


def run_diff(a: str, b: str, as_json: bool = False) -> int:
    """比较两份配置。退出码约定同 diff(1)：0 相同 / 1 有差异 / 2 读不了。"""
    from exp_framework.utils.xdg import ConfigNotFound, resolve_config
    docs = []
    for p in (a, b):
        try:
            docs.append(json.loads(resolve_config(p).read_text(encoding="utf-8-sig")))
        except ConfigNotFound as exc:
            print(f"diff: {exc}", file=sys.stderr)
            return 2
        except (OSError, ValueError) as exc:
            print(f"diff: 读不了 {p}: {exc}", file=sys.stderr)
            return 2
    rows = confpath.diff(docs[0], docs[1])
    if as_json:
        print(json.dumps({"same": not rows, "changes": rows}, ensure_ascii=False))
    elif not rows:
        print("两份配置完全相同")
    else:
        print(f"--- {a}\n+++ {b}")
        for ln in confpath.render_diff(rows):
            print(ln)
        print(f"共 {len(rows)} 处差异")
    return 1 if rows else 0
