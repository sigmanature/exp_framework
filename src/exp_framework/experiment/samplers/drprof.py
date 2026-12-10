"""drprof 采样器：direct reclaim 长窗口的 on-CPU 火焰图数据。

direct reclaim 分散在各任务里，不能像 kswapd 那样 attach 单个线程：
drprof 自己跟踪每个任务的 reclaim begin/end，按固定频率在全 CPU 采样 on-CPU
栈，最后只输出 on-CPU 时间超过阈值的窗口的 folded stacks。

config: sample_config.drprof = {enabled, min_run_ms, freq, duration_s, bin}
产物:
  drprof/drprof.folded   folded stacks（每行 "stack count"）
  drprof/stdout.log      drprof 自身的汇总输出
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import List

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework.utils import exec_proc

_DEV_NAME = "drprof"
_DEFAULT_BIN = os.environ.get("DRPROF_BIN", "")


@register_sampler
class DrprofSampler(Sampler):
    description = "direct reclaim 长窗口的 on-CPU 栈采样（folded stacks，供火焰图）"
    name = config_key = "drprof"
    requires_os = ("android",)
    outputs = {"drprof.folded": "sample", "drprof/stdout.log": "log"}
    required = False
    order = 15

    params = {
        "min_run_ms": {
            "type": "integer",
            "default": 20,
            "description": "只保留 on-CPU 时间 >= 该值的 reclaim 窗口（毫秒）",
        },
        "freq": {
            "type": "integer",
            "default": 1000,
            "description": "全 CPU on-CPU 采样频率（Hz）",
        },
        "duration_s": {
            "type": "integer",
            "default": 3600,
            "description": "兜底运行时长；正常由 stop 时的 SIGINT 收尾",
        },
        "bin": {
            "type": "string",
            "default": _DEFAULT_BIN,
            "description": "本机 drprof 二进制路径；运行时会 push 到设备",
        },
    }

    def __init__(self, sess):
        super().__init__(sess)
        self.handle = None

    def _int(self, key: str, default: int) -> int:
        try:
            return max(1, int(self.cfg.get(key) or default))
        except (TypeError, ValueError):
            return default

    def start(self) -> None:
        serial = self.sess.serial
        argv = [
            "-d", str(self._int("duration_s", 3600)),
            "-m", str(self._int("min_run_ms", 20)),
            "-f", str(self._int("freq", 1000)),
            "-o", "drprof.folded",
        ]
        binary = str(self.cfg.get("bin") or _DEFAULT_BIN)
        if not binary:
            raise RuntimeError(
                "drprof 二进制未配置：设置环境变量 DRPROF_BIN，"
                "或 sample_config.drprof.bin 指向本机二进制")
        self.handle = exec_proc.start("device", serial, _DEV_NAME,
                                      Path(binary), argv)
        time.sleep(1)
        if not exec_proc.is_alive(self.handle):
            code = exec_proc.read_exit_code(self.handle)
            files = exec_proc.collect(self.handle, self.sess.out_dir)
            raise RuntimeError(
                f"drprof 启动后立即退出 (exit_code={code})，"
                f"日志已收回 {self.sess.out_dir / _DEV_NAME}"
                f"（{', '.join(files) or '空'}）")
        print(f"[{serial}] drprof started: min_run={argv[3]}ms "
              f"freq={argv[5]}Hz", file=sys.stderr)

    def stop(self) -> None:
        if self.handle is None:
            return
        exec_proc.stop(self.handle, "INT", timeout_s=90.0)
        files = exec_proc.collect(self.handle, self.sess.out_dir)
        print(f"[{self.sess.serial}] drprof stopped; "
              f"{len(files)} files under {self.sess.out_dir / _DEV_NAME}",
              file=sys.stderr)

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        exec_proc.cleanup("device", serial, _DEV_NAME)

    @classmethod
    def residuals(cls, serial: str) -> List[str]:
        return exec_proc.residuals("device", serial, _DEV_NAME)
