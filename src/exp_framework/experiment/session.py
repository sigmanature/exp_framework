"""RunSession：一次实验运行的会话对象（session 作用域的状态容器）。

定位（v2 架构）：
- 替代 runner.py 里"进程级全局 _STOP_REASON"：停止原因/结局（outcome）
  挂在本对象上，谁停止就往哪个 session 写，收尾读自己 session 的字段
  ——多个 run 共存（调度器/并发测试）时互不串号。
- 持有锁标识（platform/device/exp_id）、运行目录、规格引用；提供
  set_outcome()/release() 两个收尾口，其余状态读写全部走 exp_lock API。

outcome 结构（L3 病历，release 时落 cursor 项 + run_dir/state/outcome.json）：
  {
    "reason_code": "ok|user_stop|launch_gate|progress_timeout|device_lost|..."
    "reason_detail": "一行可行动摘要（模板合成，见 compose_reason_detail）",
    "duration_s": 停滞/恢复时长（progress_timeout 用）,
    "progress_last": {"ts": "...", "detail": "cycle=5/15"},
    "run_dir": "绝对路径",
    "key_artifacts": ["relative/path/..."]
  }
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from exp_framework.utils.exp_lock import (exp_lock_claim_head_stamped,
                                          exp_lock_release,
                                          exp_lock_heartbeat,
                                          exp_lock_progress)

REASON_CODES = ("ok", "user_stop", "launch_gate", "progress_timeout",
                "device_lost", "crash", "signal", "cleanup_failed",
                "sched_failed")


class RunSession:
    def __init__(self, platform: str, device: str, exp_id: str,
                 run_dir: Path, out_base: Optional[Path] = None,
                 spec: Optional[Dict[str, Any]] = None):
        self.platform = platform
        self.device = device
        self.exp_id = exp_id
        self.run_dir = Path(run_dir)
        self.out_base = out_base
        self.spec = spec or {}
        # session 作用域结局（取代进程全局 _STOP_REASON）
        self.outcome: Optional[Dict[str, Any]] = None
        self._start_ts = time.time()

    # ---------------- claim / release ----------------

    @classmethod
    def claim_head_stamped(cls, platform: str, device: str,
                           stamp: int) -> "RunSession":
        """按印记认领对端队首项（调度器 spawn 的路径）。

        印记 = 调度器 spawn 出的 runner 子进程 pid（即本进程 pid）。
        认领成功后从项里读 exp_id/config_path/out_base/run_dir——调度器
        不传这些，完全解耦 exp_id。失败抛 RuntimeError。"""
        status, item = exp_lock_claim_head_stamped(platform, device,
                                                   stamp=stamp)
        if status != "running":
            raise RuntimeError(
                f"claim_head_stamped failed: {status} (stamp={stamp})")
        run_dir = Path(item.get("run_dir") or "")
        out_base = Path(item.get("out_base") or "")
        return cls(platform, device, item["exp_id"], run_dir,
                   out_base=out_base,
                   spec={**item, "config_path": item.get("config_path"),
                         "input_cfg_path": item.get("config_path")})

    # ---------------- 心跳 / 进展 ----------------

    def heartbeat(self) -> str:
        return exp_lock_heartbeat(self.platform, self.device, self.exp_id)

    def progress(self, detail: str = "") -> str:
        return exp_lock_progress(self.platform, self.device, self.exp_id,
                                 detail)

    # ---------------- outcome ----------------

    def set_outcome(self, code: str, detail: str = "",
                    duration_s: Optional[float] = None,
                    progress_last: Optional[Dict[str, Any]] = None,
                    artifacts: Optional[List[str]] = None,
                    run_dir: Optional[Path] = None) -> None:
        """登记结局（可在收尾前多次调用，最后一次生效）。"""
        if code not in REASON_CODES:
            code = "cleanup_failed"
        self.outcome = {
            "reason_code": code,
            "reason_detail": self.compose_reason_detail(
                code, detail, duration_s, progress_last, artifacts),
            "duration_s": duration_s,
            "progress_last": progress_last or {},
            "run_dir": str(run_dir or self.run_dir),
            "key_artifacts": artifacts or [],
        }

    @staticmethod
    def compose_reason_detail(code: str, detail: str,
                              duration_s: Optional[float],
                              progress_last: Optional[Dict[str, Any]],
                              artifacts: Optional[List[str]]) -> str:
        """摘要模板（用户确认格式）：{code}: stalled {d}s at {detail}; see {p}"""
        parts = []
        if progress_last and progress_last.get("detail"):
            parts.append(f"at {progress_last['detail']}")
        elif detail:
            parts.append(f"at {detail}")
        if duration_s is not None:
            parts.append(f"stalled {duration_s:.0f}s")
        if artifacts:
            parts.append(f"see {artifacts[0]}")
        base = code if code != "ok" else "ok"
        return f"{base}: " + "; ".join(parts) if parts else base

    def make_stop_reason(self) -> Dict[str, Any]:
        """兼容旧 stop_reason 形状（manifest/审计仍读 triggered_by/detail/ts）。"""
        o = self.outcome or {}
        return {
            "triggered_by": o.get("reason_code", "unknown"),
            "detail": o.get("reason_detail", ""),
            "ts": int(time.time()),
            "outcome": o,
        }

    def release(self, state: str) -> str:
        """终态释放：outcome 一并写入 cursor 项。"""
        return exp_lock_release(self.platform, self.device, self.exp_id,
                                state, outcome=self.outcome or None)