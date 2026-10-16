#!/usr/bin/env python3
"""旧格式 config → 新格式（config_version: 2）的迁移，带逐文件等价性核对。

新旧格式的关键差别（详见 docs/spec/manifest.md 与 docs/architecture.md）：

  1. 采样器是否启用只看实验 config 里有没有列出它（键存在即启用，不写就是关）。
     旧格式靠默认层悄悄开着的 vmstat 基线/周期、counters、power.odpm，迁移时**显式写出来**，
     保证每个实验观测的内容不变。
  2. cycle_sample.probes 列表 → sample_config 下的具名采样器（"vmstat": {}、"migref": {}）；
     probe 的声明（kind/path/parse/out…）挪进采样器包清单（samplers/<名>/sampler.json）。
  3. 平台身份只有 config.exp_ctx.platform；config.platform 扁平为平台自己的设置；
     旧 shim（memstress 悄悄开冷却+锁频）显式写成 config.platform。
  4. exp_ctx.domain 移除。
  5. 配置带 config_version: 2。**没有这个标记的才会被迁移**（新旧格式里同一份 JSON
     含义可能相反，不能靠结构猜是否已迁移）。

**等价性核对**：迁移后的配置用真实的新代码求值（resolve_sample_config + 各采样器的
applies()/probes()），和旧语义求值（本文件内置的旧合并逻辑 + 冻结的旧默认模板）逐项
比较——周期 probe 的完整内容与 cmd/stream 的相对顺序、tasktime/trace/simpleperf/
lock_stat/power/vmstat 快照是否启用及其参数、平台身份与设置。**任何一项不等价就整体拒绝写盘**。

用法:
    python3 scripts/migrate_sample_config.py [--write] [--quiet] [文件或目录 ...]
不带 --write 只核对并打印，不改文件（默认目录: 仓库 config/）。
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.utils.config_utils import deep_merge  # noqa: E402
from exp_framework.utils.cycle_sample import norm_probe, visible_probes  # noqa: E402

LEGACY_TEMPLATE = ROOT / "scripts" / "migrate_sample_config_legacy_template.json"
CONFIG_VERSION = 2

# 旧模板里的 6 个内置周期 probe 名；其余出现在 probes 里的都是自定义 probe
BUILTIN_PROBES = ("counters", "vmstat", "buddyinfo", "thermal", "cpufreq", "pagetypeinfo")
# 自定义 probe 名 → 所属包（同一个包里的 probe 在旧列表里的相对顺序即清单里 source 的顺序）
PACKAGE_OF = {
    "migref_on": "migref", "migref_events": "migref",
    "migref_watch": "migref", "migref_status": "migref",
    "patch_hits_start": "patch_hits", "patch_hits_stop": "patch_hits",
    "patch_hits": "patch_hits_end",
    "drop_caches": "drop_caches",
    "fragmem_start": "fragmem", "fragmem_stop": "fragmem",
}
TUNABLE = ("interval_s", "keys", "cols")           # 用户可调；其余是声明，已在包清单里
DECLARATION = ("kind", "path", "path_template", "parse", "out", "label_keys",
               "cmd", "stage", "extra_paths")


class MigrationError(Exception):
    """无法安全迁移（需要人工处理）；消息说明原因。"""


# ============================================================ 旧语义求值（冻结）

def legacy_template() -> Dict[str, Any]:
    return json.loads(LEGACY_TEMPLATE.read_text(encoding="utf-8"))


def _legacy_merge_probe_lists(tpl_probes, cfg_probes, cfg_global_iv=None):
    by_name: Dict[str, list] = {}
    for p in tpl_probes or []:
        if isinstance(p, dict) and p.get("name"):
            by_name.setdefault(str(p["name"]), []).append(p)
    for p in cfg_probes or []:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        name = str(p["name"])
        merged = dict(p)
        if "interval_s" not in merged and cfg_global_iv:
            merged["interval_s"] = cfg_global_iv
        if name in by_name:
            by_name[name] = [deep_merge(by_name[name][-1], merged)]
        else:
            by_name[name] = [merged]
    out: list = []
    for lst in by_name.values():
        out.extend(lst)
    return out


def legacy_resolve(sample_cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """旧 resolve_sample_config（①默认模板 ②实验差异 深合并；probes 按 name 二次合并）。"""
    tpl = legacy_template()
    merged = deep_merge(tpl, dict(sample_cfg or {}))
    cfg_cs = dict(sample_cfg or {}).get("cycle_sample") or {}
    tpl_cs = tpl.get("cycle_sample") or {}
    if (isinstance(tpl_cs.get("probes"), list)
            and isinstance(merged.get("cycle_sample", {}).get("probes"), list)
            and isinstance(cfg_cs.get("probes"), list)):
        cfg_global = int(cfg_cs.get("interval_s", 0) or 0) or None
        merged["cycle_sample"]["probes"] = _legacy_merge_probe_lists(
            tpl_cs["probes"], cfg_cs["probes"], cfg_global)
    return merged


def legacy_platform(config: Dict[str, Any]) -> Tuple[str, dict]:
    """旧 platform_from_config（含按后端名的 shim）。"""
    cfg = config.get("config", {})
    platform = cfg.get("platform")
    if platform is not None:
        return platform.get("name") or "pixel", platform.get("config", {}) or {}
    ctx = cfg.get("exp_ctx", {}) or {}
    name = ctx.get("platform") or "pixel"
    backend_name = (cfg.get("backend", {}) or {}).get("name") or "memstress"
    shim = {"cooldown": True, "lock_freq": True} if backend_name == "memstress" \
        else {"cooldown": False, "lock_freq": False}
    return name, dict(shim)


def legacy_queue_platform(config: Dict[str, Any]) -> str:
    ctx = (config.get("config") or {}).get("exp_ctx", {}) or {}
    return ctx.get("platform") or ctx.get("domain") or "pixel"


# ============================================================ 迁移

def _tunables(probe: Dict[str, Any], name: str, notes: List[str]) -> Dict[str, Any]:
    """用户 probe 里可调的字段；声明字段必须与旧模板/包一致才能丢弃，否则人工处理。"""
    tpl = {p["name"]: p for p in legacy_template()["cycle_sample"]["probes"]}.get(name)
    out = {k: probe[k] for k in TUNABLE if k in probe}
    for k in DECLARATION:
        if k in probe and tpl is not None and probe[k] != tpl.get(k):
            raise MigrationError(f"probe {name!r} 改写了声明字段 {k}={probe[k]!r}"
                                 f"（模板是 {tpl.get(k)!r}），需人工处理")
    return out


def migrate_sample_config(old_sc: Optional[Dict[str, Any]], old_effective: Dict[str, Any],
                          notes: List[str]) -> Dict[str, Any]:
    old_sc = dict(old_sc or {})
    new: Dict[str, Any] = {}
    unknown = [k for k in old_sc if k not in
               ("enabled", "cycle_sample", "tasktime", "trace", "simpleperf",
                "lock_stat", "power")]
    if unknown:
        raise MigrationError(f"sample_config 含未识别的键 {unknown}，需人工处理")

    master_off = old_sc.get("enabled") is False
    if master_off:
        new["enabled"] = False       # 总开关关：runner 整轮跳过采样，下面不物化任何"旧默认开"的项

    # ---- 周期采样：先按旧 probes 列表的顺序收集用户写过的 probe ----
    cs = old_sc.get("cycle_sample") or {}
    user_probes = [p for p in cs.get("probes") or [] if isinstance(p, dict)]
    eff = {p["name"]: p for p in old_effective["cycle_sample"]["probes"]}
    periodic: Dict[str, Dict[str, Any]] = {}
    packages_seen: List[str] = []
    for p in user_probes:
        name = p["name"]
        if name in BUILTIN_PROBES:
            continue
        pkg = PACKAGE_OF.get(name)
        if pkg is None:
            raise MigrationError(f"未识别的自定义 probe {name!r}，需要先为它写一个采样器包")
        if p.get("enabled", True) is False:
            raise MigrationError(f"自定义 probe {name!r} 显式 enabled:false，需人工处理")
        if pkg not in packages_seen:
            packages_seen.append(pkg)
    for pkg in packages_seen:                       # 包是整体启停的：旧 probe 必须成套出现
        want = [n for n, owner in PACKAGE_OF.items() if owner == pkg]
        have = [p["name"] for p in user_probes if PACKAGE_OF.get(p["name"]) == pkg]
        if sorted(have) != sorted(want):
            raise MigrationError(
                f"采样器包 {pkg!r} 在旧配置里只出现了部分 probe {sorted(have)}"
                f"（包是整体启停的，需要 {sorted(want)}），需人工处理")
    for p in user_probes:
        if p["name"] in BUILTIN_PROBES:
            continue
        defn = {k: v for k, v in p.items() if k != "enabled"}
        std = CUSTOM_DEFS.get(p["name"])
        if std is None or defn != std:
            raise MigrationError(f"自定义 probe {p['name']!r} 的定义与包清单不一致：{defn}")

    # 内置周期 probe：旧语义下 enabled（模板默认 + 用户覆盖）的都要列出
    user_by_name = {p["name"]: p for p in user_probes if p["name"] in BUILTIN_PROBES}
    for name in BUILTIN_PROBES:
        if not eff[name].get("enabled", False):
            continue
        if name not in user_by_name and master_off:
            continue
        section = _tunables(user_by_name.get(name, {}), name, notes) \
            if name in user_by_name else {}
        periodic[name] = section
        if name not in user_by_name:
            notes.append(f"+{name}(旧默认开)")

    # vmstat：旧框架恒做起止快照；新规则里 vmstat 键同时控制快照与周期采样
    if "vmstat" not in periodic and not master_off:
        raise MigrationError("旧语义下 vmstat 周期采样被关闭，但快照恒开——新格式无法分别表达，需人工处理")

    # 书写顺序：先内置周期源（按用户 probes 里出现的顺序，缺的按默认顺序补），再自定义包
    order: List[str] = [p["name"] for p in user_probes if p["name"] in BUILTIN_PROBES]
    order += [n for n in BUILTIN_PROBES if n in periodic and n not in order]
    for n in order:
        new[n] = periodic[n]
    for pkg in packages_seen:
        new[pkg] = {}

    # ---- 其余采样器 ----
    tt_old, tr_old = old_sc.get("tasktime"), old_sc.get("trace")
    for key in ("tasktime", "trace"):
        old = old_sc.get(key)
        if old is None:
            continue
        procs_key = "procs" if key == "tasktime" else "captures"
        explicit_off = old.get("enabled") is False
        has_target = bool(old.get(procs_key))
        body = {k: v for k, v in old.items() if k != "enabled"}
        if explicit_off:
            new[key] = {"enabled": False, **body}
        elif has_target:
            new[key] = body
        else:
            notes.append(f"-{key}(无目标,旧语义本就不生效)")
    for key in ("simpleperf", "lock_stat"):
        old = old_sc.get(key)
        if old is None:
            continue
        body = {k: v for k, v in old.items() if k != "enabled"}
        if old.get("enabled") is True:
            new[key] = body
        elif old.get("enabled") is False:
            new[key] = {"enabled": False, **body}
        else:
            notes.append(f"-{key}(未写 enabled,旧语义默认关)")
    pw = old_sc.get("power")
    odpm_on = bool(old_effective.get("power", {}).get("odpm")) \
        and bool(old_effective.get("power", {}).get("enabled", True))
    if odpm_on and not (master_off and pw is None):
        new["power"] = {}
        if pw is None:
            notes.append("+power(旧默认开)")
    elif pw is not None:
        new["power"] = {"enabled": False}
    if "interval_s" in cs:
        new["cycle_sample"] = {"interval_s": cs["interval_s"]}
    return new


def migrate_config(cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    if cfg.get("config_version") == CONFIG_VERSION:
        raise MigrationError("已是新格式(config_version: 2)，不重复迁移")
    notes: List[str] = []
    new = copy.deepcopy(cfg)
    conf = new["config"]
    old_sc = cfg.get("sample_config") or {}
    old_effective = legacy_resolve(old_sc)

    # ---- 平台：身份只留 exp_ctx.platform；config.platform 扁平 ----
    q_platform = legacy_queue_platform(cfg)
    p_name, p_cfg = legacy_platform(cfg)
    if q_platform != p_name:
        raise MigrationError(f"队列平台 {q_platform!r} 与平台轴 {p_name!r} 不一致，需人工处理")
    ctx = conf.setdefault("exp_ctx", {})
    if ctx.get("platform") is None:
        notes.append(f"+exp_ctx.platform={q_platform}")
    ctx["platform"] = q_platform
    if "domain" in ctx:
        del ctx["domain"]
        notes.append("-exp_ctx.domain")
    had_block = conf.get("platform") is not None
    if p_cfg:
        conf["platform"] = dict(p_cfg)
        if not had_block:
            notes.append(f"+platform={p_cfg}(旧 shim 显式化)")
    elif had_block:
        conf["platform"] = {}
    if had_block and "name" in cfg["config"]["platform"]:
        notes.append("platform 块扁平化")

    new["sample_config"] = migrate_sample_config(old_sc, old_effective, notes)

    # ---- 顶层遗留键（_template→name、无作用的 serial、run_manifest 复制来的运行结果占位键）----
    # 与 scripts/clean_templates.py 同一份逻辑：新校验会拒绝它们，迁移产物必须直接可用。
    new, tl_notes, tl_refuse = _clean_top_level(new)
    if tl_refuse:
        raise MigrationError("顶层遗留键需人工处理: " + "; ".join(tl_refuse))
    notes.extend(tl_notes)

    # config_version 放在最前面（可读性）
    out = {"config_version": CONFIG_VERSION}
    out.update({k: v for k, v in new.items() if k != "config_version"})
    return out, notes


def _clean_top_level(cfg: Dict[str, Any]):
    """复用 clean_templates.clean（按路径加载：scripts/ 不是包）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("clean_templates", ROOT / "scripts" / "clean_templates.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.clean(cfg)


# 自定义 probe 的标准定义：取自仓库 samplers/ 包清单对应的旧 probe 形态（迁移时逐字核对）
CUSTOM_DEFS: Dict[str, Dict[str, Any]] = {
    "migref_on": {"name": "migref_on", "kind": "cmd", "stage": "start",
                  "cmd": "echo 1 > /sys/kernel/debug/migref/enabled", "out": "migref_enable.txt"},
    "migref_events": {"name": "migref_events", "kind": "stream",
                      "path": "/sys/kernel/debug/migref/events", "out": "migref_events.txt"},
    "migref_watch": {"name": "migref_watch", "kind": "cmd", "stage": "stop",
                     "cmd": "cat /sys/kernel/debug/migref/watch", "out": "migref_watch.txt"},
    "migref_status": {"name": "migref_status", "kind": "cmd", "stage": "stop",
                      "cmd": "cat /sys/kernel/debug/migref/status", "out": "migref_status.txt"},
    "patch_hits_start": {"name": "patch_hits_start", "kind": "cmd", "stage": "start",
                         "cmd": "cat /proc/sys/vm/kswapd_balance_compaction_hits",
                         "out": "patch_hits_start.txt"},
    "patch_hits_stop": {"name": "patch_hits_stop", "kind": "cmd", "stage": "stop",
                        "cmd": "cat /proc/sys/vm/kswapd_balance_compaction_hits",
                        "out": "patch_hits_stop.txt"},
    "patch_hits": {"name": "patch_hits", "kind": "cmd", "stage": "stop",
                   "cmd": "cat /proc/sys/vm/kswapd_balance_compaction_hits",
                   "out": "patch_hits.txt"},
    "drop_caches": {"name": "drop_caches", "kind": "cmd", "stage": "start",
                    "cmd": "sync; echo 3 > /proc/sys/vm/drop_caches", "out": "drop_caches.txt"},
    "fragmem_start": {"name": "fragmem_start", "kind": "cmd", "stage": "start",
                      "cmd": "/data/local/tmp/fragmem --alloc-mb 4096 --chunk-kb 4 --stride 2 "
                             "--quiet >/dev/null 2>&1 &", "out": "fragmem_start.txt"},
    "fragmem_stop": {"name": "fragmem_stop", "kind": "cmd", "stage": "stop",
                     "cmd": "killall fragmem", "out": "fragmem_stop.txt"},
}


# ============================================================ 等价性核对

def _quiet():
    return contextlib.redirect_stderr(io.StringIO())


def new_effective(new_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """用真实的新代码求值：哪些采样器启用 + 周期 probe + 各采样器的有效参数。"""
    from exp_framework.experiment import samplers  # noqa: F401
    from exp_framework.experiment.config import resolve_sample_config
    from exp_framework.experiment.sampler import SampleSession, ordered_samplers
    from exp_framework.experiment.samplers.cycle import CycleSampler

    merged = resolve_sample_config(new_cfg.get("sample_config"))
    sess = SampleSession("S", Path("/tmp"), merged, {}, threading.Event(), None)
    with _quiet():
        objs = [cls(sess) for cls in ordered_samplers()]
        applies = {o.name: o.applies() for o in objs}
    sess.samplers = [o for o in objs if applies[o.name] and o.periodic]
    engine = CycleSampler(sess)
    probes: List[Dict[str, Any]] = []
    for s in engine._sources():
        probes.extend(s.probes())
    return {"merged": merged, "applies": applies,
            "probes": visible_probes({"interval_s": merged["cycle_sample"].get("interval_s"),
                                      "probes": probes})}


def _split(probes: List[Dict[str, Any]]):
    files = {p["name"]: p for p in probes if p["kind"] in ("file", "files")}
    seq = [{k: v for k, v in p.items() if k != "name"}
           for p in probes if p["kind"] in ("cmd", "stream")]
    return files, seq


def verify_equivalent(old_cfg: Dict[str, Any], new_cfg: Dict[str, Any]) -> List[str]:
    """返回不等价项描述（空 = 完全等价）。"""
    diffs: List[str] = []
    old_sc = old_cfg.get("sample_config") or {}
    oe = legacy_resolve(old_sc)
    ne = new_effective(new_cfg)
    merged, applies = ne["merged"], ne["applies"]

    if bool(oe.get("enabled", True)) != merged["enabled"]:
        diffs.append("总开关 enabled 不同")
    if not oe.get("enabled", True):
        # 总开关关：runner 整轮跳过采样，采样器级差异无意义，只核对平台与非采样字段
        return diffs + _platform_and_config_diffs(old_cfg, new_cfg)

    # 周期 probe：file/files 按名字逐字段相等；cmd/stream 的相对顺序与内容相等
    of, oseq = _split(visible_probes(oe["cycle_sample"]))
    nf, nseq = _split(ne["probes"])
    if of != nf:
        for k in sorted(set(of) | set(nf)):
            if of.get(k) != nf.get(k):
                diffs.append(f"周期 probe {k}: 旧={of.get(k)} 新={nf.get(k)}")
    if oseq != nseq:
        diffs.append(f"cmd/stream 序列不同: 旧={oseq} 新={nseq}")

    # vmstat 起止快照：旧恒开，keys = 旧 vmstat probe 的 keys
    if not applies["vmstat_snapshot"]:
        diffs.append("vmstat 快照在新配置下未启用（旧语义恒开）")
    else:
        old_keys = next((p["keys"] for p in visible_probes(oe["cycle_sample"])
                         if p["name"] == "vmstat"), None)
        new_keys = list(merged["vmstat"].get("keys") or []) or None
        if (old_keys or None) != new_keys:
            diffs.append("vmstat 快照 keys 不同")

    # tasktime / trace / simpleperf / lock_stat / power
    t = oe.get("tasktime", {})
    old_tt = bool(t.get("enabled", True)) and bool([p for p in t.get("procs") or [] if p])
    if old_tt != applies["tasktime"]:
        diffs.append(f"tasktime 启用: 旧={old_tt} 新={applies['tasktime']}")
    elif old_tt:
        for k in ("procs", "strict", "interval_s"):
            if t.get(k) != merged["tasktime"].get(k):
                diffs.append(f"tasktime.{k}: 旧={t.get(k)} 新={merged['tasktime'].get(k)}")
    tr = oe.get("trace", {})
    old_tr = bool(tr.get("enabled", True)) and bool(tr.get("captures"))
    if old_tr != applies["trace"]:
        diffs.append(f"trace 启用: 旧={old_tr} 新={applies['trace']}")
    elif old_tr:
        for k in ("captures", "strict"):
            if tr.get(k) != merged["trace"].get(k):
                diffs.append(f"trace.{k} 不同")
    sp = oe.get("simpleperf", {})
    old_sp = bool(sp.get("enabled"))
    if old_sp != applies["simpleperf"]:
        diffs.append(f"simpleperf 启用: 旧={old_sp} 新={applies['simpleperf']}")
    elif old_sp:
        o = {k: v for k, v in sp.items() if k != "enabled"}
        n = {k: v for k, v in merged["simpleperf"].items() if k != "enabled"}
        if o != n:
            diffs.append(f"simpleperf 参数: 旧={o} 新={n}")
    old_ls = bool(oe.get("lock_stat", {}).get("enabled"))
    if old_ls != applies["lock_stat"]:
        diffs.append(f"lock_stat 启用: 旧={old_ls} 新={applies['lock_stat']}")
    pw = oe.get("power", {})
    old_pw = bool(pw.get("odpm")) and bool(pw.get("enabled", True))
    if old_pw != applies["power"]:
        diffs.append(f"power 启用: 旧={old_pw} 新={applies['power']}")

    return diffs + _platform_and_config_diffs(old_cfg, new_cfg)


def _platform_and_config_diffs(old_cfg: Dict[str, Any], new_cfg: Dict[str, Any]) -> List[str]:
    diffs: List[str] = []
    # 平台：身份与设置
    from exp_framework.experiment.config import platform_from_config
    # 平台自己的设置从 exp_ctx 搬进来的那几项（vendor_boot_*）是已知规整：核对时从新平台设置里扣除，
    # 另行验证“值原样搬到了新位置”
    moved = ("vendor_boot_dir", "vendor_boot_dist_dir")
    new_name, new_plat = platform_from_config(new_cfg)
    expect_moved = {k: v for k, v in (old_cfg["config"].get("exp_ctx") or {}).items() if k in moved}
    for k, v in expect_moved.items():
        if new_plat.get(k) != v:
            diffs.append(f"exp_ctx.{k} 的值没有原样出现在 platform.{k}")
    new_plat = {k: v for k, v in new_plat.items() if k not in expect_moved}
    if (legacy_platform(old_cfg) != (new_name, new_plat)
            or legacy_queue_platform(old_cfg) != new_cfg["config"]["exp_ctx"]["platform"]):
        diffs.append(f"平台不同: 旧={legacy_platform(old_cfg)} 新={platform_from_config(new_cfg)}")
    # 其余顶层字段（后端、sysctl_nodes、boot_params、rounds…）逐字不变
    dead = ("counters", "interval_s")          # 没有代码读的死键，规整时会删（scripts/clean_templates.py）
    for k in set(old_cfg["config"]) | set(new_cfg["config"]):
        if k in ("exp_ctx", "platform") or k in dead:
            continue
        if old_cfg["config"].get(k) != new_cfg["config"].get(k):
            diffs.append(f"config.{k} 被改动")
    for k in dead:                              # 只允许“删掉”，不允许改值或凭空出现
        if k in new_cfg["config"] and new_cfg["config"].get(k) != old_cfg["config"].get(k):
            diffs.append(f"config.{k} 被改动")
    return diffs


def check_valid(new_cfg: Dict[str, Any]) -> Optional[str]:
    from exp_framework.experiment.validation import ConfigError, validate_config
    try:
        validate_config(new_cfg)
    except ConfigError as exc:
        return str(exc)
    return None


# ============================================================ CLI

def _targets(paths: List[str]) -> List[Path]:
    out: List[Path] = []
    for raw in paths or [str(ROOT / "config")]:
        p = Path(raw)
        out += sorted(p.glob("*.json")) if p.is_dir() else [p]
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="*", help="配置文件或目录（默认: 仓库 config/）")
    ap.add_argument("--write", action="store_true", help="核对全部通过后写盘（默认只核对）")
    ap.add_argument("--quiet", action="store_true", help="只打印失败与汇总")
    args = ap.parse_args(argv)

    results: List[Tuple[Path, Dict[str, Any], List[str]]] = []
    failures: List[str] = []
    skipped = 0
    for path in _targets(args.paths):
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            failures.append(f"{path}: 读取失败: {exc}")
            continue
        if not isinstance(cfg, dict) or not isinstance(cfg.get("config"), dict):
            skipped += 1
            if not args.quiet:
                print(f"跳过  {path.name}（不是含 config 对象的实验配置）")
            continue
        if cfg.get("config_version") == CONFIG_VERSION:
            skipped += 1
            if not args.quiet:
                print(f"跳过  {path.name}（已是新格式）")
            continue
        try:
            new, notes = migrate_config(cfg)
            diffs = verify_equivalent(cfg, new)
            bad = check_valid(new)
        except MigrationError as exc:
            failures.append(f"{path.name}: {exc}")
            continue
        if diffs:
            failures.append(f"{path.name}: 不等价 ↓\n    "
                            + "\n    ".join(d if len(d) <= 300 else d[:300] + "…(截断)" for d in diffs))
            continue
        if bad:
            failures.append(f"{path.name}: 迁移结果通不过新校验: {bad}")
            continue
        results.append((path, new, notes))
        if not args.quiet:
            print(f"等价  {path.name}  {' '.join(notes) if notes else '(无需补充)'}")

    print(f"\n汇总: 可迁移且等价 {len(results)}, 跳过 {skipped}, 失败 {len(failures)}")
    for msg in failures:
        print("失败  " + msg, file=sys.stderr)
    if failures:
        print("存在失败项：一个文件都不写。", file=sys.stderr)
        return 1
    if args.write:
        for path, new, _ in results:
            path.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        print(f"已写入 {len(results)} 个文件")
    else:
        print("（未加 --write，未改动任何文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
