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
from typing import Dict, List, Optional, Sequence

from exp_framework.utils.exp_lock import (exp_lock_cancel, exp_lock_iter_runs,
                                          exp_lock_move, exp_lock_start_now)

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


def _not_found(exp_id: str) -> str:
    """找不到 ≠ 不存在：终态项超过每设备 20 个后会被调度器滚动归档出 cursor。
    只有这时才说“已归档”；历史读不出来（文件坏）就如实说读不出，不能默默当成“没有”。"""
    from exp_framework.utils.exp_lock import CursorFormatError, read_history
    try:
        if any(item.get("exp_id") == exp_id for item in read_history().get("archived", [])):
            return "error:already-finished-and-archived(终态项不能再操作；`expf list --archived` 查看)"
    except CursorFormatError as exc:
        return f"error:not-found(且归档历史读取失败: {exc})"
    return "error:not-found"


def move(exp_id: str, *, position: str = "head", anchor: Optional[str] = None,
         index: Optional[int] = None) -> str:
    """调整 queued 项的队列位置（纯状态改动，不涉及任何进程）。

    position/head/tail/before/after/index 语义见 exp_lock_move。
    """
    rows = find_runs(exp_id)
    if not rows:
        return _not_found(exp_id)
    row = rows[0]
    if row.get("state") != "queued":
        return f"error:only-queued-can-move(state={row.get('state')})"
    return exp_lock_move(row["platform"], row["device"], exp_id,
                         position=position, anchor=anchor, index=index)


def cancel(exp_id: str) -> str:
    """按 exp_id 停止一个项（queued 撤销 / running 发信号）。"""
    rows = find_runs(exp_id)
    if not rows:
        return _not_found(exp_id)
    return stop_item(rows[0])


def start_now(exp_id: str) -> str:
    """取消延时项的等待：'started' / 'not-delayed' / 'error:<原因>'。"""
    rows = find_runs(exp_id)
    if not rows:
        return _not_found(exp_id)
    r = rows[0]
    res = exp_lock_start_now(r["platform"], r["device"], exp_id)
    if res == "ok:started":
        return "started"
    if res == "ok:not-delayed":
        return "not-delayed"
    return f"error:{res}"


def clear(platform: Optional[str] = None,
          device: Optional[str] = None,
          skip_stopping: Sequence[str] = ()) -> List[Dict]:
    """全杀光：范围内所有 queued 撤销 + running 发停止信号。

    先撤 queued 再停 running：否则 running 一收尾，调度器下一拍就会把
    下一个 queued 拉起来。返回 [{exp_id, platform, device, state, action}]。

    skip_stopping：已经发过停止信号、正在收尾的 exp_id。不再重发——runner 每收到一次信号就多起一个
    设备清理线程，在它收尾的同时再来一遍没有好处（前台 Ctrl-C 阶梯的第三下就是这个场景）。
    """
    rows = exp_lock_iter_runs(platform=platform, device=device,
                              states=("queued", "running"))
    rows.sort(key=lambda r: 0 if r.get("state") == "queued" else 1)
    skip = set(skip_stopping)
    out = []
    for r in rows:
        action = ("skip:already-stopping" if r["exp_id"] in skip and r.get("state") == "running"
                  else stop_item(r))
        out.append({"exp_id": r["exp_id"], "platform": r["platform"],
                    "device": r["device"], "state": r["state"],
                    "action": action})
    return out
