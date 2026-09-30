"""Scheduler：实验队列调度器（唯一 spawn runner 的执行者，v2）。

职责（一进程只做这一件事）：
- 每 poll_s 扫 cursor：对每个 (platform, device)——无 running 且队首 queued →
  mark_launching（防重复 spawn）→ setsid 拉起 runner（--claim-exp-id）。
- 自愈：
  * running 但 pid 死 + heartbeat 陈旧 → 转 failed(device_lost)，继续队首；
  * mark_launching 后 runner 迟迟未 claim（launch pid 死且过 max_launch_age_s）
    → 清除 launch 占位，让下一拍重试；连续失败 retry_max 次 → sched_failed；
  * 单实例：pidfile + flock（第二个实例直接退出）。
- 不依赖 GUI；GUI/CLI 用 ensure_scheduler() 幂等拉起。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import fcntl
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

SRC_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]

from exp_framework.utils.exp_lock import (CURSOR_FILE,
                                          exp_lock_list,
                                          exp_lock_stamp_head,
                                          exp_lock_release)

PIDFILE = Path(os.environ.get("EXP_SCHED_PIDFILE",
                              str(Path.home() / ".worklog" / "expf"
                                  / "scheduler.pid")))
# 源码指纹文件：用于「改了代码 → 自动重启调度器」。
# editable 安装下，已在跑的常驻 scheduler 不会热加载新代码，只有重启才生效；
# ensure_scheduler() 对比此指纹，变了就把旧 scheduler 重启掉。
SRC_FINGERPRINT_FILE = PIDFILE.parent / "src_fingerprint"

DEFAULT_POLL_S = 5.0
STALE_HEARTBEAT_S = 120.0   # 存活心跳陈旧阈值（>即视为进程可能已死）
MAX_LAUNCH_AGE_S = 120.0    # launch 占位最大年龄（超过且 pid 死 → 重试）
RETRY_MAX = 3               # 同一 queued 项连续 spawn 失败次数上限

_fail_counts: Dict[str, int] = {}   # 进程内 spawn 失败计数（重启清零）


def _pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _src_fingerprint() -> str:
    """src/exp_framework 下所有 *.py 的 (相对路径, mtime_ns, size) 指纹。

    便宜、无依赖：只 stat,不读内容。用于判断"调度器启动后源码有没有变过"。
    """
    h = hashlib.sha1()
    try:
        files = sorted(SRC_DIR.rglob("*.py"))
    except OSError:
        return ""
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        h.update(str(p.relative_to(SRC_DIR)).encode())
        h.update(f":{st.st_mtime_ns}:{st.st_size}".encode())
    return h.hexdigest()


def _spawn_runner(device: str, key: str, run_dir: str) -> subprocess.Popen:
    """按设备键拼 runner 命令并脱离父进程拉起。返回 Popen。

    不传 exp_id/config：runner 启动时以自身 pid 为印记认领队首项，
    从认领到的项里读 exp_id/config_path/out_base/run_dir（印记认领语义）。
    runner.log 由本进程 open（Unix 惯例：父进程提供 stdio fd）。
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    log_dir = Path(run_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "runner.log", "ab")
    cmd = [
        sys.executable, "-u", "-m", "exp_framework.experiment.runner",
        "--serial", device,
        "--claim-key", key,
    ]
    return subprocess.Popen(cmd, cwd=str(REPO_ROOT), env=env,
                            stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)


