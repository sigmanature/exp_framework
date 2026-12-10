"""只执行平台准备的空壳案例。

该案例用于验证设备平台的启动与准备链路；它不安装 workload、不启动压力
进程、不产生采样数据，主循环立即返回。
"""
from __future__ import annotations

from typing import Any, Dict

from exp_framework.experiment.experiment import Experiment, register


@register("prepare_only")
class PrepareOnly(Experiment):
    description = "只执行平台准备的空壳：验证设备拉起与准备链路，不装负载、不采样"
    requires_root = False          # 后端自己不碰设备（平台准备另算）
    def prepare(self) -> Dict[str, Any]:
        return {"prepare_only": True}

    def run(self) -> Dict[str, Any]:
        return {"workload_started": False}
