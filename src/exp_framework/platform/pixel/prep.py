"""Pixel 6 专有的设备准备：热区冷却、锁频（global_freq_lock）、关热降频 trip、framework 停启。

这些依赖 Pixel 的 thermal_zone 编号和 Google 内核的 global_freq_lock 节点，不适用于别的机型/平台；
通用动作（重启、zram、开机清理、解锁）在 utils/android_device.py。
"""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from exp_framework import transport
from exp_framework.utils.signal_utils import sleep_interruptible
from exp_framework.platform.pixel.thermal_model import compute_virtual_skin
from exp_framework.utils.android_device import cleanup_after_boot


def _read_thermal_zone(serial: str, zone: str) -> float:
    out = transport.shell_root(
        serial, f"cat /sys/class/thermal/{zone}/temp 2>/dev/null || echo -1",
        timeout_s=30, check=False)
    val = out.strip()
    if not val:
        raise RuntimeError(f"adb returned empty output for {zone} temp on {serial}")
    try:
        celsius = float(val) / 1000.0
    except ValueError:
        raise RuntimeError(f"unexpected temp value {val!r} for {zone} on {serial}")
    if celsius < 0:
        raise RuntimeError(f"reading {zone} temp failed on device {serial} (raw={val!r})")
    return celsius


def _read_battery_temp(serial: str) -> Optional[float]:
    """Fallback when the battery thermal zone is missing or clearly invalid."""
    out = transport.shell_root(
        serial, "dumpsys battery 2>/dev/null | grep -m1 temperature",
        timeout_s=10, check=False)
    try:
        # "  temperature: 231" -> 23.1 C
        return float(out.split(":", 1)[1].strip()) / 10.0
    except (IndexError, ValueError):
        return None


def _read_battery_by_type(serial: str) -> Optional[float]:
    """Resolve the battery thermal zone by type; oriole renumbers zones at runtime."""
    out = transport.shell_root(
        serial,
        "grep -l '^battery$' /sys/class/thermal/thermal_zone*/type 2>/dev/null | head -1",
        timeout_s=10, check=False)
    path = out.strip().splitlines()[0] if out.strip() else ""
    if not path:
        return None
    try:
        return _read_thermal_zone(serial, Path(path).parent.name)
    except Exception:
        return None


def _zone_by_type(serial: str, type_name: str) -> Optional[str]:
    """Resolve a thermal zone name by its type file (layout differs on A16/A17)."""
    try:
        out = transport.shell_root(
            serial,
            f"grep -l '^{type_name}$' /sys/class/thermal/thermal_zone*/type 2>/dev/null | head -1",
            timeout_s=30, check=False)
    except Exception:
        return None
    path = (out or "").strip().splitlines()[0] if (out or "").strip() else ""
    return Path(path).parent.name if path else None


def _read_thermal_opt(serial: str, zone: Optional[str]) -> Optional[float]:
    if not zone:
        return None
    try:
        val = _read_thermal_zone(serial, zone)
    except Exception:
        return None
    return val if 0.0 <= val <= 150.0 else None


COOLDOWN_TYPES = (
    ("BIG", 50.0),
    ("MID", 55.0),
    ("LITTLE", 60.0),
    ("G3D", 55.0),
    ("battery", 40.0),
)

# Android 16/17 renumber thermal zones between boots. Resolve by type.
SKIN_SOURCE_TYPES = (
    ("quiet_therm", "quiet"),
    ("qi_therm", "qi"),
    ("usb_pwr_therm2", "usb"),
    ("disp_therm", "disp"),
    ("gnss_tcxo_therm", "gnss"),
    ("battery", "battery"),
)


# VIRTUAL-SKIN 硬冷却阈值：thermal HAL 55°C 关机红线。
# 温度账：settle 升温(+4.5°C 实测) + 运行升幅(+11°C) = +15.5°C →
# 冷却判据须 ≤ 39.5°C（55 - 15.5）→ 取 39°C。
# 可达性：冷却 45s 已到 40.6°C（不是极限），判据 39°C 意味着冷却更久
# （设备彻底凉时 gnss/qi 可降到 38-39°C），不是物理下限（43°C 判据
# 40.6 就放行导致 settle 后 44.9 超线的教训）。settle 后复查循环兜底。
VIRTUAL_SKIN_SAFE_C = 39.0




