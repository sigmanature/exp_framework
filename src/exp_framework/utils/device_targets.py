"""设备端采样目标解析：把 name / pid / pidfile 解析成存活 PID。

只承诺两种语义（与采样器文档一致）：

  resolve-once   wait_s=0，启动时解析一次
  wait-appear    wait_s>0，轮询到目标第一次出现，最多等 wait_s

**本模块不做 follow-restart**：目标退出后不会重新解析。需要跟随的采样器
可以自己轮询并重新 attach，框架不禁止；当前没有采样器实现 follow。

strict=True 时解析失败抛 RuntimeError（中止实验）；strict=False 时打印诊断、
返回 pid=None，由调用方跳过。
"""
from __future__ import annotations

import shlex
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence, Union

from exp_framework import transport

POLL_S = 0.2


@dataclass(frozen=True)
class TargetSpec:
    kind: str                      # "name" | "pid" | "pidfile"
    value: Union[str, int]
    wait_s: int = 0                # 0 = resolve-once；>0 = wait-appear


@dataclass(frozen=True)
class ResolvedTarget:
    name: str
    pid: Optional[int]
    spec: TargetSpec


def _sh(serial: str, cmd: str, timeout_s: int = 30) -> str:
    return str(transport.shell_root(serial, cmd, timeout_s=timeout_s,
                                    check=False) or "")


def _first_pid(text: str) -> Optional[int]:
    for line in text.splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def _alive(serial: str, pid: int) -> bool:
    out = _sh(serial, f"test -d /proc/{pid} && echo 1 || echo 0")
    return out.strip().endswith("1")


def _lookup(serial: str, spec: TargetSpec) -> Optional[int]:
    if spec.kind == "pid":
        try:
            return int(spec.value)
        except (TypeError, ValueError):
            return None
    if spec.kind == "name":
        return _first_pid(_sh(serial, f"pgrep -x {shlex.quote(str(spec.value))} | head -1"))
    if spec.kind == "pidfile":
        return _first_pid(_sh(serial, f"cat {shlex.quote(str(spec.value))} 2>/dev/null"))
    raise ValueError(f"unknown target kind {spec.kind!r}")


def _diagnostics(serial: str, spec: TargetSpec) -> str:
    if spec.kind == "name":
        name = shlex.quote(str(spec.value))
        return (f"pgrep={_sh(serial, f'pgrep -x {name}')!r} "
                f"pidof={_sh(serial, f'pidof {name}')!r}")
    if spec.kind == "pidfile":
        path = shlex.quote(str(spec.value))
        return f"pidfile content={_sh(serial, f'cat {path} 2>/dev/null')!r}"
    return f"pid={spec.value!r} not alive"


def resolve_targets(serial: str, specs: Sequence[TargetSpec],
                    strict: bool = False) -> List[ResolvedTarget]:
    resolved: List[ResolvedTarget] = []
    for spec in specs:
        deadline = time.monotonic() + max(0, int(spec.wait_s or 0))
        pid: Optional[int] = None
        while True:
            candidate = _lookup(serial, spec)
            if candidate is not None and _alive(serial, candidate):
                pid = candidate
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(POLL_S)
        name = str(spec.value) if spec.kind != "pid" else f"pid:{spec.value}"
        if pid is None:
            diag = _diagnostics(serial, spec)
            if strict:
                raise RuntimeError(
                    f"target '{spec.value}' not resolvable on device "
                    f"({diag}); aborting")
            print(f"[targets] resolve {spec.value} failed: {diag}")
        resolved.append(ResolvedTarget(name=name, pid=pid, spec=spec))
    return resolved


def resolve_names(serial: str, names: Sequence[str], strict: bool = False,
                  wait_s: int = 0) -> List[ResolvedTarget]:
    return resolve_targets(
        serial, [TargetSpec("name", n, wait_s=wait_s) for n in names],
        strict=strict)
