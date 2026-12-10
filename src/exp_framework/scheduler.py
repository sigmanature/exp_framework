"""Scheduler：实验队列调度器（唯一 spawn runner 的执行者，v2）。

职责（一进程只做这一件事）：
- 每 poll_s 扫 cursor：对每个 (platform, device)——无 running 且队首 queued →
  mark_launching（防重复 spawn）→ setsid 拉起 runner（--claim-exp-id）。
- 自愈：
  * running 但 pid 死 + heartbeat 陈旧 → 转 failed(device_lost)，继续队首；
  * mark_launching 后 runner 迟迟未 claim（launch pid 死且过 max_launch_age_s）
    → 清除 launch 占位，让下一拍重试；连续失败 retry_max 次 → sched_failed；
  * 单实例：pidfile + flock（第二个实例直接退出）；
  * 每拍回收已退出的 runner 子进程（防僵尸），僵尸视为已死；
  * 自身代码变更 → 预检新代码可导入后原地 os.execv（pid 不变）。
- 不依赖 GUI；GUI/CLI 用 ensure_scheduler() 幂等拉起。
- 队列状态全在 cursor，调度器无状态：任何时刻重启都不影响在跑的 runner。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import fcntl
from pathlib import Path
from typing import Any, Dict, List, Optional

SRC_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]

from exp_framework import transport
from exp_framework.utils.code_version import src_hash
from exp_framework.utils.exp_lock import (CURSOR_FILE,
                                          is_delayed,
                                          exp_lock_archive,
                                          exp_lock_list,
                                          exp_lock_stamp_head,
                                          exp_lock_release)

PIDFILE = Path(os.environ.get("EXP_SCHED_PIDFILE",
                              str(Path.home() / ".worklog" / "expf"
                                  / "scheduler.pid")))
# 调度器日志（启动/每拍动作/re-exec），ensure 拉起时 stdout/stderr 追加到这里
SCHED_LOG = PIDFILE.parent / "scheduler.log"

DEFAULT_POLL_S = 5.0
STALE_HEARTBEAT_S = 120.0   # 存活心跳陈旧阈值（>即视为进程可能已死）
MAX_LAUNCH_AGE_S = 120.0    # launch 占位最大年龄（超过且 pid 死 → 重试）
RETRY_MAX = 3               # 同一 queued 项连续 spawn 失败次数上限
DEVICE_LOSS_COOLDOWN_S = 90 # device_lost 后暂停 spawn 的冷却

_cooldown: Dict[str, float] = {}


def _self_boot(platform_name: str) -> bool:
    """平台声明 Cap.SELF_BOOT 时，设备由 runner 的 prepare 拉起，不能做 spawn 前在线门。"""
    try:
        import exp_framework.platform  # noqa: F401  (插件注册副作用)
        from exp_framework.experiment.platform import Cap, platform_has
        return platform_has(platform_name, Cap.SELF_BOOT)
    except Exception:
        return False


def _transport_online(config_path: str, device: str) -> bool:
    """用配置声明的 transport 探测在线；不硬编码 adb。读不到配置时不阻塞队列。"""
    if not config_path:
        return True
    try:
        cfg = json.load(open(config_path, encoding="utf-8"))
        name, settings = transport.transport_from_config(cfg)
        t = transport.create_transport(name, settings)
        t.ensure_available()
        return bool(t.is_online(device))
    except Exception:
        return True
ARCHIVE_KEEP = 20           # 每设备 cursor 里保留的最近终态项数；更早的滚动归档到 history

_fail_counts: Dict[str, int] = {}   # 进程内 spawn 失败计数（重启清零）


def _pid_alive(pid: Optional[int]) -> bool:
    """进程存在且不是僵尸（僵尸 = 已退出未回收，kill(pid,0) 仍会成功）。"""
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text()
        # 格式 "pid (comm) S ..."，comm 可含空格/括号 → 取最后一个 ')' 之后
        return stat[stat.rindex(")") + 2] != "Z"
    except (OSError, ValueError, IndexError):
        return True


def _reap_children() -> List[int]:
    """回收所有已退出的子进程（不依赖 Popen 对象，re-exec 后依旧有效）。"""
    reaped = []
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == 0:
            break
        reaped.append(pid)
    return reaped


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
                _cooldown[key] = time.monotonic() + DEVICE_LOSS_COOLDOWN_S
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
        if is_delayed(head):
            continue  # 队首延时中：不拉起它，也不越过它（严格 FIFO）
        if _cooldown.get(key, 0) > time.monotonic():
            actions.setdefault(key, []).append("wait_device(cooldown)")
            continue
        if not _self_boot(platform) and not _transport_online(
                head.get("config_path", ""), device):
            actions.setdefault(key, []).append("wait_device(offline)")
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
    _archive_sweep(d, actions)
    return actions


def _archive_sweep(d: Dict[str, Any], actions: Dict[str, List[str]]) -> None:
    """每拍对每个设备滚动归档终态项（只留最近 ARCHIVE_KEEP 个）。

    放在排队逻辑之后、独立 try：归档失败（历史文件坏/磁盘问题）只记录，绝不能让队列推不动；
    但也不静默——失败原因进 actions，会随 `[sched] tick` 日志打印。
    exp_lock_archive 只移 done/failed/stopped/cleanup_failed，且各自带 @_with_lock，
    不会动 queued/running。"""
    for key, entry in (d.get("entries") or {}).items():
        terminal = [r for r in entry.get("runs", [])
                    if r.get("state") in ("done", "failed", "stopped", "cleanup_failed")]
        if len(terminal) <= ARCHIVE_KEEP:
            continue
        platform = entry.get("platform", key.split(":", 1)[0])
        device = entry.get("device", key.split(":", 1)[1])
        try:
            res = exp_lock_archive(platform, device, keep=ARCHIVE_KEEP)
        except Exception as exc:     # noqa: BLE001 — 归档是附带职责，失败不得拖垮调度
            actions.setdefault(key, []).append(f"archive failed: {type(exc).__name__}: {exc}")
            continue
        if res.startswith("ok:moved=") and res != "ok:moved=0":
            actions.setdefault(key, []).append(f"archived {res.split('=')[1]} 个终态项 → history")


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


def _spawn_scheduler_daemon() -> bool:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-u", "-m", "exp_framework.scheduler"]
    SCHED_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(SCHED_LOG, "ab") as log:
        subprocess.Popen(cmd, cwd=str(REPO_ROOT), env=env,
                         stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT, start_new_session=True)
    time.sleep(0.5)
    try:
        return _pid_alive(int(PIDFILE.read_text().strip()))
    except (OSError, ValueError):
        return False


def ensure_scheduler(serial: str = "", poll_s: float = DEFAULT_POLL_S,
                     daemon: bool = True) -> bool:
    """幂等拉起调度器：在跑 → True（no-op）；未在跑 → spawn 脱离版。

    代码更新不需要这里处理：调度器每拍自检代码版本并原地 re-exec。
    """
    try:
        old_pid = int(PIDFILE.read_text().strip() or "0")
    except (OSError, ValueError):
        old_pid = 0
    if _pid_alive(old_pid):
        return True
    if not daemon:
        return False
    return _spawn_scheduler_daemon()


def _new_code_importable() -> bool:
    """re-exec 前预检：新代码导入失败（改到一半/语法错）就先不切，下拍再试。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        r = subprocess.run([sys.executable, "-c",
                            "import exp_framework.scheduler, "
                            "exp_framework.experiment.runner"],
                           cwd=str(REPO_ROOT), env=env, timeout=60,
                           capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _reexec(poll_s: float) -> None:
    """原地替换进程映像：pid 不变，子进程关系保留（仍由本 pid 回收）。
    pidfile 的 flock fd 为 non-inheritable，exec 时关闭，新映像重新加锁
    （_acquire_singleton 允许 pidfile 里就是自己的 pid）。"""
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, "-u", "-m",
                              "exp_framework.scheduler",
                              "--poll-s", str(poll_s)])


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="实验队列调度器")
    p.add_argument("--poll-s", type=float, default=DEFAULT_POLL_S)
    p.add_argument("--once", action="store_true", help="跑一拍即退（调试）")
    args = p.parse_args(argv)

    if not _acquire_singleton():
        print(f"scheduler already running (pidfile={PIDFILE})", file=sys.stderr)
        return 1

    loaded_version = src_hash()
    print(f"scheduler up: poll={args.poll_s}s pid={os.getpid()} "
          f"code={loaded_version[:8]} cursor={CURSOR_FILE}", file=sys.stderr)
    try:
        while True:
            try:
                actions = tick()
                for key, acts in actions.items():
                    for a in acts:
                        print(f"[{key}] {a}", file=sys.stderr)
            except Exception as exc:
                print(f"[sched] tick failed: {exc}", file=sys.stderr)
            _reap_children()
            if args.once:
                return 0
            time.sleep(args.poll_s)
            disk_version = src_hash()
            if disk_version != loaded_version:
                if _new_code_importable():
                    print(f"[sched] code changed {loaded_version[:8]} -> "
                          f"{disk_version[:8]}, re-exec", file=sys.stderr)
                    _reexec(args.poll_s)
                print(f"[sched] code changed but not importable yet, "
                      f"keep running {loaded_version[:8]}", file=sys.stderr)
    finally:
        try:
            PIDFILE.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