PLATEAU_DELTA_C = 1.0        # plateau: delta T <= 1C between samples


PLATEAU_SAMPLES = 3          # consecutive samples for plateau/abs-stable


PLATEAU_MAX_C = 65.0         # plateau balance temperature upper bound


COOLDOWN_TIMEOUT_S = 600


FRAMEWORK_READY_TIMEOUT_S = 180


# framework start 后稳定等待：get-config 可达 ≠ 系统完全就绪，
# 冷启动多 app（burst）需要 zygote/AMS/PMS 完全稳定，否则偶发启动失败
# （实测 start 后立刻 am start 报 Can't find service: activity）。
FRAMEWORK_SETTLE_S = 15


# 锁频 ~75% of max（全部 3 个 cluster；就近可用 OPP：73.7% / 73.8% / 73.1%）。
# 80% 档（1401/1836/2252）实测 40 轮 BIG 贴 115°C 内核 trip 线，降至 75% 留余量。
# 通过内核 global_freq_lock 锁定（屏蔽一切其他频率设置源）：
# 写 cpuN/cpufreq/global_freq_lock = 锁定值（kHz），写 0 解除。
GFL = "/sys/devices/system/cpu/cpu$i/cpufreq/global_freq_lock"


LOCK_FREQ_TABLE = {
    30: (574000, 696000, 851000),
    40: (738000, 910000, 1106000),
    50: (930000, 1197000, 1426000),
    75: (1328000, 1663000, 2048000),
    100: (1803000, 2253000, 2802000),
}


def lock_freq_cmd(percent: int) -> str:
    """Return global_freq_lock command for a supported percentage.

    The table is intentionally explicit: these are the nearest available OPPs
    used in previous Pixel 6 experiments, not a runtime frequency calculation.
    """
    if percent not in LOCK_FREQ_TABLE:
        raise ValueError("unsupported lock_freq_percent=%r; choose one of %s"
                         % (percent, sorted(LOCK_FREQ_TABLE)))
    little, mid, big = LOCK_FREQ_TABLE[percent]
    return (
        "for i in 0 1 2 3; do "
        f"echo {little} > {GFL} 2>/dev/null; "
        "done; "
        "for i in 4 5; do "
        f"echo {mid} > {GFL} 2>/dev/null; "
        "done; "
        "for i in 6 7; do "
        f"echo {big} > {GFL} 2>/dev/null; "
        "done")


LOCK_FREQ_75PCT_CMD = lock_freq_cmd(75)


# 冷却最低频：framework-stop 后锁到各核 cpuinfo_min（每 cluster 不同：
# little=300000 / mid=400000 / big=500000），空转降温最快。
# 不能写死单一值——store 校验 lock < cpuinfo_min 会 EINVAL。
LOCK_FREQ_MIN_CMD = (
    "for i in 0 1 2 3 4 5 6 7; do "
    f"m=$(cat /sys/devices/system/cpu/cpu$i/cpufreq/cpuinfo_min_freq 2>/dev/null); "
    f"[ -n \"$m\" ] && echo $m > {GFL} 2>/dev/null; "
    "done")


# 解除频率锁（实验结束/解锁场景）
LOCK_FREQ_UNLOCK_CMD = (
    "for i in 0 1 2 3 4 5 6 7; do "
    f"echo 0 > {GFL} 2>/dev/null; "
    "done")


