"""kernel boot 参数的**通用**原语（读回比较，不写设备）。

**不再按平台名分发**：每个平台自己决定 boot_params 怎么处理，见
experiment/platform.Platform 的两个方法：

  - check_boot_params(boot_params)  只读：读回每一项并比较，永不写设备、永不刷机
  - apply_boot_params(boot_params)  基类默认 = check；Pixel 覆盖为"读回→不匹配则重打包
    vendor_boot → fastboot 刷入 → 重启 → 回读"（那条链在 platform/pixel/boot.py）；
    cvd 只读 /proc/cmdline

本模块只放跨平台通用的读回/比较。config["boot_params"] 每项 = {param, expected}，另有三个
可选字段：path（回读节点）、contains（旧写法：子串匹配）、absent（要求不存在，结果取反）。
每项返回 {param, expected, actual, ok} 并当场打印。

省略 path 的项读 /proc/cmdline，按 token **精确**匹配：expected 自带 '=' 时它本身就是一个
token（cgroup_disable=memory），否则 token = "<param>=<expected>"（thp_anon=16K:never）。
不做子串匹配——expected="memory" 不会被 cmdline 里的 cgroup.memory=nokmem 命中。
显式写了 path 的老条目行为不变（严格相等，或 contains=true 时子串）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from exp_framework import transport
from exp_framework.utils import device_nodes

DEFAULT_PATH = "/proc/cmdline"


def cmdline_token(p: Dict[str, Any]) -> str:
    """这一项要求的完整 cmdline token。

    expected 自带 '=' → 它本身就是 token（注入值和参数名不同，如 cgroup_disable=memory）；
    否则 token = "<param>=<expected>"（如 thp_anon=16K:never）。
    """
    expected = str(p["expected"]).strip()
    return expected if "=" in expected else f"{p['param']}={expected}"


def _match_param(actual: str, p: Dict[str, Any]) -> bool:
    """boot 参数校验：旧写法严格相等（contains=true 做子串）；新写法按 cmdline token 精确匹配。

    absent=true 时把结果取反——要求这个参数**不存在**（例如 memcg 开要求 cmdline 里
    没有 cgroup_disable=memory）。
    """
    if p.get("contains"):
        hit = str(p["expected"]) in actual
    elif p.get("path"):
        hit = actual == str(p["expected"]).strip()
    else:
        hit = cmdline_token(p) in actual.split()
    return (not hit) if p.get("absent") else hit


def _line(p: Dict[str, Any], actual: str, ok: bool) -> None:
    if ok:
        verdict = "OK"
    elif p.get("absent"):
        verdict = f"MISMATCH(要求不存在 {p['param']})"
    else:
        verdict = f"MISMATCH(期望={p['expected']})"
    print(f"  {p['param']:<28s} = {actual!r:<38s} [{verdict}]", flush=True)


def read_params(serial: str, params: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """只读：回读每项并比较（逐项打印，全部打印，不静默）。

    省略 path 的项都读 /proc/cmdline：一次调用里只 cat 一次，多个参数共用。
    """
    results: List[Dict[str, Any]] = []
    cmdline: Optional[str] = None
    for p in params:
        path = p.get("path")
        if path:
            actual = device_nodes.read_node(serial, path)
        else:
            if cmdline is None:
                cmdline = device_nodes.read_node(serial, DEFAULT_PATH)
            actual = cmdline
        ok = _match_param(actual, p)
        # 新写法只关心那一个 token：命中就打印 token，不命中才打印整行（看设备上到底是什么）。
        _line(p, actual if (path or not ok) else cmdline_token(p), ok)
        results.append({"param": p["param"], "expected": p["expected"],
                        "actual": actual, "ok": ok})
    return results


def check_cmdline(serial: str, params: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """只读：/proc/cmdline 里是否含 param=expected（cvd 的 boot 参数由启动命令行注入）。"""
    out = transport.shell(serial, "cat /proc/cmdline", timeout_s=15, check=False)
    results: List[Dict[str, Any]] = []
    for p in params:
        token = f"{p['param']}={p['expected']}"
        ok = token in out
        print(f"  {p['param']:<28s} = cmdline{'+' if ok else '-'}{token} "
              f"[{'OK' if ok else 'MISMATCH'}]", flush=True)
        results.append({"param": p["param"], "expected": p["expected"],
                        "actual": token if ok else "(cmdline 未含)", "ok": ok})
    return results
