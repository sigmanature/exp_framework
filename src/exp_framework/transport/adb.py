"""adb 传输：主机控制安卓设备（USB 或无线 adb）。

由原来的 utils/adb_utils.py 搬来，命令行与行为保持逐字不变（tests/test_transport_adb.py 锁住构造出的 argv）：
  - 普通 shell：`adb -s S shell <cmd>`；tty：`adb -s S shell -t -t <cmd>`（伪终端，部分设备 sysfs 写必须）
  - root 直接模式（adbd 已是 root）：同普通 shell，tty 忽略
  - root su 模式：`adb -s S shell su -c <引用后的 cmd>`；tty 时 `adb -s S shell -t -t "su -c <引用后的 cmd>"`
特权模式按设备序列号记在传输实例上（不再是模块级全局重绑）。

只属于 Android 的 logcat 流留在本模块（`start_logcat_stream`），要求该设备绑定的是 adb 传输。
"""
from __future__ import annotations

import os
import pty
import select
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Callable, Dict, List, Optional, Sequence

from exp_framework.transport import Transport, TransportError, for_serial, register_transport


def run_command(
    cmd: Sequence[str],
    *,
    timeout_s: float = 60,
    check: bool = False,
    capture_output: bool = True,
    text: bool = True,
    stop_event: Optional[object] = None,
) -> subprocess.CompletedProcess:
    """统一命令执行入口；stop_event 非 None 时事件化（置位立即 terminate）。

    标准输入一律是 /dev/null：`adb shell` 会把调用者的 stdin 转发到设备端，从终端跑 `expf check` 时
    会悄悄吃掉键盘输入（契约测试 test_commands_do_not_consume_the_callers_stdin 抓到的）。"""
    if stop_event is not None:
        from exp_framework.utils.signal_utils import run_interruptible
        return run_interruptible(
            stop_event, list(cmd), timeout_s=timeout_s, check=check,
            capture_output=capture_output, text=text, stdin=subprocess.DEVNULL)
    return subprocess.run(
        list(cmd),
        timeout=timeout_s,
        check=check,
        capture_output=capture_output,
        text=text,
        stdin=subprocess.DEVNULL,
    )


def run_with_pty(cmd: Sequence[str], *, timeout_s: float = 60) -> subprocess.CompletedProcess:
    """Run a command with a pseudo-tty attached and return combined output in stdout.

    Some Android devices require an interactive TTY for `adb shell -t -t su -c ...`
    to make sysfs writes succeed.
    """

    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(list(cmd), stdin=slave_fd, stdout=slave_fd, stderr=slave_fd, close_fds=True)
    os.close(slave_fd)

    chunks: List[bytes] = []
    deadline = time.time() + timeout_s

    try:
        while True:
            if time.time() > deadline:
                proc.kill()
                proc.wait(timeout=5)
                raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout_s)

            ready, _, _ = select.select([master_fd], [], [], 0.2)
            if master_fd in ready:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    data = b""
                if data:
                    chunks.append(data)
                elif proc.poll() is not None:
                    break

            if proc.poll() is not None and master_fd not in ready:
                break
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass

    stdout = b"".join(chunks).decode("utf-8", "ignore")
    return subprocess.CompletedProcess(list(cmd), proc.returncode or 0, stdout=stdout, stderr="")


