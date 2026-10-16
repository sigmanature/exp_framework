"""local 传输：就在运行 expf 的这台机器上测试（“设备侧”就是本机）。

命令交给本机 POSIX sh 执行；root=True 时 uid 0 直接跑，否则用 `sudo -n`（免密 sudo）。
push / pull 是本机文件拷贝，语义与 adb 一致（目录拷进已存在的目标目录时落在 目标/末段名）。
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

from exp_framework.transport import Transport, TransportError, register_transport

def run_in_group(argv: List[str], *, timeout_s: float, stop_event: Optional[object] = None) -> subprocess.CompletedProcess:
    """在**自己的进程组**里执行；超时或 stop_event 置位时杀整个进程组（SIGTERM，2 秒后 SIGKILL）。

    本机传输的“设备侧”就是本机：只杀 sh 的话，它 fork 出的 sleep / 编译进程会继续跑，还攥着输出管道，
    调用者要等它们自己结束才能返回。超时 / 被中断一律抛 subprocess.TimeoutExpired（与其它传输一致）。
    """
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    deadline = time.monotonic() + timeout_s
    stopped = False
    while proc.poll() is None:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stopped = True
            break
        time.sleep(min(0.1, remaining))
    if stopped:
        for sig, grace in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                break
            try:
                proc.wait(timeout=grace)
                break
            except subprocess.TimeoutExpired:
                continue
    out, err = proc.communicate()
    if stopped:
        raise subprocess.TimeoutExpired(argv, timeout_s, output=out, stderr=err)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def copy_like_adb(src: str, dst: str) -> subprocess.CompletedProcess:
    """本机拷贝，语义同 adb push/pull：目录 → dst 已是目录时落在 dst/<末段名>，否则 dst 就是该目录；
    文件 → dst 是目录时落在其中，否则 dst 是目标文件名。失败不抛，返回 returncode=1 + stderr。"""
    args = ["cp", src, dst]
    try:
        s, d = Path(src), Path(dst)
        if s.is_dir():
            shutil.copytree(s, d / s.name if d.is_dir() else d, dirs_exist_ok=True)
        else:
            if not d.is_dir():
                d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d / s.name if d.is_dir() else d)
    except OSError as exc:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=f"{type(exc).__name__}: {exc}")
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


@register_transport("local")
class LocalTransport(Transport):
    description = "在运行 expf 的这台机器上直接测试"
    scratch_dir = "/tmp"
    params = {
        "scratch_dir": {"type": "string", "default": "/tmp",
                        "description": "设备侧暂存根目录（<scratch_dir>/expf/）；长实验请改持久盘"},
    }

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self.scratch_dir = self.cfg.get("scratch_dir") or "/tmp"

    params: dict = {}                   # 没有可调参数：写了任何参数都会被校验拒绝

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self._mode: Dict[str, str] = {}        # 设备标识 -> "direct"（uid 0）| "sudo"

    def run(self, serial, cmd, *, root=False, tty=False, timeout_s=30, stop_event=None):
        argv = ["sh", "-c", cmd]
        if root and self._mode_of(serial) == "sudo":
            argv = ["sudo", "-n"] + argv
        return run_in_group(argv, timeout_s=timeout_s, stop_event=stop_event)

    def push(self, serial, local, remote, *, timeout_s=60, stop_event=None):
        return copy_like_adb(local, remote)

    def pull(self, serial, remote, local, *, timeout_s=60, stop_event=None):
        return copy_like_adb(remote, local)

    def is_online(self, serial):
        return True

    def check_connection(self, serial):
        uname = os.uname()
        lines = ["本机", f"{uname.sysname} {uname.release}"]
        try:
            self.ensure_privilege(serial)
            lines.append(f"特权: {self._mode[serial]}")
        except RuntimeError as exc:
            lines.append(f"⚠ 特权不可用: {exc}")
        return lines

    def _mode_of(self, serial: str) -> str:
        try:
            return self._mode[serial]
        except KeyError:
            raise TransportError(f"privilege mode not initialized on {serial}: "
                                 f"call transport.ensure_privilege(serial) first") from None

    def ensure_privilege(self, serial):
        if os.geteuid() == 0:
            self._mode[serial] = "direct"
            return
        cp = run_in_group(["sudo", "-n", "true"], timeout_s=15)
        if cp.returncode == 0:
            self._mode[serial] = "sudo"
            return
        raise RuntimeError(
            "no privilege mode available on this machine: 当前不是 root，且 `sudo -n true` 失败"
            f"（{(cp.stderr or cp.stdout or '').strip()[:120]}）。需要免密 sudo（sudoers 里给该用户 NOPASSWD）才能写内核节点")
