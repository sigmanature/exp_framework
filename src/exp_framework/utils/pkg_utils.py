"""后端目标包的安装校验（`expf check` 用）。"""
from __future__ import annotations

from typing import Any, Dict, List


def verify(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """`pm list packages` 与后端要启动的包比对（只读）。

    config 约定：config["config"]["backend"]["config"]["packages"]（后端 packages 列表，
    memstress 等都用这个键），config["exp_ctx"]["serial"]。后端没有 packages 则返回 []。
    此前读的是已不存在的旧路径 config.memstress.packages，永远得到空列表、什么都不检查。
    """
    from exp_framework import transport
    serial = (config.get("exp_ctx") or {}).get("serial")
    backend_cfg = (((config.get("config") or {}).get("backend") or {}).get("config")) or {}
    pkgs = backend_cfg.get("packages")
    if not isinstance(pkgs, list) or not pkgs:
        return []
    try:
        out = transport.shell(serial, "pm list packages", timeout_s=30, check=True)
    except Exception as exc:
        print(f"  {'packages':<28s} = 无法执行 pm list packages [READ_FAILED: {exc}]", flush=True)
        return [{"param": "packages", "expected": f"{len(pkgs)} 个包已安装",
                 "actual": f"读取失败: {exc}", "ok": False}]
    installed = {ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.startswith("package:")}
    if not installed:
        print(f"  {'packages':<28s} = pm list packages 没有返回任何包 [READ_FAILED]", flush=True)
        return [{"param": "packages", "expected": f"{len(pkgs)} 个包已安装",
                 "actual": "pm list packages 输出为空", "ok": False}]
    missing = [p for p in pkgs if p not in installed]
    shown = missing[:5]
    print(f"  {'packages':<28s} = {len(pkgs) - len(missing)}/{len(pkgs)} 已装 "
          f"[{'OK' if not missing else 'MISMATCH(缺 ' + str(shown) + ('…' if len(missing) > 5 else '') + ')'}]",
          flush=True)
    return [{"param": "packages", "expected": f"{len(pkgs)} 个包已安装",
             "actual": f"缺 {len(missing)} 个", "ok": not missing}]