def _parse_ts(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(
            ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _expired(ts: Optional[str], window_s: float) -> bool:
    t = _parse_ts(ts)
    return t is not None and (time.time() - t) >= window_s


def tick() -> Dict[str, List[str]]:
    """扫一遍所有设备：跑该跑的实验，返回本次动作摘要。"""
    actions: Dict[str, List[str]] = {}
    d = exp_lock_list()
    for key, entry in (d.get("entries") or {}).items():
        platform = entry.get("platform", key.split(":", 1)[0])
        device = entry.get("device", key.split(":", 1)[1])
        runs = entry.get("runs", [])
        running = [r for r in runs if r.get("state") == "running"]
        if len(running) > 1:
            action = (f"inconsistent: {len(running)} running; "
                      f"head={running[0].get('exp_id')}")
            actions.setdefault(key, []).append(action)
            continue
        if running:
            # 自愈：running 但 pid 死 + 心跳陈旧 → device_lost
            r = running[0]
            if not _pid_alive(r.get("pid")) and _expired(
                    r.get("heartbeat_ts"), STALE_HEARTBEAT_S):
                outcome = {
                    "reason_code": "device_lost",
                    "reason_detail": ("runner pid dead & heartbeat stale; "
                                      "self-healed by scheduler"),
                    "run_dir": r.get("run_dir", ""),
                    "key_artifacts": ["runner.log"],
                }
                exp_lock_release(platform, device, r["exp_id"], "failed",
                                 outcome=outcome)
                actions.setdefault(key, []).append(
                    f"device_lost->failed {r['exp_id']}")
            continue
        # 无 running：队首 queued → spawn
        head = None
        for r in runs:
            if r.get("state") == "queued":
                head = r
                break
        if head is None:
            continue
        lp = head.get("launch_pid")
        lt = head.get("launch_ts")
        if lp is not None and _pid_alive(lp):
            continue  # 上一拍刚拉起，等 claim
        if lp is not None and not _expired(lt, MAX_LAUNCH_AGE_S):
            continue  # 占位还没过期，等
        if lp is not None and _expired(lt, MAX_LAUNCH_AGE_S):
            fail_n = _fail_counts.get(head["exp_id"], 0) + 1
            if fail_n >= RETRY_MAX:
                exp_lock_release(platform, device, head["exp_id"], "failed",
                                 outcome={
                                     "reason_code": "sched_failed",
                                     "reason_detail":
                                         f"launch stale x{fail_n}",
                                     "run_dir": head.get("run_dir", ""),
                                     "key_artifacts": ["runner.log"]})
                _fail_counts.pop(head["exp_id"], None)
                actions.setdefault(key, []).append(
                    f"sched_failed {head['exp_id']}")
                continue
        try:
            proc = _spawn_runner(device, key, head.get("run_dir", ""))
        except Exception as exc:
            fail_n = _fail_counts.get(head["exp_id"], 0) + 1
            if fail_n >= RETRY_MAX:
                exp_lock_release(platform, device, head["exp_id"], "failed",
                                 outcome={
                                     "reason_code": "sched_failed",
                                     "reason_detail": f"spawn err x{fail_n}: "
                                                      f"{exc}",
                                     "run_dir": head.get("run_dir", ""),
                                     "key_artifacts": ["runner.log"]})
                _fail_counts.pop(head["exp_id"], None)
            else:
                _fail_counts[head["exp_id"]] = fail_n
            actions.setdefault(key, []).append(
                f"spawn failed({fail_n}) {head['exp_id']}: {exc}")
            continue
        _fail_counts.pop(head["exp_id"], None)
        exp_lock_stamp_head(platform, device, proc.pid)
        actions.setdefault(key, []).append(
            f"launched {head['exp_id']} pid={proc.pid}")
    return actions


# ---------------- 单实例 / ensure ----------------

def _acquire_singleton() -> bool:
    PIDFILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(PIDFILE, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    # 已有 pid 且存活 → 拒绝；pidfile 是旧残尸则覆盖
    try:
        old = int(PIDFILE.read_text().strip())
        if _pid_alive(old) and old != os.getpid():
            return False
    except (OSError, ValueError):
        pass
    PIDFILE.write_text(str(os.getpid()) + "\n")
    return True


def _read_fingerprint() -> str:
    try:
        return SRC_FINGERPRINT_FILE.read_text().strip()
    except OSError:
        return ""


def _spawn_scheduler_daemon(env_base: Optional[Dict[str, str]] = None) -> bool:
    env = dict(env_base or os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-u", "-m", "exp_framework.scheduler"]
    subprocess.Popen(cmd, cwd=str(REPO_ROOT), env=env,
                     stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL,
                     start_new_session=True)
    time.sleep(0.5)
    try:
        return _pid_alive(int(PIDFILE.read_text().strip()))
    except (OSError, ValueError):
        return False


def _capture_proc_env(pid: int) -> Optional[Dict[str, str]]:
    """读 /proc/<pid>/environ（NUL 分隔）。失败返回 None。

    重启调度器时用它**继承旧调度器的环境**——否则会丢掉启动时手动 export 的
    变量（如 ANDROID_HOST_BIN，vendor_boot 重打包依赖它）。
    """
    try:
        raw = Path(f"/proc/{int(pid)}/environ").read_bytes()
    except OSError:
        return None
    env: Dict[str, str] = {}
    for kv in raw.split(b"\x00"):
        if b"=" in kv:
            k, _, v = kv.partition(b"=")
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return env or None


def _restart_scheduler(old_pid: int) -> Optional[Dict[str, str]]:
    """优雅终止旧调度器（TERM → 最多 10s → KILL），清 pidfile。

    返回旧调度器的环境（供新实例继承），失败返回 None。
    """
    old_env = _capture_proc_env(old_pid)
    try:
        os.kill(old_pid, 15)
    except OSError:
        pass
    for _ in range(50):
        if not _pid_alive(old_pid):
            break
        time.sleep(0.2)
    if _pid_alive(old_pid):
        try:
            os.kill(old_pid, 9)
        except OSError:
            pass
        time.sleep(0.3)
    try:
        PIDFILE.unlink(missing_ok=True)
    except OSError:
        pass
    return old_env


def ensure_scheduler(serial: str = "", poll_s: float = DEFAULT_POLL_S,
                     daemon: bool = True,
                     restart_on_change: bool = True) -> bool:
    """幂等拉起调度器。

    - 未在跑 → spawn 脱离版 → True。
    - 在跑且源码指纹未变 → True（no-op）。
    - 在跑但源码指纹变了 → 重启调度器（继承旧环境，让新代码生效）→ True。

    背景：editable 安装下，常驻 scheduler 不会热加载新代码；改了代码若要在
    scheduler 内生效，必须重启。此守卫让 enqueue/GUI 拉起的 ensure 自动完成重启。
    """
    pidfile = PIDFILE
    fp_now = _src_fingerprint()
    old_pid = 0
    try:
        if pidfile.exists():
            old_pid = int(pidfile.read_text().strip() or "0")
    except (OSError, ValueError):
        old_pid = 0

    env_base: Optional[Dict[str, str]] = None
    if _pid_alive(old_pid):
        fp_old = _read_fingerprint()
        if not restart_on_change or not fp_now or fp_old == fp_now:
            return True
        print(f"[ensure_sched] source changed ({fp_old[:8]} -> {fp_now[:8]}), "
              f"restarting scheduler pid={old_pid}", file=sys.stderr)
        env_base = _restart_scheduler(old_pid)

    if not daemon:
        return False  # daemon=False 不走前台模式（调度器应常驻）
    ok = _spawn_scheduler_daemon(env_base)
    if ok:
        try:
            SRC_FINGERPRINT_FILE.parent.mkdir(parents=True, exist_ok=True)
            SRC_FINGERPRINT_FILE.write_text(fp_now + "\n")
        except OSError:
            pass
    return ok


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="实验队列调度器")
    p.add_argument("--poll-s", type=float, default=DEFAULT_POLL_S)
    p.add_argument("--once", action="store_true", help="跑一拍即退（调试）")
    args = p.parse_args(argv)

    if not _acquire_singleton():
        print(f"scheduler already running (pidfile={PIDFILE})", file=sys.stderr)
        return 1

    # 记录本次调度器的源码指纹（ensure_scheduler 据此判断是否需要重启）
    try:
        SRC_FINGERPRINT_FILE.parent.mkdir(parents=True, exist_ok=True)
        SRC_FINGERPRINT_FILE.write_text(_src_fingerprint() + "\n")
    except OSError:
        pass

    print(f"scheduler up: poll={args.poll_s}s pid={os.getpid()} "
          f"cursor={CURSOR_FILE}", file=sys.stderr)
    try:
        while True:
            try:
                actions = tick()
                for key, acts in actions.items():
                    for a in acts:
                        print(f"[{key}] {a}", file=sys.stderr)
            except Exception as exc:
                print(f"[sched] tick failed: {exc}", file=sys.stderr)
            if args.once:
                return 0
            time.sleep(args.poll_s)
    finally:
        try:
            PIDFILE.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
