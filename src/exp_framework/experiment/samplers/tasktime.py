"""tasktime 采样器：设备端进程 CPU 时间统计（tasktime 二进制）。

架构：**二进制只采样，Python 解析**。
  start()    解析目标 PID，用 exec_proc 拉起 tasktime，stdout 落到工作目录
  stop()     只停进程、收回工作目录，不解析
  finalize() 解析 stdout.log，写 tasktime_report.txt

config: sample_config.tasktime = {
    procs: [进程名], interval_s, hist, hist_objects, dr_agg, all_tgids,
    bin, strict, enabled
}
hist_objects: ["direct", "kswapd"] 只控制报告里解析/输出哪些直方图。
目标语义：resolve-once（start 时 pgrep 一次）。
产物：
  tasktime/stdout.log    原始采样输出（sample）
  tasktime_report.txt    CPU/回收/kswapd 汇总（result）
"""
from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from exp_framework.experiment.sampler import Sampler, register_sampler
from exp_framework.utils import device_targets, exec_proc

# 设备端工作目录名；exec_proc 会把它放到 <scratch>/expf/tasktime/ 下
_DEV_NAME = "tasktime"
# 本机二进制；用 config.bin 或环境变量 TASKTIME_BIN 指定（不内置私有路径）
_DEFAULT_BIN = ""

_HIST_RE = re.compile(
    r"^kswapd (wall|running|runnable) \(nid = (\d+)\) episodes = (\d+)$")
_TOTAL_RE = re.compile(r"^total = (\d+) us, max = (\d+) us$")
# 可配置的被解析对象：只决定报告里解析/输出哪些直方图，不改原始采样
_HIST_OBJECTS = ("direct", "kswapd")
# -A 聚合块：tgid = 0 (all) kind = direct reclaim  count = N
_DR_AGG_RE = re.compile(
    r"^tgid = 0 \(all\) kind = direct(?: reclaim)?\s+count = (\d+)$")
_DR_PHASE_RE = re.compile(
    r"^\s*(wall|running|runnable)\s+total = (\d+) us, max = (\d+) us$")
_DR_BUCKET_RE = re.compile(r"^\s*(\d+) -> (\d+)\s*:\s*(\d+)")
_DR_SLEEP_RE = re.compile(r"^\s*sleep\s+total = (-?\d+) us")


@dataclass
class TasktimeTarget:
    """要采样的进程；pid 为 None 表示设备上不存在（跳过）。"""
    name: str
    pid: Optional[int] = None


def _local_bin(cfg: Mapping[str, Any]) -> str:
    return str(cfg.get("bin") or os.environ.get("TASKTIME_BIN") or _DEFAULT_BIN)


def resolve_tasktime_targets(serial: str, proc_names: Sequence[str],
                             strict: bool = True,
                             retries: int = 3) -> List[TasktimeTarget]:
    """把进程名解析成 PID（pgrep -x）。

    语义是 resolve-once：start 时查一次，之后目标退出/重启都不再跟踪。
    strict=True 解析失败抛 RuntimeError；strict=False 打印诊断后跳过。
    """
    # retries 只是保留旧签名；重试/轮询由 device_targets 自己控制
    _ = retries
    resolved = device_targets.resolve_names(serial, proc_names, strict=strict)
    return [TasktimeTarget(name=r.name, pid=r.pid) for r in resolved]


def _start_tasktime(serial: str, pids: str, interval_s: int = 2,
                    hist: bool = True, binary: Optional[str] = None,
                    agg: bool = False):
    """拉起 tasktime，返回 exec_proc 句柄（测试可替换）。

    pids 为空表示不传 -p：tasktime 进入 all-tgid 模式（需要新版二进制）。
    agg=True 时传 -A：所有 tgid 的 direct reclaim 合并成一条系统级直方图。
    """
    argv: List[str] = []
    if pids:
        argv += ["-p", pids]
    if hist:
        argv.append("-H")
    if agg:
        argv.append("-A")
    argv.append(str(max(1, int(interval_s))))
    return exec_proc.start("device", serial, _DEV_NAME,
                           Path(binary or _DEFAULT_BIN), argv)


