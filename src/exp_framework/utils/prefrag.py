"""Prefrag（打碎）precondition：以用户操作方式（抖音刷视频等）耗尽 buddy order2+ 内存。

慢节奏深交互（用户确认的形态）：
  对每个重内存应用：am start 点开 → 自定义交互（抖音刷视频、bilibili 点视频等，
  不是 monkey 随机事件）→ 驻留后台 → 切下一个应用。
  切换由脚本显式控制（不是 monkey 随机 appswitch），模拟"点开→玩→切走"。

网络控制（实测：airplane_mode 标记在 Pixel6 不断网，必须组件级）：
  打碎阶段：网络开（svc wifi enable）——应用加载内容，内存占用大
  打碎完成后：断网（svc wifi disable）——冷启动阶段等效飞行模式（排除网络因素）

注意：打碎应用（backend.packages 之外的专用重内存应用）与冷启动负载包必须
不相交——打碎时启动过的应用是热进程，后面冷启动测它们就不是冷启动了
（memstress.prepare 调用前会校验 disjoint）。
"""
from __future__ import annotations

import argparse
import shlex
import sys
import time
from typing import Dict, List, Optional, Sequence

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from exp_framework import transport
from exp_framework.utils.buddyinfo_utils import parse_buddyinfo

DEFAULT_ZONE = "Normal"
DEFAULT_EVENTS_PER_APP = 1200
DEFAULT_THROTTLE_MS = 60
DEFAULT_SEED = 42

# 重内存打碎应用（已确认设备安装；与 memstress 负载包不相交）
DEFAULT_FRAGMENT_APPS = [
    "com.ss.android.ugc.aweme",       # 抖音刷视频（bilibili 点击率低，弃用）
]


def _buddy_high_order_sum(serial: str, min_order: int = 2) -> int:
    """读 /proc/buddyinfo，返回 Normal zone 的 order>=min_order 页数之和。"""
    out = transport.shell_root(serial, "cat /proc/buddyinfo",
                                   timeout_s=15, check=False)
    zones = parse_buddyinfo(out)
    orders = zones.get(DEFAULT_ZONE, [])
    if len(orders) <= min_order:
        return 0
    return sum(orders[min_order:])


def set_network(serial: str, enabled: bool, ssid: str | None = None,
                security: str = "open",
                password: str | None = None) -> None:
    """组件级断网/联网（飞行模式标记在 Pixel6 不断网，实测必须 svc）。

    ssid 非空时，在 svc wifi enable 之后显式 connect-network；部分设备
    （例如 1A 的 user build）在飞行模式标记下不会自动连已保存网络，
    只 enable 会导致 prefrag 刷抖音没有网络。
    """
    cmd = "svc wifi enable" if enabled else "svc wifi disable"
    transport.shell_root(serial, cmd, timeout_s=15, check=False)
    if enabled and ssid:
        args = f"{shlex.quote(ssid)} {shlex.quote(security)}"
        if password:
            args += f" {shlex.quote(password)}"
        transport.shell_root(
            serial,
            f"cmd wifi connect-network {args}",
            timeout_s=15, check=False)
        for _ in range(10):
            out = transport.shell_root(serial, "cmd wifi status",
                                       timeout_s=10, check=False)
            if "connected to" in (out or ""):
                break
            time.sleep(1)
    if not enabled:
        transport.shell_root(serial, "svc data disable",
                                 timeout_s=15, check=False)
    print(f"[fragment] network {'ON' if enabled else 'OFF（冷启动等效飞行模式）'}"
          f"{(' ssid=' + ssid) if enabled and ssid else ''}",
          flush=True)


def fragment_douyin_until(serial: str, threshold: int = 2000,
                            max_swipes: int = 400,
                            gap_s: float = 0.5,
                            pkg: str = "com.ss.android.ugc.aweme") -> Dict:
    """刷抖音直到 order2+ < threshold（每次 swipe 后采样），达标即停。

    pkg 默认完整版抖音；设备只装了极速版时可传
    com.ss.android.ugc.aweme.lite（splash 类名相同）。
    固定滑动坐标（屏幕中部，不下拉通知栏），每 swipe 一次采样
    /proc/buddyinfo——order2+ 降到阈值（默认 2000）就停，打碎结束。
    返回 {swipes, final_o2, low_o2, threshold_met, pkg}。
    """
    from exp_framework.utils.interactive import _swipe

    activity = f"{pkg}/com.ss.android.ugc.aweme.splash.SplashActivity"
    result: Dict = {"swipes": 0, "final_o2": 0, "low_o2": 2**31,
                    "threshold_met": False, "pkg": pkg}
    transport.shell_root(serial, f"am force-stop {pkg}",
                             timeout_s=8, check=False)
    time.sleep(0.5)
    transport.shell_root(
        serial, f"am start -n {activity}",
        timeout_s=15, check=False)
    time.sleep(4.0)  # 首屏视频加载

    for i in range(max_swipes):
        _swipe(serial, 540, 1800, 540, 600, 300)   # 刷下一个视频
        o2 = _buddy_high_order_sum(serial)
        result["swipes"] = i + 1
        result["final_o2"] = o2
        result["low_o2"] = min(result["low_o2"], o2)
        if o2 < threshold:
            result["threshold_met"] = True
            print(f"[fragment] swipe {i+1}: order2+={o2} < {threshold} —— 达标",
                  flush=True)
            break
        if (i + 1) % 10 == 0:
            print(f"[fragment] swipe {i+1}: order2+={o2}", flush=True)
        time.sleep(gap_s)
    return result


