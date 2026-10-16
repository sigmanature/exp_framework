"""tasktime 采样器：设备端进程 CPU 时间统计（tasktime 二进制）。

config: sample_config.tasktime = {procs: [进程名], interval_s, strict, enabled}
产物: tasktime_report.txt（实验窗口内首末样本差分）
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework import transport

_TASKTIME_DEV = "/data/local/tmp/tasktime"
_TASKTIME_OUT = "/data/local/tmp/tasktime_out.txt"


@dataclass
class TasktimeTarget:
    """要采样的进程；pid 为 None 表示设备上不存在（跳过）。"""
    name: str
    pid: Optional[int] = None


def _tasktime_adb(serial: str, cmd: str, timeout_s: int = 30,
                  retries: int = 3) -> str:
    last = ""
    for attempt in range(max(1, retries)):
        cp = transport.run(serial, cmd, timeout_s=timeout_s)
        last = (cp.stdout or "") + (cp.stderr or "")
        if cp.returncode == 0 and last.strip():
            return last
        time.sleep(1 + attempt)
    return last


def _tasktime_adb_root(serial: str, cmd: str, timeout_s: int = 30,
                       retries: int = 3) -> str:
    """tasktime 用权限命令（root/su 自动）。"""
    last = ""
    for attempt in range(max(1, retries)):
        try:
            out = transport.shell_root(serial, cmd, timeout_s=timeout_s,
                                           check=False)
        except Exception as e:
            last = str(e)
            time.sleep(1 + attempt)
            continue
        if out.strip():
            return out
        last = out
        time.sleep(1 + attempt)
    return last


def _push_tasktime(serial: str):
    local = os.environ.get("TASKTIME_BIN", "/home/user/下载/tasktime")
    if not os.path.exists(local):
        print(f"[tasktime] local binary not found: {local}", file=sys.stderr)
        return
    transport.push(serial, local, _TASKTIME_DEV, timeout_s=60)
    _tasktime_adb(serial, f"chmod 755 {_TASKTIME_DEV}")


def resolve_tasktime_targets(serial: str, proc_names: Sequence[str],
                             strict: bool = True,
                             retries: int = 3) -> List[TasktimeTarget]:
    """把进程名解析成 PID（pgrep -x）。

    strict=True：解析失败抛 RuntimeError 中止实验；strict=False 优雅跳过。
    """
    targets: List[TasktimeTarget] = []
    for name in proc_names:
        raw = _tasktime_adb_root(serial, f"pgrep -x {name} | head -1",
                                 retries=retries)
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if lines and lines[0].isdigit():
            targets.append(TasktimeTarget(name=name, pid=int(lines[0])))
        else:
            diag: Dict[str, str] = {}
            for label, cmd in (
                ("plain", f"pgrep -x {name}"),
                ("shc", f'sh -c "pgrep -x {name} | head -1"'),
                ("pidof", f"pidof {name}"),
            ):
                diag[label] = f"cmd={cmd!r} -> out={_tasktime_adb_root(serial, cmd, retries=1)!r}"
            if strict:
                raise RuntimeError(
                    f"tasktime target '{name}' not resolvable on device "
                    f"(raw={raw!r}; diag={diag}); aborting")
            print(f"[tasktime] resolve {name} failed: raw={raw!r} diag={diag}",
                  file=sys.stderr)
            targets.append(TasktimeTarget(name=name, pid=None))
    return targets


def _start_tasktime(serial: str, pids: str):
    cmd = (f"rm -f {_TASKTIME_OUT}; "
           f"({_TASKTIME_DEV} -p {pids} 2 0 > {_TASKTIME_OUT} 2>&1 &)")
    _tasktime_adb_root(serial, cmd)


def _finish_tasktime(serial: str,
                     targets: Sequence[TasktimeTarget] = ()) -> str:
    _tasktime_adb_root(serial, f"pkill -f {_TASKTIME_DEV}", timeout_s=15)
    time.sleep(1)
    out = _tasktime_adb_root(serial, f"cat {_TASKTIME_OUT} 2>/dev/null",
                             timeout_s=30)
    if not out.strip():
        return ""
    blocks = [b for b in out.split("\n\n") if b.strip()]
    if len(blocks) < 2:
        return f"tasktime: insufficient samples ({len(blocks)} block(s))\n{out[:2000]}"
    name_by_pid = {t.pid: t.name for t in targets if t.pid is not None}
    lines = []
    pid_first: Dict[str, str] = {}
    pid_last: Dict[str, str] = {}
    rec_first: Dict[str, List[str]] = {}
    rec_last: Dict[str, List[str]] = {}
    for block in blocks:
        for ln in block.splitlines():
            parts = ln.split()
            if not parts:
                continue
            if parts[0].isdigit() and len(parts) >= 2:
                pid_first.setdefault(parts[0], parts[1])
                pid_last[parts[0]] = parts[1]
            elif parts[0] in ("direct", "memcg", "node") and len(parts) >= 5:
                vals = parts[1:5]
                rec_first.setdefault(parts[0], vals)
                rec_last[parts[0]] = vals

    lines.append("tasktime deltas (experiment window, first vs last sample)")
    lines.append("PID   running_ms_delta   name")
    for pid in sorted(set(pid_first) | set(pid_last), key=int):
        fv = float(pid_first.get(pid, "0.0"))
        lv = float(pid_last.get(pid, "0.0"))
        name = name_by_pid.get(int(pid), "?")
        lines.append(f"{pid}   {lv - fv:.3f}   {name}")
    lines.append("")
    lines.append("reclaim (system-wide) delta: count  total_ms  avg_us  max_us")
    for kind in ("direct", "memcg", "node"):
        fr = rec_first.get(kind)
        lr = rec_last.get(kind)
        if fr and lr:
            try:
                d = [float(lr[i]) - float(fr[i]) for i in range(4)]
                lines.append(f"{kind:8s} {int(d[0]):>6} {d[1]:>10.3f} "
                             f"{d[2]:>10.3f} {d[3]:>10.3f}")
            except (ValueError, IndexError):
                lines.append(f"{kind}: parse error")
    return "\n".join(lines)


@register_sampler
class TasktimeSampler(Sampler):
    name = config_key = "tasktime"
    requires_os = ("android",)          # 推送的是 Android 上的预编译二进制
    outputs = {"tasktime_report.txt": "result"}
    order = 10

    def __init__(self, sess):
        super().__init__(sess)
        self.targets: List[TasktimeTarget] = []

    def _procs(self) -> List[str]:
        return [p.strip() for p in (self.cfg.get("procs") or []) if p]

    def applies(self) -> bool:
        if not self.selected():
            return False
        if not self._procs():
            print(f"[{self.sess.serial}] tasktime: 已启用但 procs 为空，没有采样目标，跳过",
                  file=sys.stderr)
            return False
        return True

    def start(self) -> None:
        serial = self.sess.serial
        # 预校验（设备准备之后、采样启动前，快速失败）
        targets = resolve_tasktime_targets(
            serial, self._procs(), strict=bool(self.cfg.get("strict", True)))
        print(f"[{serial}] tasktime targets: "
              + ", ".join(f"{t.name}={t.pid}" for t in targets),
              file=sys.stderr)
        present = [t for t in targets if t.pid is not None]
        absent = [t.name for t in targets if t.pid is None]
        if absent:
            print(f"[{serial}] tasktime: absent (skipped): {', '.join(absent)}",
                  file=sys.stderr)
        if present:
            _push_tasktime(serial)
            _start_tasktime(serial, ",".join(str(t.pid) for t in present))
            print(f"[{serial}] tasktime started: "
                  f"{', '.join(f'{t.name}({t.pid})' for t in present)}",
                  file=sys.stderr)
        else:
            print(f"[{serial}] tasktime: no traceable targets, sampler disabled",
                  file=sys.stderr)
        self.targets = targets

    def stop(self) -> None:
        if not self.targets:
            return
        report = _finish_tasktime(self.sess.serial, self.targets)
        if report:
            path = self.sess.out_dir / "tasktime_report.txt"
            path.write_text(report + "\n", encoding="utf-8")
            print(f"[{self.sess.serial}] tasktime deltas saved to {path}",
                  file=sys.stderr)

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        transport.shell_root(serial, "pkill -x tasktime 2>/dev/null; true",
                                 timeout_s=5, check=False)

    @classmethod
    def residuals(cls, serial: str) -> List[str]:
        cnt = transport.shell_root(
            serial, "ps -A | grep '[t]asktime' | wc -l", timeout_s=5,
            check=False).strip()
        if cnt.isdigit() and int(cnt) > 0:
            return [f"tasktime 残留 ({cnt})"]
        return []
