#!/usr/bin/env python3
"""boot_mem 的临时汇总：读运行目录，按轮算稳态窗指标、标离群轮，写 summary.tsv / summary.md。

用法（框架用，也可手工重跑）:
    EXPF_RUN_DIR=<运行目录> python3 summarize.py

窗口规则：采样器启动后前 118s（hold_s=130 的最后 12s 留给 smaps_vma 读 VMA），
所以 summary 不受 smaps 抓取影响。

离群规则（固定，两臂同一套）：
    MemAvailable 偏离本轮中位数 > 3×MAD(1.4826 倍)
    且 Cached > 中位数×1.25、SwapUsed > 中位数+200MB（cache 重 + app 被换出）
只有三条同时成立才把该轮标成离群；只标不删，mean±SD 同时给“全部轮”和“剔除后”。
"""
import csv
import glob
import os
import statistics as st
import sys

WINDOW_S = 118
MEM_KEYS = ["MemAvailable", "MemFree", "Cached", "AnonPages", "SReclaimable", "SUnreclaim"]
PROCS = ["system_server", "com.android.systemui", "surfaceflinger", "zygote64"]


def read_csv(path):
    return list(csv.DictReader(open(path))) if os.path.exists(path) else []


def windowed(rows, tkey, win=WINDOW_S):
    rows = [r for r in rows if r.get(tkey)]
    if not rows:
        return []
    rows.sort(key=lambda r: float(r[tkey]))
    t0 = float(rows[0][tkey])
    return [r for r in rows if float(r[tkey]) - t0 < win]


def mean_kb(rows, key):
    vals = [int(r[key]) / 1024 for r in rows if r.get(key)]
    return st.mean(vals) if vals else None


def slope(xs, ys):
    n = len(xs)
    if n < 3:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else 0.0


def round_stats(rd):
    mem = windowed(read_csv(rd + "/meminfo_samples.csv"), "host_ts")
    if not mem:
        return None
    d = {"round": os.path.basename(rd)}
    for k in MEM_KEYS:
        d[k] = mean_kb(mem, k)
    d["SwapUsed"] = mean_kb(mem, "SwapTotal") - mean_kb(mem, "SwapFree")
    d["windows"] = len(mem)
    ts = [float(r["host_ts"]) for r in mem]
    ts = [t - ts[0] for t in ts]
    d["anon_slope"] = slope(ts, [int(r["AnonPages"]) / 1024 for r in mem])
    d["cached_slope"] = slope(ts, [int(r["Cached"]) / 1024 for r in mem])
    d["swap_slope"] = slope(ts, [(int(r["SwapTotal"]) - int(r["SwapFree"])) / 1024 for r in mem])

    pm = windowed(read_csv(rd + "/procmem/proc_mem_samples.csv"), "uptime_s")
    for name in PROCS:
        sel = [r for r in pm if r["name"] == name and r.get("pss_kb")]
        if sel:
            d[f"pss:{name}"] = st.mean(int(r["pss_kb"]) / 1024 for r in sel)
            d[f"rss:{name}"] = st.mean(int(r["rss_kb"]) / 1024 for r in sel)

    ds = read_csv(rd + "/deferred_split/deferred_split_samples.csv")
    if ds:
        fast = [int(r["fast_len"]) for r in ds if r.get("fast_len")]
        if fast:
            d["ds_fast_peak"] = max(fast)
        slow = [r for r in ds if r.get("total_folios")]
        if slow:
            d["ds_mapped"] = int(slow[-1]["mapped"]) * 4 / 1024
            d["ds_retained"] = int(slow[-1]["retained"]) * 4 / 1024

    for f in glob.glob(rd + "/smaps_vma/smaps_*.tsv"):
        proc = os.path.basename(f)[len("smaps_"):-len(".tsv")]
        for row in read_csv(f):
            name = row.get("name", "")
            if "scudo" not in name and "malloc" not in name:
                continue
            d[f"vma_pss:{proc}"] = d.get(f"vma_pss:{proc}", 0) + int(row["pss_kb"]) / 1024
            d[f"vma_rss:{proc}"] = d.get(f"vma_rss:{proc}", 0) + int(row["rss_kb"]) / 1024
    return d


