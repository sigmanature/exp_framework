"""进程入口的启停与回收（host / device 同一套接口）。

exec_proc 面向「后台启动一个可执行入口 → 之后停止它 → 回收它的工作目录」这一
类需求：调用方只需给出 runs_on、serial、逻辑名 name 与入口 argv，本模块负责在
host 用独立会话的子进程、在 device 经 adb（root shell + setsid）拉起，并把
pid、stdout、退出码统一落到工作目录下的 pid / stdout.log / exit_code 三个文件，
供上层采样器/后端查询与回收。
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from exp_framework import transport



def device_root(serial: str) -> str:
    """设备侧放各工具工作目录的根：传输的暂存目录下的 expf/（adb: /data/local/tmp/expf；ssh、本机: /tmp/expf）。"""
    return f"{transport.scratch_dir(serial)}/expf"

# host 进程句柄表：key = host workdir，value = 已启动的 Popen。
_HOST_PROCS: Dict[str, subprocess.Popen] = {}
# workdir -> 事件：回收线程**写完 exit_code 文件之后**才 set。host 进程的“已死”以它为准：
# 以前 is_alive 在进程变僵尸的瞬间就返回 False，而 exit_code 由回收线程稍后写——两者之间的窗口里
# read_exit_code 读到 None，packaged 后端会把一个成功退出(0)的脚本判成“退出码 None = 失败”（偶发竞态）。
_HOST_DONE: Dict[str, threading.Event] = {}

# shell 引用（device 端命令拼装统一走它）。
q = shlex.quote


@dataclass(frozen=True)
class ProcHandle:
    """一个已启动进程的定位信息（host 本地目录 / device 远端目录同构）。"""

    name: str
    runs_on: str
    serial: str
    workdir: str
    pidfile: str
    logfile: str
    exitfile: str


def build_argv(params: Mapping[str, Any],
               schema: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[str]:
    """把参数字典转成命令行参数列表（返回原始字符串，不做 shell 引用）。

    跳过 key=="enabled" 与值为 None 的项；bool 只产出 flag（False 省略）；
    list/tuple 非空时合并为逗号分隔的单参数；其余按 "flag 值" 输出。
    """
    argv: List[str] = []
    for key, value in params.items():
        if key == "enabled" or value is None:
            continue
        flag = "--" + key
        if schema:
            spec = schema.get(key)
            if spec and spec.get("flag"):
                flag = spec["flag"]
        if isinstance(value, bool):
            if value:
                argv.append(flag)
        elif isinstance(value, (list, tuple)):
            if value:
                argv.extend([flag, ",".join(str(item) for item in value)])
        else:
            argv.extend([flag, str(value)])
    return argv


# 入口退出后给组内其余成员的收尾宽限上限（秒）。组里没有别的成员就立即结束（见 _COUNT_OTHERS），
# 只有真有成员还在时才等，到期无条件清场。必须小于 stop() 里 INT 的等待（15s），否则会被误升级。
GRACE_S = 3

# 设备端 shell 函数：数“本进程组里除我之外的存活成员”，结果放进 $OTHERS。
# 只用 shell 内建扫 /proc/*/stat（不产生管道/子 shell/外部进程），所以不会把“数数的自己”算进组里
# ——曾试过 `ps | awk | wc`，数出的成员含管道自身的进程（真机 1A：2 个 sleep 数成 6 个），不可靠。
# 取 stat 第 3 个字段之后（pgrp 在 ") " 之后的第 3 个字段：state ppid pgrp），用 `##*) ` 贪婪去掉 comm，
# comm 含空格/括号也不会错位；僵尸（Z）不算存活。开销随整机进程数线性增长（1A 约 770 个进程，每次约 0.1s）。
_COUNT_OTHERS = (
    'others() { OTHERS=0; for f in /proc/[0-9]*/stat; do '
    '{ read -r l < "$f"; } 2>/dev/null || continue; r=${l##*) }; set -- $r; '
    '[ "$1" = Z ] && continue; [ "$3" = "$$" ] || continue; '
    '[ "$f" = "/proc/$$/stat" ] && continue; OTHERS=$((OTHERS+1)); done; }; ')


# 设备端 shell 函数：把系统运行时间（/proc/uptime，精度 0.01s）读成整数厘秒放进 $T。纯内建（read + 参数展开），
# 不产生进程，所以也不会被 _COUNT_OTHERS 数到。宽限按**墙钟**算而不是“检查几次”：每次检查要花扫描时间
# （进程多的机器上约 0.1s），按次数算的话实际等待会比声明的宽限长出一截。
_TNOW = 'tnow() { read u _ < /proc/uptime; T=${u%.*}${u#*.}; }; '


def device_wrapper(pidfile: str, logfile: str, exitfile: str, entry_name: str,
                   args_str: str, grace_s: int = GRACE_S) -> str:
    """设备端包装 shell（`setsid sh -c` 的脚本体）。

    停止是对**整个进程组**发信号（为的是杀掉脚本派生的子孙进程）。设计要点：
      - 外层 shell 忽略 INT/TERM/HUP，只负责等待 + 记录退出码。否则它会和脚本一起被杀，
        `echo $? > exit_code` 来不及执行（真机 1A 实测：信号终止时 exit_code 缺失）。
      - 入口在子 shell 里先 `trap -` 恢复默认处置再 exec——“忽略”会被子进程继承，
        不恢复的话脚本自己的 `trap ... INT` 会失效。
      - 入口退出、写完 exit_code 后，**每 0.2s 数一次组内其余成员，没有就立即结束，最多等 grace_s 秒**，
        到期仍有成员就 `kill -s KILL 0` 整组清场：整组 INT 的模型是入口和子孙同时收尾，入口先退时
        子孙可能还在落盘，立刻 KILL 会截断它们的产物；而忽略 INT 的后台子进程（POSIX 规定非交互 shell 里
        `cmd &` 忽略 SIGINT，dash 如此）会在入口退出后变成孤儿，stop()/residuals 只看组长，发现不了。
        自然退出且没有遗留的常见情形不多等一秒（以前是无条件 sleep 3）。
      - 清场前确认自己是进程组组长（`/proc/$$/stat` 的 pgrp 等于 `$$`）：`kill -KILL 0` 打给调用者所在的
        整个进程组，没有 setsid 就会误杀调用方；不是组长则只记录退出码，不等待也不清场。
      - 外层在清场前一直活着，所以主机侧“等组长死”天然等到清场结束；
        且补刀由组内成员自己做——组内还有成员时组号被内核保留，没有 pgid 复用误杀的窗口。
    KILL 无法被忽略，升级到 KILL 时外层照样会死、退出码缺失（read_exit_code 返回 None）。
    """
    grace_cs = max(0, int(grace_s)) * 100
    return (f"trap '' INT TERM HUP; echo $$ > {q(pidfile)}; "
            f"( trap - INT TERM HUP; exec ./{q(entry_name)} {args_str} ) "
            f"> {q(logfile)} 2>&1; echo $? > {q(exitfile)}; "
            + _COUNT_OTHERS + _TNOW +
            # 取 /proc/$$/stat 第 5 个字段（pgrp）而不是 `ps -o PGID`：procps 不认大写 PGID（本机实测），
            # toybox 认——/proc 两边都有。$$ 是 sh，comm 不含空格，字段不会错位。
            'G=$(cut -d" " -f5 /proc/$$/stat 2>/dev/null); '
            'if [ "$G" = "$$" ]; then '
            + (
                # grace=0：不等不扫，直接清场（扫描本身要几十到几百毫秒，“立即”就不立即了）
                'kill -s KILL 0; ' if grace_cs == 0 else
                f'tnow; end=$((T+{grace_cs})); '
                'while :; do others; [ $OTHERS -eq 0 ] && break; tnow; [ $T -ge $end ] && break; sleep 0.2; done; '
                'others; if [ $OTHERS -gt 0 ]; then kill -s KILL 0; fi; ') +
            'fi')


def start(runs_on: str, serial: str, name: str, entry: Path,
          argv: Sequence[str], env: Optional[Mapping[str, str]] = None,
          assets: Sequence[Path] = ()) -> ProcHandle:
    """后台启动 entry：host 起本地子进程，device 推送后经 adb 用 setsid 拉起。

    host 另起 daemon 线程，等进程退出后把退出码写入 exit_code 文件。
    """
    if runs_on not in ("host", "device"):
        raise ValueError(f"runs_on 必须是 host 或 device，得到 {runs_on!r}")
    entry = Path(entry)
    if not entry.is_file():
        raise FileNotFoundError(str(entry))

    if runs_on == "host":
        parent = tempfile.mkdtemp(prefix="expf_")
        workdir = os.path.join(parent, name)
        os.makedirs(workdir)
        pidfile = f"{workdir}/pid"
        logfile = f"{workdir}/stdout.log"
        exitfile = f"{workdir}/exit_code"
        proc_env = os.environ.copy()
        proc_env.update(env or {})
        proc_env["EXPF_OUT"] = workdir
        proc_env["EXPF_SERIAL"] = serial
        with open(logfile, "wb") as log:
            proc = subprocess.Popen(
                [str(entry), *argv],
                cwd=workdir,
                env=proc_env,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        with open(pidfile, "w", encoding="utf-8") as fp:
            fp.write(str(proc.pid) + "\n")
        _HOST_PROCS[workdir] = proc
        done = _HOST_DONE[workdir] = threading.Event()
        threading.Thread(target=_write_exit_code,
                         args=(proc, exitfile, done), daemon=True).start()
        return ProcHandle(name, runs_on, serial, workdir, pidfile, logfile, exitfile)

    workdir = f"{device_root(serial)}/{name}"
    # 先清扫上一次遗留的同名进程再删目录：崩溃/被 kill -9 的 runner 没机会收尾，
    # 旧 pidfile 是回收它们的唯一句柄，rm -rf 之后就永远丢了（孤儿一直占着设备）。
    stale = residuals("device", serial, name)
    if stale:
        print(f"[{serial}] exec_proc: 启动 {name} 前发现上次遗留进程 {stale}，先清扫", file=sys.stderr)
        cleanup("device", serial, name)
    # root 建目录后必须放开写权限：ssh 传输的 shell_root 用 sudo 变成 root，而
    # push 走 scp（非 root，见 transport.ssh.push），否则 scp 写 root 属主的目录会 Permission denied
    # （adb 的 /data/local/tmp 本来是 shell 可写，所以这条路径以前没暴露）。scratch 在 /tmp，放宽无碍。
    transport.shell_root(
        serial, f"rm -rf {q(workdir)}; mkdir -p {q(workdir)}; "
                f"chmod 0777 {q(device_root(serial))} {q(workdir)}",
        timeout_s=30, check=False)
    pushed = transport.push(serial, entry, f"{workdir}/{entry.name}", timeout_s=120)
    if pushed.returncode != 0:
        raise RuntimeError(f"push 失败: {pushed.stderr.strip()}")
    transport.shell_root(
        serial, f"chmod 755 {q(workdir + '/' + entry.name)}",
        timeout_s=30, check=False)
    for asset in assets:
        asset = Path(asset)
        pushed = transport.push(serial, asset, f"{workdir}/{asset.name}",
                                timeout_s=180)
        if pushed.returncode != 0:
            raise RuntimeError(f"push asset 失败 {asset.name}: {pushed.stderr.strip()}")
        transport.shell_root(
            serial, f"chmod 755 {q(workdir + '/' + asset.name)}",
            timeout_s=30, check=False)
    pidfile = f"{workdir}/pid"
    logfile = f"{workdir}/stdout.log"
    exitfile = f"{workdir}/exit_code"
    args_str = " ".join(q(a) for a in argv)
    inner = device_wrapper(pidfile, logfile, exitfile, entry.name, args_str)
    env_all = {"EXPF_OUT": workdir, "EXPF_SERIAL": serial, **(env or {})}
    envs = "".join(f"{k}={q(v)} " for k, v in env_all.items())
    cmd = f"cd {q(workdir)} && ({envs}setsid sh -c {q(inner)} </dev/null >/dev/null 2>&1 &)"
    transport.shell_root(serial, cmd, timeout_s=30, check=False)
    return ProcHandle(name, runs_on, serial, workdir, pidfile, logfile, exitfile)


def _write_exit_code(proc: subprocess.Popen, exitfile: str, done: threading.Event) -> None:
    """host 回收线程：wait 后把退出码写盘（负值信号码原样写），写完才 set done。"""
    code = proc.wait()
    try:
        with open(exitfile, "w", encoding="utf-8") as fp:
            fp.write(str(code) + "\n")
    except OSError:
        pass
    finally:
        done.set()


def read_pid(handle: ProcHandle) -> Optional[int]:
    """读取 pid 文件；内容不是纯整数时返回 None。"""
    return _read_number(handle, handle.pidfile)


def read_exit_code(handle: ProcHandle) -> Optional[int]:
    """读取退出码文件；尚未写出或内容非法时返回 None。"""
    return _read_number(handle, handle.exitfile)


def _read_number(handle: ProcHandle, path: str) -> Optional[int]:
    if handle.runs_on == "host":
        try:
            with open(path, "r", encoding="utf-8") as fp:
                text = fp.read()
        except OSError:
            return None
    else:
        text = transport.shell_root(
            handle.serial, f"cat {q(path)} 2>/dev/null", timeout_s=15, check=False)
    return _parse_int(text)


def _parse_int(text: Optional[str]) -> Optional[int]:
    s = (text or "").strip()
    if not s:
        return None
    body = s[1:] if s.startswith("-") else s
    if body.isdigit():
        return int(s)
    return None


class LogTail:
    """按“完整行”增量读取进程的 stdout.log（前台实时回显用）。

    host：按字节偏移读本地文件；device：按行号 `tail -n +K` 读设备文件——不做字节算术，
    所以不会把多字节 UTF-8 字符从中间截断。未写完的最后一行先留着，下次补全后再给出；
    `final=True`（进程已退出）时连不完整的最后一行也一并给出。读不到（文件还没出现/adb 抖动）返回空，
    不抛：回显是附带功能，不能因为它拖垮实验。设备端每次读都要在设备上从头数行，日志巨大时有开销，
    所以调用方应降低设备端的轮询频率（packaged 后端设备端每 2 秒一次）。
    """

    def __init__(self, handle: ProcHandle):
        self.h = handle
        self._off = 0          # host：已读字节
        self._lines = 0        # device：已给出的完整行数
        self._buf = b""        # host：不完整的最后一行（保留**字节**：多字节字符可能正好被截断，解码只对完整行做）

    def read(self, final: bool = False) -> List[str]:
        if self.h.runs_on == "host":
            return self._read_host(final)
        return self._read_device(final)

    def _read_host(self, final: bool) -> List[str]:
        try:
            with open(self.h.logfile, "rb") as fp:
                fp.seek(self._off)
                data = fp.read()
        except OSError:
            data = b""
        self._off += len(data)
        parts = (self._buf + data).split(b"\n")
        self._buf = parts.pop()                      # 最后一段：以换行结尾则为 b""，否则是不完整行
        if final and self._buf:
            parts.append(self._buf)
            self._buf = b""
        return [ln.decode("utf-8", errors="replace").rstrip("\r") for ln in parts]

    def _read_device(self, final: bool) -> List[str]:
        try:
            out = transport.shell_root(
                self.h.serial, f"tail -n +{self._lines + 1} {q(self.h.logfile)} 2>/dev/null",
                timeout_s=15, check=False) or ""
        except Exception:                            # adb 抖动：下次再读，不影响实验
            return []
        if not out:
            return []
        parts = out.split("\n")
        tail = parts.pop()                           # 以换行结尾 → ""；否则是不完整行
        lines = list(parts)
        self._lines += len(lines)
        if final and tail:
            lines.append(tail)
            self._lines += 1
        return [ln.rstrip("\r") for ln in lines]


def is_alive(handle: ProcHandle) -> bool:
    """进程是否还活着（host 额外排除僵尸态；device 用 kill -0 探测）。"""
    pid = read_pid(handle)
    if pid is None:
        return False
    if handle.runs_on == "host":
        done = _HOST_DONE.get(handle.workdir)
        if done is not None:
            return not done.is_set()          # 已死 ⇔ 回收线程已写完 exit_code，二者不可能错位
        # 不是本进程 start 出来的（例如 runner 重启后只剩 pidfile）：退回 /proc 探测
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as fp:
                stat = fp.read()
        except OSError:
            return True
        # 进程名可能含空格/括号，状态字段取最后一个 ')' 之后的第一个字段。
        tail = stat[stat.rfind(")") + 1:].split()
        if tail and tail[0] == "Z":
            return False
        return True
    out = transport.shell_root(
        handle.serial, f"kill -0 {pid} 2>/dev/null && echo alive",
        timeout_s=15, check=False)
    return "alive" in out


def stop(handle: ProcHandle, signal_name: str = "INT", timeout_s: float = 15.0,
         term_wait_s: float = 5.0, poll_s: float = 0.2) -> Dict[str, Any]:
    """按信号序列优雅停止，必要时升级：先 signal_name，再 TERM，最后 KILL。"""
    if signal_name not in ("INT", "TERM", "KILL", "HUP"):
        raise ValueError(
            f"signal_name 必须是 INT/TERM/KILL/HUP，得到 {signal_name!r}")
    if not is_alive(handle):
        return {"signal": None, "exited": True, "exit_code": read_exit_code(handle)}
    seq: List[str] = []
    for sig in (signal_name, "TERM", "KILL"):
        if sig not in seq:
            seq.append(sig)
    waits = (timeout_s, term_wait_s, 5.0)
    last_signal: Optional[str] = None
    for index, sig in enumerate(seq):
        _send_signal(handle, sig)
        last_signal = sig
        if _wait_dead(handle, waits[index], poll_s):
            break
    return {"signal": last_signal, "exited": not is_alive(handle),
            "exit_code": read_exit_code(handle)}


def _send_signal(handle: ProcHandle, sig: str) -> None:
    if handle.runs_on == "host":
        pid = read_pid(handle)
        if pid is None:
            return
        signum = getattr(signal, "SIG" + sig)
        try:
            os.killpg(pid, signum)
        except ProcessLookupError:
            pass
        except (PermissionError, OSError):
            try:
                os.kill(pid, signum)
            except ProcessLookupError:
                pass
    else:
        transport.shell_root(
            handle.serial,
            _device_is_ours(handle.workdir) +
            f'if [ "$OURS" = 1 ]; then kill -s {sig} -- -$P 2>/dev/null || kill -s {sig} $P 2>/dev/null; fi; true',
            timeout_s=15, check=False)


def _wait_dead(handle: ProcHandle, wait_s: float, poll_s: float) -> bool:
    """在 wait_s 秒内每 poll_s 秒轮询一次 is_alive；一旦不活立即返回 True。"""
    deadline = time.monotonic() + wait_s
    while True:
        if not is_alive(handle):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)


def collect(handle: ProcHandle, local_dir: Path) -> List[str]:
    """把工作目录拷回本地；返回 dest 下所有文件相对 dest 的 posix 路径（排序）。

    **调用顺序约定：先 read_exit_code / stop，后 collect。** host 模式下进程已死时 collect 会删掉源目录
    （含 exit_code 文件），之后该 handle 就不能再读退出码了（退出码已随产物拷到 dest/exit_code）。"""
    dest = Path(local_dir) / handle.name
    if handle.runs_on == "host":
        shutil.copytree(handle.workdir, dest, dirs_exist_ok=True)
        # 已拷贝到结果目录；进程已死时源（mkdtemp 的 /tmp/expf_xxxx）不再有用，不删就是每次运行泄漏一个目录。
        # 进程还活着（中途 collect）则保留，它还在往里写。
        if not is_alive(handle):
            shutil.rmtree(Path(handle.workdir).parent, ignore_errors=True)
            _HOST_PROCS.pop(handle.workdir, None)
            _HOST_DONE.pop(handle.workdir, None)
    else:
        Path(local_dir).mkdir(parents=True, exist_ok=True)
        pulled = transport.pull(handle.serial, handle.workdir, local_dir, timeout_s=300)
        if pulled.returncode != 0:
            raise RuntimeError(f"pull 失败: {pulled.stderr.strip()}")
    if not dest.exists():
        return []
    files = [p.relative_to(dest).as_posix()
             for p in dest.rglob("*") if p.is_file()]
    return sorted(files)


def _device_is_ours(workdir: str) -> str:
    """shell 片段：`P` 是 pidfile 里的号码；仅当 /proc/$P/cmdline 含本包 workdir 时 OURS=1。

    pidfile 可能陈旧（上次的进程早已死光，号码被无关进程复用）。直接 `kill -- -$P` 会误杀。
    wrapper 的 `sh -c` 命令行里含有它的 pidfile/logfile/exitfile 路径（都在 workdir 下），
    无关进程不含（真机 1A 实测 /proc/<pid>/cmdline 可读）。"""
    pidfile = f"{workdir}/pid"
    return (f'P=$(cat {q(pidfile)} 2>/dev/null); OURS=0; '
            f'if [ -n "$P" ] && tr "\\0" " " < /proc/$P/cmdline 2>/dev/null | grep -qF {q(workdir)}; '
            f'then OURS=1; fi; ')


def cleanup(runs_on: str, serial: str, name: str) -> None:
    """只杀进程，不删 workdir（留给 collect / 事后排查）。设备端先校验 pidfile 里的号码确实是本包的 wrapper。"""
    if runs_on not in ("host", "device"):
        raise ValueError(f"runs_on 必须是 host 或 device，得到 {runs_on!r}")
    if runs_on == "host":
        for workdir, proc in list(_HOST_PROCS.items()):
            if os.path.basename(workdir) != name or proc.poll() is not None:
                continue
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    else:
        cmd = (_device_is_ours(f"{device_root(serial)}/{name}") +
               'if [ "$OURS" = 1 ]; then kill -s KILL -- -$P 2>/dev/null; kill -s KILL $P 2>/dev/null; fi; true')
        transport.shell_root(serial, cmd, timeout_s=15, check=False)


def residuals(runs_on: str, serial: str, name: str) -> List[str]:
    """报告仍存活的同名进程（收尾审计用）。"""
    if runs_on not in ("host", "device"):
        raise ValueError(f"runs_on 必须是 host 或 device，得到 {runs_on!r}")
    if runs_on == "host":
        return [
            f"{name} 残留 (pid {proc.pid})"
            for workdir, proc in list(_HOST_PROCS.items())
            if os.path.basename(workdir) == name and proc.poll() is None
        ]
    workdir = f"{device_root(serial)}/{name}"
    out = transport.shell_root(
        serial, _device_is_ours(workdir) + 'if [ "$OURS" = 1 ]; then echo "ALIVE $P"; fi',
        timeout_s=15, check=False)
    m = re.search(r"ALIVE (\d+)", out or "")
    return [f"{name} 残留 (pid {m.group(1)})"] if m else []
