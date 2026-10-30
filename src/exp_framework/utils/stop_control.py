"""后端设备端进程的通用停止/回收模型。

生命周期四段是所有 backend 共有的：

    request() -> wait_ack(grace) -> reclaim() -> residuals()

统一的是顺序、超时、幂等和"干净/需要回收"的判定；信号载体、ack 方式、
回收单位由 StopSpec 参数化。默认实现是"文件 token + DONE/ack + pid 文件"，
适合设备端长跑 runner；信号型（perfetto/simpleperf）覆写 request/reclaim 即可。

设计约束（来自真实 bug，别再踩）：
- 所有调用点只能走本模型；不要在别处写死 stop 文件路径（曾经因此让设备端
  收不到停止信号，且 force_kill 后 DONE 永不出现，等待循环永久空转）。
- reclaim 之后必须清掉 token，避免下一次 run 一启动就"看到停止信号"。
"""
from __future__ import annotations

import shlex
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence

from exp_framework import transport


@dataclass
class StopSpec:
    """停止模型的声明式参数（每 backend 一份，通常按 run 重新构造）。

    token        设备端停止信号文件（touch 它 = 请求退出）
    ack          设备端完成/确认文件（存在 = 已干净退出）
    pidfile      设备端 runner pid 文件（回收时优先按它精确 kill）
    kill_cmd     自定义回收命令；为空时按 pidfile kill，无 pidfile 则报错
    residual_cmd 残留检查命令；输出非空 = 有残留
    grace_s      request 之后等 ack 的默认窗口（秒）
    poll_s       wait_ack 的轮询间隔（秒）
    use_root     走 shell_root 还是 shell（Android 设备通常需要 root）
    """

    token: str
    ack: Optional[str] = None
    pidfile: Optional[str] = None
    kill_cmd: Optional[str] = None
    residual_cmd: Optional[str] = None
    grace_s: float = 5.0
    poll_s: float = 0.5
    use_root: bool = True


class StopModel:
    """默认实现：文件 token 软停 -> 有界等 ack -> pid 精确回收 -> 残留检查。"""

    def __init__(self, serial: str, spec: StopSpec,
                 shell: Optional[Callable[[str], str]] = None,
                 log: Callable[[str], None] = print):
        self.serial = serial
        self.spec = spec
        self._log = log
        self._shell = shell or self._device_shell

    # ---------------------------------------------------------------- 底层
    def _device_shell(self, cmd: str) -> str:
        fn = transport.shell_root if self.spec.use_root else transport.shell
        try:
            return str(fn(self.serial, cmd, timeout_s=15, check=False) or "")
        except Exception:
            return ""

    def _q(self, path: str) -> str:
        return shlex.quote(path)

    # ---------------------------------------------------------------- 四段
    def request(self) -> None:
        """发停止信号（幂等、尽力而为）。"""
        self._shell(f"touch {self._q(self.spec.token)}")

    def ack_present(self) -> bool:
        """是否已干净退出：ack 文件存在，或（无 ack 时）pid 已消失。"""
        if self.spec.ack:
            out = self._shell(
                f"[ -e {self._q(self.spec.ack)} ] && echo yes").strip()
            return out == "yes"
        if self.spec.pidfile:
            pid = self._shell(
                f"cat {self._q(self.spec.pidfile)} 2>/dev/null").strip()
            if not pid.isdigit():
                return True
            alive = self._shell(
                f"kill -0 {pid} 2>/dev/null && echo yes").strip()
            return alive != "yes"
        return False

    def wait_ack(self, grace_s: Optional[float] = None,
                 stop_event=None) -> bool:
        """在 grace 窗口内有界等待 ack；返回是否干净退出。"""
        deadline = time.monotonic() + float(
            self.spec.grace_s if grace_s is None else grace_s)
        while time.monotonic() < deadline:
            if self.ack_present():
                return True
            if stop_event is not None:
                if stop_event.wait(self.spec.poll_s):
                    # 再次请求退出（可能刚过一轮循环检查），继续等剩余窗口
                    self.request()
            else:
                time.sleep(self.spec.poll_s)
        return self.ack_present()

    def reclaim(self) -> str:
        """强制回收设备端进程并清 token；返回执行结果（日志/证据用）。"""
        if self.spec.kill_cmd:
            cmd = self.spec.kill_cmd
        elif self.spec.pidfile:
            cmd = (f'pid=$(cat {self._q(self.spec.pidfile)} 2>/dev/null); '
                    'if [ -n "$pid" ]; then kill -9 "$pid" 2>/dev/null; '
                    'echo "killed pid=$pid"; else echo "no pid file"; fi')
        else:
            cmd = 'echo "no kill target configured"'
        out = self._shell(f"{cmd}; rm -f {self._q(self.spec.token)}").strip()
        if out:
            self._log(f"[{self.serial}] stop reclaim: {out}")
        return out

    def residuals(self) -> List[str]:
        if not self.spec.residual_cmd:
            return []
        out = self._shell(self.spec.residual_cmd).strip()
        return [out.splitlines()[0][:120]] if out else []

    # ---------------------------------------------------------------- 组合
    def cleanup(self, grace_s: Optional[float] = None) -> List[str]:
        """收尾：软停 -> 等 ack -> 不干净则回收 -> 残留检查。"""
        self.request()
        if not self.wait_ack(grace_s):
            self.reclaim()
        else:
            self._shell(f"rm -f {self._q(self.spec.token)}")
        return self.residuals()

    def reclaim_after(self, grace_s: Optional[float] = None) -> None:
        """软停 + 有界等待 + 强制回收（信号路径的 force 语义）。"""
        self.request()
        if not self.wait_ack(grace_s):
            self.reclaim()
