"""Experiment backend base class and registry.

实验后端基类与注册表。任何实验（memstress、micro bench、……）只要：
  1. 继承 Experiment
  2. 实现 run()（主循环，必须响应 stop_event）
  3. @register("<name>") 注册
即可接入统一前端（采样、设备准备、信号清理、结果归档全部由框架提供）。
"""
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, Any, List, Optional
import threading

from exp_framework.experiment.declared import Declared

REGISTRY: Dict[str, type] = {}


def register(name: str):
    """类装饰器：把后端类注册到 REGISTRY，name 即 config 中 backend.name。"""
    def deco(cls):
        cls.name = name
        cls._declare(f"backend {name!r}")
        REGISTRY[name] = cls
        return cls
    return deco


def create_experiment(name: str, backend_config: Dict[str, Any],
                      global_config: Dict[str, Any],
                      serial: str, out_dir: Path,
                      stop_event: threading.Event) -> "Experiment":
    """按 name 实例化后端。"""
    if name not in REGISTRY:
        raise RuntimeError(f"unknown experiment: {name!r} "
                           f"(registered: {sorted(REGISTRY)})")
    return REGISTRY[name](backend_config, global_config, serial, out_dir,
                          stop_event)


class Experiment(Declared, ABC):
    """实验后端基类。框架流程：prepare -> sample_start -> run -> sample_end。

    `params`（类属性，见 declared.Declared）声明后端的参数（config.backend.config 下的键）：
    声明了 → 校验 + 默认值由框架合并进 self.backend_config；没声明 → 不校验、原样透传。
    后端自己的产物目录是 `<运行目录>/<后端名>/`（self.work_dir），其下文件默认归 result；
    `outputs` 里更具体的声明（比如该目录下的脚本、日志）优先。
    """

    @classmethod
    def declared_outputs(cls) -> Dict[str, str]:
        return {f"{cls.name}/*": "result", **super().declared_outputs()}

    name: str = ""

    def __init__(self, backend_config: Dict[str, Any],
                 global_config: Dict[str, Any],
                 serial: str, out_dir: Path,
                 stop_event: threading.Event):
        defaults = self.param_defaults()
        # config["backend"]["config"]；声明过默认值的键在用户没写时由框架补上
        self.backend_config = {**defaults, **backend_config} if defaults else backend_config
        self.global_config = global_config     # config 顶层（采样/全局参数）
        self.serial = serial
        self.out_dir = out_dir                 # 实验输出目录
        self.stop_event = stop_event           # 置位后 run() 必须尽快退出
        self.work_dir = out_dir / self.name    # 后端产物目录（自动创建）
        self.work_dir.mkdir(parents=True, exist_ok=True)
        # 设备端进程的停止/回收模型：默认 None（不启动设备端进程的后端不需要）。
        # 有设备端 runner 的后端在 run() 里构造 StopModel 并赋给本字段；
        # 停止信号、等 ack、强杀回收、残留检查统一走它，不要在调用点写死路径。
        from exp_framework.utils.stop_control import StopModel
        self.stop_model: Optional[StopModel] = None

    @abstractmethod
    def prepare(self) -> Dict[str, Any]:
        """预检与准备（设备准备、包解析、事件校验等）。

        返回需要写进 run_manifest.json 的私有字段（如 packages_resolved）。
        失败抛 RuntimeError -> 实验在采样启动前中止。
        每轮运行只执行一次（precondition 属于独立 hook，见 precondition()）。
        """

    def precondition(self) -> Dict[str, Any]:
        """可选：制造实验前置状态（碎片化/打碎等），由框架按模式调度。

        两种调度模式（config["config"]["precondition"]["mode"]）：
        - once       ：所有 round 前只跑一次（prepare 之后、第一轮采样之前）
        - per_round  ：每个 round 开始前都跑一次
        precondition 与 prepare 不同——prepare 做设备准备（唤醒/锁频/包解析），
        每轮运行只执行一次；precondition 制造内存初始状态，按模式可反复执行。
        返回值并入当轮 run_manifest.json（如 fragment 结果）。
        """
        return {}

    def assign_work_dir(self, work_dir: Path) -> None:
        """切换后端产物目录（多 round 实验：每轮一个子目录）。

        默认 work_dir = out_dir / <backend.name>；多 round 时框架在每轮开始前
        调用本方法，把 run() 产物落到 round_N/<backend.name>。
        """
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def device_residuals(self, serial: str) -> List[str]:
        """可选：后端自身的设备端残留检查（结束后由框架合并上报）。

        后端在自己层里检查自己部署的东西（如 device runner 进程/标记文件），
        框架统一调用；返回空列表 = 无残留。采样设施（tasktime/trace probe）
        的残留由 sample 层负责，不在这里。
        """
        return []

    @abstractmethod
    def run(self) -> Dict[str, Any]:
        """主循环。必须周期性检查 self.stop_event，置位即尽早返回。

        返回值并入 run_manifest.json（如 launch_failures/timing/rounds）。
        """

    def progress(self):
        """可选：工作进展探针，供 RunMonitor 判停滞。

        返回 (counter:int, detail:str)——counter 单调递增代表"活干得动"，
        detail 是给摘要/看板的短锚点（如 "cycle=5/15"）。未实现 = 无进展
        看门狗（仍会做存活心跳）。
        """
        return None

    def evidence(self, reason_code: str) -> List[str]:
        """可选：某失败原因下最相关的证据文件（相对 evidence 目录的文件名）。

        框架负责解析 evidence 目录（rounds=1 → run_dir/evidence；否则最近
        round_N/evidence），把返回值 resolve 成 key_artifacts。未实现 = 空。
        """
        return []

    # ---- 设备端进程停止/回收：默认委托 stop_model，后端通常无需覆写 ----

    def stop_device(self) -> None:
        """请求设备端进程退出（软停，幂等）。"""
        if self.stop_model is not None:
            self.stop_model.request()

    def force_kill_device(self, grace_s: float = 5.0) -> None:
        """软停 + 有界等待 + 强制回收（用户取消/异常路径）。"""
        if self.stop_model is not None:
            self.stop_model.reclaim_after(grace_s)

    def device_residuals(self, serial: str) -> List[str]:
        """设备端残留检查（收尾时并入框架统一残留上报）。"""
        if self.stop_model is None:
            return []
        return self.stop_model.residuals()

    def cleanup(self) -> None:
        """收尾：软停 -> 等 ack -> 必要时回收 -> 残留检查（默认走 stop_model）。"""
        if self.stop_model is not None:
            self.stop_model.cleanup()
