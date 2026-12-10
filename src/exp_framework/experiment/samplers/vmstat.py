"""vmstat 采样器：/proc/vmstat 起止快照 + 主机端指标推导（derive_metrics）。

起止快照限定在 cycle_sample 的 vmstat probe 声明的 keys 内（未声明则读全部）。
推导（derive_metrics 读 raw_samples.csv / vmstat_samples.csv 等）较慢，放在
finalize：所有采样器 stop 之后再做，不拉长其他采样器的采集窗口。
产物: vmstat_start.json / vmstat_end.json / vmstat_derived.csv / derive_*.txt
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework.utils.errors import safe_call
from exp_framework.utils.sampling_utils import run_derive_metrics
from exp_framework.utils.vmstat_utils import derive_vmstat_csv, read_vmstat

# derive_metrics.py 所在目录（experiment/samplers/vmstat.py → exp_framework/utils/）
DERIVE_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "utils"


def record_vmstat_start(serial: str, out_dir: Path,
                        keys: Optional[Sequence[str]] = None) -> dict:
    """记录实验开始前的 /proc/vmstat 到 vmstat_start.json。"""
    values = read_vmstat(serial, keys=keys)
    (out_dir / "vmstat_start.json").write_text(
        json.dumps(values, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    return values


def record_vmstat_end(serial: str, out_dir: Path,
                      keys: Optional[Sequence[str]] = None) -> dict:
    """记录实验结束后的 /proc/vmstat 到 vmstat_end.json。"""
    values = read_vmstat(serial, keys=keys)
    (out_dir / "vmstat_end.json").write_text(
        json.dumps(values, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    return values


@register_sampler
class VmstatSampler(Sampler):
    """vmstat 起止快照 + derive。与周期采样包 `vmstat` 共用 config 键 vmstat：
    键存在 → 快照与周期采样都开。"""
    name = "vmstat_snapshot"
    config_key = "vmstat"
    requires_root = False          # 只读 /proc/vmstat，普通用户可读（已实测）
    light = True                   # 轻采样固定保留：起止快照 + derive 是基线证据
    outputs = {
        "vmstat_start.json": "sample", "vmstat_end.json": "sample",
        "vmstat_raw.txt": "sample", "vmstat_filtered.txt": "sample",
        "vmstat_derived.csv": "result", "derived.csv": "result", "summary.md": "result",
        "derive_stdout.txt": "log", "derive_stderr.txt": "log",
    }
    order = 50

    def __init__(self, sess):
        super().__init__(sess)
        self.keys = list(self.cfg.get("keys") or []) or None

    def start(self) -> None:
        record_vmstat_start(self.sess.serial, self.sess.out_dir, keys=self.keys)

    def stop(self) -> None:
        record_vmstat_end(self.sess.serial, self.sess.out_dir, keys=self.keys)

    def finalize(self) -> None:
        """两项互相独立的推导，一项失败/跳过不影响另一项；失败汇总后一起抛。

        derive_metrics 的输入是 counters 采样器落的 raw_samples.csv；“键存在才启用”之后
        “只开 vmstat、不开 counters”是合法配置——此时明确跳过并说明原因，而不是让
        derive_metrics 报 FileNotFoundError，还连带丢掉 vmstat_derived.csv
        （真机 1A 上暴露：vmstat_derived.csv 缺失）。"""
        out_dir = self.sess.out_dir
        serial = self.sess.serial
        errors = []
        if (out_dir / "raw_samples.csv").exists():
            safe_call("derive_metrics", run_derive_metrics, scripts_dir=DERIVE_SCRIPTS_DIR,
                      out_dir=out_dir, vmstat_start=out_dir / "vmstat_start.json",
                      vmstat_end=out_dir / "vmstat_end.json", errors=errors)
        else:
            print(f"[{serial}] vmstat: 跳过 derive_metrics（没有 raw_samples.csv：counters 采样器未启用）",
                  file=sys.stderr)
        vmstat_samples = out_dir / "vmstat_samples.csv"
        if vmstat_samples.exists():
            safe_call("derive_vmstat_csv", derive_vmstat_csv, vmstat_samples,
                      out_dir / "vmstat_derived.csv", errors=errors)
        else:
            print(f"[{serial}] vmstat: 跳过 vmstat_derived.csv（没有 vmstat_samples.csv）",
                  file=sys.stderr)
        if errors:
            raise RuntimeError("; ".join(errors))
