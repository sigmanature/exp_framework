"""douyin_swipe 实验后端：抖音前台快速持续 swipe（网络开）+ 可选后台驻留 app 压力。

- 网络：run() 开始先确保网络开（svc wifi enable），收尾断网（与 frag_ab 同款）。
- 前台压源：force-stop 抖音 -> 冷启 -> 快速 swipe 刷视频，直到 duration_s 用满。
- 后台驻留压力：backend_config["background_packages"] 非空时逐个启动并驻留；
  循环中周期检查存活，掉线即重启并把抖音切回前台。缺省/空列表 = 不启用。
- 后台 app 会占用内存/CPU 形成"前台刷视频 + 后台驻留"的复合压力。

配置（只有两项）：
  duration_s            压源运行时长（秒）
  background_packages   后台驻留包名列表（可空）

采样/设备准备/信号清理全部由前端框架提供。
"""
from __future__ import annotations

import json
import sys
import time
from typing import Any, Dict, List

from exp_framework.backend.memstress import resolve_activity, validate_packages
from exp_framework.experiment.experiment import Experiment, register
from exp_framework.utils.prefrag import set_network
from exp_framework import transport
from exp_framework.utils.interactive import _swipe
from exp_framework.utils.signal_utils import sleep_interruptible

DOUYIN = "com.ss.android.ugc.aweme"
DOUYIN_ACT = "com.ss.android.ugc.aweme/.splash.SplashActivity"

# 快刷：短 swipe 手势（100ms）+ 极短间隔（0.05s）
SWIPE = (540, 1800, 540, 600, 100)
SWIPE_GAP_S = 0.05
DOUYIN_LAUNCH_WAIT_S = 4.0
RESIDENCY_CHECK_EVERY = 50
RESIDENT_LAUNCH_WAIT_S = 1.0