@register_transport("adb")
class AdbTransport(Transport):
    description = "适用于主机控制安卓设备测试（USB 或无线 adb）"
    scratch_dir = "/data/local/tmp"
    params = {"adb_bin": {"type": "string", "default": "adb",
                          "description": "adb 可执行文件（默认走 PATH 里的 adb）"},
              "su_bin": {"type": "string", "default": "su",
                         "description": "设备侧 su 路径/命令。部分 Magisk 设备（如 Pixel 6 user 构建）的 su 不在 adb shell 的 PATH 里，"
                                        "需要写成 /debug_ramdisk/su"}}

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self._mode: Dict[str, str] = {}        # 设备序列号 -> "direct"（adbd 已是 root）| "su"

    def base(self, serial: str) -> List[str]:
        return [self.cfg["adb_bin"], "-s", serial]

    # ---------------- 原语 ----------------

    def run(self, serial, cmd, *, root=False, tty=False, timeout_s=30, stop_event=None):
        base = self.base(serial)
        mode = self._mode_of(serial) if root else None
        if mode == "su":
            return self._run_su(serial, cmd, tty=tty, timeout_s=timeout_s, stop_event=stop_event)
        if tty and not root:        # root 直接模式忽略 tty（与此前 _shell_root_direct 一致）
            return run_with_pty(base + ["shell", "-t", "-t", cmd], timeout_s=timeout_s)
        # Avoid extra `sh -c` layer for argv-style tools such as `input`/`wm`.
        return run_command(base + ["shell", cmd], timeout_s=timeout_s, check=False, stop_event=stop_event)

    def _run_su(self, serial, cmd, *, tty=False, timeout_s=30, stop_event=None):
        """su 模式：adb shell su -c '<cmd>'（cmd 整体单引号引用）。

        注意：不能包一层 `sh -c`（su -c sh -c 'cmd'）——magisk su 的 -c 只取紧跟的一个参数作为命令，
        `sh` 会被当作命令执行而 'cmd' 被忽略，输出为空。tty 时用交互 TTY（部分设备 sysfs 写必须 -t -t + pty 才能成功）。
        """
        quoted = shlex.quote(cmd)
        base = self.base(serial)
        su = str(self.cfg.get("su_bin") or "su")
        if tty:
            return run_with_pty(base + ["shell", "-t", "-t", f"{su} -c {quoted}"], timeout_s=timeout_s)
        return run_command(base + ["shell", su, "-c", quoted], timeout_s=timeout_s, check=False, stop_event=stop_event)

    def push(self, serial, local, remote, *, timeout_s=60, stop_event=None):
        return run_command(self.base(serial) + ["push", str(local), remote], timeout_s=timeout_s, check=False,
                           stop_event=stop_event)

    def pull(self, serial, remote, local, *, timeout_s=60, stop_event=None):
        return run_command(self.base(serial) + ["pull", remote, str(local)], timeout_s=timeout_s, check=False,
                           stop_event=stop_event)

    def device_info(self) -> List[Dict[str, str]]:
        """`adb devices -l` 的结构化结果：每台在线设备一个 dict（serial/state/product/model/device/usb/…）。

        UI 用 product（设备代号，如 oriole / raven）判断平台，不用序列号或 model 猜。
        """
        cp = run_command([self.cfg["adb_bin"], "devices", "-l"], timeout_s=20, check=True)
        out: List[Dict[str, str]] = []
        for line in cp.stdout.splitlines():
            parts = line.split()
            if len(parts) < 2 or parts[1] != "device":
                continue
            info: Dict[str, str] = {"serial": parts[0], "state": parts[1]}
            for tok in parts[2:]:
                key, sep, value = tok.partition(":")
                if sep:
                    info[key] = value
            out.append(info)
        return out

    def devices(self) -> List[str]:
        cp = run_command([self.cfg["adb_bin"], "devices"], timeout_s=20, check=True)
        serials: List[str] = []
        for line in cp.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices"):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                serials.append(parts[0])
        return serials

    def is_online(self, serial):
        try:
            return serial in self.devices()
        except Exception:
            return False

    def ensure_available(self):
        try:
            run_command([self.cfg["adb_bin"], "version"], timeout_s=10, check=True)
        except Exception as e:
            raise RuntimeError("adb not found or not working in PATH") from e

    def check_connection(self, serial):
        lines = super().check_connection(serial)
        # 不探测 root：`adb root` 会重启设备上的 adbd，“测试连接”不能有这种副作用；真正跑实验时才探测
        return lines + ["未探测 root（adb root 会重启 adbd，测试连接不做有副作用的事）"]

    # ---------------- 权限 ----------------

    def _mode_of(self, serial: str) -> str:
        try:
            return self._mode[serial]
        except KeyError:
            raise TransportError(f"privilege mode not initialized on {serial}: "
                                 f"call transport.ensure_privilege(serial) first") from None

    def _id_uid0(self, serial: str) -> bool:
        """adb shell id 输出是否 uid=0（adbd 已 root）。"""
        try:
            out = self.shell(serial, "id", timeout_s=15, check=False)
        except Exception:
            return False
        return "uid=0" in out

    def _su_id_uid0(self, serial: str) -> bool:
        """su -c id 是否 uid=0（magisk/root su 可用）。tty 变体兜底。"""
        for tty in (False, True):
            try:
                cp = self._run_su(serial, "id", tty=tty, timeout_s=15)
            except Exception:
                continue
            if "uid=0" in (cp.stdout or ""):
                return True
        return False

    def ensure_privilege(self, serial: str) -> None:
        """探测权限模式并记在本传输上。顺序：
          1) adbd 已是 root（uid=0）          -> 直接模式
          2) adb root（adbd 重启后重连验证）  -> 直接模式
          3) su -c id uid=0                   -> su 模式
          4) 全部失败                          -> 抛错（实验早停）
        """
        base = self.base(serial)
        if self._id_uid0(serial):
            self._mode[serial] = "direct"
            return

        # 尝试 adb root（重启 adbd；user build 会失败）
        cp = run_command(base + ["root"], timeout_s=20, check=False)
        root_out = (cp.stdout or "") + (cp.stderr or "")
        if "cannot run as root in production" not in root_out:
            try:
                run_command(base + ["wait-for-device"], timeout_s=30, check=False)
            except Exception:
                pass
            time.sleep(1)
            if self._id_uid0(serial):
                self._mode[serial] = "direct"
                return

        if self._su_id_uid0(serial):
            self._mode[serial] = "su"
            return

        raise RuntimeError(
            f"no privilege mode available on {serial}: adb root refused "
            f"({root_out.strip()[:120]}) and su is not usable")


