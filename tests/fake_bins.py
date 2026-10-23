"""测试用的假 adb / ssh / scp / sudo 可执行文件。

它们是真正的可执行文件（Python 脚本），被传输层当成真的二进制去调用，所以测试覆盖的是**构造出的命令行、环境变量、
标准输入**，而不是对 subprocess 的 mock。它们会在本机真的执行“设备侧”命令（`sh -c`），并把每次调用记进日志，
还模拟认证：

  adb   : devices / version / -s S shell [-t -t] <cmd | su -c <cmd>> / root / wait-for-device / push / pull
          FAKE_ADB_UID=shell|root（adbd 当前身份）、FAKE_ADB_ROOT=refuse|ok（`adb root` 的反应）、FAKE_ADB_SU=1（有 su）
  ssh   : 选项解析（-o X -p N -i F）+ 主机 + 远端命令串；FAKE_SSH_PASSWORD=<密码> 时模拟“只接受密码”：
          BatchMode=yes → 拒绝；否则真的调用 SSH_ASKPASS 脚本取密码，不对就拒绝
  scp   : 同上认证；`host:path` 当作本机路径拷贝（cp -r 语义）
  sudo  : -n 只在 FAKE_SUDO_NOPASSWD=1 时成功；-S -p '' 从标准输入第一行读密码，要等于 FAKE_SUDO_PASSWORD

日志：每行一个 JSON（FAKE_LOG 文件）：{"bin":..., "argv":[...], "stdin":..., "env":{SSH_ASKPASS...}}
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Dict, List

_COMMON = r'''
import json, os, sys, subprocess, shutil, signal

def _run_sh(argv, stdin_text=None):
    """执行“设备侧”命令。收到 SIGTERM（传输层的 stop_event / 超时会 terminate 我们）时连子进程一起杀掉，
    否则孙进程会攥着管道让调用者一直等到它自己结束。"""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin_text is not None else None, start_new_session=True)
    def _die(*_):
        try:
            os.killpg(p.pid, signal.SIGKILL)         # 整个进程组（sh 和它 fork 出的 sleep 等）
        except OSError:
            pass
        sys.exit(143)
    signal.signal(signal.SIGTERM, _die)
    p.communicate(stdin_text.encode() if stdin_text is not None else None)
    return p.returncode

def _log(name, extra=None):
    path = os.environ.get("FAKE_LOG")
    if not path:
        return
    rec = {"bin": name, "argv": sys.argv[1:],
           "env": {k: os.environ[k] for k in ("SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "EXPF_SSH_PASSWORD_FILE") if k in os.environ}}
    rec.update(extra or {})
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

def _cp_like(src, dst):
    if os.path.isdir(src):
        target = os.path.join(dst, os.path.basename(src.rstrip("/"))) if os.path.isdir(dst) else dst
        shutil.copytree(src, target, dirs_exist_ok=True)
    else:
        shutil.copy2(src, os.path.join(dst, os.path.basename(src)) if os.path.isdir(dst) else dst)
'''

_ADB = _COMMON + r'''
args = sys.argv[1:]
_log("adb")
state = os.environ.get("FAKE_ADB_STATE")        # 保存“adbd 已被 adb root 切成 root”的状态文件
def _uid_root():
    if state and os.path.exists(state):
        return True
    return os.environ.get("FAKE_ADB_UID", "shell") == "root"

if args == ["devices"]:
    print("List of devices attached\nSER\tdevice\nOFF\toffline"); sys.exit(0)
if args == ["devices", "-l"]:
    print("List of devices attached\n"
          "SER\tdevice usb:1-1 product:oriole model:Pixel_6 device:oriole transport_id:7\n"
          "XIA\tdevice usb:1-2 product:unknown_board model:PRIVATE_MODEL device:unknown_board transport_id:8\n"
          "OFF\toffline"); sys.exit(0)
if args == ["version"]:
    print("Android Debug Bridge version 1.0.41"); sys.exit(0)
if args[:2] == ["-s", args[1] if len(args) > 1 else ""]:
    args = args[2:]
cmd = args[0] if args else ""
if cmd == "root":
    if os.environ.get("FAKE_ADB_ROOT", "refuse") == "ok":
        if state:
            open(state, "w").close()
        print("restarting adbd as root"); sys.exit(0)
    print("adbd cannot run as root in production builds", file=sys.stderr); sys.exit(1)
if cmd == "wait-for-device":
    sys.exit(0)
if cmd == "push":
    _cp_like(args[1], args[2]); print("1 file pushed"); sys.exit(0)
if cmd == "pull":
    _cp_like(args[1], args[2]); print("1 file pulled"); sys.exit(0)
if cmd == "shell":
    rest = args[1:]
    if rest[:2] == ["-t", "-t"]:
        rest = rest[2:]
    line = " ".join(rest)
    if line.startswith("su -c "):
        if os.environ.get("FAKE_ADB_SU") != "1":
            print("/system/bin/sh: su: inaccessible or not found", file=sys.stderr); sys.exit(127)
        line = line[len("su -c "):]
        import shlex
        line = shlex.split(line)[0]
        if line == "id":
            print("uid=0(root) gid=0(root)"); sys.exit(0)
    elif line == "id":
        print("uid=0(root)" if _uid_root() else "uid=2000(shell)"); sys.exit(0)
    sys.exit(_run_sh(["sh", "-c", line]))
print("unknown adb command: " + " ".join(args), file=sys.stderr); sys.exit(1)
'''

_SSH_AUTH = r'''
def _opts(argv):
    """解析 ssh/scp 选项：返回 (-o 值列表, 端口, 剩余位置参数)。"""
    oo, port, pos, i = [], None, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("-o",):
            oo.append(argv[i + 1]); i += 2
        elif a in ("-p", "-P", "-i"):
            if a in ("-p", "-P"):
                port = argv[i + 1]
            i += 2
        elif a in ("-q", "-r"):
            i += 1
        else:
            pos = argv[i:]; break
    return oo, port, pos

def _auth(oo):
    want = os.environ.get("FAKE_SSH_PASSWORD")
    if want is None:
        return                                    # 密钥登录，直接放行
    if "BatchMode=yes" in oo:
        print("Permission denied (publickey,password).", file=sys.stderr); sys.exit(255)
    askpass = os.environ.get("SSH_ASKPASS")
    if not askpass or os.environ.get("SSH_ASKPASS_REQUIRE") != "force":
        print("no askpass configured", file=sys.stderr); sys.exit(255)
    got = subprocess.run([askpass, "Password: "], capture_output=True, text=True).stdout.rstrip("\n")
    if got != want:
        print("Permission denied, please try again.", file=sys.stderr); sys.exit(255)
'''

_SSH = _COMMON + _SSH_AUTH + r'''
oo, port, pos = _opts(sys.argv[1:])
stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
_log("ssh", {"stdin": stdin, "options": oo, "port": port})
_auth(oo)
host, cmd = pos[0], " ".join(pos[1:])
sys.exit(_run_sh(["sh", "-c", cmd], stdin))
'''

_SCP = _COMMON + _SSH_AUTH + r'''
oo, port, pos = _opts(sys.argv[1:])
_log("scp", {"options": oo, "port": port})
_auth(oo)
def _local(p):
    return p.split(":", 1)[1] if ":" in p and not p.startswith("/") else p
src, dst = _local(pos[0]), _local(pos[1])
if not os.path.exists(src):
    print(f"scp: {src}: No such file or directory", file=sys.stderr); sys.exit(1)
if os.path.isdir(src) and "-r" not in sys.argv:
    print(f"scp: {src}: not a regular file", file=sys.stderr); sys.exit(1)
_cp_like(src, dst)
'''

_SUDO = _COMMON + r'''
args = sys.argv[1:]
stdin = sys.stdin.read() if "-S" in args and not sys.stdin.isatty() else ""
_log("sudo", {"stdin": stdin})
if "-n" in args:
    if os.environ.get("FAKE_SUDO_NOPASSWD") != "1":
        print("sudo: a password is required", file=sys.stderr); sys.exit(1)
    args = [a for a in args if a != "-n"]
elif "-S" in args:
    want = os.environ.get("FAKE_SUDO_PASSWORD")
    if want is None or stdin.split("\n")[0] != want:
        print("sudo: Sorry, try again.", file=sys.stderr); sys.exit(1)
    i = args.index("-S"); args = args[:i] + args[i + 1:]
    if "-p" in args:
        j = args.index("-p"); args = args[:j] + args[j + 2:]
sys.exit(_run_sh(args))
'''

SCRIPTS = {"adb": _ADB, "ssh": _SSH, "scp": _SCP, "sudo": _SUDO}


def make_fake_bin_dir(parent: Path | None = None) -> Path:
    """建一个放着四个假可执行文件的目录（调用者把它放进 PATH 前面）。"""
    d = Path(tempfile.mkdtemp(prefix="fakebins_", dir=str(parent) if parent else None))
    for name, body in SCRIPTS.items():
        f = d / name
        f.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        f.chmod(f.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return d


def read_log(path: Path) -> List[Dict]:
    if not Path(path).exists():
        return []
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def calls(path: Path, name: str) -> List[List[str]]:
    return [r["argv"] for r in read_log(path) if r["bin"] == name]


def with_path(fake_dir: Path, extra: Dict[str, str] | None = None) -> Dict[str, str]:
    """返回应并入 os.environ 的变量：PATH 前置假二进制目录 + 额外变量。"""
    env = {"PATH": f"{fake_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    env.update(extra or {})
    return env
