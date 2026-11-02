"""设备端采样目标解析：把 name / pid / pidfile 解析成存活 PID。

统一按 wait 处理：

  wait_s=0   用一次 adb 查一次
  wait_s>0   在设备端每 poll_s 秒查一次，host 只发一次阻塞 adb

lookup 和 /proc 存活检查合在同一条 shell 里，每次 probe 只花一个 adb RTT。

strict=True 时解析失败抛 RuntimeError（中止实验）；strict=False 时打印诊断、
返回 pid=None，由调用方跳过。
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import List, Optional, Sequence, Union

from exp_framework import transport

POLL_S = 0.05


@dataclass(frozen=True)
class TargetSpec:
    kind: str                      # "name" | "pid" | "pidfile"
    value: Union[str, int]
    wait_s: int = 0                # 0 = 只查一次；>0 = 最多等 wait_s
    poll_s: float = POLL_S         # 轮询周期；实际周期 = max(poll_s, adb RTT)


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


_ALIVE = ('[ -n "$P" ] && [ -d /proc/$P ] && '
          '[ "$(cut -d" " -f3 /proc/$P/stat 2>/dev/null)" != Z ] && echo "$P"')


def _lookup_expr(spec: TargetSpec) -> Optional[str]:
    """返回一段设置 $P 的 shell；pid 非法时返回 None。"""
    if spec.kind == "pid":
        try:
            pid = int(spec.value)
        except (TypeError, ValueError):
            return None
        return f"P={pid}"
    if spec.kind == "name":
        return (f"P=$(pgrep -x {shlex.quote(str(spec.value))} "
                f"2>/dev/null | head -1)")
    if spec.kind == "pidfile":
        return f"P=$(cat {shlex.quote(str(spec.value))} 2>/dev/null)"
    raise ValueError(f"unknown target kind {spec.kind!r}")


def _probe(serial: str, spec: TargetSpec) -> Optional[int]:
    """一次 adb 完成 lookup + /proc 存活（排除 zombie）检查。"""
    expr = _lookup_expr(spec)
    if expr is None:
        return None
    return _first_pid(_sh(serial, f"{expr}; {_ALIVE}"))


def _wait_device(serial: str, spec: TargetSpec, wait_s: float,
                 poll_s: float) -> Optional[int]:
    """在设备端轮询，host 只发一次阻塞 adb；检测精度由 poll_s 决定。"""
    expr = _lookup_expr(spec)
    if expr is None:
        return None
    poll_s = max(0.01, float(poll_s))       # 再小没有意义，只会打满设备 CPU
    us = max(10_000, int(poll_s * 1_000_000))
    loops = max(1, int(wait_s * 1_000_000 / us) + 1)
    cmd = (f"i=0; while [ $i -lt {loops} ]; do {expr}; "
           f"{_ALIVE} && exit 0; "
           f"usleep {us} 2>/dev/null || sleep 0.05; "
           f"i=$((i+1)); done; exit 1")
    return _first_pid(_sh(serial, cmd, timeout_s=int(wait_s) + 10))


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
        wait_s = max(0.0, float(spec.wait_s or 0))
        if wait_s <= 0:
            pid = _probe(serial, spec)
        else:
            pid = _wait_device(serial, spec, wait_s, spec.poll_s)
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
                  wait_s: int = 0, poll_s: float = POLL_S) -> List[ResolvedTarget]:
    return resolve_targets(
        serial, [TargetSpec("name", n, wait_s=wait_s, poll_s=poll_s)
                 for n in names],
        strict=strict)
