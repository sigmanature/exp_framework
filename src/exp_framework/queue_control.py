"""队列控制动作（有副作用）：撤销 / 停止 / 清空。

exp_lock 是纯状态层（不碰进程）；本模块在其上组合「改状态 + 给 runner
发信号」，供 CLI（expf cancel/clear）与 GUI 共用。语义见
docs/queue/state-machine.md、docs/cli.md。

- queued  → exp_lock_cancel → stopped(user_stop)。其余项相对顺序不变。
- running → 向 runner 发 SIGTERM；runner 的信号处理器做设备清理并自己
  release 为 stopped(signal)。本模块不直接改 running 项的状态——收尾
  （清理/残留检查/终态判定）只有 runner 能做对。
- 终态项 → 不动。
"""
from __future__ import annotations

import os
import signal
from pathlib import Path
from typing import Dict, List, Optional

from exp_framework.utils.exp_lock import (exp_lock_cancel, exp_lock_iter_runs,
                                          exp_lock_start_now)

RUNNER_MODULE = "exp_framework.experiment.runner"


def _is_our_runner(pid: int) -> bool:
    """pid 确实是 runner 进程（防 pid 复用误杀别的进程）。"""
    try:
        cmd = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    return RUNNER_MODULE.encode() in cmd


def stop_item(run: Dict) -> str:
    """对一个 run 行（exp_lock_iter_runs 的行，含 platform/device）执行停止。

    返回动作摘要：'cancelled' / 'signaled:<pid>' / 'skip:<原因>' / 'error:<原因>'。
    """
    state = run.get("state")
    platform, device, exp_id = run["platform"], run["device"], run["exp_id"]
    if state == "queued":
        r = exp_lock_cancel(platform, device, exp_id)
        return "cancelled" if r.startswith("ok") else f"error:{r}"
    if state == "running":
        pid = run.get("pid")
        if not pid or not _is_our_runner(pid):
            # runner 已死：由调度器自愈转 failed(device_lost)，这里不越权改状态
            return f"skip:runner-not-alive(pid={pid})"
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError as exc:
            return f"error:kill {pid}: {exc}"
        return f"signaled:{pid}"
    return f"skip:terminal({state})"


def find_runs(exp_id: str) -> List[Dict]:
    return [r for r in exp_lock_iter_runs() if r.get("exp_id") == exp_id]


def cancel(exp_id: str) -> str:
    """按 exp_id 停止一个项（queued 撤销 / running 发信号）。"""
    rows = find_runs(exp_id)
    if not rows:
        return "error:not-found"
    return stop_item(rows[0])


def start_now(exp_id: str) -> str:
    """取消延时项的等待：'started' / 'not-delayed' / 'error:<原因>'。"""
    rows = find_runs(exp_id)
    if not rows:
        return "error:not-found"
    r = rows[0]
    res = exp_lock_start_now(r["platform"], r["device"], exp_id)
    if res == "ok:started":
        return "started"
    if res == "ok:not-delayed":
        return "not-delayed"
    return f"error:{res}"


def clear(platform: Optional[str] = None,
          device: Optional[str] = None) -> List[Dict]:
    """全杀光：范围内所有 queued 撤销 + running 发停止信号。

    先撤 queued 再停 running：否则 running 一收尾，调度器下一拍就会把
    下一个 queued 拉起来。返回 [{exp_id, platform, device, state, action}]。
    """
    rows = exp_lock_iter_runs(platform=platform, device=device,
                              states=("queued", "running"))
    rows.sort(key=lambda r: 0 if r.get("state") == "queued" else 1)
    out = []
    for r in rows:
        out.append({"exp_id": r["exp_id"], "platform": r["platform"],
                    "device": r["device"], "state": r["state"],
                    "action": stop_item(r)})
    return out
