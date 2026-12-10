"""trace 采样器：设备端 ftrace probe（reader 进程 + 事件配置）。

config: sample_config.trace = {captures: [{name, buffer_kb, events, filters, stacktrace}],
                               strict, enabled}
产物: 各 capture 的 trace 文件（由 trace_utils.stop_trace_probe 拉回）
"""
from __future__ import annotations

import sys
from typing import List

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework import transport
from exp_framework.utils import trace_utils
from exp_framework.utils.errors import safe_call
from exp_framework.utils.trace_utils import (deploy_trace_probe,
                                             start_trace_probe,
                                             stop_trace_probe, validate_events)

def _trace_stop_cmd(serial: str) -> str:
    return (
        f"touch {trace_utils.probe_dir(serial)}/stop 2>/dev/null; "
        "echo 0 > /sys/kernel/tracing/tracing_on 2>/dev/null; "
        "echo 0 > /sys/kernel/tracing/options/stacktrace 2>/dev/null; "
        "for f in /sys/kernel/tracing/instances/*/options/stacktrace; do "
        "[ -e \"$f\" ] && echo 0 > \"$f\" 2>/dev/null; done; true")


def _probe_residual(serial: str) -> List[str]:
    out = transport.shell_root(
        serial, "ps -A | grep 'probe\\.sh' | grep -v grep",
        timeout_s=5, check=False)
    if (out or "").strip():
        return [f"trace probe 残留: {out.strip()[:80]}"]
    return []


def _stacktrace_residual(serial: str) -> List[str]:
    out = transport.shell_root(
        serial,
        "for f in /sys/kernel/tracing/options/stacktrace "
        "/sys/kernel/tracing/instances/*/options/stacktrace; do "
        "[ -e \"$f\" ] && [ \"$(cat \"$f\" 2>/dev/null)\" != \"0\" ] "
        "&& echo \"$f\"; done",
        timeout_s=5, check=False)
    if (out or "").strip():
        return [f"stacktrace 残留: {(out or '').strip()[:80]}"]
    return []


@register_sampler
class TraceSampler(Sampler):
    description = "设备端 ftrace 抓取（按 captures 配置事件、过滤器、缓冲大小）"
    name = config_key = "trace"
    outputs = {"trace_*.txt": "sample"}
    order = 20

    def __init__(self, sess):
        super().__init__(sess)
        self.captures: List[dict] = []

    def _captures(self) -> List[dict]:
        return list(self.cfg.get("captures") or [])

    def applies(self) -> bool:
        if not self.selected():
            return False
        if not self._captures():
            print(f"[{self.sess.serial}] trace: 已启用但 captures 为空，没有采集目标，跳过",
                  file=sys.stderr)
            return False
        return True

    def start(self) -> None:
        serial = self.sess.serial
        self.captures = self._captures()
        deploy_trace_probe(serial, self.captures)
        start_trace_probe(serial, self.captures)
        print(f"[{serial}] trace probe started: "
              f"{', '.join((c.get('name') or 'main') for c in self.captures)}",
              file=sys.stderr)
        for cap in self.captures:
            missing = validate_events(serial, cap.get("events", []),
                                      strict=bool(self.cfg.get("strict", True)))
            if missing:
                print(f"[{serial}] trace probe: skipping missing events: "
                      f"{missing}", file=sys.stderr)

    def stop(self) -> None:
        stop_trace_probe(self.sess.serial, self.captures, self.sess.out_dir)
        print(f"[{self.sess.serial}] trace probe stopped; outputs under "
              f"{self.sess.out_dir}", file=sys.stderr)

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        transport.shell_root(serial, _trace_stop_cmd(serial), timeout_s=5,
                                 check=False)

    @classmethod
    def residuals(cls, serial: str) -> List[str]:
        problems: List[str] = []
        for label, check in (("trace probe", _probe_residual),
                             ("stacktrace", _stacktrace_residual)):
            problems.extend(safe_call(f"{label} residual check", check, serial,
                                      errors=problems) or [])
        return problems
