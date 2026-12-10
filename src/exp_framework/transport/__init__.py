"""传输层：框架怎么到达“设备那一侧”。

框架内置三种（adb / ssh / local），也可以写单文件插件加更多（`transports/<名>.py`，见 docs/spec/transport.md）：

    adb    主机控制安卓设备（USB 或无线 adb）。设备标识 = adb 序列号或 ip:端口
    ssh    主机用 SSH 控制服务器/虚拟机。设备标识 = user@host（或 ~/.ssh/config 里的别名）
    local  就在运行 expf 的这台机器上测试。设备标识 = 任意名字（如 local）

平台决定默认用哪种、支持哪几种（`Platform.transports`，第一个是默认）；用户在配置里
`config.transport: {"name": "ssh", ...参数}` 选择，写法与后端的“名字加参数”一致，参数由传输自己声明（`params`）。

框架里所有“到设备上执行一条命令 / 传文件”都走本模块的顶层函数（`shell_root`、`push` …），它们按设备标识找到绑定的
传输去做；没绑定就直接报错（不会悄悄退回 adb）。runner / `expf check|apply|sample` 入口调用 `setup(cfg, serial)` 绑定。

只属于 Android 的动作（logcat 流、`adb install`、fastboot、`adb reboot`）不在这里抽象，继续显式用 adb
（`exp_framework.transport.adb`）；采样器/后端用 `requires_os` 声明自己需要什么目标系统，不匹配在校验阶段就报错。
"""
from __future__ import annotations

import subprocess
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Mapping, Optional, Tuple

from exp_framework.experiment.declared import Declared

TRANSPORT_REGISTRY: Dict[str, type] = {}


class TransportError(RuntimeError):
    """传输层的错误（未绑定、不可用、权限探测失败…），消息里写明原因和怎么办。"""


def register_transport(name: str):
    """类装饰器：把传输类注册到 TRANSPORT_REGISTRY，name 即配置里 `transport.name` 的值。

    类上的 `params`（与清单、平台、后端同一套词汇）在注册时就规范化——声明写错在 import 时立刻抛 ManifestError。"""
    def deco(cls):
        cls.name = name
        cls._declare(f"transport {name!r}")
        TRANSPORT_REGISTRY[name] = cls
        return cls
    return deco


