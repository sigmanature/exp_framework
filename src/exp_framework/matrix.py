"""expf matrix：以一个（或几个）基础模板为起点，乘上若干个轴，批量生成实验配置；可选整批入队。

    expf matrix --base m_4k m_16k \\
                --axis zram.comp_algorithm=lzo-rle,lzo,lz4,zstd \\
                --axis backend.config.pattern=period2k,counter4k \\
                --out ~/runs/zram_matrix --serial SERIAL_PLACEHOLDER --enqueue

设计要点（都是从 gen_madvise_matrix.py 这个真实的一次性脚本里看出来的）：
  - **不引入新的描述文件格式**。“一个名字同时改好几个值”（madvise 的 mode：4k / 16k_bypass / 16k_no_bypass 各改 4 处）
    用**多个基础模板**表达——基础模板本来就是完整、可校验、可 `expf diff` 的配置，不需要再学一套变体语法。
  - 改键用 `expf edit` 同一套路径引擎（experiment/confpath.py），所以路径写法、类型转换、拼错提示都一样。
  - **整批先全部校验，一份不合格就一份都不写、一份都不入队**（循环里逐个 enqueue 可能排进 5 个才在第 6 个失败）。
  - 默认只生成不入队；`--enqueue` 才排进队列，并用 `--session` 记下批次。
  - 输出目录不许放 /tmp（实验配置和数据要保留）——这是 gen_madvise_matrix.py 沉淀下来的规则。
  - 生成 `matrix_manifest.json`：每一格的坐标、与基础的差异、来源（框架 commit、基础模板哈希）和完整参数；
    `expf matrix --from matrix_manifest.json` 原样复现，不用重新敲参数。
  - 不是所有矩阵都是完整笛卡尔积（语料模式下 pattern 无意义）：`--skip 轴=值,轴=值` 排除指定组合。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from exp_framework import edit as edit_mod
from exp_framework.experiment import confpath

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_NAME = "{base}_{axes}"


class MatrixError(ValueError):
    """参数不合法 / 某一格不合格：消息里带是哪一格、什么原因。"""


# ---------------------------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------------------------

def parse_axis(text: str) -> Tuple[str, List[Any]]:
    """`路径=值1,值2,…` -> (路径, [值…])。值按 JSON 标量解析，解析不了就是字符串；整个值部分写成 JSON 数组也行
    （值里需要逗号时用它：`path=[["a","b"],["c"]]`）。"""
    path, sep, raw = edit_mod._split_set(text)
    if not sep or not path.strip():
        raise MatrixError(f"--axis 需要 路径=值1,值2，得到 {text!r}")
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        try:
            vals = json.loads(raw)
        except ValueError:
            vals = None
        if isinstance(vals, list):
            if not vals:
                raise MatrixError(f"--axis {path} 的取值是空数组")
            return path.strip(), vals
    vals = [confpath.parse_value(v) for v in _split_commas(raw)]
    if not vals or any(v == "" for v in vals):
        raise MatrixError(f"--axis {path} 的取值里有空项：{text!r}")
    return path.strip(), vals


def _split_commas(raw: str) -> List[str]:
    """按逗号拆，但方括号 / 引号里的逗号不拆（`[always],[never]`、`"a,b",c`）。"""
    out, buf, depth, quote = [], "", 0, False
    for ch in raw:
        if ch == '"':
            quote = not quote
        elif not quote and ch in "[{":
            depth += 1
        elif not quote and ch in "]}":
            depth -= 1
        if ch == "," and depth == 0 and not quote:
            out.append(buf)
            buf = ""
        else:
            buf += ch
    out.append(buf)
    return [x.strip() for x in out]


def parse_skip(text: str) -> Dict[str, str]:
    """`轴=值,轴=值` -> {轴: 值}（值按文本比较）。"""
    out: Dict[str, str] = {}
    for part in _split_commas(text):
        k, sep, v = part.partition("=")
        if not sep or not k.strip():
            raise MatrixError(f"--skip 需要 轴=值,轴=值，得到 {text!r}")
        out[k.strip()] = v.strip()
    return out


def axis_label(path: str) -> str:
    """路径的最后一段键名，作命名模板里的占位符：`config.zram.comp_algorithm` -> `comp_algorithm`。"""
    steps = [s for s in confpath.parse(path) if isinstance(s, str)]
    return steps[-1] if steps else path


def sanitize(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "x"


# ---------------------------------------------------------------------------------------------
# 展开
# ---------------------------------------------------------------------------------------------

def _product(axes: List[Tuple[str, List[Any]]]):
    if not axes:
        yield ()
        return
    (path, vals), rest = axes[0], axes[1:]
    for v in vals:
        for tail in _product(rest):
            yield ((path, v),) + tail


def expand(bases: Sequence[Tuple[str, Dict[str, Any]]], axes: List[Tuple[str, List[Any]]], sets: Sequence[str] = (),
           skips: Sequence[Dict[str, str]] = (), name_pattern: str = DEFAULT_NAME,
           exp_name_pattern: Optional[str] = None) -> List[Dict[str, Any]]:
    """展开成格子列表。每格：{index, base, coords{轴标签: 值}, config, name, exp_name, diff}。出错抛 MatrixError（带哪一格）。

    顺序：基础模板在最外层，其后轴按给出的顺序（最后一个轴变化最快）——和 gen_madvise_matrix.py 一致，便于逐份对照。
    """
    labels = [axis_label(p) for p, _ in axes]
    dup = sorted({lb for lb in labels if labels.count(lb) > 1})
    if dup:
        raise MatrixError(f"两个轴的最后一段键名相同 {dup}：命名模板里分不开，请改用不同的键，或给基础模板里的键换个位置")
    for p, _ in axes:
        steps = [s for s in confpath.parse(p) if isinstance(s, str)]
        if len(steps) >= 2 and steps[-2:] == ["backend", "name"]:
            raise MatrixError(
                "backend.name 不能作为 matrix 的轴：换后端要连 backend.config 一起换，不同后端的参数不通用。"
                "跨后端对比请写多份 --base（每份一个后端），轴只扫参数")
    cells: List[Dict[str, Any]] = []
    for base_name, base in bases:
        for combo in _product(axes):
            coords = {lb: v for lb, (_p, v) in zip(labels, combo)}
            if any(all(str(coords.get(k)) == v for k, v in sk.items()) for sk in skips):
                continue
            index = len(cells) + 1
            where = f"第 {index} 格（基础 {base_name}，" + "，".join(f"{k}={v}" for k, v in coords.items()) + "）"
            try:
                ops = [("set", s) for s in sets]
                cfg = edit_mod.apply_ops(base, ops)
                for p, v in combo:
                    path = edit_mod.normalize_path(cfg, p)
                    cfg = confpath.set_value(cfg, path, edit_mod.coerce(path, v, []))
            except confpath.PathError as exc:
                raise MatrixError(f"{where}: {exc}") from None
            label = "_".join(f"{sanitize(v)}" for v in coords.values())
            fields = {"base": sanitize(base_name), "n": f"{index:02d}", "axes": label, **{k: sanitize(v) for k, v in coords.items()}}
            try:
                name = name_pattern.format(**fields)
                ename = (exp_name_pattern or "{base}_{axes}").format(**fields)
            except KeyError as exc:
                raise MatrixError(f"命名模板里的 {{{exc.args[0]}}} 不存在；可用: {sorted(fields)}") from None
            cfg = confpath.set_value(cfg, "config.exp_ctx.exp_name", ename)
            cells.append({"index": index, "base": base_name, "coords": coords, "config": cfg, "name": f"{index:02d}_{name}",
                          "exp_name": ename, "diff": confpath.diff(base, cfg)})
    if not cells:
        raise MatrixError("没有生成任何格子（--skip 排掉了全部组合？）")
    return cells


def validate_all(cells: List[Dict[str, Any]]) -> List[str]:
    """逐格校验（和 expf validate 同一套），返回问题列表（带格号）；空 = 全部合格。"""
    from exp_framework.experiment.validation import ConfigError, validate_config
    bad = []
    for c in cells:
        try:
            validate_config(c["config"])
        except ConfigError as exc:
            bad.append(f"第 {c['index']} 格（{c['name']}）: " + " ".join(str(exc).split("\n")[:3]))
    return bad


# ---------------------------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------------------------

def add_matrix_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--base", nargs="+", default=None, metavar="模板", help="基础模板（可多个，当作命名变体：每个都乘上所有轴）")
    p.add_argument("--axis", action="append", default=None, metavar="路径=值1,值2", help="一个轴（可重复）；值按 JSON 标量解析")
    p.add_argument("--set", dest="matrix_set", action="append", default=None, metavar="路径=值", help="对所有格子都设的公共值（可重复）")
    p.add_argument("--skip", action="append", default=None, metavar="轴=值,轴=值", help="排除这个组合（可重复）；轴用路径的最后一段键名")
    p.add_argument("--name", default=DEFAULT_NAME, help="文件名模板，占位符 {base} {n} {axes} 和各轴的键名；默认 {base}_{axes}")
    p.add_argument("--exp-name", default=None, help="实验名模板，同上；默认 {base}_{axes}（框架会再加时间戳）")
    p.add_argument("--out", default=None, help="输出目录（不许放 /tmp）；不给就只预览不写文件")
    p.add_argument("--serial", default=None, help="设备；写进每一份配置的 exp_ctx.serial，--enqueue 时也用它")
    p.add_argument("--batch", default=None, help="批次名；--enqueue 时记在队列项的 session 里，之后可按它找这一批")
    p.add_argument("--enqueue", action="store_true", help="生成后整批入队（先全部校验通过才排；默认只生成不入队）")
    p.add_argument("--from", dest="from_manifest", default=None, metavar="matrix_manifest.json",
                   help="从以前生成的 matrix_manifest.json 读参数原样复现（其它参数只有 --out / --serial / --enqueue 生效）")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")


def _refuse_tmp(path: Path) -> None:
    if str(path.resolve()).startswith("/tmp"):
        raise MatrixError(f"输出目录不能放 /tmp（实验配置和数据要保留；重启会被清空）：{path}")


def _load_base(path: str) -> Tuple[str, Dict[str, Any], str]:
    from exp_framework.utils.xdg import ConfigNotFound, resolve_config
    try:
        p = resolve_config(path)
    except ConfigNotFound as exc:
        raise MatrixError(str(exc)) from None
    try:
        raw = p.read_bytes()
        return p.stem, json.loads(raw.decode("utf-8-sig")), hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError) as exc:
        raise MatrixError(f"读不了基础模板 {path}: {exc}") from None


def _framework_commit() -> str:
    try:
        return subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True,
                                       stderr=subprocess.DEVNULL, timeout=10).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def args_from_manifest(path: str) -> Dict[str, Any]:
    try:
        m = json.loads(Path(path).read_text(encoding="utf-8"))
        return dict(m["args"])
    except (OSError, ValueError, KeyError) as exc:
        raise MatrixError(f"读不了 {path}（要 expf matrix 生成的 matrix_manifest.json）: {exc}") from None


def run_matrix(a: argparse.Namespace, _enqueue=None, _now=None) -> int:
    """成功 0；参数 / 校验有问题 2；入队被拒 1。"""
    try:
        return _run(a, _enqueue, _now)
    except MatrixError as exc:
        if getattr(a, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"matrix: {exc}", file=sys.stderr)
        return 2


def _run(a: argparse.Namespace, _enqueue, _now) -> int:
    if a.from_manifest:
        saved = args_from_manifest(a.from_manifest)
        bases_in, axes_in, sets_in, skips_in = saved["base"], saved["axis"], saved.get("set") or [], saved.get("skip") or []
        name_p, ename_p = saved.get("name", DEFAULT_NAME), saved.get("exp_name")
        batch = a.batch or saved.get("batch")
        serial = a.serial or saved.get("serial")
    else:
        bases_in, axes_in, sets_in, skips_in = a.base, a.axis, a.matrix_set or [], a.skip or []
        name_p, ename_p, batch, serial = a.name, a.exp_name, a.batch, a.serial
    if not bases_in or not axes_in:
        raise MatrixError("至少要 --base 一个基础模板和 --axis 一个轴（或用 --from 复现一个 matrix_manifest.json）")
    loaded = [_load_base(b) for b in bases_in]
    axes = [parse_axis(x) for x in axes_in]
    skips = [parse_skip(x) for x in skips_in]
    sets = list(sets_in) + ([f"config.exp_ctx.serial={json.dumps(serial)}"] if serial else [])
    try:
        cells = expand([(n, c) for n, c, _h in loaded], axes, sets, skips, name_p, ename_p)
    except confpath.PathError as exc:
        raise MatrixError(str(exc)) from None
    bad = validate_all(cells)
    if bad:
        raise MatrixError(f"{len(bad)} / {len(cells)} 格不合格，一份都没写、没入队:\n  - " + "\n  - ".join(bad[:8])
                          + ("\n  …" if len(bad) > 8 else ""))
    if a.enqueue and not serial:
        raise MatrixError("--enqueue 需要 --serial（设备）；也可以在基础模板的 exp_ctx.serial 里写好后加 --serial 与之一致")
    out = Path(a.out).expanduser() if a.out else None
    if out is not None:
        _refuse_tmp(out)
    if a.enqueue and out is None:
        raise MatrixError("--enqueue 需要 --out（配置要落盘，入队时才有可引用的文件；也方便事后复现）")
    ts = (_now or datetime.now)().strftime("%Y%m%d_%H%M%S")
    manifest = {
        "generated_at": ts, "exp_framework_commit": _framework_commit(),
        "args": {"base": list(bases_in), "axis": list(axes_in), "set": list(sets_in), "skip": list(skips_in),
                 "name": name_p, "exp_name": ename_p, "batch": batch, "serial": serial},
        "bases": [{"path": b, "sha256": h} for b, (_n, _c, h) in zip(bases_in, loaded)],
        "axes": [{"path": p, "label": axis_label(p), "values": v} for p, v in axes],
        "cells": [{"index": c["index"], "config": f"configs/{c['name']}.json", "base": c["base"], "coords": c["coords"],
                   "exp_name": c["exp_name"], "diff_from_base": confpath.render_diff(c["diff"])} for c in cells],
    }
    if a.json:
        print(json.dumps({"ok": True, "written": out is not None, "enqueued": False, **manifest}, ensure_ascii=False))
    else:
        _print_table(cells, axes, out)
    if out is not None:
        (out / "configs").mkdir(parents=True, exist_ok=True)
        for c in cells:
            (out / "configs" / f"{c['name']}.json").write_text(edit_mod.dump(c["config"]), encoding="utf-8")
        (out / "matrix_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not a.json:
            print(f"已写出 {len(cells)} 份配置和 matrix_manifest.json → {out}")
    elif not a.json:
        print("未写出（预览）：加 --out 目录 写文件，再加 --enqueue 入队")
    if not a.enqueue:
        return 0
    return _enqueue_all(cells, out, serial, batch, _enqueue, a.json)


def _print_table(cells: List[Dict[str, Any]], axes: List[Tuple[str, List[Any]]], out: Optional[Path]) -> None:
    labels = [axis_label(p) for p, _ in axes]
    print(f"{len(cells)} 格（基础 × " + " × ".join(f"{lb}({len(v)})" for lb, (_p, v) in zip(labels, axes)) + "），已逐格校验通过")
    head = f"  {'#':>3s}  {'基础':<22s}" + "".join(f"  {lb:<16s}" for lb in labels)
    print(head)
    for c in cells:
        print(f"  {c['index']:>3d}  {c['base'][:22]:<22s}" + "".join(f"  {str(c['coords'][lb])[:16]:<16s}" for lb in labels))


def _enqueue_all(cells, out: Path, serial: str, batch: Optional[str], _enqueue, as_json: bool) -> int:
    from exp_framework.cli import enqueue_config
    enq = _enqueue or enqueue_config
    rows, rc = [], 0
    for c in cells:
        code, exp_id, run_dir = enq(copy.deepcopy(c["config"]), serial, session=batch or "", agent_tool="expf-matrix")
        rows.append({"index": c["index"], "rc": code, "exp_id": exp_id, "run_dir": run_dir})
        if code != 0:
            rc = 1
            if not as_json:
                print(f"第 {c['index']} 格入队被拒（返回 {code}），后面的不再入队", file=sys.stderr)
            break
    if as_json:
        print(json.dumps({"enqueued": [r for r in rows if r["rc"] == 0], "failed": [r for r in rows if r["rc"] != 0]}, ensure_ascii=False))
    else:
        ok = [r for r in rows if r["rc"] == 0]
        print(f"已入队 {len(ok)} / {len(cells)}" + (f"，批次 {batch}" if batch else "") + "（调度器按设备串行执行）")
    return rc
