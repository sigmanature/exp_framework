"""kernel boot 参数的**通用**原语（读回比较，不写设备）。

**不再按平台名分发**：每个平台自己决定 boot_params 怎么处理，见
experiment/platform.Platform 的两个方法：

  - check_boot_params(boot_params)  只读：读回每一项并比较，永不写设备、永不刷机
  - apply_boot_params(boot_params)  基类默认 = check；Pixel 覆盖为"读回→不匹配则重打包
    vendor_boot → fastboot 刷入 → 重启 → 回读"（那条链在 platform/pixel/boot.py）；
    cvd 只读 /proc/cmdline

本模块只放跨平台通用的读回/比较。config["boot_params"] 每项 = {param, path(回读节点),
expected, contains(可选, 子串匹配)}；每项返回 {param, expected, actual, ok} 并当场打印。
"""
from __future__ import annotations

from typing import Any, Dict, List

from exp_framework import transport
from exp_framework.utils import device_nodes


def _match_param(actual: str, p: Dict[str, Any]) -> bool:
    """boot 参数校验：默认严格相等；contains=True 时做子串匹配
    （用于 /proc/cmdline 这类整行内容，例如 thp_anon=16K:always）。"""
    if p.get("contains"):
        hit = str(p["expected"]) in actual
    else:
        hit = actual == str(p["expected"]).strip()
    return (not hit) if p.get("absent") else hit


def _line(p: Dict[str, Any], actual: str, ok: bool) -> None:
    print(f"  {p['param']:<28s} = {actual!r:<38s} "
          f"[{'OK' if ok else 'MISMATCH(期望=' + str(p['expected']) + ')'}]",
          flush=True)


def read_params(serial: str, params: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """只读：回读每项节点并比较（逐项打印，全部打印，不静默）。"""
    results: List[Dict[str, Any]] = []
    for p in params:
        actual = device_nodes.read_node(serial, p["path"])
        ok = _match_param(actual, p)
        _line(p, actual, ok)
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