class Transport(Declared, ABC):
    """到达设备侧的方式。子类实现 6 个原语，其余（shell / shell_root / shell_cp / shell_retry）由基类组合。

    约定（所有传输一致）：
      - `run` 超时抛 `subprocess.TimeoutExpired`（与 subprocess.run 一致）；返回码非 0 不抛，交给调用者看 returncode。
      - `cmd` 是**一条交给设备端 POSIX sh 的命令字符串**（不是 argv）。
      - `push` / `pull` 返回 CompletedProcess；`pull` 与 adb 一致：remote 是目录且 local 已存在时，落在 local/<remote 的末段名>。
    """

    name: str = ""
    description: str = ""
    scratch_dir: str = "/tmp"          # 设备侧放脚本/临时产物的目录（adb: /data/local/tmp）
    # True: 拿不到 root 时可以降级成“无特权”模式继续（前提是这次配置不需要 root，见 experiment/privilege.py）。
    # local / ssh 是 True：Linux 主机上读 /proc/vmstat 等本来就不需要 root。adb 是 False：Android 上要读的很多节点
    # 本来就要 root，而且 `adb root` 会重启 adbd，时机必须稳定——所以 adb 的特权探测一行都不变。
    privilege_optional: bool = False

    def __init__(self, cfg: Optional[Mapping[str, Any]] = None):
        self.cfg: Dict[str, Any] = {**self.param_defaults(), **(cfg or {})}

    # ---------------- 原语（必须实现）----------------

    @abstractmethod
    def run(self, serial: str, cmd: str, *, root: bool = False, tty: bool = False,
            timeout_s: float = 30, stop_event: Optional[object] = None) -> subprocess.CompletedProcess:
        """在设备侧执行一条命令。root=True 用特权（需先 ensure_privilege）；tty 只是对 adb 的提示，其它传输忽略。"""

    @abstractmethod
    def push(self, serial: str, local: str, remote: str, *, timeout_s: float = 60,
             stop_event: Optional[object] = None) -> subprocess.CompletedProcess:
        ...

    @abstractmethod
    def pull(self, serial: str, remote: str, local: str, *, timeout_s: float = 60,
             stop_event: Optional[object] = None) -> subprocess.CompletedProcess:
        ...

    @abstractmethod
    def is_online(self, serial: str) -> bool:
        ...

    @abstractmethod
    def ensure_privilege(self, serial: str) -> None:
        """探测并记住特权模式；没有可用的特权方式就抛 RuntimeError（实验早停）。"""

    # ---------------- 可选 ----------------

    def ensure_privilege_if_possible(self, serial: str) -> Optional[str]:
        """尽量拿到特权；成功返回 None。

        拿不到时：`privilege_optional` 的传输（local / ssh）把该设备记成“无特权”模式并**返回原因**（调用方决定这次配置能不能
        在无特权下继续）；adb 照旧直接抛错。无特权模式下 `run(root=True)` 按当前用户执行，不加 sudo。"""
        try:
            self.ensure_privilege(serial)
            return None
        except RuntimeError as exc:
            if not self.privilege_optional:
                raise
            self._set_no_privilege(serial)
            return str(exc)

    def _set_no_privilege(self, serial: str) -> None:
        """记成无特权模式。local / ssh 在各自的 _mode 字典里写 "none"。"""
        raise NotImplementedError(f"{self.name} 传输没有实现无特权模式")

    def has_privilege(self, serial: str) -> bool:
        """这个设备当前是否有特权（none 模式 = 否；没探测过 = 否）。"""
        return False


    def ensure_available(self) -> None:
        """传输所需的本机工具在不在（adb / ssh 可执行文件…）；不可用抛 RuntimeError。"""

    def devices(self) -> List[str]:
        """能枚举的设备（adb 有；ssh / 本机没有“枚举”，返回空）。"""
        return []

    def check_connection(self, serial: str) -> List[str]:
        """“测试连接”：**只读**自检（绝不改设备状态），返回给人看的事实行；连不上抛 RuntimeError(原因)。
        UI 的“测试连接”按钮和以后的命令行自检共用。默认：本机工具可用 + 设备在线；传输可以补充更多事实。"""
        self.ensure_available()
        if not self.is_online(serial):
            raise RuntimeError(f"{serial!r} 连不上或不在线（{self.name}）")
        return ["本机工具可用", "设备在线"]

    # ---------------- 组合（基类提供）----------------

    def shell(self, serial: str, cmd: str, *, timeout_s: float = 30, tty: bool = False, check: bool = True,
              stop_event: Optional[object] = None) -> str:
        cp = self.run(serial, cmd, root=False, tty=tty, timeout_s=timeout_s, stop_event=stop_event)
        if check and cp.returncode != 0:
            raise RuntimeError((cp.stderr or cp.stdout or f"{self.name} shell failed").strip())
        return cp.stdout or ""

    def shell_root(self, serial: str, cmd: str, *, timeout_s: float = 30, tty: bool = False, check: bool = True,
                   stop_event: Optional[object] = None) -> str:
        cp = self.run(serial, cmd, root=True, tty=tty, timeout_s=timeout_s, stop_event=stop_event)
        if check and cp.returncode != 0:
            raise RuntimeError((cp.stderr or cp.stdout or f"{self.name} shell failed").strip())
        return cp.stdout or ""

    def shell_cp(self, serial: str, cmd: str, *, timeout_s: float = 60, check: bool = False,
                 stop_event: Optional[object] = None) -> subprocess.CompletedProcess:
        """长循环里用：超时不抛，返回 returncode=124 的合成 CompletedProcess，调用者记日志后继续。"""
        try:
            cp = self.run(serial, cmd, root=False, timeout_s=timeout_s, stop_event=stop_event)
        except subprocess.TimeoutExpired as exc:
            out, err = exc.stdout, exc.stderr
            if isinstance(out, bytes):
                out = out.decode("utf-8", "ignore")
            if isinstance(err, bytes):
                err = err.decode("utf-8", "ignore")
            return subprocess.CompletedProcess(exc.cmd, 124, stdout=(out or ""),
                                               stderr=(err or f"timeout after {timeout_s}s"))
        if check and cp.returncode != 0:
            raise subprocess.CalledProcessError(cp.returncode, cp.args, cp.stdout, cp.stderr)
        return cp

    def shell_retry(self, serial: str, cmd: str, *, timeout_s: float, retries: int, retry_sleep_s: float,
                    tty: bool = False) -> str:
        last_err: Optional[Exception] = None
        attempts = max(1, retries + 1)
        for i in range(attempts):
            try:
                return self.shell(serial, cmd, timeout_s=timeout_s, tty=tty, check=True)
            except Exception as exc:
                last_err = exc
                if i + 1 < attempts:
                    time.sleep(max(0, retry_sleep_s))
        raise RuntimeError(str(last_err) if last_err else f"{self.name} shell_retry failed")