def _parse_dr_agg(lines: Sequence[str]):
    """解析 -A 的 `tgid = 0 (all) kind = direct` 聚合块。

    每个 interval 一个块，块内依次是 wall/running/runnable 的
    total+max+26 个 log2 桶，最后是 sleep 合计。跨块把 count/total/bucket
    相加，max 取最大；sleep 直接相加。没有聚合块返回 None。
    """
    phases = {p: {"total_us": 0, "max_us": 0, "buckets": {}}
              for p in ("wall", "running", "runnable")}
    count = 0
    blocks = 0
    sleep_us = 0
    in_agg = False
    cur_phase = None
    for line in lines:
        s = line.strip()
        m = _DR_AGG_RE.match(s)
        if m:
            in_agg = True
            blocks += 1
            count += int(m.group(1))
            cur_phase = None
            continue
        if s.startswith("tgid = "):
            # 非聚合的 per-tgid 块（all_tgids 模式）不参与
            in_agg = False
            cur_phase = None
            continue
        if not in_agg:
            continue
        m = _DR_PHASE_RE.match(s)
        if m:
            phase, total_us, max_us = m.group(1), int(m.group(2)), int(m.group(3))
            phases[phase]["total_us"] += total_us
            phases[phase]["max_us"] = max(phases[phase]["max_us"], max_us)
            cur_phase = phase
            continue
        m = _DR_BUCKET_RE.match(s)
        if m and cur_phase:
            hi_us, n = int(m.group(2)), int(m.group(3))
            buckets = phases[cur_phase]["buckets"]
            buckets[hi_us] = buckets.get(hi_us, 0) + n
            continue
        m = _DR_SLEEP_RE.match(s)
        if m:
            sleep_us += int(m.group(1))
            cur_phase = None
    if not blocks:
        return None
    return {"blocks": blocks, "count": count, "sleep_us": sleep_us,
            "phases": phases}


def _bucket_pct(buckets: Mapping[int, int], q: float):
    """log2 直方图的近似分位数（返回桶上界，单位 ms）。"""
    total = sum(buckets.values())
    if not total:
        return None
    target = total * q
    cum = 0
    for hi_us, n in sorted(buckets.items()):
        cum += n
        if cum >= target:
            return hi_us / 1000.0
    return max(buckets) / 1000.0


def _fmt(v, nd: int = 3) -> str:
    return "-" if v is None else f"{v:.{nd}f}"


