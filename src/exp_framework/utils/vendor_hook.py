"""vendor_hooks：内核里“挂钩模块”（厂商 hook 模块等可加载内核模块）的状态与参数。

和普通 sysctl 节点不同：
  - 有“动作”：加载 / 卸载一个模块（`insmod` / `rmmod`），不是往节点写个值；
  - 模块加载之后才会出现 `/sys/module/<模块>/parameters/*`，所以它必须排在 sysctl_nodes 之前；
  - 验证方式不同：看 `/proc/modules` 里它在不在，再回读它的参数。
本模块是 config.vendor_hooks 的唯一所有者。

框架的一贯做法：只设置并回读，**不还原**（靠重启复位）。卸载更是如此——设备上的 .ko 文件也不一定还在。

配置（以模块名为键，不是列表——这样界面里没有 [0] [1] 这种下标，也不会写重复）::

    "vendor_hooks": {
      "vendor_hook_b": {
        "state": "loaded",                       # loaded（默认）/ unloaded
        "params": {"refill_cpus": "0-3"},        # 写到 /sys/module/vendor_hook_b/parameters/refill_cpus
        "ko": "/vendor_dlkm/lib/modules/vendor_hook_b.ko",   # 设备上的 .ko；模块没加载时才用
        "description": "回收线程绑核",           # 说明（给人看，运行时不用）
        "patch": "patches/vendor_hook_b_refill.patch"        # 对应的补丁路径（目前只记录）
      }
    }

每项结果 {"param", "expected", "actual", "ok"} 并当场打印一行，格式与 sysctl_util 一致；失败原因放在 "note"。
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from exp_framework import transport

NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")
STATES = ("loaded", "unloaded")
ITEM_KEYS = ("state", "params", "ko", "description", "patch")
_TRUE = ("1", "y", "yes", "true", "on")
_FALSE = ("0", "n", "no", "false", "off")


class VendorHookError(RuntimeError):
    """vendor_hooks 配置不合法或设备上执行失败。"""


@dataclass(frozen=True)
class ModuleInfo:
    """/proc/modules 里一行的含义。

    permanent：内核标 `[permanent]` = 模块没有退出函数，**不能卸载**；
    deps：依赖它的其它模块（有就不能卸）；refcnt：引用计数（>0 就不能卸）。
    """
    name: str
    refcnt: Optional[int]
    deps: Tuple[str, ...]
    permanent: bool
    live: bool


def parse_proc_modules(text: str) -> Dict[str, ModuleInfo]:
    """解析 /proc/modules。行格式：名字 大小 引用数 依赖列表 状态 地址（依赖列表可含 `[permanent],`）。"""
    mods: Dict[str, ModuleInfo] = {}
    for line in (text or "").replace("\r", "").splitlines():
        f = line.split()
        if len(f) < 5:
            continue
        name, ref, deps_raw, state = f[0], f[2], f[3], f[4]
        tokens = [t.strip() for t in deps_raw.split(",") if t.strip() and t.strip() != "-"]
        deps = tuple(t for t in tokens if t != "[permanent]")
        mods[name] = ModuleInfo(
            name=name, refcnt=int(ref) if ref.isdigit() else None, deps=deps,
            permanent="[permanent]" in tokens, live=state == "Live")
    return mods


# ---------------------------------------------------------------- 配置读取

def _text(value: Any) -> str:
    """配置值 → 写给内核的字符串；布尔写成 1/0。"""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value).strip()


def _match(actual: str, expected: str) -> bool:
    """回读值与期望值是否一致。内核 bool 参数读回 Y/N，所以 1/0/true/false 与 Y/N 互认。"""
    if actual == expected:
        return True
    a, e = actual.strip().lower(), expected.strip().lower()
    return (a in _TRUE and e in _TRUE) or (a in _FALSE and e in _FALSE)


def _check_name(kind: str, name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise VendorHookError(
            f"{kind} {name!r} 不合法：只能含字母、数字、下划线（内核把 `-` 当 `_`，/proc/modules 里显示的是下划线）")
    return name


def _items(hooks: Mapping[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """按配置顺序返回 (模块名, 配置项)，并再次校验名字（命令里会用到，防注入）。"""
    out = []
    for mod, item in (hooks or {}).items():
        _check_name("模块名", mod)
        item = dict(item or {})
        for p in (item.get("params") or {}):
            _check_name(f"{mod} 的参数名", p)
        out.append((mod, item))
    return out


def _param_path(mod: str, name: str) -> str:
    return f"/sys/module/{mod}/parameters/{name}"


# ---------------------------------------------------------------- 设备读写

def read_modules(serial: str) -> Dict[str, ModuleInfo]:
    out = transport.shell_root(serial, "cat /proc/modules", timeout_s=15, check=False)
    return parse_proc_modules(out or "")


def _read_param(serial: str, mod: str, name: str) -> Optional[str]:
    """读模块参数；没有这个参数返回 None。"""
    cp = transport.run(serial, f"cat {_param_path(mod, name)}", root=True, timeout_s=15, check=False)
    if cp.returncode != 0:
        return None
    return (cp.stdout or "").replace("\r", "").strip()


def _run(serial: str, cmd: str, timeout_s: int) -> Tuple[int, str]:
    cp = transport.run(serial, cmd, root=True, timeout_s=timeout_s, check=False)
    return cp.returncode, ((cp.stderr or "") + (cp.stdout or "")).replace("\r", "").strip()


def _unload_blocker(info: ModuleInfo) -> Optional[str]:
    """不能卸载的原因；None = 可以试。"""
    if info.permanent:
        return "[permanent]：模块没有退出函数，内核不允许卸载"
    if info.deps:
        return f"被其它模块依赖 {list(info.deps)}"
    if info.refcnt:
        return f"引用计数 {info.refcnt}，正在被使用"
    return None


def _row(rows: List[Dict[str, Any]], param: str, expected: str, actual: str, ok: bool,
         note: str = "", verb: str = "MISMATCH") -> None:
    tail = "OK" if ok else f"{verb}(期望={expected})"
    print(f"  {param:<28s} = {actual!r:<38s} [{tail}]" + (f"  {note}" if note and not ok else ""), flush=True)
    rows.append({"param": param, "expected": expected, "actual": actual, "ok": ok, "note": note})


# ---------------------------------------------------------------- 只读检查

def check(serial: str, hooks: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """**只读**：模块当前状态与参数值是否和配置一致；永不 insmod / rmmod / 写参数。

    期望卸载而模块是 [permanent] / 被占用时，会提前告诉你“卸不掉”，而不是等实验跑到一半才失败。
    """
    rows: List[Dict[str, Any]] = []
    items = _items(hooks)                    # 先校验名字（命令里会用到），再碰设备
    mods = read_modules(serial)
    for mod, item in items:
        want = item.get("state", "loaded")
        info = mods.get(mod)
        actual = "loaded" if info else "unloaded"
        note = ""
        if want == "unloaded" and info:
            note = _unload_blocker(info) or ""
            note = f"卸不掉：{note}" if note else ""
        if want == "loaded" and not info and not item.get("ko"):
            note = "没加载，且配置里没写 ko，实验时没法加载它"
        _row(rows, f"{mod}.state", want, actual, actual == want, note, verb="DIFF")
        for p, v in (item.get("params") or {}).items():
            exp = _text(v)
            if not info:
                _row(rows, f"{mod}.{p}", exp, "(模块未加载)", False, verb="DIFF")
                continue
            got = _read_param(serial, mod, p)
            if got is None:
                _row(rows, f"{mod}.{p}", exp, "(没有这个参数)", False, verb="DIFF")
            else:
                _row(rows, f"{mod}.{p}", exp, got, _match(got, exp), verb="DIFF")
    return rows


# ---------------------------------------------------------------- 应用

def _apply_state(serial: str, mod: str, item: Mapping[str, Any], mods: Dict[str, ModuleInfo],
                 rows: List[Dict[str, Any]]) -> Dict[str, ModuleInfo]:
    """把模块调到期望状态；返回重新读到的模块表。失败写进 rows（不抛），由调用方决定是否继续。"""
    want = item.get("state", "loaded")
    info = mods.get(mod)
    if want == "unloaded" and info:
        why = _unload_blocker(info)
        if why:
            _row(rows, f"{mod}.state", want, "loaded", False, f"卸不掉：{why}")
            return mods
        rc, msg = _run(serial, f"rmmod {mod}", 30)
        if rc != 0:
            _row(rows, f"{mod}.state", want, "loaded", False, f"rmmod 失败 rc={rc}: {msg[:160]}")
            return mods
    elif want == "loaded" and not info:
        ko = item.get("ko")
        if not ko:
            _row(rows, f"{mod}.state", want, "unloaded", False, "模块没加载，且配置里没写 ko，没法加载")
            return mods
        args = []
        for p, v in (item.get("params") or {}).items():
            val = _text(v)
            if re.search(r"\s", val):
                _row(rows, f"{mod}.state", want, "unloaded", False,
                     f"参数 {p} 的值含空白，insmod 命令行表达不了；先不带它加载，再用已加载模块的 params 写入")
                return mods
            args.append(f"{p}={val}")
        rc, msg = _run(serial, f"insmod {shlex.quote(str(ko))} {' '.join(args)}".strip(), 60)
        if rc != 0:
            _row(rows, f"{mod}.state", want, "unloaded", False, f"insmod 失败 rc={rc}: {msg[:160]}")
            return mods
    after = read_modules(serial)
    actual = "loaded" if mod in after else "unloaded"
    _row(rows, f"{mod}.state", want, actual, actual == want)
    return after


def apply(serial: str, hooks: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """按配置顺序逐个模块：调状态 → 写参数 → 回读。不还原。任何一项失败都继续做完，返回全部结果。"""
    rows: List[Dict[str, Any]] = []
    items = _items(hooks)                    # 先校验名字（命令里会用到），再碰设备
    mods = read_modules(serial)
    for mod, item in items:
        mods = _apply_state(serial, mod, item, mods, rows)
        if not rows[-1]["ok"] or item.get("state", "loaded") == "unloaded":
            continue
        for p, v in (item.get("params") or {}).items():
            exp = _text(v)
            if _read_param(serial, mod, p) is None:
                _row(rows, f"{mod}.{p}", exp, "(没有这个参数)", False,
                     f"模块 {mod} 没有参数 {p}（看 ls /sys/module/{mod}/parameters）")
                continue
            rc, msg = _run(serial, f"echo {shlex.quote(exp)} > {_param_path(mod, p)}", 15)
            got = _read_param(serial, mod, p) or ""
            _row(rows, f"{mod}.{p}", exp, got, rc == 0 and _match(got, exp),
                 "" if rc == 0 else f"写入失败 rc={rc}: {msg[:160]}")
    return rows


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """结果行 → 写进 run_manifest 的形状：{模块: {"state": 实际状态, "params": {参数: 回读值}}}。"""
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        mod, _, key = r["param"].partition(".")
        ent = out.setdefault(mod, {"state": None, "params": {}})
        if key == "state":
            ent["state"] = r["actual"]
        else:
            ent["params"][key] = r["actual"]
    return out