# ---------------------------------------------------------------- 创建与绑定

_BOUND: Dict[str, Transport] = {}


def create_transport(name: str, cfg: Optional[Mapping[str, Any]] = None) -> Transport:
    if name not in TRANSPORT_REGISTRY:
        raise TransportError(f"未知传输 {name!r}。已注册: {sorted(TRANSPORT_REGISTRY)}")
    return TRANSPORT_REGISTRY[name](cfg)


def bind(serial: str, transport: Transport) -> Transport:
    _BOUND[serial] = transport
    return transport


def unbind(serial: Optional[str] = None) -> None:
    if serial is None:
        _BOUND.clear()
    else:
        _BOUND.pop(serial, None)


def for_serial(serial: str) -> Transport:
    try:
        return _BOUND[serial]
    except KeyError:
        raise TransportError(
            f"设备 {serial!r} 还没有绑定传输：入口（runner / expf check|apply|sample）应先调用 "
            f"transport.setup(config, serial)。已绑定: {sorted(_BOUND) or '无'}") from None


def wait_online(serial: str, *, timeout_s: float = 300, poll_s: float = 5,
                stop_event: Any = None) -> bool:
    """Wait until the bound transport reports the device online.

    Transport-agnostic: adb checks adb state, ssh checks a command, local is
    always online. Returns False on timeout or stop request.
    """
    t = for_serial(serial)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        try:
            if t.is_online(serial):
                return True
        except Exception:
            pass
        time.sleep(poll_s)
    return False


