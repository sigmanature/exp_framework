"""通用 Android 设备动作（与具体机型无关）：zram、重启等上线、开机后清理、解锁保持亮屏。

机型专有的冷却/锁频/热区在 platform/pixel/prep.py，不在这里。
"""
from __future__ import annotations

import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

from exp_framework import transport
from exp_framework.utils.signal_utils import sleep_interruptible


def ensure_zram(serial: str) -> None:
    """确保 zram swap 启用（框架级通用逻辑，sysctl_nodes 含 zram 节点时调用）。

    重启后 swap off 会导致 MADV_PAGEOUT/swap 相关实验无空间、orig_delta=0；
    disksize 由 sysctl_nodes 的 zram_disksize 节点设置（verify），本函数只做
    检查 + mkswap + swapon。
    """
    swaps = transport.shell_root(
        serial, "grep zram0 /proc/swaps", timeout_s=15, check=False)
    disksize = transport.shell_root(
        serial, "cat /sys/block/zram0/disksize", timeout_s=15, check=False).strip()
    print(f"[ensure_zram] before: disksize={disksize} "
          f"swapon={'yes' if 'zram0' in swaps else 'no'}", flush=True)
    if "zram0" in swaps:
        return
    for c in ("mkswap /dev/block/zram0",
              "swapon -p 100 /dev/block/zram0"):
        transport.shell_root(serial, c, timeout_s=30, check=False)
    got = transport.shell_root(
        serial, "grep zram0 /proc/swaps", timeout_s=15, check=False)
    disksize = transport.shell_root(
        serial, "cat /sys/block/zram0/disksize", timeout_s=15, check=False).strip()
    print(f"[ensure_zram] after: disksize={disksize} "
          f"swapon={'yes' if 'zram0' in got else 'no'}", flush=True)
    if "zram0" not in got:
        raise RuntimeError("zram swap 启用失败")


def ensure_zram_for_nodes(serial: str, nodes) -> None:
    """安卓平台的 `after_nodes_applied`：sysctl_nodes 含 zram 节点时确保 zram swap 启用。"""
    if any("zram" in n.get("path", "") for n in nodes or []):
        ensure_zram(serial)


def prepare_zram_nodes(serial: str, nodes) -> None:
    """安卓平台的 `before_nodes_applied`：让 zram disksize 变得可写。

    Android 开机时可能已经用较小的 disksize 建好 zram0 swap；这时通用
    流程直接写 disksize 会 EBUSY。若目标值与现状不同且 swap 已启用，
    先 swapoff + reset，把写入留给后续通用 sysctl 阶段（再由
    ensure_zram 重新 mkswap/swapon）。
    """
    want = None
    for n in nodes or []:
        if n.get("path") == "/sys/block/zram0/disksize":
            want = str(n.get("expected", "")).strip()
            break
    if not want:
        return
    cur = transport.shell_root(
        serial, "cat /sys/block/zram0/disksize", timeout_s=15, check=False).strip()
    if cur == want:
        return
    swaps = transport.shell_root(
        serial, "grep zram0 /proc/swaps", timeout_s=15, check=False)
    print(f"[prepare_zram] before: disksize={cur} "
          f"swapon={'yes' if 'zram0' in swaps else 'no'} want={want}", flush=True)
    if "zram0" in swaps:
        transport.shell_root(serial, "swapoff /dev/block/zram0",
                             timeout_s=180, check=False)
    transport.shell_root(serial, "echo 1 > /sys/block/zram0/reset",
                         timeout_s=30, check=False)
    got = transport.shell_root(
        serial, "cat /sys/block/zram0/disksize", timeout_s=15, check=False).strip()
    print(f"[prepare_zram] after reset: disksize={got}", flush=True)


