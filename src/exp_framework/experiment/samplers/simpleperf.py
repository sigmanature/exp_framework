"""simpleperf 采样器：设备端 simpleperf record（按 sample_config.simpleperf 声明）。

config: sample_config.simpleperf = {enabled, target, event, callgraph, duration_s, out, extra_args}
产物: <out>（默认 simpleperf.data）+ simpleperf.log
启动失败只记录、不中止实验（required = False）。
"""
from __future__ import annotations

import sys
from typing import List

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework import transport
from exp_framework.utils import simpleperf_utils

_SIMPLEPERF_STOP_CMD = (
    "P=$(cat /data/local/tmp/simpleperf.pid 2>/dev/null); "
    "[ -n \"$P\" ] && kill -INT $P 2>/dev/null; "
    "for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do "
    "[ -z \"$P\" ] && break; kill -0 $P 2>/dev/null || break; sleep 1; done; "
    "rm -f /data/local/tmp/simpleperf.pid /data/local/tmp/simpleperf.log "
    "/data/local/tmp/simpleperf_probe.sh; true")


@register_sampler
class SimpleperfSampler(Sampler):
    description = "设备端 simpleperf record（按 sample_config.simpleperf 声明的目标、事件、调用图录制）"
    name = config_key = "simpleperf"
    requires_os = ("android",)
    outputs = {"simpleperf.data": "sample", "simpleperf.log": "log"}
    required = False
    order = 30

    def start(self) -> None:
        cfg = dict(self.cfg)
        simpleperf_utils.start(self.sess.serial, cfg)
        print(f"[{self.sess.serial}] simpleperf started: "
              f"target={cfg.get('target')} -e {cfg.get('event')} "
              f"out={cfg.get('out', 'simpleperf.data')}", file=sys.stderr)

    def stop(self) -> None:
        local = simpleperf_utils.stop(self.sess.serial, dict(self.cfg),
                                      self.sess.out_dir)
        print(f"[{self.sess.serial}] simpleperf stopped; data at {local}",
              file=sys.stderr)

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        transport.shell_root(serial, _SIMPLEPERF_STOP_CMD, timeout_s=5,
                                 check=False)

    @classmethod
    def residuals(cls, serial: str) -> List[str]:
        pid = transport.shell_root(
            serial, "cat /data/local/tmp/simpleperf.pid 2>/dev/null",
            timeout_s=5, check=False).strip()
        if pid.isdigit() and transport.shell_root(
                serial, f"kill -0 {pid} 2>/dev/null && echo alive",
                timeout_s=5, check=False).strip():
            return [f"simpleperf 残留 (pid {pid})"]
        return []