def _finish_tasktime(raw: str,
                     targets: Sequence[TasktimeTarget] = (),
                     hist_objects: Optional[Sequence[str]] = None) -> str:
    """把 tasktime 的原始 stdout 解析成报告（纯函数，不碰设备）。"""
    if not raw.strip():
        return ""

    selected = tuple(o for o in (hist_objects or _HIST_OBJECTS)
                     if o in _HIST_OBJECTS)
    name_by_pid = {t.pid: t.name for t in targets if t.pid is not None}
    pid_first: Dict[str, float] = {}
    pid_last: Dict[str, float] = {}
    rec_first: Dict[str, List[float]] = {}
    rec_last: Dict[str, List[float]] = {}
    rec_max: Dict[str, float] = {}
    # (nid, kind) -> [episodes, total_us, max_us]
    hist: Dict[Tuple[int, str], List[int]] = {}
    # (nid, kind) -> {bucket_hi_us: count}
    hist_buckets: Dict[Tuple[int, str], Dict[int, int]] = {}

    lines = raw.splitlines()
    for i, ln in enumerate(lines):
        parts = ln.split()
        if not parts:
            continue
        # PID running(ms)：第二列必须能转 float；直方图 bucket 行是
        # "512 -> 1023 : 3 ..."，parts[1] == "->"，在这里被排除。
        if parts[0].isdigit() and len(parts) >= 2:
            try:
                value = float(parts[1])
            except ValueError:
                pass
            else:
                pid_first.setdefault(parts[0], value)
                pid_last[parts[0]] = value
            continue
        if parts[0] in ("direct", "memcg", "node") and len(parts) >= 5:
            try:
                vals = [float(x) for x in parts[1:5]]
            except ValueError:
                continue
            rec_first.setdefault(parts[0], vals)
            rec_last[parts[0]] = vals
            rec_max[parts[0]] = max(rec_max.get(parts[0], 0.0), vals[3])
            continue
        m = _HIST_RE.match(ln.strip())
        if m and i + 1 < len(lines):
            kind, nid, episodes = m.group(1), int(m.group(2)), int(m.group(3))
            t = _TOTAL_RE.match(lines[i + 1].strip())
            if not t:
                continue
            total_us, max_us = int(t.group(1)), int(t.group(2))
            slot = hist.setdefault((nid, kind), [0, 0, 0])
            slot[0] += episodes
            slot[1] += total_us
            slot[2] = max(slot[2], max_us)
            # kswapd 的桶紧跟在 total 行后面；复用 direct reclaim 的
            # bucket 正则和 _bucket_pct，不另写一套解析。
            j = i + 2
            while j < len(lines):
                s = lines[j].strip()
                bm = _DR_BUCKET_RE.match(s)
                if bm:
                    hi_us, n = int(bm.group(2)), int(bm.group(3))
                    buckets = hist_buckets.setdefault((nid, kind), {})
                    buckets[hi_us] = buckets.get(hi_us, 0) + n
                    j += 1
                    continue
                if not s or s.startswith("usecs"):
                    j += 1
                    continue
                break

    dr_agg = _parse_dr_agg(lines) if "direct" in selected else None
    if not pid_first and not rec_first and not hist and not dr_agg:
        return ""

    out: List[str] = []
    out.append("tasktime deltas (experiment window, first vs last sample)")
    out.append("PID   running_ms_delta   name")
    for pid in sorted(set(pid_first) | set(pid_last), key=int):
        delta = pid_last.get(pid, 0.0) - pid_first.get(pid, 0.0)
        out.append(f"{pid}   {delta:.3f}   {name_by_pid.get(int(pid), '?')}")

    out.append("")
    out.append("reclaim (system-wide) delta: count  total_ms  avg_us  max_us")
    for kind in ("direct", "memcg", "node"):
        fr, lr = rec_first.get(kind), rec_last.get(kind)
        if fr and lr:
            count = int(lr[0] - fr[0])
            total_ms = lr[1] - fr[1]
            avg_us = total_ms * 1000.0 / count if count > 0 else 0.0
            out.append(f"{kind:8s} {count:>6} {total_ms:>10.3f} "
                       f"{avg_us:>10.3f} {rec_max.get(kind, 0.0):>10.3f}")

    if dr_agg and "direct" in selected:
        ph = dr_agg["phases"]
        wall_s = ph["wall"]["total_us"] / 1e6
        run_s = ph["running"]["total_us"] / 1e6
        runq_s = ph["runnable"]["total_us"] / 1e6
        sleep_s = dr_agg["sleep_us"] / 1e6
        out.append("")
        out.append("direct reclaim aggregate (all tgids, -A)")
        out.append(f"intervals={dr_agg['blocks']} events={dr_agg['count']} "
                   f"wall={wall_s:.3f}s")
        for phase in ("wall", "running", "runnable"):
            p = ph[phase]
            out.append(
                f"{phase:8s} total={p['total_us'] / 1e6:9.3f}s "
                f"max={p['max_us'] / 1000.0:9.3f}ms "
                f"p50~{_fmt(_bucket_pct(p['buckets'], 0.50))}ms "
                f"p90~{_fmt(_bucket_pct(p['buckets'], 0.90))}ms "
                f"p99~{_fmt(_bucket_pct(p['buckets'], 0.99))}ms")
        out.append(f"sleep    total={sleep_s:9.3f}s")
        if wall_s > 0:
            out.append(f"on_cpu   running={run_s:.3f}s "
                       f"({run_s / wall_s * 100:.1f}% of wall)")
            out.append(f"off_cpu  wall-running={wall_s - run_s:.3f}s "
                       f"({(wall_s - run_s) / wall_s * 100:.1f}%) "
                       f"[runnable={runq_s:.3f}s "
                       f"({runq_s / wall_s * 100:.1f}%), "
                       f"sleep={sleep_s:.3f}s "
                       f"({sleep_s / wall_s * 100:.1f}%)]")

    if hist and "kswapd" in selected:
        out.append("")
        out.append("kswapd busy windows (sum over printed intervals)")
        out.append("kind       nid   episodes   total_ms     avg_ms     max_ms"
                   "     p50_ms     p90_ms     p99_ms")
        order = {"wall": 0, "running": 1, "runnable": 2}
        for (nid, kind) in sorted(hist, key=lambda k: (k[0], order[k[1]])):
            episodes, total_us, max_us = hist[(nid, kind)]
            if episodes <= 0:
                continue
            total_ms = total_us / 1000.0
            buckets = hist_buckets.get((nid, kind), {})
            out.append(f"{kind:10s} {nid:>3d} {episodes:>10d} "
                       f"{total_ms:>10.3f} {total_ms / episodes:>10.3f} "
                       f"{max_us / 1000.0:>10.3f} "
                       f"{_fmt(_bucket_pct(buckets, 0.50)):>10s} "
                       f"{_fmt(_bucket_pct(buckets, 0.90)):>10s} "
                       f"{_fmt(_bucket_pct(buckets, 0.99)):>10s}")
    return "\n".join(out)


