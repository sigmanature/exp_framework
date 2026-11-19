"""采样器契约 + 注册表 + 采样会话。

采样层的每个功能（tasktime / trace / simpleperf / lock_stat / vmstat / power /
cycle_sample / logcat）是一个自包含的 Sampler：自己拥有配置读取、运行时状态、
启动/停止、设备端清理与残留检查。框架（experiment/sample.py）只持有注册表并按契约
循环调用，不知道任何采样器的内部细节——新增/删除一个采样器不需要改框架文件。

生命周期契约（一次 start、一次 stop）：

    applies()   本轮是否启用。默认 = "实验 config 里列出了我的键"（键存在即启用，
                enabled:false 关；见 experiment/config.resolve_sample_config）
    start()     启动。可以直接抛：抛 = 中止实验，框架先倒序 stop 已启动的采样器
                （required = False 的采样器启动失败只记录、不中止）
    stop()      停止采集并把产物落到 out_dir。可以直接抛：由框架用 safe_call 隔离，
                一个失败不影响其他采样器，错误记进 sess.errors（进 manifest）
    finalize()  可选。所有采样器 stop 之后的主机端后处理（慢操作放这里，
                不要拉长其他采样器的采集窗口）
    cleanup_remote(serial)  类方法。设备端残留清理，不依赖实例/配置（信号路径也会调）
    residuals(serial)       类方法。设备端残留检查，返回问题描述列表

作者不需要写任何防御性 try/except：契约就是"你可以直接抛，框架负责隔离"。
停止顺序 = 启动顺序的逆序（后启动的先停）。

`light = True` 声明"轻采样模式也保留我"：配置写 `sample_config.mode = "light"` 时，
只有这些采样器（外加固定保留的 vmstat）会启动，其余照常定义但本轮关闭。
"""
from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional, Type

from exp_framework.experiment.declared import Declared


class StopEvent:
    """多线程停止信号，接口与 threading.Event 兼容（含 wait）。"""
    def __init__(self):
        self._events: List[threading.Event] = []

    def add(self, e: threading.Event):
        self._events.append(e)

    def set(self):
        for e in self._events:
            e.set()

    def is_set(self):
        return any(e.is_set() for e in self._events)

    def wait(self, timeout: Optional[float] = None) -> bool:
        """等待任一子事件置位（返回 True）或超时（返回 False）。

        多 Event 无法 select，用 50ms 轮询切片实现，满足事件化唤醒粒度。
        """
        if timeout is not None and timeout <= 0:
            return self.is_set()
        deadline = (time.monotonic() + timeout
                    if timeout is not None else None)
        while True:
            if self.is_set():
                return True
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(0.05, remaining))
            else:
                time.sleep(0.05)


class SampleSession:
    """一次采样会话：采样器共享的上下文 + 运行时状态（sample_start 创建，sample_end 收尾）。"""

    def __init__(self, serial: str, out_dir: Path, cfg: Dict[str, Any],
                 global_cfg: Dict[str, Any], stop_event: threading.Event,
                 resolved_pkgs: Optional[List[str]] = None):
        self.serial = serial
        self.out_dir = Path(out_dir)
        self.cfg = cfg                    # 合并后的完整 sample_config
        self.global_cfg = global_cfg
        self.stop_event = stop_event      # 外部停止信号（用户/看门狗）
        self.resolved_pkgs = list(resolved_pkgs or [])
        # 正常收尾只停采样线程（local_stop），不污染 stop_event：否则 manifest
        # 会被记成 stopped、退出码 130。crash 检测路径用 combined_stop
        # （stop_event + local_stop 一起停，主流程感知）。
        self.local_stop = threading.Event()
        self.combined_stop = StopEvent()
        self.combined_stop.add(stop_event)
        self.combined_stop.add(self.local_stop)
        self.crash_event = threading.Event()
        self.sampling_result: Dict[str, int] = {"samples": 0, "errors": 0}
        self.samplers: List["Sampler"] = []   # 已成功启动的（停止时倒序）
        self.errors: List[str] = []           # 采样层错误（软启动失败/停止失败/后处理失败）


class Sampler(Declared, ABC):
    """采样器基类。子类用 @register_sampler 注册；注册顺序 = 启动顺序。

    `params`（类属性，见 declared.Declared）声明 sample_config[config_key] 下的参数：
    声明了 → 校验 + 默认值并入有效采样配置（三层默认值最底下一层）；没声明 → 不校验。
    """

    name: str = ""                       # 注册名
    config_key: Optional[str] = None     # sample_config 里属于它的键；None = 不由 config 配置
    required: bool = True                # False: 启动失败只记录、不中止实验
    order: int = 50                      # 启动顺序键（小的先启动，停止时反过来）；同值按注册先后
    periodic: bool = False               # True: 本采样器提供周期采样源，由 cycle_sample 引擎统一启停
    light: bool = False                  # True: 轻采样模式（sample_config.mode=light）下保留

    def __init__(self, sess: SampleSession):
        self.sess = sess

    @property
    def cfg(self) -> Dict[str, Any]:
        """本采样器自己的配置段（sample_config[config_key]）。"""
        if self.config_key is None:
            return {}
        return self.sess.cfg.get(self.config_key) or {}

    def selected(self) -> bool:
        """实验 config 是否启用了我（合并后的配置段里 enabled 为真）。"""
        return bool(self.cfg.get("enabled"))

    def applies(self) -> bool:
        return self.selected() if self.config_key is not None else True

    @classmethod
    def param_names(cls) -> frozenset:
        """本采样器声明了哪些参数名（未声明则为空）。默认值见 Declared.param_defaults()。"""
        return frozenset(cls._params_norm or {})

    @abstractmethod
    def start(self) -> None:
        ...

    @abstractmethod
    def stop(self) -> None:
        ...

    def finalize(self) -> None:
        """所有采样器 stop 之后的主机端后处理（默认无）。"""

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        """设备端残留清理（默认无）。"""

    @classmethod
    def residuals(cls, serial: str) -> List[str]:
        """设备端残留检查（默认无残留）。"""
        return []


SAMPLER_REGISTRY: Dict[str, Type[Sampler]] = {}


def register_sampler(cls: Type[Sampler]) -> Type[Sampler]:
    """类装饰器：注册采样器。启动顺序见 ordered_samplers()。"""
    if not cls.name:
        raise ValueError(f"{cls.__name__} 缺少 name")
    cls._declare(f"sampler {cls.name!r}")
    SAMPLER_REGISTRY[cls.name] = cls
    return cls


def ordered_samplers() -> List[Type[Sampler]]:
    """按启动顺序排列：order 小的在前；order 相同按注册先后（排序是稳定的）。"""
    return sorted(SAMPLER_REGISTRY.values(), key=lambda c: c.order)
