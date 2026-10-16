"""RunMonitor：合并"存活心跳 + 进展看门狗"的运行时监控（v2）。

- 一个 daemon 线程，一个 tick 循环：
  ① 存活租约：无条件续 exp_lock heartbeat（进程活着 ≠ 活干得动）；
  ② 进展租约：调 backend.progress() -> (counter:int, detail:str)，
     计数器推进则刷 progress_ts/detail；停滞超 timeout_s → 升级。
- 升级阶梯（文件重定向修复后 STOP 文件可达，但管道阻塞等场景不可达：
  必须能精确 kill 设备端 runner）：
    session.set_outcome("progress_timeout") → backend.stop_device()
     → grace → backend.force_kill_device() → 置 stop_event（runner 收尾）
- 策略默认值：poll 5s；grace 5s；timeout 派生（后端 config 可覆盖）。
  派生公式 = max(600, max_cycles*(burst*(launch_cap+hold+gap)+cycle_sleep)*2)。
"""
from __future__ import annotations

import sys
import threading
import time
from typing import Any, Optional

from exp_framework.experiment.session import RunSession


def derive_progress_timeout(backend_cfg: Optional[dict],
                            fallback_s: float = 1500.0) -> float:
    """按负载规模派生停滞阈值（可被 heartbeat_timeout_s 显式覆盖）。

    backend_cfg = 后端自己的 backend.config（burst_size/max_cycles/...），
    不是 global_cfg。公式按最坏情形宽松取值（防轮间准备期误杀）。
    """
    if backend_cfg and backend_cfg.get("heartbeat_timeout_s"):
        return float(backend_cfg["heartbeat_timeout_s"])
    cfg = backend_cfg or {}
    burst = int(cfg.get("burst_size", 4) or 4)
    cycles = int(cfg.get("max_cycles", 15) or 15)
    hold = float(cfg.get("hold_ms", 15) or 15) / 1000.0
    gap = float(cfg.get("launch_gap_ms", 15) or 15) / 1000.0
    sleep = float(cfg.get("cycle_sleep_ms", 1000) or 1000) / 1000.0
    per_launch = hold + gap + 10.0  # am 10s timeout + 等待余量
    budget = cycles * (burst * per_launch + sleep) + 120.0
    # *3 余量：覆盖轮间 reboot/cool_down/prefrag 等非 workload 阶段
    return max(fallback_s, round(budget * 3, 1))


class RunMonitor:
    def __init__(self, session: RunSession, backend: Any,
                 stop_event: threading.Event,
                 timeout_s: Optional[float] = None,
                 poll_s: float = 5.0,
                 grace_s: float = 5.0,
                 progress_timeout_s_override: Optional[float] = None):
        self.session = session
        self.backend = backend
        self.stop_event = stop_event
        self.timeout_s = timeout_s or derive_progress_timeout(
            getattr(backend, "backend_config", None) or {})
        self.poll_s = poll_s
        self.grace_s = grace_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_counter: Optional[int] = None
        self._last_detail = ""
        self._last_progress_ts: Optional[float] = None
        self._stall_since: Optional[float] = None
        self.escalated = False
        self._in_workload = False  # 只有 workload 阶段判停滞（轮间只续心跳）

    # ---------------- 阶段门（runner 每轮调用） ----------------

    def begin_workload(self) -> None:
        """backend.run() 开始：进入停滞监控窗口，重置停滞基线。"""
        self._in_workload = True
        self._last_counter = None
        self._stall_since = None

    def end_workload(self) -> None:
        """backend.run() 结束：退出停滞监控（轮间准备/收尾不算停滞）。"""
        self._in_workload = False
        self._stall_since = None

    # ---------------- 生命周期 ----------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop,
                                        name=f"runmon_{self.session.exp_id}",
                                        daemon=True)
        self._thread.start()

    def stop(self, join_s: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=join_s)
            self._thread = None

    # ---------------- 进展探针 ----------------

    def _probe(self):
        """返回 (counter, detail)；后端无 progress() 则返回 None。"""
        fn = getattr(self.backend, "progress", None)
        if fn is None:
            return None
        try:
            r = fn()
            if r is None:
                return None      # 后端没有进展上报（如打包后端）：只保活，不判停滞
            return int(r[0]), str(r[1])
        except Exception as exc:
            # 探针抛错 = 监控链路的故障，要可见；且本轮不算“进展推进”
            print(f"[runmon:{self.session.exp_id}] progress() failed: {exc}",
                  file=sys.stderr)
            return ("_error", "")

    def _log_err(self, what: str, exc: BaseException) -> None:
        print(f"[runmon:{self.session.exp_id}] {what} failed: {exc}",
              file=sys.stderr)

    # ---------------- tick ----------------

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_s):
            if self.stop_event.is_set():
                return
            self._check_tick()

    def _check_tick(self) -> None:
        """单拍：存活心跳（无条件）+ workload 内停滞判定（可单测）。"""
        try:
            self.session.heartbeat()
        except Exception as exc:
            self._log_err("heartbeat", exc)
        if not self._in_workload:
            return  # 轮间（reboot/cool_down/prefrag/收尾）不判停滞
        probe = self._probe()
        if probe is None:
            return  # 后端无进展上报：只保活
        if probe[0] == "_error":
            return  # 探针故障：不影响心跳，本轮不判进展
        counter, detail = probe
        now = time.monotonic()
        if self._last_counter is None or counter > self._last_counter:
            self._last_counter = counter
            self._last_detail = detail
            self._last_progress_ts = now
            self._stall_since = None
            try:
                self.session.progress(detail)
            except Exception as exc:
                self._log_err("progress", exc)
            return
        if self._stall_since is None:
            self._stall_since = now
        if now - self._stall_since >= self.timeout_s:
            self._escalate(detail)

    def _escalate(self, last_detail: str) -> None:
        if self.escalated:
            return
        self.escalated = True
        progress_last = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "detail": last_detail or self._last_detail,
        }
        artifacts: list = []
        ev = getattr(self.backend, "evidence", None)
        if ev is not None:
            try:
                artifacts = list(ev("progress_timeout") or [])
            except Exception as exc:
                self._log_err("evidence()", exc)
                artifacts = []
        self.session.set_outcome(
            "progress_timeout",
            detail=(f"no progress for {self.timeout_s:.0f}s"),
            duration_s=self.timeout_s,
            progress_last=progress_last,
            artifacts=artifacts)
        # 升级阶梯（一步完成）：touch STOP → grace（脚本若在边界正常退出则
        # 免强杀）→ 读设备 pid kill -9。grace 余量见 self.grace_s。
        try:
            print(f"[{self.session.device}] progress stall: "
                  f"force_kill_device(grace={self.grace_s:.0f}s)")
            self.backend.force_kill_device(grace_s=self.grace_s)
        except Exception as exc:
            self._log_err("force_kill_device", exc)
        self.stop_event.set()  # runner 看到停，走干净收尾