def transport_from_config(cfg: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """从输入配置取 (传输名, 传输参数)。

    `config.transport` 写成 {"name": "ssh", ...参数}；没写就用平台的默认传输（平台声明的 `transports` 的第一个）。
    """
    conf = (cfg.get("config") or cfg) if isinstance(cfg, Mapping) else {}
    block = conf.get("transport")
    if isinstance(block, Mapping) and block.get("name"):
        return str(block["name"]), {k: v for k, v in block.items() if k != "name"}
    return default_transport_for(conf), {}


def default_transport_for(conf: Mapping[str, Any]) -> str:
    """配置所选平台的默认传输；平台没声明（第三方旧平台）按 adb，与此前的行为一致。"""
    import exp_framework.platform  # noqa: F401  (注册副作用)
    from exp_framework.experiment.platform import PLATFORM_REGISTRY
    pname = (conf.get("exp_ctx") or {}).get("platform")
    cls = PLATFORM_REGISTRY.get(pname)
    options = tuple(getattr(cls, "transports", ()) or ("adb",))
    return options[0]


def use(serial: str, name: str = "adb", cfg: Optional[Mapping[str, Any]] = None, *, privilege: bool = False) -> Transport:
    """显式创建传输、检查可用、绑定到 serial（独立脚本 tools/* 用；privilege=True 同时探测特权）。"""
    t = create_transport(name, cfg)
    t.ensure_available()
    bind(serial, t)
    if privilege:
        t.ensure_privilege(serial)
    return t


def setup(cfg: Mapping[str, Any], serial: str) -> Transport:
    """入口调用：按配置创建传输、检查本机工具可用、绑定到 serial。"""
    name, settings = transport_from_config(cfg)
    return use(serial, name, settings)


# ---------------------------------------------------------------- 顶层动作（调用点用这些；按设备标识分派）

def run(serial: str, cmd: str, *, check: bool = False, **kw) -> subprocess.CompletedProcess:
    """在设备侧执行一条命令，返回 CompletedProcess（超时抛 TimeoutExpired）。check=True：返回码非 0 抛 CalledProcessError。"""
    cp = for_serial(serial).run(serial, cmd, **kw)
    if check and cp.returncode != 0:
        raise subprocess.CalledProcessError(cp.returncode, cp.args, cp.stdout, cp.stderr)
    return cp


def shell(serial: str, cmd: str, **kw) -> str:
    return for_serial(serial).shell(serial, cmd, **kw)


def shell_root(serial: str, cmd: str, **kw) -> str:
    return for_serial(serial).shell_root(serial, cmd, **kw)


def shell_cp(serial: str, cmd: str, **kw) -> subprocess.CompletedProcess:
    return for_serial(serial).shell_cp(serial, cmd, **kw)


def shell_retry(serial: str, cmd: str, **kw) -> str:
    return for_serial(serial).shell_retry(serial, cmd, **kw)


def _checked(cp: subprocess.CompletedProcess, check: bool) -> subprocess.CompletedProcess:
    if check and cp.returncode != 0:
        raise subprocess.CalledProcessError(cp.returncode, cp.args, cp.stdout, cp.stderr)
    return cp


def push(serial: str, local, remote: str, *, check: bool = False, **kw) -> subprocess.CompletedProcess:
    """check=True：返回码非 0 抛 CalledProcessError（与 subprocess.run(check=True) 一致）。"""
    return _checked(for_serial(serial).push(serial, str(local), remote, **kw), check)


def pull(serial: str, remote: str, local, *, check: bool = False, **kw) -> subprocess.CompletedProcess:
    return _checked(for_serial(serial).pull(serial, remote, str(local), **kw), check)


def is_online(serial: str) -> bool:
    return for_serial(serial).is_online(serial)


def ensure_privilege(serial: str) -> None:
    for_serial(serial).ensure_privilege(serial)


def ensure_privilege_if_possible(serial: str) -> Optional[str]:
    """尽量拿到特权，成功返回 None；拿不到而传输允许降级时返回原因（并记成无特权模式）；adb 拿不到仍抛错。

    探测本身仍走模块级 `ensure_privilege`（单一入口：测试和外部代码 mock 它就能覆盖这条路径）。"""
    t = for_serial(serial)
    try:
        ensure_privilege(serial)
        return None
    except RuntimeError as exc:
        if not t.privilege_optional:
            raise
        t._set_no_privilege(serial)
        return str(exc)


def has_privilege(serial: str) -> bool:
    return for_serial(serial).has_privilege(serial)


def scratch_dir(serial: str) -> str:
    return for_serial(serial).scratch_dir


# ---------------------------------------------------------------- 内置传输 + 插件

from exp_framework.transport import adb as _adb      # noqa: E402,F401  (register side effect)
from exp_framework.transport import local as _local  # noqa: E402,F401
from exp_framework.transport import ssh as _ssh      # noqa: E402,F401

from exp_framework.experiment import pyplugins  # noqa: E402  (单文件 Python 插件，晚于内置加载以便报重名)

pyplugins.load("transport")

BUILTIN_TRANSPORTS = (_adb.AdbTransport, _local.LocalTransport, _ssh.SshTransport)

__all__ = ["Transport", "TransportError", "register_transport", "TRANSPORT_REGISTRY", "create_transport", "bind", "unbind",
           "for_serial", "setup", "use", "transport_from_config", "default_transport_for", "run", "shell", "shell_root",
           "shell_cp", "shell_retry", "push", "pull", "is_online", "ensure_privilege", "scratch_dir"]
