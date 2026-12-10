"""ssh 传输：主机用 SSH 控制服务器/虚拟机。设备标识 = `user@host`（或 ~/.ssh/config 里的别名）。

- **连接复用**（OpenSSH 的 ControlMaster）：采样器每秒都要执行命令，每次新建 SSH 连接（握手 + 认证）太慢；第一条命令建立
  主连接，之后的命令都走这条连接，空闲 `control_persist_s` 秒后自动退出。
- **认证**：默认只用密钥（BatchMode，绝不弹密码提示，失败立刻报错而不是卡住）。配置了 `password_file` 才用密码：
  密码由 SSH_ASKPASS 机制（OpenSSH 8.4+ 的 SSH_ASKPASS_REQUIRE=force）从该文件读，**永远不出现在命令行、环境变量值、
  配置、run_manifest 或日志里**；文件权限必须是 600。密码只在建立主连接时用一次。
- **特权**：uid 0 直接跑；否则 `sudo -n`；还不行且配置了 password_file，就把同一个密码经 **ssh 的标准输入**交给
  `sudo -S`（不进命令行，远端 `ps` 看不到）。
- 主机密钥用 `StrictHostKeyChecking=accept-new`：第一次见到的主机记住，之后指纹变了就拒绝（不会关掉校验）。
"""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from exp_framework.transport import Transport, TransportError, register_transport

_ASKPASS_BODY = '#!/bin/sh\n# expf 生成：把密码文件内容交给 ssh（ssh 把它当作用户输入的密码）\nexec cat -- "$EXPF_SSH_PASSWORD_FILE"\n'


def cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    d = base / "expf" / "ssh"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _run(argv: List[str], *, env: Optional[dict], stdin_text: Optional[str], timeout_s: float,
         stop_event: Optional[object]) -> subprocess.CompletedProcess:
    """执行 ssh/scp。stdin 一律显式指定（无输入时 /dev/null），免得 ssh 吃掉 expf 自己的标准输入。
    stdin_text 经 os.pipe 交给子进程（不落盘、不进命令行）。"""
    r_fd = w_fd = None
    try:
        if stdin_text is not None:
            r_fd, w_fd = os.pipe()
            os.write(w_fd, stdin_text.encode("utf-8"))
            os.close(w_fd)
            w_fd = None
            stdin = r_fd
        else:
            stdin = subprocess.DEVNULL
        if stop_event is not None:
            from exp_framework.utils.signal_utils import run_interruptible
            return run_interruptible(stop_event, argv, timeout_s=timeout_s, check=False, env=env, stdin=stdin)
        return subprocess.run(argv, timeout=timeout_s, check=False, capture_output=True, text=True, env=env, stdin=stdin)
    finally:
        for fd in (r_fd, w_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


@register_transport("ssh")
class SshTransport(Transport):
    description = "适用于主机用 SSH 控制服务器/虚拟机测试"
    scratch_dir = "/tmp"   # 可被 config.transport.scratch_dir 覆盖（长实验应指向持久盘）
    params = {
        "port": {"type": "integer", "default": 22, "description": "SSH 端口"},
        "identity_file": {"type": "string", "description": "私钥文件；不写则用 ssh 默认（ssh-agent / ~/.ssh/config / 默认私钥）"},
        "password_file": {"type": "string",
                          "description": "密码文件路径（权限必须 600，内容就是密码）。不写 = 只用密钥登录（不弹密码提示）"},
        "connect_timeout_s": {"type": "integer", "default": 10, "description": "建立连接的超时（秒）"},
        "control_persist_s": {"type": "integer", "default": 300,
                              "description": "连接复用：主连接空闲多久后退出（秒）。采样每秒执行命令，不复用会很慢"},
        "ssh_bin": {"type": "string", "default": "ssh", "description": "高级：ssh 可执行文件"},
        "scp_bin": {"type": "string", "default": "scp", "description": "高级：scp 可执行文件（push/pull 用）"},
        "scratch_dir": {"type": "string", "default": "/tmp",
                        "description": "设备侧暂存根目录（框架把每个工具的工作目录放在 <scratch_dir>/expf/ 下）。"
                                       "默认 /tmp；**长实验必须改成持久盘**，否则重启即丢"},
    }

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self.scratch_dir = self.cfg.get("scratch_dir") or "/tmp"
        self._mode: Dict[str, str] = {}        # 设备标识 -> "direct" | "sudo" | "sudo_pw"
        self._password: Optional[str] = None   # 仅用于 sudo -S（经 stdin），从 password_file 读，不写任何地方

    # ---------------- 命令行构造 ----------------

    def _password_path(self) -> Optional[Path]:
        pf = self.cfg.get("password_file")
        return Path(os.path.expanduser(pf)) if pf else None

    def _common_opts(self) -> List[str]:
        opts = [
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={cache_dir()}/%C",
            "-o", f"ControlPersist={int(self.cfg['control_persist_s'])}",
            "-o", f"ConnectTimeout={int(self.cfg['connect_timeout_s'])}",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "LogLevel=ERROR",
        ]
        if self.cfg.get("identity_file"):
            opts += ["-i", os.path.expanduser(self.cfg["identity_file"]), "-o", "IdentitiesOnly=yes"]
        if self._password_path() is None:
            opts += ["-o", "BatchMode=yes"]
        else:
            opts += ["-o", "NumberOfPasswordPrompts=1",
                     "-o", "PreferredAuthentications=publickey,password,keyboard-interactive"]
        return opts

    def _ssh_argv(self, serial: str) -> List[str]:
        return [self.cfg["ssh_bin"]] + self._common_opts() + ["-p", str(int(self.cfg["port"])), serial]

    def _env(self) -> Optional[dict]:
        pf = self._password_path()
        if pf is None:
            return None
        askpass = cache_dir() / "askpass.sh"
        if not askpass.exists() or askpass.read_text(encoding="utf-8") != _ASKPASS_BODY:
            askpass.write_text(_ASKPASS_BODY, encoding="utf-8")
        os.chmod(askpass, 0o700)
        env = dict(os.environ)
        env.update({"SSH_ASKPASS": str(askpass), "SSH_ASKPASS_REQUIRE": "force", "EXPF_SSH_PASSWORD_FILE": str(pf)})
        return env

    def _wrap(self, serial: str, cmd: str, root: bool) -> Tuple[str, Optional[str]]:
        """远端命令串 + 要经 stdin 送的内容。命令统一交给远端 POSIX sh（不依赖登录 shell 是 bash/zsh/fish）。"""
        inner = f"sh -c {shlex.quote(cmd)}"
        if not root:
            return inner, None
        mode = self._mode_of(serial)
        if mode == "sudo":
            return f"sudo -n {inner}", None
        if mode == "sudo_pw":
            return f"sudo -S -p '' {inner}", self._read_password() + "\n"
        return inner, None

    def _read_password(self) -> str:
        if self._password is None:
            pf = self._password_path()
            self._password = pf.read_text(encoding="utf-8").rstrip("\r\n") if pf else ""
        return self._password

    # ---------------- 原语 ----------------

    def run(self, serial, cmd, *, root=False, tty=False, timeout_s=30, stop_event=None):
        remote, stdin_text = self._wrap(serial, cmd, root)
        return _run(self._ssh_argv(serial) + [remote], env=self._env(), stdin_text=stdin_text,
                    timeout_s=timeout_s, stop_event=stop_event)

    def _scp(self, args: List[str], timeout_s: float, stop_event=None) -> subprocess.CompletedProcess:
        argv = [self.cfg["scp_bin"], "-q"] + self._common_opts() + ["-P", str(int(self.cfg["port"]))] + args
        return _run(argv, env=self._env(), stdin_text=None, timeout_s=timeout_s, stop_event=stop_event)

    def push(self, serial, local, remote, *, timeout_s=60, stop_event=None):
        recursive = ["-r"] if os.path.isdir(local) else []
        return self._scp(recursive + [str(local), f"{serial}:{remote}"], timeout_s, stop_event)

    def pull(self, serial, remote, local, *, timeout_s=60, stop_event=None):
        return self._scp(["-r", f"{serial}:{remote}", str(local)], timeout_s, stop_event)

    def is_online(self, serial):
        try:
            return self.run(serial, "true", timeout_s=self.cfg["connect_timeout_s"] + 5).returncode == 0
        except Exception:
            return False

    def check_connection(self, serial):
        self.ensure_available()
        cp = self.run(serial, "id -un; uname -sr", timeout_s=self.cfg["connect_timeout_s"] + 20)
        if cp.returncode != 0:
            raise RuntimeError(f"ssh 连不上 {serial}: {(cp.stderr or cp.stdout or '').strip()[:200]}"
                               f"（密钥/密码是否配置？password_file 写了吗？）")
        who, _, kernel = cp.stdout.strip().partition("\n")
        lines = [f"已登录 {who.strip()}", kernel.strip()]
        try:                                    # 特权探测只执行 id/sudo -n true/sudo -S true，都是只读的
            self.ensure_privilege(serial)
            lines.append(f"特权: {self._mode[serial]}")
        except RuntimeError as exc:
            lines.append(f"⚠ 特权不可用: {str(exc).split(': ', 1)[-1][:120]}")
        return lines

    def ensure_available(self):
        for key in ("ssh_bin", "scp_bin"):
            if shutil.which(self.cfg[key]) is None:
                raise RuntimeError(f"找不到 {self.cfg[key]!r}：ssh 传输需要 OpenSSH 客户端（apt install openssh-client）")
        pf = self._password_path()
        if pf is not None:
            try:
                st = pf.stat()
            except OSError as exc:
                raise RuntimeError(f"password_file 读不了: {exc}") from None
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError(f"password_file {pf} 不是普通文件")
            if st.st_mode & 0o077:
                raise RuntimeError(f"password_file {pf} 权限过宽（{stat.filemode(st.st_mode)}），"
                                   f"请执行: chmod 600 {pf}")

    # ---------------- 权限 ----------------

    privilege_optional = True

    def _mode_of(self, serial: str) -> str:
        try:
            return self._mode[serial]
        except KeyError:
            raise TransportError(f"privilege mode not initialized on {serial}: "
                                 f"call transport.ensure_privilege(serial) first") from None

    def _set_no_privilege(self, serial: str) -> None:
        self._mode[serial] = "none"

    def has_privilege(self, serial: str) -> bool:
        return self._mode.get(serial) in ("direct", "sudo", "sudo_pw")

    def ensure_privilege(self, serial: str) -> None:
        """uid 0 → 直接；否则 `sudo -n` 可用 → sudo；否则有 password_file 且 `sudo -S` 验证通过 → sudo_pw；都不行抛错。"""
        cp = self.run(serial, "id -u", timeout_s=30)
        if cp.returncode != 0:
            raise RuntimeError(f"ssh 连不上 {serial}: {(cp.stderr or cp.stdout or '').strip()[:200]}"
                               f"（密钥/密码是否配置？password_file 写了吗？）")
        if cp.stdout.strip() == "0":
            self._mode[serial] = "direct"
            return
        if self.run(serial, "sudo -n true", timeout_s=30).returncode == 0:
            self._mode[serial] = "sudo"
            return
        if self._password_path() is not None:
            self._mode[serial] = "sudo_pw"
            if self.run(serial, "true", root=True, timeout_s=30).returncode == 0:
                return
            del self._mode[serial]
        raise RuntimeError(
            f"no privilege mode available on {serial}: 不是 root，`sudo -n` 失败"
            + ("，用 password_file 的密码给 `sudo -S` 也失败" if self._password_path() else
               "；可在 transport 里配置 password_file（同一个密码用于 sudo），或给该用户免密 sudo"))