@register_sampler
class TasktimeSampler(Sampler):
    description = ("设备端进程 CPU 时间 + kswapd wall/running/runnable 分布"
                   "（tasktime 二进制只采样，Python 解析）")
    name = config_key = "tasktime"
    requires_os = ("android",)
    light = True                   # 轻采样保留：一次进程 CPU 时间分桶，成本低且是调度侧基线
    outputs = {
        "tasktime_report.txt": "result",
        "tasktime/*": "sample",
    }
    order = 10

    params = {
        "procs": {
            "type": "array",
            "items": {"type": "string"},
            "default": [],
            "description": "按进程名跟踪（pgrep -x，start 时解析一次；不会跟随重启）",
        },
        "interval_s": {
            "type": "integer",
            "default": 2,
            "description": "tasktime 打印间隔（秒）",
        },
        "hist": {
            "type": "boolean",
            "default": True,
            "description": "打印 kswapd wall/running/runnable 直方图（-H）",
        },
        "hist_objects": {
            "type": "array",
            "items": {"type": "string"},
            "default": list(_HIST_OBJECTS),
            "description": "要解析/输出的直方图对象：direct=系统 direct reclaim 聚合（-A），kswapd=per-node kswapd busy window（-H）；只影响报告，原始 stdout 不变",
        },
        "dr_agg": {
            "type": "boolean",
            "default": False,
            "description": "把所有 tgid 的 direct reclaim 合并成一条系统级 "
                           "wall/running/runnable/sleep 直方图（-A，需要新版 tasktime）；"
                           "-p 仍用于 PID CPU 时间和 kswapd 直方图",
        },
        "bin": {
            "type": "string",
            "default": _DEFAULT_BIN,
            "description": "本机 tasktime 二进制路径；运行时会 push 到设备",
        },
        "strict": {
            "type": "boolean",
            "default": True,
            "description": "目标解析失败时中止（false = 跳过并继续）",
        },
        "all_tgids": {
            "type": "boolean",
            "default": False,
            "description": "不传 -p，记录所有 tgid 的 direct reclaim 分布（需要支持 all-tgid 的新版 tasktime）",
        },
    }

    def __init__(self, sess):
        super().__init__(sess)
        self.targets: List[TasktimeTarget] = []
        self.handle = None
        self._raw_text = ""

    def _procs(self) -> List[str]:
        return [p.strip() for p in (self.cfg.get("procs") or []) if p]

    def _interval_s(self) -> int:
        try:
            return max(1, int(self.cfg.get("interval_s") or 2))
        except (TypeError, ValueError):
            return 2

    def applies(self) -> bool:
        if not self.selected():
            return False
        if not self._procs() and not bool(self.cfg.get("all_tgids", False)):
            print(f"[{self.sess.serial}] tasktime: 已启用但 procs 为空，没有采样目标，跳过",
                  file=sys.stderr)
            return False
        return True

    def start(self) -> None:
        serial = self.sess.serial
        all_tgids = bool(self.cfg.get("all_tgids", False))
        if all_tgids:
            self.targets = []
            present = []
            print(f"[{serial}] tasktime: all-tgid direct reclaim histogram mode "
                  f"(no -p)", file=sys.stderr)
        else:
            targets = resolve_tasktime_targets(
                serial, self._procs(), strict=bool(self.cfg.get("strict", True)))
            print(f"[{serial}] tasktime targets: "
                  + ", ".join(f"{t.name}={t.pid}" for t in targets),
                  file=sys.stderr)
            self.targets = targets

            present = [t for t in targets if t.pid is not None]
            absent = [t.name for t in targets if t.pid is None]
            if absent:
                print(f"[{serial}] tasktime: absent (skipped): {', '.join(absent)}",
                      file=sys.stderr)
            if not present:
                print(f"[{serial}] tasktime: no traceable targets, sampler disabled",
                      file=sys.stderr)
                return

        pids = ",".join(str(t.pid) for t in present)
        dr_agg = bool(self.cfg.get("dr_agg", False))
        binary = _local_bin(self.cfg)
        if not binary:
            raise RuntimeError(
                "tasktime 二进制未配置：设置环境变量 TASKTIME_BIN，"
                "或 sample_config.tasktime.bin 指向本机二进制")
        self.handle = _start_tasktime(
            serial, pids,
            interval_s=self._interval_s(),
            hist=bool(self.cfg.get("hist", True)),
            binary=binary,
            agg=dr_agg,
        )
        if dr_agg:
            print(f"[{serial}] tasktime: aggregate direct reclaim "
                  f"histograms enabled (-A)", file=sys.stderr)
        if self.handle is not None:
            time.sleep(1)
            if not exec_proc.is_alive(self.handle):
                code = exec_proc.read_exit_code(self.handle)
                log = exec_proc.collect(self.handle, self.sess.out_dir)
                raise RuntimeError(
                    f"tasktime 启动后立即退出 (exit_code={code})，"
                    f"日志已收回 {self.sess.out_dir / _DEV_NAME}"
                    f"（{', '.join(log) or '空'}）")
        if all_tgids:
            print(f"[{serial}] tasktime started: all-tgid DR histogram",
                  file=sys.stderr)
        else:
            print(f"[{serial}] tasktime started: "
                  f"{', '.join(f'{t.name}({t.pid})' for t in present)}",
                  file=sys.stderr)

    def stop(self) -> None:
        """只停进程 + 收原始输出；解析放到 finalize。"""
        self._raw_text = ""
        if self.handle is None:
            return
        interval = self._interval_s()
        exec_proc.stop(self.handle, "INT",
                       timeout_s=max(15.0, float(interval) + 5.0))
        files = exec_proc.collect(self.handle, self.sess.out_dir)
        raw_path = self.sess.out_dir / _DEV_NAME / "stdout.log"
        if raw_path.exists():
            self._raw_text = raw_path.read_text(encoding="utf-8",
                                                errors="replace")
        print(f"[{self.sess.serial}] tasktime stopped; raw at "
              f"{self.sess.out_dir / _DEV_NAME} ({len(files)} files)",
              file=sys.stderr)

    def finalize(self) -> None:
        """所有采样器停完后解析，不拉长采集窗口。"""
        if not self.targets and not bool(self.cfg.get("all_tgids", False)):
            return
        objects = tuple(self.cfg.get("hist_objects") or _HIST_OBJECTS)
        report = _finish_tasktime(self._raw_text, self.targets,
                                  hist_objects=objects)
        if not report:
            print(f"[{self.sess.serial}] tasktime: no parsable output "
                  f"(raw={self.sess.out_dir / _DEV_NAME})", file=sys.stderr)
            return
        path = self.sess.out_dir / "tasktime_report.txt"
        path.write_text(report + "\n", encoding="utf-8")
        print(f"[{self.sess.serial}] tasktime report saved to {path}",
              file=sys.stderr)

    @classmethod
    def cleanup_remote(cls, serial: str) -> None:
        exec_proc.cleanup("device", serial, _DEV_NAME)

    @classmethod
    def residuals(cls, serial: str) -> List[str]:
        return exec_proc.residuals("device", serial, _DEV_NAME)
