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
from __future__ import annotations

import re
import threading
from abc import ABC
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from exp_framework.experiment.declared import Declared

PLATFORM_REGISTRY: Dict[str, type] = {}


class Cap(str, Enum):
    """平台能力词表：通用代码只查能力，不查平台名。

    新增一项能力 = 在通用代码里出现一种新的“平台可能怎么做”，必须同时想清楚
    没声明它的平台默认行为是什么。不要在通用模块里写具体平台名。
    """

    SELF_BOOT = "self_boot"          # 设备由 prepare_device 拉起（CVD / 模拟器类）
    ADB_LOOPBACK = "adb_loopback"    # 设备是 adb 127.0.0.1:port 代理


def _snake(name: str) -> str:
    """CamelCase → snake_case：CVDPlatform → cvd_platform，Pixel6 → pixel6。"""
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    return s.lower()


def _as_cap(owner: str, value: Any) -> Cap:
    try:
        return Cap(value)
    except ValueError:
        known = ", ".join(repr(c.value) for c in Cap)
        raise TypeError(f"{owner}: 未知能力 {value!r}；可用: {known}") from None


def register_platform(name: Optional[str] = None):
    """类装饰器：把 platform 类注册到 PLATFORM_REGISTRY。

    两种写法等价：
        @register_platform              # key = 类名转 snake_case（MyBoard → my_board）
        @register_platform("my_board") # 显式 key（公开/稳定平台建议写死，改名不破坏配置）

    类上若声明了 `params`（与采样器/后端清单**同一套词汇**：type/default/enum/description/items/required），
    注册时就规范化——声明写错是程序错误，在 import 时立刻抛 ManifestError，而不是等到某次实验才炸。
    能力声明（`capabilities`）也在这里校验：拼错能力名同样在 import 时报错。
    """
    def deco(cls):
        # 只认本类自己写的 name；不能继承基类注册时写回的 name（否则变体类会撞基类的 key）
        key = name or cls.__dict__.get("name", "") or _snake(cls.__name__)
        if key in PLATFORM_REGISTRY and PLATFORM_REGISTRY[key] is not cls:
            from exp_framework.experiment.manifest import ManifestError
            raise ManifestError(
                f"重名: 平台 {key!r} 已注册 {PLATFORM_REGISTRY[key].__name__}；"
                f"换一个类名，或显式写 @register_platform(\"{key}\") 前先改名")
        cls.name = key
        cls._declare(f"platform {key!r}")
        PLATFORM_REGISTRY[key] = cls
        return cls
    if isinstance(name, type):               # 直接 @register_platform（无参数形式）
        cls, name = name, None
        return deco(cls)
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


# ------------------------------------------------------------------ 查询 API
#
# 通用代码（runner / scheduler / UI / 文档）只调这些函数，不写平台名。
# 平台名是配置/队列的外部契约；能力与默认传输由平台自己声明。

def platform_names(*, transport: Optional[str] = None) -> List[str]:
    """已注册平台名（注册顺序：内置在前，插件在后）；可按传输过滤。"""
    return [n for n, cls in PLATFORM_REGISTRY.items()
            if transport is None or transport in tuple(getattr(cls, "transports", ("adb",)))]


def platform_capabilities(name: str) -> frozenset:
    """平台声明的能力集合；未知平台返回空集。"""
    cls = PLATFORM_REGISTRY.get(name)
    return frozenset(getattr(cls, "capabilities", ())) if cls is not None else frozenset()


def platform_has(name: str, cap: Cap) -> bool:
    return cap in platform_capabilities(name)


def platforms_with(cap: Cap, *, transport: Optional[str] = None) -> List[str]:
    """声明了某项能力（且支持指定传输）的平台名，按注册顺序。"""
    return [n for n in platform_names(transport=transport) if platform_has(n, cap)]


