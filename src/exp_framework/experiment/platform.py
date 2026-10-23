"""Platform 轴：命令式设备拉起的正交轴（与 case 轴解耦）。

case 轴（Experiment/backend/*）回答"跑什么压力"；platform 轴回答"设备怎么
被命令式拉起/收拾"。platform 内只有命令式动作（launch/insmod/装包/冷却锁频/
解频/服务恢复等），不做 sysctl set/verify、采样或 knob 校验——那些属于
声明式轴（config.sysctl_nodes / sample_config / boot_params），由框架统一处理。

组合（runner.py）：
    platform = create_platform(cfg.exp_ctx.platform, cfg.platform, ...)
    case     = create_experiment(cfg.case.name, ...)
    prepare : platform.prepare_device() -> case.prepare()
    cleanup : case.cleanup() -> platform.teardown()
    residual: case.device_residuals() + platform.device_residuals()
"""
from abc import ABC
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import threading

from exp_framework.experiment.declared import Declared

PLATFORM_REGISTRY: Dict[str, type] = {}


def register_platform(name: str):
    """类装饰器：把 platform 类注册到 PLATFORM_REGISTRY，name 即 config 里
    `exp_ctx.platform` 的值。

    类上若声明了 `params`（与采样器/后端清单**同一套词汇**：type/default/enum/description/items/required），
    注册时就规范化——声明写错是程序错误，在 import 时立刻抛 ManifestError，而不是等到某次实验才炸。
    """
    def deco(cls):
        cls.name = name
        cls._declare(f"platform {name!r}")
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


class Platform(Declared, ABC):
    """platform 基类：命令式设备生命周期管理。数据从 cfg/global_cfg 自取。

    `params`（类属性，见 declared.Declared）声明平台自己的设置（config.platform 下的键）：
    声明了 → 校验未知键（带近似名提示）/类型/枚举/必填，默认值由框架合并进 self.cfg，UI 出下拉与提示；
    None（未声明）→ 不校验、原样透传（仅供尚未补声明的第三方插件；内置平台都应声明）。
    """

    name: str = ""
    description: str = ""
    # 支持哪几种传输（框架内置 adb / ssh / local，也可以是插件传输）；第一个是默认。用户在配置里
    # `config.transport: {"name": ...}` 选；不写就用默认。没声明的第三方旧平台按 adb，与此前的行为一致。
    transports: Tuple[str, ...] = ("adb",)
    # 该平台在 `adb devices -l` 里的 product（设备代号，如 oriole / cvd）。
    # UI 用它把“设备”与“平台”对上；不声明 = 不参与自动识别（用户自己选）。
    device_products: Tuple[str, ...] = ()
    # 目标系统（"android" / "linux" …）：采样器/后端用 requires_os 声明自己需要什么系统，不匹配在校验阶段就报错
    target_os: str = "android"
    # precondition.restart 是否可用；声明 True 的平台必须实现 reboot_device_and_wait()
    supports_restart: bool = False

    def __init__(self, cfg: Dict[str, Any],
                 global_cfg: Dict[str, Any],
                 serial: str, out_dir: Path,
                 stop_event: threading.Event):
        # config["platform"]（平台自己的设置，扁平）；声明过默认值的键在用户没写时由框架补上，
        # 平台代码读 self.cfg 就拿到生效值，不必各处重复写默认值
        self.cfg = {**self.param_defaults(), **(cfg or {})}
        self.global_cfg = global_cfg or {}  # config 顶层（采样/全局参数）
        self.serial = serial
        self.out_dir = out_dir
        self.stop_event = stop_event

    def prepare_device(self) -> dict:
        """命令式设备拉起（每轮 prepare 前）。返回并入 manifest 私有字段。"""
        return {}

    def after_nodes_applied(self, nodes: List[dict]) -> None:
        """sysctl_nodes 写入并回读之后的平台收尾（默认无）。
        例：安卓平台在节点含 zram 时确保 zram swap 启用（路径是 /dev/block/zram0，Linux 是 /dev/zram0，由平台自己决定）。"""

    def reboot_device_and_wait(self, serial: str, stop_event=None) -> Dict[str, Any]:
        """precondition.restart 的平台侧实现：重启 → 等重新上线 → settle，返回并入 manifest 的字段。

        默认：安卓目标走 adb reboot 合成编排；其余平台未实现 → 抛错（校验阶段会先拦）。
        """
        if self.target_os == "android":
            from exp_framework.utils.android_device import reboot_device_and_wait as _rb
            return _rb(serial, stop_event=stop_event)
        raise RuntimeError(
            f"平台 {self.name!r} 不支持 precondition.restart（未实现 reboot_device_and_wait）")

    def teardown(self) -> None:
        """命令式设备收拾（收尾时 backend.cleanup 之后）。默认 no-op。"""

    def device_residuals(self, serial: str) -> List[str]:
        """platform 自身的设备端残留检查（收尾时并入框架统一残留上报）。"""
        return []

    def boot_cmdline(self, boot_params) -> Optional[str]:
        """由 boot_params 派生启动命令行（声明式 cmdline 由平台负责组装）。

        返回 None 表示平台不需要/不参与 cmdline 组装。
        """
        return None

    # ---- boot_params：每个平台自己决定怎么处理（不再有按平台名的分发表）----

    # True: 设备要等 prepare_device 拉起后才存在（如 cvd），boot 参数校验推迟到
    # 每轮 prepare_device 之后；False: 设备本来就在，runner 启动时校验一次
    boot_params_after_prepare: bool = False

    def check_boot_params(self, boot_params) -> List[dict]:
        """**只读**检查：读回每项并比较，逐项打印。永不写设备、永不刷机。
        基类按每项的 path 读回节点；平台可覆盖（如 cvd 读 /proc/cmdline）。"""
        from exp_framework.utils import kernel_boot_utils
        return kernel_boot_utils.read_params(self.serial, list(boot_params))

    def apply_boot_params(self, boot_params) -> List[dict]:
        """让设备满足 boot_params。基类默认 = 只读检查（**不会**自行刷机）；
        需要修复能力的平台（如 pixel）覆盖本方法。返回每项 {param,expected,actual,ok}。"""
        return self.check_boot_params(boot_params)