"""Platform 轴：命令式设备拉起的正交轴（与 case 轴解耦）。

case 轴（Experiment/backend/*）回答"跑什么压力"；platform 轴回答"设备怎么
被命令式拉起/收拾"。platform 内只有命令式动作（launch/insmod/装包/冷却锁频/
解频/服务恢复等），不做 sysctl set/verify、采样或 knob 校验——那些属于
声明式轴（config.sysctl_nodes / sample_config / boot_params），由框架统一处理。

组合（runner.py）：
    platform = create_platform(cfg.platform.name, cfg.platform.config, ...)
    case     = create_experiment(cfg.case.name, ...)
    prepare : platform.prepare_device() -> case.prepare()
    cleanup : case.cleanup() -> platform.teardown()
    residual: case.device_residuals() + platform.device_residuals()
"""
from abc import ABC
from pathlib import Path
from typing import Any, Dict, List, Optional
import threading

PLATFORM_REGISTRY: Dict[str, type] = {}


def register_platform(name: str):
    """类装饰器：把 platform 类注册到 PLATFORM_REGISTRY，name 即 config 中
    platform.name。"""
    def deco(cls):
        cls.name = name
        PLATFORM_REGISTRY[name] = cls
        return cls
    return deco


def create_platform(name: str, cfg: Dict[str, Any],
                    global_cfg: Dict[str, Any],
                    serial: str, out_dir: Path,
                    stop_event: threading.Event) -> "Platform":
    """按 name 实例化 platform。"""
    if name not in PLATFORM_REGISTRY:
        raise RuntimeError(f"unknown platform: {name!r} "
                           f"(registered: {sorted(PLATFORM_REGISTRY)})")
    return PLATFORM_REGISTRY[name](cfg, global_cfg, serial, out_dir,
                                   stop_event)


class Platform(ABC):
    """platform 基类：命令式设备生命周期管理。数据从 cfg/global_cfg 自取。"""

    name: str = ""

    def __init__(self, cfg: Dict[str, Any],
                 global_cfg: Dict[str, Any],
                 serial: str, out_dir: Path,
                 stop_event: threading.Event):
        self.cfg = cfg or {}             # config["platform"]["config"]
        self.global_cfg = global_cfg or {}  # config 顶层（采样/全局参数）
        self.serial = serial
        self.out_dir = out_dir
        self.stop_event = stop_event

    def prepare_device(self) -> dict:
        """命令式设备拉起（每轮 prepare 前）。返回并入 manifest 私有字段。"""
        return {}

    def teardown(self) -> None:
        """命令式设备收拾（收尾时 backend.cleanup 之后）。默认 no-op。"""

    def device_residuals(self, serial: str) -> List[str]:
        """platform 自身的设备端残留检查（收尾时并入框架统一残留上报）。"""
        return []

    def boot_cmdline(self, boot_params) -> Optional[str]:
        """由 boot_params 派生启动命令行（声明式 cmdline 由平台负责组装）。

        返回 None 表示平台不需要/不参与 cmdline 组装（pixel 仍靠
        kernel_boot_utils 回读修复）。
        """
        return None