@register("douyin_swipe")
class DouyinSwipe(Experiment):
    description = "抖音前台持续快速 swipe（网络开）+ 可选后台驻留 app 压力"
    requires_os = ("android",)
    params = {
        "background_packages": {
            "type": "array", "items": {"type": "string"}, "default": [],
            "description": "后台驻留的应用包名（空=只刷抖音）"},
        "duration_s": {
            "type": "integer", "default": 180,
            "description": "持续 swipe 的时长（秒）"},
    }

    def _cfg(self, key: str, default=None):
        return self.backend_config.get(key, default)

    # ---------------- prepare ----------------

    def prepare(self) -> Dict[str, Any]:
        self.duration_s = float(self._cfg("duration_s", 180))
        pkgs = list(self._cfg("background_packages", []) or [])
        if any(not isinstance(p, str) or not p.strip() for p in pkgs):
            raise RuntimeError(f"douyin_swipe: bad background_packages {pkgs!r}")
        self.background_packages = [p.strip() for p in pkgs]

        out = transport.shell(self.serial, f"pm list packages {DOUYIN}",
                                  timeout_s=20, check=False)
        if DOUYIN not in str(out):
            raise RuntimeError(f"douyin_swipe: {DOUYIN} not installed")

        self.background_components: Dict[str, str] = {}
        if self.background_packages:
            valid = validate_packages(self.serial, self.background_packages)
            missing = [p for p in self.background_packages if p not in valid]
            if missing:
                raise RuntimeError(
                    f"douyin_swipe: background packages not installed: {missing}")
            for pkg in self.background_packages:
                comp = resolve_activity(self.serial, pkg)
                if not comp:
                    raise RuntimeError(
                        f"douyin_swipe: cannot resolve launcher activity "
                        f"for {pkg}")
                self.background_components[pkg] = comp

        self._swipes = 0
        print(f"[{self.serial}] douyin_swipe: duration={self.duration_s}s "
              f"gap={SWIPE_GAP_S}s residents={self.background_packages}",
              file=sys.stderr, flush=True)
        return {"douyin_swipe": {
            "duration_s": self.duration_s,
            "background_packages": self.background_packages,
            "background_components": self.background_components}}

    def precondition(self) -> Dict[str, Any]:
        """无预打碎：本后端的压力在 run() 期间持续施加。"""
        return {}

    # ---------------- 设备端动作 ----------------

    def _douyin_start(self) -> None:
        transport.shell_root(self.serial, f"am force-stop {DOUYIN}",
                                 timeout_s=15, check=False)
        transport.shell_root(self.serial, f"am start -n {DOUYIN_ACT}",
                                 timeout_s=30, check=False)
        sleep_interruptible(self.stop_event, DOUYIN_LAUNCH_WAIT_S)

    def _douyin_foreground(self) -> bool:
        out = transport.shell_root(
            self.serial,
            "dumpsys activity activities | grep -m1 topResumedActivity",
            timeout_s=20, check=False)
        return DOUYIN in str(out)

    def _start_residents(self) -> None:
        """逐个启动后台驻留 app；启动会顶前台，最后把抖音切回来。"""
        for pkg, comp in self.background_components.items():
            print(f"[{self.serial}] resident start: {pkg}",
                  file=sys.stderr, flush=True)
            transport.shell_root(self.serial, f"am start -n {comp}",
                                     timeout_s=30, check=False)
            sleep_interruptible(self.stop_event, RESIDENT_LAUNCH_WAIT_S)
        if self.background_components:
            transport.shell_root(
                self.serial, f"am start -n {DOUYIN_ACT}",
                timeout_s=30, check=False)
            sleep_interruptible(self.stop_event, RESIDENT_LAUNCH_WAIT_S)

    def _keep_residents(self) -> None:
        """周期检查后台驻留 app 存活：掉线即重启，并把抖音切回前台。"""
        revived: List[str] = []
        for pkg in self.background_packages:
            out = transport.shell_root(self.serial, f"pidof {pkg}",
                                           timeout_s=15, check=False)
            if not str(out).strip():
                transport.shell_root(
                    self.serial, f"am start -n {self.background_components[pkg]}",
                    timeout_s=30, check=False)
                revived.append(pkg)
        if revived:
            print(f"[{self.serial}] resident revived: {revived}",
                  file=sys.stderr, flush=True)
            transport.shell_root(
                self.serial, f"am start -n {DOUYIN_ACT}",
                timeout_s=30, check=False)
            sleep_interruptible(self.stop_event, RESIDENT_LAUNCH_WAIT_S)

    def _stop_source(self) -> None:
        try:
            transport.shell_root(self.serial, f"am force-stop {DOUYIN}",
                                     timeout_s=15, check=False)
            for pkg in self.background_packages:
                transport.shell_root(self.serial, f"am force-stop {pkg}",
                                         timeout_s=15, check=False)
            set_network(self.serial, enabled=False)
        except Exception:
            pass

    # ---------------- 主循环 ----------------

    def run(self) -> Dict[str, Any]:
        set_network(self.serial, enabled=True)   # 首先确保网络开
        self._start_residents()
        self._douyin_start()

        t0 = time.monotonic()
        deadline = t0 + self.duration_s
        try:
            while not self.stop_event.is_set() and time.monotonic() < deadline:
                if self._swipes % RESIDENCY_CHECK_EVERY == 0:
                    if not self._douyin_foreground():
                        self._douyin_start()
                    self._keep_residents()
                _swipe(self.serial, *SWIPE)
                self._swipes += 1
                sleep_interruptible(self.stop_event, SWIPE_GAP_S)
        finally:
            self._stop_source()
        elapsed = time.monotonic() - t0

        meta = {"duration_s": self.duration_s,
                "elapsed_s": round(elapsed, 3),
                "swipes": self._swipes,
                "swipe_gap_s": SWIPE_GAP_S,
                "background_packages": self.background_packages}
        (self.work_dir / "douyin_swipe_meta.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        print(f"[{self.serial}] douyin_swipe done: swipes={self._swipes} "
              f"elapsed={elapsed:.1f}s", file=sys.stderr, flush=True)
        return {"douyin_swipe": meta}

    # ---------------- 收尾 ----------------

    def stop_device(self) -> None:
        self._stop_source()

    def cleanup(self) -> None:
        self._stop_source()

    def device_residuals(self, serial: str) -> List[str]:
        problems: List[str] = []
        for pkg in [DOUYIN] + list(self.background_packages):
            out = transport.shell_root(serial, f"pidof {pkg}",
                                           timeout_s=15, check=False)
            if str(out).strip():
                problems.append(f"{pkg} 残留: {str(out).strip()[:60]}")
        return problems

    def progress(self):
        return (self._swipes, f"swipes={self._swipes}")
