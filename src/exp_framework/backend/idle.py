"""idle 后端：什么都不跑，只等待。

配合采样器使用就是“只采样”模式（`expf sample`）：框架照常 prepare → 启动采样器 →
run（这里只是等待）→ 停止采样器并落盘。等到 duration_s 秒，或被停止（Ctrl-C / cancel）。

backend.config: {"duration_s": 秒数}；缺省/0 = 一直等到被停止。
"""
from __future__ import annotations

import time
from typing import Any, Dict

from exp_framework.experiment.experiment import Experiment, register


@register("idle")
class Idle(Experiment):
    description = "什么都不跑，只等待；配合采样器就是“只采样”（expf sample 用它）"
    requires_root = False          # 不碰设备
    params = {
        "duration_s": {
            "type": "number", "default": 0,
            "description": "等待秒数；0=一直等到被停止"},
    }
    def prepare(self) -> Dict[str, Any]:
        return {"idle": True}

    def run(self) -> Dict[str, Any]:
        duration = float(self.backend_config.get("duration_s") or 0)
        t0 = time.monotonic()
        # 被停止（stop_event 置位）时 wait 立即返回 True；到时返回 False
        stopped = self.stop_event.wait(duration if duration > 0 else None)
        return {"workload_started": False,
                "idle_s": round(time.monotonic() - t0, 3),
                "ended_by": "stop" if stopped else "duration"}