def wait_for_cool_down(
    serial: str,
    zones: list = None,
    max_temps: dict = None,
    poll_s: int = 10,
    max_wait_s: Optional[float] = None,  # None = 无限冷却，直到达标
    plateau_samples: int = PLATEAU_SAMPLES,
    stop_event=None,
) -> dict:
    # Android 16/17 renumber thermal zones; resolve cooldown zones by type.
    if zones is None:
        zones = []
        resolved = {}
        for type_name, limit in COOLDOWN_TYPES:
            z = _zone_by_type(serial, type_name)
            if z and z not in resolved:
                zones.append(z)
                resolved[z] = limit
        if not zones:
            for _ in range(3):
                time.sleep(5)
                resolved = {}
                for type_name, limit in COOLDOWN_TYPES:
                    z = _zone_by_type(serial, type_name)
                    if z and z not in resolved:
                        zones.append(z)
                        resolved[z] = limit
                if zones:
                    break
        if not zones:
            print("[cool_down] WARNING: no thermal zones after retries; "
                  "fixed 60s cooldown instead of failing the run", flush=True)
            time.sleep(60)
            return {}
        max_temps = resolved
    elif max_temps is None:
        max_temps = {}

    # VIRTUAL-SKIN sources are also resolved by type and invalid sensors are
    # skipped (e.g. disp_therm reads -9C on some A16 boots).
    skin_zones = []
    for type_name, alias in SKIN_SOURCE_TYPES:
        z = _zone_by_type(serial, type_name)
        if z:
            skin_zones.append((alias, z))

    t0 = time.time()
    stable_abs = 0
    prev_temps = None
    plateau_run = 0
    offline_run = 0
    empty_run = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            print("[cool_down] aborted by stop signal", flush=True)
            return {z: -1.0 for z in zones}

        # A device that falls off adb must fail the run instead of spinning
        # here forever: max_wait_s=None means "cool until the thresholds are
        # met", and with no device the thresholds are never met.
        if not transport.is_online(serial):
            offline_run += 1
            print(f"[cool_down] device offline ({offline_run}/3)", flush=True)
            if offline_run >= 3:
                raise RuntimeError(
                    f"device lost: {serial} went offline during cool_down")
            sleep_interruptible(stop_event, poll_s)
            continue
        offline_run = 0

        temps = {}
        for z in zones:
            val = _read_thermal_opt(serial, z)
            if val is not None:
                temps[z] = val

        # Online but unreadable (broken su / missing thermal zone): also fail
        # instead of looping forever. Six polls is about one minute at the
        # default 10 s interval.
        if not temps:
            empty_run += 1
            print(f"[cool_down] no thermal data ({empty_run}/6)", flush=True)
            if empty_run >= 6:
                raise RuntimeError(
                    f"cool_down: no thermal data from {serial} for {empty_run} polls")
        else:
            empty_run = 0

        skin_temps = {}
        for alias, z in skin_zones:
            val = _read_thermal_opt(serial, z)
            if val is not None:
                skin_temps[alias] = val
        battery = skin_temps.get("battery")
        if battery is None or not (5.0 <= battery <= 60.0):
            battery = _read_battery_temp(serial)
            if battery is not None:
                skin_temps["battery"] = battery
                print(f"[cool_down] battery zone invalid, using dumpsys "
                      f"battery {battery:.1f}°C", flush=True)

        elapsed = time.time() - t0
        skin = compute_virtual_skin(skin_temps)
        parts = "  ".join(f"{z.split('_')[-1]}={temps[z]:.1f}°C" for z in zones if z in temps)
        if not (skin != skin):
            parts += f"  skin={skin:.1f}°C"

        # Absolute thresholds only over zones that returned a valid value.
        abs_ok = bool(temps) and all(
            temps[z] <= max_temps.get(z, 999.0) for z in temps)
        if not (skin != skin):
            abs_ok = abs_ok and skin <= VIRTUAL_SKIN_SAFE_C
        stable_abs = stable_abs + 1 if abs_ok else 0

        if prev_temps is not None:
            common = [z for z in temps if z in prev_temps]
            deltas = [abs(temps[z] - prev_temps[z]) for z in common]
            if deltas and all(d <= PLATEAU_DELTA_C for d in deltas) and                all(t <= PLATEAU_MAX_C for t in temps.values()):
                plateau_run += 1
            else:
                plateau_run = 0
        prev_temps = temps

        print(f"[cool_down] {parts}  abs={stable_abs}/{plateau_samples} "
              f"plateau={plateau_run}/{plateau_samples}  elapsed={elapsed:.0f}s", flush=True)
        if stable_abs >= plateau_samples:
            return temps
        if max_wait_s is not None and elapsed >= max_wait_s:
            print(f"[cool_down] timeout after {elapsed:.0f}s", flush=True)
            return temps
        sleep_interruptible(stop_event, poll_s)


