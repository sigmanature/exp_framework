"""power 采样器：ODPM（Pixel 硬件能耗计，PowerStats HAL）。

config: sample_config.power = {}（键存在即启用 ODPM；enabled:false 关）
产物: odpm_start.txt / odpm_end.txt / odpm_delta.json
注意: 依赖 Pixel 的 android.hardware.power.stats HAL（CPUCL*/GPU 轨道），
其他厂商设备上读不到。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework import transport

_ODPM_RAIL = re.compile(r"^\s*(CPUCL\d+|GPU)\s+:\s+([0-9.]+)\s+mWs$")


def capture_odpm(serial: str, out_dir: Path, tag: str) -> float:
    """抓 PowerStats HAL 能耗计 -> odpm_<tag>.txt；返回抓取时刻设备
    CLOCK_MONOTONIC（秒），用于精确计算采样窗口。"""
    remote = f"/data/local/tmp/odpm_{tag}.txt"
    try:
        transport.shell_root(
            serial,
            f"dumpsys android.hardware.power.stats.IPowerStats/default "
            f"| sed -n '/energy consumers/,/^=============/p' "
            f"> {remote}; awk '{{print $1}}' /proc/uptime > {remote}.up",
            timeout_s=60, check=False)
        transport.pull(serial, remote, out_dir / f"odpm_{tag}.txt", timeout_s=120)
        transport.pull(serial, remote + ".up", out_dir / f"odpm_{tag}_uptime.txt", timeout_s=30)
        up = (out_dir / f"odpm_{tag}_uptime.txt").read_text(
            encoding="utf-8", errors="ignore").strip()
        return float(up.split()[0]) if up else 0.0
    except Exception:
        return 0.0


def parse_odpm(path: Path) -> dict:
    """顶层能耗轨道（CPUCL0/1/2, GPU）-> {rail: mWs}。"""
    out: dict = {}
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return out
    if "energy consumers" not in text:
        return out
    body = text.split("energy consumers", 1)[1]
    for line in body.splitlines():
        m = _ODPM_RAIL.match(line)
        if m:
            out[m.group(1)] = float(m.group(2))
    return out


def odpm_delta(start_path: Path, end_path: Path, duration_s: float) -> dict:
    """每轨道平均功率：(end - start) / 窗口时长（mW）+ 能耗差值（mWs）。"""
    s = parse_odpm(start_path)
    e = parse_odpm(end_path)
    delta: dict = {"duration_s": round(duration_s, 3)}
    total_mws = 0.0
    for rail in sorted(set(s) | set(e)):
        d_mws = e.get(rail, 0.0) - s.get(rail, 0.0)
        if d_mws < 0:
            d_mws = 0.0  # 计数器重置：视为无数据
        delta[f"{rail}_energy_mws"] = round(d_mws, 3)
        delta[f"{rail}_avg_mw"] = round(d_mws / duration_s, 3)
        total_mws += d_mws
    delta["total_energy_mws"] = round(total_mws, 3)
    delta["total_avg_mw"] = round(total_mws / duration_s, 3)
    return delta


@register_sampler
class PowerSampler(Sampler):
    description = "ODPM 能耗计起止读数（依赖 Pixel 的 PowerStats HAL，其它厂商设备上读不到）"
    name = config_key = "power"
    requires_os = ("android",)          # odpm 是 Pixel PowerStats HAL
    outputs = {"odpm_*.txt": "sample", "odpm_delta.json": "result"}
    order = 60

    def __init__(self, sess):
        super().__init__(sess)
        self.start_uptime = 0.0

    def start(self) -> None:
        self.start_uptime = capture_odpm(self.sess.serial, self.sess.out_dir,
                                         "start")

    def stop(self) -> None:
        out_dir = self.sess.out_dir
        end_uptime = capture_odpm(self.sess.serial, out_dir, "end")
        duration_s = max(end_uptime - self.start_uptime, 0.001)
        d = odpm_delta(out_dir / "odpm_start.txt", out_dir / "odpm_end.txt",
                       duration_s)
        if d:
            (out_dir / "odpm_delta.json").write_text(
                json.dumps(d, ensure_ascii=False, indent=2, sort_keys=True)
                + "\n", encoding="utf-8")
