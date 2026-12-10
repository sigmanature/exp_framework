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
        # samples = 周期采样的时间点数。以前只认 counters 这一个探针（最初周期采样只有它），所以用 vmstat / buddyinfo 等其它周期源时
        # run_manifest 里永远是 samples=0，和磁盘上几十行的 CSV 对不上。现在取所有“周期读取型”探针（file / files）行数的最大值——
        # 它们按同一个时钟采，行数应当一致，取最大值对个别源晚一拍更稳健。cmd / stream 型探针的“行数”是命令输出行数，
        # 不是时间点数，不参与。counters 单独开时数值和以前完全一样。
        periodic = {p["name"] for p in (self.cycle_cfg.get("probes") or []) if p.get("kind") in ("file", "files")}
        rows = [n for k, n in result.items() if k in periodic and isinstance(n, int)]
        if rows:
            self.sess.sampling_result = {"samples": max(rows), "errors": 0}

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        transport.shell_root(serial, _cycle_stop_cmd(serial), timeout_s=5,
                                 check=False)