# ================= Android 专有：logcat 流 =================

@dataclass
class LogcatStreamHandle:
    """A logcat capture handle that can stream lines to a callback while saving to file."""

    proc: subprocess.Popen
    path: Path
    _fh: IO[str]
    _thread: threading.Thread
    _stop_event: threading.Event

    def stop(self) -> None:
        self._stop_event.set()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        try:
            self._thread.join(timeout=5)
        except Exception:
            pass
        try:
            self._fh.close()
        except Exception:
            pass


def start_logcat_stream(
    serial: str,
    out_dir: Path,
    *,
    clear_logcat: bool,
    filename: str = "logcat_all_threadtime.txt",
    line_callback: Optional[Callable[[str], None]] = None,
    stop_event: Optional[threading.Event] = None,
    filters: Optional[Sequence[str]] = None,
) -> LogcatStreamHandle:
    """Start `adb logcat` and write to file, optionally streaming each line to callback.

    `filters` 原样追加到 logcat 命令行（如 `["lowmemorykiller:V", "*:S"]`），
    由设备端 logcat 过滤后再传回主机——大日志实验只收自己关心的 tag 时用。

    This is useful when you want to detect log signatures (e.g., crashes) and stop early.
    """
    t = for_serial(serial)
    if not isinstance(t, AdbTransport):
        raise TransportError(f"logcat 流目前只支持 adb 传输，设备 {serial!r} 绑定的是 {t.name!r}")

    out_dir.mkdir(parents=True, exist_ok=True)
    logcat_path = out_dir / filename
    base = t.base(serial)
    if clear_logcat:
        run_command(base + ["logcat", "-c"], timeout_s=20, check=False)

    fh = logcat_path.open("w", encoding="utf-8")
    logcat_cmd = base + ["logcat", "-v", "threadtime", "-b", "all"]
    if filters:
        logcat_cmd += list(filters)
    proc = subprocess.Popen(
        logcat_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    internal_stop = threading.Event()
    external_stop = stop_event

    def _pump() -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if internal_stop.is_set() or (external_stop is not None and external_stop.is_set()):
                    break
                fh.write(line)
                if line_callback is not None:
                    try:
                        line_callback(line)
                    except Exception:
                        # Never let callback failures kill log capture.
                        pass
        finally:
            try:
                fh.flush()
            except Exception:
                pass

    th = threading.Thread(target=_pump, name=f"logcat_stream_{serial}", daemon=True)
    th.start()
    return LogcatStreamHandle(proc=proc, path=logcat_path, _fh=fh, _thread=th, _stop_event=internal_stop)