def cool_down_with_framework_stop(
    serial: str,
    *,
    stop_event=None,
    max_wait_s: Optional[float] = None,  # None = 无限冷却，直到达标
    log_path: Optional[Path] = None,
    lock_freq_percent: int = 75,
    cool: bool = True,
) -> dict:
    """保持 framework 运行，锁最低频，冷却到 VIRTUAL-SKIN 硬阈值（39°C）。

    不 start/stop framework——反复启停本身是实验波动源（system_server 重启、
    后台重新加载影响冷启动一致性；用户确认）。framework 运行态 idle 时
    VIRTUAL-SKIN 基线随设备热状态漂移（凉时 ~38-39，热时 44+）——冷却到
    阈值可能需要较长时间（设备热时无限等待，stop_event 可中断）。
    锁 min 期间 framework 在跑（系统慢但可用），冷却达标后按
    lock_freq_percent 锁频返回。
    """
    def _log(msg: str) -> None:
        print(f"[cool_down] {msg}", flush=True)
        if log_path is not None:
            try:
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(f"{msg}  {datetime.now().isoformat()}\n")
            except Exception:
                pass

    if cool:
        _log("[lock_cpu_freq_min] global_freq_lock=cpuinfo_min (framework 保持运行)")
        transport.shell_root(serial, LOCK_FREQ_MIN_CMD, timeout_s=10,
                                 tty=True, check=False)
        temps = wait_for_cool_down(serial, stop_event=stop_event,
                                   max_wait_s=max_wait_s)
    else:
        # 只要锁频、不要降温：跳过锁 min + 温度轮询，直接锁目标百分比。
        # （config.platform.cooldown=false 时的语义；降温由实验自己的条件控制）
        _log("[cool_down] skipped (cooldown=false)")
        temps = {}

    freq = LOCK_FREQ_TABLE[lock_freq_percent]
    _log("[lock_cpu_freq_%dpct] global_freq_lock=%d/%d/%dMHz"
         % (lock_freq_percent, freq[0] // 1000, freq[1] // 1000,
            freq[2] // 1000))
    transport.shell_root(serial, lock_freq_cmd(lock_freq_percent), timeout_s=10,
                             tty=True, check=False)
    return temps


def prepare_cooldown_and_lock(
    serial: str,
    out_dir: Path,
    *,
    retries: int,
    retry_sleep_s: int,
    stop_event=None,
    lock_freq_percent: int = 75,
    cool: bool = True,
) -> None:
    """每轮 prepare：环境准备 + (可选)冷却 + 锁频（不含解锁；解锁在 precondition 重启链）。

    每轮采样前的设备准备（幂等，可每轮重跑）：
    - 系统环境：SELinux permissive、防热降频 trip、dexopt skip、飞行模式
    - cleanup_after_boot + am kill-all：干净内存基线
    - cool_down_with_framework_stop：冷却到 VIRTUAL-SKIN 阈值 + 按百分比锁频
    - post_framework_cleanup：framework 重启后二次清理
    解锁（wake/keyguard）不在本函数——由 unlock_and_stay_awake 在
    precondition 的重启链中执行。
    """

    log_path = out_dir / "device_prepare_log.txt"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 解锁/唤醒/保持亮屏已抽为 unlock_and_stay_awake（precondition 重启后
    # 复用同一实现）；这里只保留非解锁的"环境准备"命令。
    with log_path.open("a", encoding="utf-8") as f:
        # Boot cleanup: force-stop all apps + drop caches (best effort)
        cleanup_status = cleanup_after_boot(serial, stop_event=stop_event)
        f.write(f"[boot_cleanup] {cleanup_status}  {datetime.now().isoformat()}\n")
        f.flush()
        if stop_event is not None and stop_event.is_set():
            f.write("[boot_cleanup] aborted by stop signal\n")
            f.flush()
            return

        for prep_cmd, label in (
            # Component-level network off.  The airplane-mode flag alone does
            # not cut data on Pixel6 (measured; see prefrag.set_network), so
            # svc wifi/data disable is required.  This used to live in an
            # unused list (dead code), which silently left runs online.
            ("settings put global airplane_mode_on 1 || true; "
             "am broadcast -a android.intent.action.AIRPLANE_MODE --ez state true || true; "
             "svc wifi disable || true; "
             "svc data disable || true; "
             "svc bluetooth disable || true",
             "network_off"),
            # Read-back: all of these must report off, else the run is invalid.
            ("echo airplane=$(settings get global airplane_mode_on); "
             "cmd connectivity airplane-mode; "
             "dumpsys wifi 2>/dev/null | grep -m1 -i 'Wi-Fi is'",
             "network_off_verify"),
            # 静音：音乐/铃声/通知等全 0；闹钟流索引下限为 1，设 1 + DND 兜底。
            ("for s in 1 2 3 5 8 10 11; do "
             "cmd media_session volume --stream $s --set 0 2>/dev/null || true; done; "
             "cmd media_session volume --stream 4 --set 1 2>/dev/null || true; "
             "cmd notification set_dnd on 2>/dev/null || true; "
             "settings put system haptic_feedback_enabled 0 2>/dev/null || true; "
             "settings put system sound_effects_enabled 0 2>/dev/null || true",
             "mute_device"),
            ("svc bluetooth disable 2>/dev/null || true", "bluetooth_off"),
            ("setenforce 0 2>/dev/null || true", "setenforce 0"),
            # Disable thermal passive downclocking (kernel cpufreq cooling
            # trips at 80C passive trip on the CPU zones; raise the trip so
            # the locked frequency is never overridden). Hot shutdown trip
            # stays; mitigated by the 80% lock (lower heat).
            ("echo 115000 > /sys/class/thermal/thermal_zone0/trip_point_2_temp 2>/dev/null || true; "
             "echo 115000 > /sys/class/thermal/thermal_zone1/trip_point_2_temp 2>/dev/null || true; "
             "echo 115000 > /sys/class/thermal/thermal_zone2/trip_point_2_temp 2>/dev/null || true",
             "disable_thermal_downclock"),
            # Skip boot dexopt so dex2oat does not compete with the workload
            # (already-compiled apps keep their odex; only uncompiled boot
            # apps interpret).
            ("setprop pm.dexopt.boot skip 2>/dev/null || true", "dexopt_boot_skip"),
            # 后台 dexopt 也关掉：JobScheduler 空闲/充电时触发的编译同样
            # 会污染冷启动耗时测量（bg-dexopt 与 boot 属性独立）。
            ("setprop pm.dexopt.bg-dexopt skip 2>/dev/null || true; "
             "setprop pm.dexopt.first-boot skip 2>/dev/null || true",
             "dexopt_bg_skip"),
        ):
            f.write(f"\n[{label}] {datetime.now().isoformat()}\n")
            f.write(f"$ {prep_cmd}\n")
            try:
                out = transport.shell_root(
                    serial, prep_cmd, timeout_s=10, tty=True, check=False)
                if out.strip():
                    f.write(out)
                    if not out.endswith("\n"):
                        f.write("\n")
            except Exception as e:
                f.write(f"ERR: {e}\n")

        # Cool down: 自包含加速冷却（stop framework → 空转冷却 → 锁频 80% →
        # start framework → 就绪确认）。锁频在冷却后执行，实验起始温度真实；
        # 冷却期间 CPU 最低频空转，降温比锁频态快得多。
        f.write(f"[cool_down] start {datetime.now().isoformat()}\n")
        temps: dict = {}
        try:
            temps = cool_down_with_framework_stop(
                serial, stop_event=stop_event, log_path=log_path,
                lock_freq_percent=lock_freq_percent, cool=cool)
        finally:
            f.write(f"[cool_down] done BIG={temps.get('thermal_zone0', -1):.1f}°C "
                    f"LITTLE={temps.get('thermal_zone2', -1):.1f}°C "
                    f"SKIN={temps.get('thermal_zone16', -1):.1f}°C "
                    f"(55°C 关机红线)  "
                    f"{datetime.now().isoformat()}\n")
            f.flush()

        # Framework start 后重新清理（cleanup_after_boot 在 framework-stop 前
        # 执行的效果被 framework 重启冲掉：start 后 system_server 重启、
        # 缓存重新填充——负载起点内存状态应是清理后的干净态，而非重启后的
        # 随机态。best effort：force-stop 三方包 + am kill-all + drop caches。
        f.write(f"[post_framework_cleanup] {datetime.now().isoformat()}\n")
        for post_cmd in (
            "for p in $(pm list packages -3 2>/dev/null | cut -d: -f2); do "
            "timeout 10 am force-stop $p 2>/dev/null; done",
            "am kill-all || true",
            "echo 3 > /proc/sys/vm/drop_caches 2>/dev/null; true",
        ):
            f.write(f"$ {post_cmd}\n")
            try:
                out = transport.shell_root(
                    serial, post_cmd, timeout_s=30, check=False)
                if out.strip():
                    f.write(out)
                    if not out.endswith("\n"):
                        f.write("\n")
            except Exception as e:
                f.write(f"ERR: {e}\n")
        f.write(f"[post_framework_cleanup] done {datetime.now().isoformat()}\n")
        f.flush()