def cleanup_after_boot(serial: str, wait_after_boot_s: int = 45,
                       stop_event=None, fresh_boot_uptime_s: int = 300) -> dict:
    """Best-effort boot cleanup before a workload:
    - wait until the system is fully booted (boot_completed=1)
    - on a fresh boot, wait extra seconds for Android's background loading
      (BOOT_COMPLETED receivers, recents restore, preloads) to finish
    - force-stop ALL running app packages, am kill-all, drop caches
    Returns a small status dict for logging."""
    status = {"booted": False, "settled": False,
              "force_stopped": False, "killed": False, "dropped": False}

    # 1) wait for boot_completed
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return status
        try:
            out = transport.run(serial, "getprop sys.boot_completed", timeout_s=15).stdout.strip()
        except Exception:
            out = ""
        if out == "1":
            status["booted"] = True
            break
        sleep_interruptible(stop_event, 5)
    if not status["booted"]:
        return status

    # 2) fresh boot: let Android's background loading settle
    try:
        out = transport.run(serial, "cat /proc/uptime", timeout_s=15).stdout.strip()
        uptime = float(out.split()[0]) if out else 9999
    except Exception:
        uptime = 9999
    if uptime < fresh_boot_uptime_s:
        if stop_event is not None and stop_event.is_set():
            return status
        sleep_interruptible(stop_event, wait_after_boot_s)
        status["settled"] = True

    # 3) force-stop running THIRD-PARTY app packages (best effort; system
    #    apps are persistent and restart anyway). timeout wraps each
    #    force-stop so a stuck app cannot hang the loop.
    force_cmd = ("for p in $(pm list packages -3 2>/dev/null | cut -d: -f2); do "
                 "timeout 10 am force-stop $p 2>/dev/null; done")
    try:
        transport.shell_root(serial, force_cmd, timeout_s=180, check=False)
        status["force_stopped"] = True
    except Exception:
        pass

    # 4) am kill-all (safety net)
    try:
        transport.shell_root(serial, "am kill-all", timeout_s=30, check=False)
        status["killed"] = True
    except Exception:
        pass

    # 5) drop caches (page cache + dentries + inodes)
    try:
        transport.shell_root(serial, "echo 3 > /proc/sys/vm/drop_caches",
                                 timeout_s=30, check=False)
        status["dropped"] = True
    except Exception:
        pass
    return status


def reboot_device_and_wait(serial: str, wait_after_boot_s: int = 45,
                           stop_event=None, timeout_s: int = 600) -> dict:
    """重启 → 上线 → boot_completed → 解锁保持亮屏 → settle+清理（合成编排）。

    precondition 的"重启"段一个函数做完：
      1. adb reboot，先等旧连接断开、再等设备重新上线（get-state == device）
      2. 等 sys.boot_completed=1（framework 就绪，dumpsys 可用）
      3. unlock_and_stay_awake()：唤醒+解除 keyguard+保持亮屏
         （解锁后才能做抖音打碎等屏幕交互）
      4. cleanup_after_boot()：settle（fresh boot 干等 wait_after_boot_s，
         此时屏幕已解锁亮屏）+ force-stop 三方 + kill-all + drop caches
    失败抛 RuntimeError；stop_event 置位则放弃（返回 {}）。
    """
    try:
        cp = subprocess.run(["adb", "-s", serial, "reboot"],
                            capture_output=True, timeout=60, check=False)
    except Exception as exc:
        # The adb client sometimes hangs while the device is already
        # rebooting. If the device leaves "device" state, treat it as
        # started instead of failing the whole run.
        gone = False
        for _ in range(15):
            time.sleep(1)
            try:
                st = subprocess.run(["adb", "-s", serial, "get-state"],
                                    capture_output=True, text=True,
                                    timeout=5, check=False).stdout.strip()
            except Exception:
                st = ""
            if st != "device":
                gone = True
                break
        if not gone:
            raise RuntimeError(f"adb reboot failed: {exc}")
        cp = None
    if cp is not None and cp.returncode != 0:
        raise RuntimeError(f"adb reboot rc={cp.returncode}: "
                           f"{cp.stdout} {cp.stderr}")

    def _get_state() -> str:
        try:
            return subprocess.run(["adb", "-s", serial, "get-state"],
                                  capture_output=True, text=True,
                                  timeout=10).stdout.strip()
        except Exception:
            return ""

    # 先等旧连接真正断开（否则可能读到重启前残留的 boot_completed）
    deadline = time.monotonic() + timeout_s / 2
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return {}
        if _get_state() != "device":
            break
        sleep_interruptible(stop_event, 2)
    # 断开后等重新上线
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return {}
        if _get_state() == "device":
            break
        sleep_interruptible(stop_event, 2)
    else:
        raise RuntimeError(f"device {serial} did not come back after reboot")

    # 等 boot_completed（解锁需要 framework 就绪）
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return {}
        try:
            out = transport.run(serial, "getprop sys.boot_completed", timeout_s=15).stdout.strip()
        except Exception:
            out = ""
        if out == "1":
            break
        sleep_interruptible(stop_event, 5)
    else:
        raise RuntimeError(f"device {serial}: boot_completed not seen after "
                           f"reboot")

    # 解锁保持亮屏 → 随后的 settle 在亮屏态下进行
    unlock_and_stay_awake(serial, stop_event=stop_event)

    status = cleanup_after_boot(serial, wait_after_boot_s=wait_after_boot_s,
                                stop_event=stop_event)
    if not status.get("booted"):
        if stop_event is not None and stop_event.is_set():
            return status
        raise RuntimeError(f"device {serial}: boot_completed not seen after "
                           f"reboot (status={status})")
    return status


