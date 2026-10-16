"""cycle_sample 采样器：周期只读采样（设备端单进程 + 每 probe 一个 CSV）。

引擎在 utils/cycle_sample.py；这里只负责按契约启停并回写样本计数。
config: sample_config.cycle_sample = {interval_s, probes: [...]}
"""
from __future__ import annotations

import sys
import threading
from typing import Any, Dict, List

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework import transport
from exp_framework.utils.cycle_sample import (probe_dir, start_cycle_probes,
                                              stop_cycle_probes)

def _cycle_stop_cmd(serial: str) -> str:
    raw = f"{probe_dir(serial)}/raw"
    return (f"for f in {raw}/*.pid; do "
            "[ -f \"$f\" ] && kill $(cat \"$f\") 2>/dev/null; done; "
            f"rm -f {raw}/*.pid; true")


@register_sampler
class CycleSampler(Sampler):
    """周期采样引擎：把所有已启动的 periodic 采样器（具名源包）提供的 probe 汇总，
    交给设备端单进程循环统一采样。自己没有用户可调的参数——只有引擎级默认间隔
    sample_config.cycle_sample.interval_s。"""
    name = config_key = "cycle_sample"
    order = 80
    outputs = {"cycle_probe_sampler.sh": "script"}

    def __init__(self, sess):
        super().__init__(sess)
        self.threads: List[threading.Thread] = []
        self.cycle_cfg: Dict[str, Any] = {}

    def _sources(self) -> List[Sampler]:
        """已启动的 periodic 采样器，按它们在实验 config 里出现的顺序排列
        （cmd/stream 型源的相对顺序有语义，例如先读基线再起负载）。"""
        pos = {k: i for i, k in enumerate(self.sess.cfg)}
        found = [s for s in self.sess.samplers if s.periodic]
        return sorted(found, key=lambda s: pos.get(s.config_key, len(pos)))

    def applies(self) -> bool:
        return bool(self._sources())

    def start(self) -> None:
        probes: List[Dict[str, Any]] = []
        for s in self._sources():
            probes.extend(s.probes())
        self.cycle_cfg = {"interval_s": self.cfg.get("interval_s"), "probes": probes}
        print(f"[{self.sess.serial}] cycle_sample: "
              f"{', '.join(p['name'] for p in probes)}", file=sys.stderr)
        self.threads = list(start_cycle_probes(
            self.sess.serial, self.sess.out_dir, self.cycle_cfg,
            self.sess.combined_stop))

    def stop(self) -> None:
        # 先停心跳线程：local_stop 置位后自然退出（不 set combined_stop，
        # 它含全局 stop_event，会让 manifest 被记成 stopped）
        self.sess.local_stop.set()
        for t in self.threads:
            t.join(timeout=10)
        # 停设备端采样进程 + pull raw + 解析成各 probe 的 CSV
        result = stop_cycle_probes(self.sess.serial, self.sess.out_dir,
                                   self.cycle_cfg,
                                   warnings=self.sess.errors) or {}
        counters = result.get("counters")
        if isinstance(counters, int):
            self.sess.sampling_result = {"samples": counters, "errors": 0}

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        transport.shell_root(serial, _cycle_stop_cmd(serial), timeout_s=5,
                                 check=False)