def fragment(serial: str, apps: Sequence[str], events_per_app: int,
             seed: int, throttle_ms: int, sample_interval_s: float = 0.5,
             buddy_threshold: int = 2000) -> int:
    """逐应用交互打碎（INTERACTION_MAP 分发：douyin 刷视频/bilibili 点视频/
    youtube 下滑+点视频/camera 拍照），应用驻留后台。返回打碎后 order2+。

    sample_interval_s: 打碎期间高频采样 order2+（观察碎片化速度）。
    """
    from exp_framework.utils.interactive import (
        INTERACTION_MAP,
        interact_bilibili,
        interact_camera,
        interact_youtube,
    )

    def _interact(pkg: str) -> None:
        kind = INTERACTION_MAP.get(pkg, "")
        try:
            if kind == "douyin":
                # 上下 swipe 刷视频，每次 swipe 采样 order2——<threshold 即停
                r = fragment_douyin_until(
                    serial, threshold=buddy_threshold,
                    max_swipes=400,
                    gap_s=throttle_ms / 1000.0)
            elif kind == "bilibili":
                r = interact_bilibili(serial, clicks=max(4, events_per_app // 100),
                                      gap_s=throttle_ms / 1000.0)
            elif kind == "youtube":
                r = interact_youtube(serial, swipes=3, gap_s=0.8)
            elif pkg == "com.google.android.GoogleCamera":
                r = interact_camera(serial, shots=5)
            else:
                # 通用：启动 + 点弹窗 + 固定区域滑动（暂未精细化交互的应用）
                transport.shell_root(
                    serial, f"am start -n {pkg}", timeout_s=30, check=False)
                time.sleep(3)
                r = {"swiped": 0, "errors": 0}
        except Exception as e:
            r = {"errors": 1, "exc": str(e)[:100]}
        print(f"[fragment] {pkg} ({kind}) 交互完成: {r}", flush=True)

    # 打碎前清后台（用户确认关键）：killall 让 order2 起点干净、波动小
    transport.shell_root(serial, "am kill-all || true", timeout_s=15,
                             check=False)
    time.sleep(2)
    before = _buddy_high_order_sum(serial)
    print(f"[fragment] 打碎前 order2+={before}", flush=True)
    import threading
    samples: List[int] = []
    stop_sampling = threading.Event()

    def _sampler():
        while not stop_sampling.wait(sample_interval_s):
            samples.append(_buddy_high_order_sum(serial))

    sampler_t = threading.Thread(target=_sampler, daemon=True)
    sampler_t.start()

    for pkg in apps:
        _interact(pkg)
        o2 = _buddy_high_order_sum(serial)
        print(f"[fragment] {pkg} 后 order2+={o2}", flush=True)

    stop_sampling.set()
    sampler_t.join(timeout=5)
    if samples:
        print(f"[fragment] 打碎期间采样曲线（{sample_interval_s}s 间隔）: {samples}",
              flush=True)
    after = _buddy_high_order_sum(serial)
    print(f"[fragment] 打碎完成 order2+={after} "
          f"（相对 {before} 降 {(before - after) / max(1, before) * 100:.0f}%）",
          flush=True)
    return after


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="prefrag：自定义交互（抖音刷视频等）打碎 buddy 内存")
    p.add_argument("--serial", required=True)
    p.add_argument("--apps", nargs="*", default=None,
                   help="打碎应用包列表（默认 7 个重内存应用）")
    p.add_argument("--events-per-app", type=int, default=DEFAULT_EVENTS_PER_APP)
    p.add_argument("--throttle-ms", type=int, default=DEFAULT_THROTTLE_MS)
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--threshold", type=int, default=2000,
                   help="order2+ 打碎达标阈值（默认 2000）")
    p.add_argument("--network-off-after", action="store_true",
                   help="打碎完成后断网（冷启动阶段等效飞行模式）")
    p.add_argument("--no-fragment", action="store_true",
                   help="只做网络控制（调试用）")
    args = p.parse_args(argv)

    transport.ensure_privilege(args.serial)
    apps = list(args.apps) if args.apps else DEFAULT_FRAGMENT_APPS

    set_network(args.serial, enabled=True)   # 打碎阶段网络开（应用加载内容）
    if not args.no_fragment:
        fragment(args.serial, apps, args.events_per_app,
                 args.seed, args.throttle_ms,
                 buddy_threshold=args.threshold)
    if args.network_off_after:
        set_network(args.serial, enabled=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