def is_device_awake(serial: str) -> Tuple[bool, str]:
    try:
        out = transport.shell(serial, "dumpsys power", timeout_s=30, check=True)
    except Exception as e:
        return False, f"ERR:{e}"

    wake_lines = [ln.strip() for ln in out.splitlines() if "mWakefulness" in ln]
    awake = any(("Awake" in ln) or ("mWakefulness=1" in ln) for ln in wake_lines)

    if wake_lines:
        summary = " | ".join(wake_lines[:4])
    else:
        summary = " | ".join(out.splitlines()[:3]).strip()
    return awake, summary


_UNLOCK_CMDS = [
    "input keyevent KEYCODE_WAKEUP || true",
    "wm dismiss-keyguard || true",
    "input keyevent KEYCODE_MENU || true",
    "input swipe 300 1400 300 400 200 || true",
    "svc power stayon true || true",
    "settings put global stay_on_while_plugged_in 3 || true",
    "settings put system screen_off_timeout 1800000 || true",
]


def unlock_and_stay_awake(
    serial: str,
    log_path: Optional[Path] = None,
    *,
    retries: int = 3,
    retry_sleep_s: int = 2,
    stop_event=None,
) -> bool:
    """解锁/唤醒/保持亮屏（重启后的 precondition 用；不含冷却与锁频）。

    重启后 Android 回到锁屏/息屏态——抖音打碎与后续负载需要屏幕已唤醒、
    keyguard 已解除。只做解锁相关命令并轮询 mWakefulness 确认，
    不碰 framework/冷却/锁频（那些由 prepare_cooldown_and_lock
    在 prepare 阶段负责）。
    """
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)

    def _log(msg: str) -> None:
        if log_path is None:
            return
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"{msg}  {datetime.now().isoformat()}\n")

    _log("[unlock_and_stay_awake] start")
    for attempt in range(1, max(1, retries) + 1):
        if stop_event is not None and stop_event.is_set():
            return False
        for cmd in _UNLOCK_CMDS:
            _log(f"$ {cmd}")
            try:
                out = transport.shell_retry(serial, cmd, timeout_s=20, retries=1,
                                      retry_sleep_s=1)
                if out and out.strip():
                    _log(out.strip())
            except Exception as e:
                _log(f"ERR: {e}")
        awake, wake_out = is_device_awake(serial)
        _log(f"awake={awake} wake_out={wake_out}")
        if awake:
            _log("[unlock_and_stay_awake] done (awake)")
            return True
        if attempt < max(1, retries):
            sleep_interruptible(stop_event, max(0, retry_sleep_s))
    _log("[unlock_and_stay_awake] never awake within retries")
    return False
