"""memstress 产物解析：纯主机端、不碰设备。

主流程 `Memstress.run()` 在本模块里做两件事：
`launch_types.tsv` → 冷/热启动统计与保活率；
lmkd 原始日志 → 每次 kill 的结构化事件 + 按 oom_score_adj 分段的汇总。

单独成文件是为了让解析逻辑可以脱离一次真机运行复用：
`python -m exp_framework.backend.memstress_parse <run_dir>` 能对历史运行目录
（或任意 logcat 文件）补出同一份 `lmkd_raw.txt` / `lmkd_kills.tsv` /
`lmkd_summary.json`，不需要重跑实验。

两种 kill 日志都收，但分开统计，绝不混在一起：
- `lowmemorykiller: Kill ...`：内核/lmkd 水位触发，是“内存压力杀”；
- `am_kill : [...]`：ActivityManager 主动杀（provider 连带、isolated 沙箱
  回收、框架 force-stop 等），不等于 lmkd，混进去会把“应用互杀”算成内存压力。
两者的 oom_score_adj 都按同一套区间给出分布，便于横向比较，但汇总字段彼此独立。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# oom_score_adj 区间：与报告/图一致，覆盖 Android 常见取值 -1000..1000。
ADJ_BANDS: Tuple[Tuple[str, int, int], ...] = (
    ("≤900", -(10 ** 9), 900),
    ("901–920", 901, 920),
    ("921–950", 921, 950),
    ("951–980", 951, 980),
    ("981–1000", 981, 1000),
)

_TS_RE = re.compile(r"^(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3})")

# lowmemorykiller: Kill '<name>' (<pid>), uid <uid>, oom_score_adj <adj>
#   to free <rss>kB rss, <anon>kB anon rss, <swap>kB swap[, ...]; reason: <reason>
_LMKD_RE = re.compile(
    r"lowmemorykiller:\s*Kill '(?P<process>[^']+)' \((?P<pid>\d+)\),\s*"
    r"uid (?P<uid>\d+),\s*oom_score_adj (?P<adj>-?\d+) to free "
    r"(?P<rss>\d+)kB rss,\s*(?P<anon>\d+)kB anon rss,\s*"
    r"(?P<swap>\d+)kB swap(?:,\s*\d+kB dmabuf_(?:pss|rss))*"
    r"(?:;\s*reason: (?P<reason>.*))?$"
)

# am_kill : [user,pid,process_name,oom_adj,reason,rss_kb]
# process 名里可能有冒号；reason 贪到最后一个逗号，rss 固定在末尾。
_AM_KILL_RE = re.compile(
    r"am_kill\s*:\s*\[(?P<user>\d+),(?P<pid>\d+),(?P<process>.*?),"
    r"(?P<adj>-?\d+),(?P<reason>.*),(?P<rss>\d+)\]"
)


# ---------------- 启动统计（从 memstress.py 分出） ----------------

def parse_launch_types(path: Path) -> Dict[str, Any]:
    """按“每个应用的第一次启动”和“后续启动”聚合，并给出保活率。

    列：cycle, pos, comp, ltype, ts_start, elapsed_s[, am_total_ms]。
    第 7 列是 am start -W 的 TotalTime（首帧口径）；旧产物没有该列，
    此时只统计 elapsed。

    cold 时延集合：每个应用第一次启动、且当时 ltype=cold。
    hot 时延集合 ：第一次启动之后、当时 ltype=hot 的启动。
    第一次之后又被判定为 cold 的启动（中途被杀）只进保活率分母，
    不进 cold 时延集合，避免同一应用被算两次冷启动。
    keep_alive = 后续启动中 hot 的次数 / 后续启动总次数。
    """
    if not path.exists():
        return {}
    rows: List[tuple] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        fields = line.split("\t")
        if len(fields) < 6:
            continue
        try:
            ts = float(fields[4])
            elapsed = float(fields[5])
        except ValueError:
            continue
        tt_ms: Optional[int] = None
        if len(fields) >= 7 and fields[6].strip():
            try:
                parsed = int(fields[6])
            except ValueError:
                parsed = 0
            if parsed > 0:
                tt_ms = parsed
        rows.append((fields[2], fields[3], ts, elapsed, tt_ms))
    if not rows:
        return {}

    def pct(values: List[float], q: float) -> float:
        return round(values[min(len(values) - 1, int(len(values) * q))], 3)

    def stats(group: List[tuple]) -> Dict[str, Any]:
        elapsed = sorted(r[3] for r in group)
        out: Dict[str, Any] = {
            "count": len(group),
            "elapsed_p50_s": pct(elapsed, 0.50),
            "elapsed_p90_s": pct(elapsed, 0.90),
            "elapsed_max_s": round(elapsed[-1], 3),
        }
        tt = sorted(r[4] for r in group if r[4] is not None)
        if tt:
            out.update({
                "first_frame_p50_ms": pct(tt, 0.50),
                "first_frame_p90_ms": pct(tt, 0.90),
                "first_frame_max_ms": round(tt[-1], 3),
            })
        return out

    by_comp: Dict[str, List[tuple]] = {}
    for r in sorted(rows, key=lambda x: x[2]):
        by_comp.setdefault(r[0], []).append(r)

    cold_rows: List[tuple] = []
    hot_rows: List[tuple] = []
    retention_total = retention_hot = 0
    for group in by_comp.values():
        if group[0][1] == "cold":
            cold_rows.append(group[0])
        for r in group[1:]:
            retention_total += 1
            if r[1] == "hot":
                retention_hot += 1
                hot_rows.append(r)

    out: Dict[str, Any] = {}
    if cold_rows:
        out["cold"] = stats(cold_rows)
    if hot_rows:
        out["hot"] = stats(hot_rows)
    if retention_total:
        out["keep_alive"] = round(retention_hot / retention_total, 3)
    return out


# ---------------- kill 分类 ----------------

# 以下分类词表沿用 mem_test 的 parse_lmk.py（同一批设备的实测结论），
# 在 memstress 里只用于把 am_kill 与 lmkd 的压力杀区分开。
_APP_HEAP = ("heapexceed",)
_SELF_INFLICTED = ("due to from process:", "force-stop")
_FRAMEWORK_TIMEOUT = ("timeout publishing content providers", "anrmanagerservice")
_ROUTINE = (
    "isolated not needed",
    "umms_selfcheck",
    "wificloudsync",
    "depends on provider",
    "crash",
)
_VENDOR_PRESSURE = ("umms_pressure", "umms_launch")
_PRESSURE_MARKERS = (
    "low memory",
    "lowmemorykiller",
    "lmk",
    "pressure",
    "out of memory",
    "oom",
    "swap",
    "empty for ",
    "cached process",
    "excessive cpu",
    "watermark",
)


def classify_reason(reason: str) -> str:
    """把 kill reason 归到 pressure / self_inflicted / routine / …。

    顺序有讲究：先判框架自己的动作与常规回收，最后才判内存压力词，
    避免 force-stop 或 isolated 回收被 “swap/cached” 之类关键词误吞。
    """
    low = reason.lower()
    if any(m in low for m in _APP_HEAP):
        return "app_heap"
    if any(m in low for m in _SELF_INFLICTED):
        return "self_inflicted"
    if any(m in low for m in _FRAMEWORK_TIMEOUT):
        return "framework_timeout"
    if any(m in low for m in _ROUTINE):
        return "routine"
    if any(m in low for m in _VENDOR_PRESSURE):
        return "vendor_pressure"
    if any(m in low for m in _PRESSURE_MARKERS):
        return "pressure"
    return "unknown"


@dataclass
class KillEvent:
    source: str            # lmkd | am_kill
    ts: str
    pid: int
    process: str
    adj: int
    rss_kb: int
    anon_kb: int
    swap_kb: int
    reason: str
    kind: str
    band: str


def _band_of(adj: int) -> str:
    for label, lo, hi in ADJ_BANDS:
        if lo <= adj <= hi:
            return label
    return ">1000" if adj > 1000 else "<-1000"


def _ts_of(line: str) -> str:
    m = _TS_RE.match(line)
    return m.group(1) if m else ""


def parse_kills(text: str) -> List[KillEvent]:
    """从 logcat 文本里解析两种 kill 行；不属于 kill 的行直接跳过。"""
    events: List[KillEvent] = []
    for line in text.splitlines():
        m = _LMKD_RE.search(line)
        if m:
            reason = (m.group("reason") or "").strip()
            adj = int(m.group("adj"))
            events.append(KillEvent(
                source="lmkd", ts=_ts_of(line), pid=int(m.group("pid")),
                process=m.group("process"), adj=adj,
                rss_kb=int(m.group("rss")), anon_kb=int(m.group("anon")),
                swap_kb=int(m.group("swap")), reason=reason,
                kind=classify_reason(reason), band=_band_of(adj)))
            continue
        m = _AM_KILL_RE.search(line)
        if m:
            reason = m.group("reason").strip()
            adj = int(m.group("adj"))
            # am_kill 没有 anon/swap 字段，保持 -1 表示“该格式不采集”。
            events.append(KillEvent(
                source="am_kill", ts=_ts_of(line), pid=int(m.group("pid")),
                process=m.group("process"), adj=adj,
                rss_kb=int(m.group("rss")), anon_kb=-1, swap_kb=-1,
                reason=reason, kind=classify_reason(reason),
                band=_band_of(adj)))
    return events


# ---------------- 汇总 ----------------

def _mb(kb: int) -> float:
    return round(kb / 1024.0, 2) if kb > 0 else 0.0


def _normalize_reason(reason: str) -> str:
    """把 reason 里的数字抹掉再聚合，否则每个 pid/水位值都是一条新 reason。"""
    return re.sub(r"\d+", "N", reason)


def _summarize_source(
        events: Sequence[KillEvent]) -> Dict[str, Any]:
    total = len(events)
    bands: List[Dict[str, Any]] = []
    for label, _lo, _hi in ADJ_BANDS:
        rows = [e for e in events if e.band == label]
        count = len(rows)
        bands.append({
            "label": label,
            "count": count,
            "share_pct": round(count * 100.0 / total, 2) if total else 0.0,
            "rss_mb": _mb(sum(e.rss_kb for e in rows)),
            "anon_mb": _mb(sum(e.anon_kb for e in rows if e.anon_kb > 0)),
            "swap_mb": _mb(sum(e.swap_kb for e in rows if e.swap_kb > 0)),
        })

    by_adj: Dict[int, Dict[str, Any]] = {}
    by_process: Dict[str, Dict[str, Any]] = {}
    by_reason: Dict[str, Dict[str, Any]] = {}
    by_kind: Dict[str, int] = {}
    for e in events:
        adj_row = by_adj.setdefault(
            e.adj, {"adj": e.adj, "count": 0, "rss_mb": 0.0})
        adj_row["count"] += 1
        adj_row["rss_mb"] = round(adj_row["rss_mb"] + _mb(e.rss_kb), 2)

        proc_row = by_process.setdefault(
            e.process, {"process": e.process, "count": 0, "rss_mb": 0.0,
                        "min_adj": e.adj})
        proc_row["count"] += 1
        proc_row["rss_mb"] = round(proc_row["rss_mb"] + _mb(e.rss_kb), 2)
        proc_row["min_adj"] = min(proc_row["min_adj"], e.adj)

        reason_key = _normalize_reason(e.reason)
        reason_row = by_reason.setdefault(
            reason_key, {"reason": reason_key, "count": 0, "example": e.reason})
        reason_row["count"] += 1

        by_kind[e.kind] = by_kind.get(e.kind, 0) + 1

    return {
        "total": total,
        "adj_min": min((e.adj for e in events), default=None),
        "adj_max": max((e.adj for e in events), default=None),
        "adj_bands": bands,
        "by_adj": sorted(by_adj.values(), key=lambda x: (-x["count"], x["adj"])),
        "by_process": sorted(by_process.values(),
                             key=lambda x: (-x["count"], x["process"])),
        "by_reason": sorted(by_reason.values(), key=lambda x: -x["count"]),
        "by_kind": dict(sorted(by_kind.items(), key=lambda x: -x[1])),
        "rss_total_mb": _mb(sum(e.rss_kb for e in events)),
        "anon_total_mb": _mb(sum(e.anon_kb for e in events if e.anon_kb > 0)),
        "swap_total_mb": _mb(sum(e.swap_kb for e in events if e.swap_kb > 0)),
        "first_ts": events[0].ts if events else "",
        "last_ts": events[-1].ts if events else "",
    }


def summarize(events: Sequence[KillEvent],
              source_files: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """lmkd 与 am_kill 分开汇总；顶层只放两份独立结果和窗口。"""
    lmkd_events = [e for e in events if e.source == "lmkd"]
    am_events = [e for e in events if e.source == "am_kill"]
    am = _summarize_source(am_events)
    # am_kill 的 pressure 子集才是可比的“内存压力杀”指标。
    pressure = [e for e in am_events if e.kind == "pressure"]
    am["pressure_kill_count"] = len(pressure)
    am["pressure_rss_total_mb"] = _mb(sum(e.rss_kb for e in pressure))
    am["foreground_kill_count"] = sum(1 for e in pressure if e.adj <= 200)
    am["unknown_reasons"] = sorted({
        _normalize_reason(e.reason) for e in am_events if e.kind == "unknown"})
    return {
        "schema": "memstress-lmkd/1",
        "source_files": list(source_files or []),
        "window": {
            "first_ts": events[0].ts if events else "",
            "last_ts": events[-1].ts if events else "",
        },
        "lmkd": _summarize_source(lmkd_events),
        "am_kill": am,
    }


# ---------------- 落盘 ----------------

_KILLS_HEADER = [
    "source", "ts", "band", "adj", "pid", "process",
    "rss_kb", "anon_kb", "swap_kb", "kind", "reason",
]


def write_lmkd_summary(raw_path: Path, out_dir: Path) -> Dict[str, Any]:
    """读原始 lmkd 日志，写 lmkd_summary.json + lmkd_kills.tsv。

    原始文件由调用方保留（run 内是本后端自己的 lmkd_raw.txt 流，
    历史回放是 analyze_run_dir 从完整 logcat 里抽出的同内容）。
    """
    text = raw_path.read_text(encoding="utf-8", errors="ignore") \
        if raw_path.exists() else ""
    events = parse_kills(text)
    summary = summarize(events, source_files=[raw_path.name])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "lmkd_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    with (out_dir / "lmkd_kills.tsv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(_KILLS_HEADER)
        for e in events:
            writer.writerow([e.source, e.ts, e.band, e.adj, e.pid,
                             e.process, e.rss_kb,
                             "" if e.anon_kb < 0 else e.anon_kb,
                             "" if e.swap_kb < 0 else e.swap_kb,
                             e.kind, e.reason])
    return summary


def extract_kill_lines(text: str) -> List[str]:
    """从完整 logcat 里只留 kill 相关行（用于历史运行补解析）。"""
    lines: List[str] = []
    for line in text.splitlines():
        if _LMKD_RE.search(line) or "lowmemorykiller:" in line \
                or _AM_KILL_RE.search(line):
            lines.append(line)
    return lines


def analyze_text(text: str, out_dir: Path,
                 source_label: str = "logcat") -> Dict[str, Any]:
    """对任意 logcat 文本补出 lmkd_raw.txt / lmkd_kills.tsv / lmkd_summary.json。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / "lmkd_raw.txt"
    kept = extract_kill_lines(text)
    raw_path.write_text("\n".join(kept) + ("\n" if kept else ""),
                        encoding="utf-8")
    summary = write_lmkd_summary(raw_path, out_dir)
    summary["source_files"] = [source_label]
    (out_dir / "lmkd_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return summary


def analyze_run_dir(run_dir: Path,
                    out_dir: Optional[Path] = None) -> Dict[str, Any]:
    """回放一个历史运行目录：读其中的 logcat_*.txt。"""
    files = sorted(run_dir.glob("logcat_*.txt"))
    if not files:
        raise FileNotFoundError(f"no logcat_*.txt under {run_dir}")
    text = "\n".join(p.read_text(encoding="utf-8", errors="ignore")
                     for p in files)
    return analyze_text(text, out_dir or (run_dir / "memstress"),
                        source_label=",".join(p.name for p in files))


def _print_summary(label: str, summary: Dict[str, Any]) -> None:
    lmkd = summary["lmkd"]
    bands = " ".join(f"{b['label']}={b['share_pct']:.1f}%"
                     for b in lmkd["adj_bands"])
    am = summary["am_kill"]
    print(f"[{label}] lmkd kills={lmkd['total']} rss={lmkd['rss_total_mb']}MB "
          f"bands: {bands}")
    print(f"[{label}] am_kill={am['total']} "
          f"pressure={am['pressure_kill_count']} "
          f"fg={am['foreground_kill_count']} "
          f"kinds={am['by_kind']}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="解析 memstress 历史运行的 lmkd/am_kill 日志")
    parser.add_argument("paths", nargs="+",
                        help="运行目录（含 logcat_*.txt）或 logcat 文件")
    parser.add_argument("--out", default=None,
                        help="输出目录；运行目录缺省为 <run_dir>/memstress，"
                             "文件缺省为文件所在目录")
    args = parser.parse_args(argv)
    for raw in args.paths:
        path = Path(raw)
        if path.is_dir():
            summary = analyze_run_dir(path, Path(args.out) if args.out else None)
            label = str(path)
        else:
            summary = analyze_text(
                path.read_text(encoding="utf-8", errors="ignore"),
                Path(args.out) if args.out else path.parent,
                source_label=path.name)
            label = str(path)
        _print_summary(label, summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
