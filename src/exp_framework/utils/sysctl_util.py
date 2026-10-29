"""sysctl / sysfs / procfs 节点：设置 + 回读自检（launch 脚本 REQS 数组逻辑搬运）。

verify(config) 输入 config 约定：
  config["sysctl_nodes"] = [{"param", "path", "expected"}]
  config["exp_ctx"] = {"serial"}
比对规则：先等值；期望值以 "[" 开头时前缀匹配（Android sysfs 激活项标记格式）。
每项返回 {"param", "expected", "actual", "ok"} 并当场打印一行（对齐 launch 输出）。
"""
from __future__ import annotations

from typing import Any, Dict, List

from exp_framework.utils import device_nodes


def _match(actual: str, expected: str) -> bool:
    if actual == expected:
        return True
    # 方括号期望值（如 [always]）表示"激活标记"，显示格式不保证在首位
    # （anon_enabled_show 只有 [always] 在首位，[inherit]/[madvise]/[never]
    #  都在中间或末尾）——用包含匹配，括号标记在字符串里唯一。
    if expected.startswith("[") and expected in actual:
        return True
    return False


def _write_value(expected: str) -> str:
    """写入值剥掉方括号显示标记：内核按无括号值解析（[never] -> never）。"""
    if expected.startswith("[") and expected.endswith("]"):
        return expected[1:-1]
    return expected


def verify(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    ctx = config.get("exp_ctx", {})
    serial = ctx.get("serial")
    nodes = config.get("sysctl_nodes", [])
    results: List[Dict[str, Any]] = []
    for n in nodes:
        path, expected = n["path"], n["expected"]
        resolved = device_nodes.resolve_path(serial, path)
        device_nodes.set_node(serial, resolved, _write_value(expected))
        actual = device_nodes.read_node(serial, resolved)
        if resolved != path:
            print(f"  {n['param']:<28s} path {path} -> {resolved}", flush=True)
        ok = _match(actual, expected)
        # flush=True：runner 可能被信号/kill 中止，未 flush 的 print 会随
        # stdout 块缓冲丢失，导致"节点校验看似没跑"（实测教训）。
        print(f"  {n['param']:<28s} = {actual!r:<38s} "
              f"[{'OK' if ok else 'MISMATCH(期望=' + expected + ')'}]",
              flush=True)
        results.append({"param": n["param"], "expected": expected,
                        "actual": actual, "ok": ok})
    return results


def check(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """**只读**：回读每个节点并与期望比较（永不写设备）。逐项打印，成功项也打印。

    输入约定同 verify。每项返回 {"param","expected","actual","ok"}。
    """
    serial = config.get("exp_ctx", {}).get("serial")
    results: List[Dict[str, Any]] = []
    for n in config.get("sysctl_nodes", []):
        resolved = device_nodes.resolve_path(serial, n["path"])
        actual = device_nodes.read_node(serial, resolved)
        ok = _match(actual, n["expected"])
        print(f"  {n['param']:<28s} = {actual!r:<38s} "
              f"[{'OK' if ok else 'DIFF(期望=' + n['expected'] + ')'}]", flush=True)
        results.append({"param": n["param"], "expected": n["expected"],
                        "actual": actual, "ok": ok})
    return results


def apply(config: Dict[str, Any], platform=None) -> List[Dict[str, Any]]:
    """写节点 + 回读（= verify），然后交给平台做收尾（`platform.after_nodes_applied(nodes)`，如安卓确保 zram swap 启用）。

    runner 的每轮 sysctl 自检与 `expf apply` 共用这一个入口，行为完全一致。核心不认识具体系统：
    zram 的设备路径、swapon 方式由平台决定。
    """
    # 有些节点需要独占：例如 zram disksize 在 swap 已启用时写不进去。
    # 平台可在 verify 之前先拆掉现有配置（before_nodes_applied），
    # 再让通用 verify 写入并回读。
    if platform is not None and hasattr(platform, "before_nodes_applied"):
        platform.before_nodes_applied(config.get("sysctl_nodes", []))
    results = verify(config)
    if platform is not None:
        platform.after_nodes_applied(config.get("sysctl_nodes", []))
    return results
