#!/usr/bin/env python3
"""一次性规整 config/*.json 模板里的遗留键与字段位置（幂等）。

顶层：
  - `_template`（改名前的标题键，自由文本）→ `name`
  - 顶层 `serial`：只有 UI 提交时写入，运行时代码从不读（真正生效的是 config.exp_ctx.serial）→ 删
  - 运行时记录占位键 start_host_ts/end_host_ts/status/packages_resolved/samples/sample_errors：
    某次把 run_manifest 复制成模板的遗留，全是空占位值 → 删
config 层：
  - `config.counters` / `config.interval_s`：没有任何代码读它们（采样的 counters 与间隔在 sample_config）→ 删
  - `exp_ctx.vendor_boot_dir` / `exp_ctx.vendor_boot_dist_dir`：这是 Pixel 平台自己的设置 → 搬到 `config.platform`
  - 平台声明为 boolean 的设置写成了整数 0/1（如 cvd 的 adb_root_required: 1）→ true/false（无损）

等价核对（任何一个文件不通过就整体不写盘）：
  1. 把上述变更在**新旧两边都撤销/规整**后，其余内容逐字相同（config / sample_config / config_version / 其他键）
  2. 搬走的字段在新位置取值相同；被删的运行时键必须是**空占位值**（null / "pending" / {} / [] / 0），有真实数据拒绝删
  3. 通过 validate_config

用法: python3 scripts/clean_templates.py [--write] [路径...]   默认 dry-run，目录缺省 config/
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

RUNTIME_KEYS = ("start_host_ts", "end_host_ts", "status", "packages_resolved", "samples", "sample_errors")
EMPTY = (None, "pending", {}, [], 0, "")
DEAD_CONFIG_KEYS = ("counters", "interval_s")
CTX_TO_PLATFORM = ("vendor_boot_dir", "vendor_boot_dist_dir")


def clean(cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """返回 (新配置, 动作说明, 拒绝原因)。保持键顺序：name 取代 _template 的位置。"""
    notes: List[str] = []
    refuse: List[str] = []
    out: Dict[str, Any] = {}
    for k, v in cfg.items():
        if k == "_template":
            if "name" in cfg:
                refuse.append("同时有 _template 和 name，无法判断以谁为准")
                out[k] = v
            else:
                out["name"] = v
                notes.append("_template→name")
        elif k == "serial":
            notes.append("删顶层 serial")
        elif k in RUNTIME_KEYS:
            if v in EMPTY:
                notes.append(f"删运行时占位 {k}")
            else:
                refuse.append(f"运行时键 {k} 有真实数据 {json.dumps(v, ensure_ascii=False)[:60]}，不自动删")
                out[k] = v
        elif k == "config" and isinstance(v, dict):
            conf, cnotes, crefuse = _clean_config(v)
            out[k] = conf
            notes += cnotes
            refuse += crefuse
        else:
            out[k] = v
    return out, notes, refuse


def _platform_bool_keys(cfg: Dict[str, Any]) -> set:
    """该配置所选平台声明为 boolean 的设置名（用于把整数 0/1 无损改成布尔）。"""
    try:
        import exp_framework.platform  # noqa: F401
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        cls = PLATFORM_REGISTRY.get(((cfg.get("exp_ctx") or {}).get("platform")))
        specs = (cls.declared_params() if cls else None) or {}
    except Exception:           # 脚本要在平台模块暂时不可用时也能跑；这一步只是锦上添花
        return set()
    return {k for k, v in specs.items() if v.get("type") == "boolean"}


def _clean_config(conf: Dict[str, Any]):
    notes: List[str] = []
    refuse: List[str] = []
    conf = dict(conf)
    for k in DEAD_CONFIG_KEYS:
        if k in conf:
            del conf[k]
            notes.append(f"删死键 config.{k}")
    ctx = dict(conf.get("exp_ctx") or {})
    moved = {k: ctx.pop(k) for k in CTX_TO_PLATFORM if k in ctx}
    if moved:
        plat = dict(conf.get("platform") or {})
        for k, v in moved.items():
            if k in plat and plat[k] != v:
                refuse.append(f"exp_ctx.{k} 与 platform.{k} 同时存在且不同，无法判断以谁为准")
                ctx[k] = v
                continue
            plat[k] = v
            notes.append(f"exp_ctx.{k}→platform.{k}")
        conf["platform"] = plat
        conf["exp_ctx"] = ctx
    plat = conf.get("platform")
    if isinstance(plat, dict):
        for k in _platform_bool_keys(conf):
            if k in plat and type(plat[k]) is int and plat[k] in (0, 1):
                plat = dict(plat)
                plat[k] = bool(plat[k])
                conf["platform"] = plat
                notes.append(f"platform.{k}: {int(plat[k])}→{str(plat[k]).lower()}")
    return conf, notes, refuse


def _normalized_config(conf: Dict[str, Any], bools: set) -> Dict[str, Any]:
    """撤销所有已知规整后的 config：删死键、把搬走的字段放回 exp_ctx、0/1 与布尔视为同一值。"""
    conf = json.loads(json.dumps(conf))
    for k in DEAD_CONFIG_KEYS:
        conf.pop(k, None)
    plat = conf.get("platform")
    ctx = conf.setdefault("exp_ctx", {}) if isinstance(conf.get("exp_ctx"), dict) or "exp_ctx" in conf else {}
    if isinstance(plat, dict):
        for k in CTX_TO_PLATFORM:
            if k in plat:
                ctx[k] = plat.pop(k)
        for k in bools:
            if k in plat and isinstance(plat[k], (bool, int)):
                plat[k] = bool(plat[k])
    if conf.get("platform") == {}:       # 空块与没有块等价（搬完字段后剩下的空壳不算差异）
        del conf["platform"]
    return conf


def equivalent(old: Dict[str, Any], new: Dict[str, Any]) -> List[str]:
    """除已知变更外必须逐字节相同。"""
    diffs = []
    skip = {"_template", "name", "serial", "config", *RUNTIME_KEYS}
    for k in set(old) | set(new):
        if k in skip:
            continue
        if json.dumps(old.get(k), sort_keys=True) != json.dumps(new.get(k), sort_keys=True):
            diffs.append(f"键 {k!r} 发生了变化")
    if "_template" in old and old["_template"] != new.get("name"):
        diffs.append("name 的值与原 _template 不同")
    if isinstance(old.get("config"), dict) and isinstance(new.get("config"), dict):
        bools = _platform_bool_keys(old["config"])
        a = json.dumps(_normalized_config(old["config"], bools), sort_keys=True)
        b = json.dumps(_normalized_config(new["config"], bools), sort_keys=True)
        if a != b:
            diffs.append("config 在撤销已知规整后仍不相同（有未预期的改动）")
        for k in CTX_TO_PLATFORM:
            ov = (old["config"].get("exp_ctx") or {}).get(k)
            if ov is not None and (new["config"].get("platform") or {}).get(k) != ov:
                diffs.append(f"exp_ctx.{k} 的值没有原样出现在 platform.{k}")
    elif old.get("config") != new.get("config"):
        diffs.append("config 发生了变化")
    return diffs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--write", action="store_true", help="真正写盘（默认只演练）")
    args = ap.parse_args(argv)
    from exp_framework.experiment.validation import ConfigError, validate_config

    files: List[Path] = []
    for p in (args.paths or [str(ROOT / "config")]):
        pp = Path(p)
        files += sorted(pp.glob("*.json")) if pp.is_dir() else [pp]
    defaults = [f for f in files if f.name == "default_sample_config.json"]      # 不是完整实验配置：不过 validate_config
    files = [f for f in files if f.name != "default_sample_config.json"]

    plan: List[Tuple[Path, Dict[str, Any], str]] = []
    problems: List[str] = []
    for f in files:
        raw = f.read_text(encoding="utf-8")
        old = json.loads(raw)
        new, notes, refuse = clean(old)
        probs = [f"{f.name}: {r}" for r in refuse] + [f"{f.name}: {d}" for d in equivalent(old, new)]
        try:
            validate_config(new)
        except ConfigError as exc:
            probs.append(f"{f.name}: 清理后未通过校验: {str(exc)[:120]}")
        problems += probs
        if notes:
            plan.append((f, new, "; ".join(notes)))
            print(f"{'改' if args.write else '将改'}  {f.name}: {'; '.join(notes)}")
        else:
            print(f"已干净  {f.name}")
    for f in defaults:                  # 默认层：只处理 _template→name，其余键必须逐字节不变
        old = json.loads(f.read_text(encoding="utf-8"))
        new = {("name" if k == "_template" else k): v for k, v in old.items()}
        if "_template" in old and "name" in old:
            problems.append(f"{f.name}: 同时有 _template 和 name")
        elif "_template" in old:
            plan.append((f, new, "_template→name"))
            print(f"{'改' if args.write else '将改'}  {f.name}: _template→name")
        else:
            print(f"已干净  {f.name}")
        files = files + [f]
    print(f"\n共 {len(files)} 个文件，需要改 {len(plan)} 个，已干净 {len(files) - len(plan)} 个")
    if problems:
        print("\n拒绝（任何一个有问题就整体不写盘）:", file=sys.stderr)
        for pr in problems:
            print("  - " + pr, file=sys.stderr)
        return 1
    if args.write:
        for f, new, _ in plan:
            f.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已写盘 {len(plan)} 个文件")
    else:
        print("(演练：未写盘。确认后加 --write)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