def mad_flag(rounds):
    vals = [r["MemAvailable"] for r in rounds if r.get("MemAvailable") is not None]
    if len(vals) < 4:
        return {}
    med = st.median(vals)
    mad = st.median([abs(v - med) for v in vals]) * 1.4826
    flags = {}
    if mad <= 0:
        return flags
    cached = [r["Cached"] for r in rounds if r.get("Cached") is not None]
    swap = [r["SwapUsed"] for r in rounds if r.get("SwapUsed") is not None]
    cmed, smed = st.median(cached), st.median(swap)
    for r in rounds:
        z = abs(r["MemAvailable"] - med) / mad
        if z <= 3:
            continue
        if r["Cached"] > cmed * 1.25 and r["SwapUsed"] > smed + 200:
            r["outlier"] = f"{z:.1f}MAD, cache {r['Cached']:.0f}MB(中位{cmed:.0f}), swap {r['SwapUsed']:.0f}MB(中位{smed:.0f})"
        else:
            r["suspect"] = f"{z:.1f}MAD，但 cache/swap 特征不符，保留"
    return flags


def main():
    run_dir = os.environ.get("EXPF_RUN_DIR") or (sys.argv[1] if len(sys.argv) > 1 else ".")
    rounds = [s for s in (round_stats(rd) for rd in sorted(glob.glob(run_dir + "/round_*"))) if s]
    if not rounds:
        print(f"summarize: {run_dir} 没有可汇总的轮次")
        return 0

    mad_flag(rounds)
    ts_rows, subj_rows = [], []
    for r in rounds:
        for k, v in r.items():
            if k in ("round",) or v is None:
                continue
            if isinstance(v, str):
                continue
            ts_rows.append((k, v, r["round"]))
    with open(run_dir + "/summary.tsv", "w", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["metric", "value", "round", "subject", "source"])
        for k, v, rd in ts_rows:
            src = "meminfo_samples.csv" if k in MEM_KEYS or k in ("SwapUsed", "windows", "anon_slope", "cached_slope", "swap_slope") else ""
            w.writerow([k, f"{v:.2f}", rd, "", src])

    lines = [f"# {os.path.basename(run_dir.rstrip('/'))}", ""]
    lines.append(f"- 轮数：{len(rounds)}")
    lines.append(f"- 稳态窗：采样器启动后前 {WINDOW_S}s（smaps_vma 抓取在窗口之外）")
    out = [r for r in rounds if "outlier" not in r]
    for label, group in (("全部轮", rounds), ("剔除离群后", out)):
        if not group:
            continue
        lines.append(f"- {label}：n={len(group)}")
        for k in ("MemAvailable", "AnonPages", "Cached", "SwapUsed"):
            vals = [r[k] for r in group if r.get(k) is not None]
            if vals:
                lines.append(f"  - {k}: {st.mean(vals):.1f} ± {st.pstdev(vals):.1f} MB")
    lines.append("")
    lines.append("| 轮 | MemAvailable | AnonPages | Cached | SwapUsed | anon斜率 | swap斜率 | 标记 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---|")
    for r in rounds:
        mark = r.get("outlier") and "**离群** " + r["outlier"] or r.get("suspect", "")
        lines.append(
            f"| {r['round']} | {r.get('MemAvailable', 0):.0f} | {r.get('AnonPages', 0):.0f} | "
            f"{r.get('Cached', 0):.0f} | {r.get('SwapUsed', 0):.0f} | {r.get('anon_slope', 0):+.2f} | "
            f"{r.get('swap_slope', 0):+.2f} | {mark} |")
    lines.append("")
    scudo = [(k, v) for r in rounds for k, v in r.items() if k.startswith("vma_pss:")]
    if scudo:
        lines.append("## VMA（scudo/malloc）PSS")
        lines.append("")
        lines.append("| 进程 | PSS |")
        lines.append("|---|---:|")
        names = sorted({k.split(":", 1)[1] for k, _ in scudo})
        for n in names:
            vals = [r.get(f"vma_pss:{n}") for r in rounds if r.get(f"vma_pss:{n}") is not None]
            lines.append(f"| {n} | {st.mean(vals):.1f} ± {st.pstdev(vals):.1f} MB |")
        lines.append("")
    with open(run_dir + "/summary.md", "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