def default_platform_for(transport: str) -> Optional[str]:
    """某传输没有别的线索时的默认平台：平台用 `default_for` 声明，先注册者优先。

    没有默认返回 None——调用方不要替用户猜平台。
    """
    for name, cls in PLATFORM_REGISTRY.items():
        if transport in tuple(getattr(cls, "default_for", ())):
            return name
    return None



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
    # 该平台在 `adb devices -l` 里的 product（设备代号，如 oriole / raven）。
    # UI 用它把“设备”与“平台”对上；不声明 = 不参与自动识别（用户自己选）。
    device_products: Tuple[str, ...] = ()
    # 目标系统（"android" / "linux" …）：采样器/后端用 requires_os 声明自己需要什么系统，不匹配在校验阶段就报错
    target_os: str = "android"
    # precondition.restart 是否可用；声明 True 的平台必须实现 reboot_device_and_wait()
    supports_restart: bool = False
    # 能力声明（见 Cap）。通用代码只查这些，不查平台名；拼错在 import 时报错
    capabilities: frozenset = frozenset()
    # 某传输没有别的线索时的默认平台，例如 linux 的 ("ssh", "local")；先注册者优先
    default_for: Tuple[str, ...] = ()
    # 兼容旧写法：等价于 Cap.SELF_BOOT / Cap.ADB_LOOPBACK。新插件直接用 capabilities
    self_boot: bool = False
    adb_loopback: bool = False

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        caps = {_as_cap(cls.__name__, c) for c in (cls.capabilities or ())}
        if getattr(cls, "self_boot", False):
            caps.add(Cap.SELF_BOOT)
        if getattr(cls, "adb_loopback", False):
            caps.add(Cap.ADB_LOOPBACK)
        cls.capabilities = frozenset(caps)
        cls.default_for = tuple(str(t) for t in (getattr(cls, "default_for", ()) or ()))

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

    @classmethod
    def needs_root(cls, cfg: Dict[str, Any]) -> str:
        """这个平台在给定设置下是否需要 root。返回理由字符串，空串 = 不需要。

        默认需要（保守）：拿不准时多要一次特权，比实验跑到一半才发现写不了好。local / ssh 传输拿不到 root 时，
        只有“配置里没有任何需要 root 的东西”才能继续——平台是其中一项来源（如 linux 平台每轮固定 CPU 调频要写 sysfs）。
        adb 传输不看这个：Android 恒要求特权（见 docs/spec/transport.md）。"""
        return "平台默认需要特权"

    @classmethod
    def sample_only_settings(cls) -> Dict[str, Any]:
        """`expf sample`（只采样、不改设备）时，写进 config.platform 的设置——让这个平台**什么都不改**。

        不能靠“把 platform 块剥掉”：有的平台把“改设备”做成了默认开（linux 平台每轮固定 CPU 调频 / 关 turbo），剥掉设置反而回到默认开，
        只采样就悄悄去写 sysfs。所以由平台自己说“关掉我的准备动作要写什么”。默认空 = 平台没有会改设备的准备动作，剥掉即可。"""
        return {}

    def prepare_device(self) -> dict:
        """命令式设备拉起（每轮 prepare 前）。返回并入 manifest 私有字段。"""
        return {}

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

    # True: 设备要等 prepare_device 拉起后才存在（CVD / 模拟器类），boot 参数校验推迟到
    # 每轮 prepare_device 之后；False: 设备本来就在。自举平台通常同时声明 Cap.SELF_BOOT
    boot_params_after_prepare: bool = False

    def check_boot_params(self, boot_params) -> List[dict]:
        """**只读**检查：读回每项并比较，逐项打印。永不写设备、永不刷机。
        基类按每项的 path 读回节点；平台可覆盖（如读 /proc/cmdline）。"""
        from exp_framework.utils import kernel_boot_utils
        return kernel_boot_utils.read_params(self.serial, list(boot_params))

    def apply_boot_params(self, boot_params) -> List[dict]:
        """让设备满足 boot_params。基类默认 = 只读检查（**不会**自行刷机）；
        需要修复能力的平台（如 pixel）覆盖本方法。返回每项 {param,expected,actual,ok}。"""
        return self.check_boot_params(boot_params)