#!/usr/bin/env python3
"""从 launch_types.tsv + logcat 里找出"容易被杀"的应用，给出建议排除集。

判定口径：
  - 额外 cold = 每个 app 每轮第一次 cold 之外的 cold 次数（进程中途被杀导致）
  - 死因分类（只看主进程，子进程 :xxx 单独计数）：
      freezer   -> am_kill reason 含 "frozen"
      lmkd      -> lowmemorykiller: Kill '<pkg>'
      system    -> am_kill reason 是 stop/kill all background/isolated not needed/...
      sigkill   -> Zygote: Process <pid> exited due to signal 9，且没有 am_kill/lmkd
      self_exit -> 只有 am_proc_died，没有上面任何记录
  - 建议排除：额外 cold/轮 >= 阈值，或 freezer 杀/轮 >= 阈值

用法:
  python3 freeze_kill_advisor.py --run-dir <run_dir> [--out-dir DIR]
  （expf hook 里 cwd=run_dir、EXPF_RUN_DIR 已设置，可省略 --run-dir）
"""
import argparse
import glob
import json
import os
import re
import sys
from collections import defaultdict

AM_KILL = re.compile(r"am_kill\s*:\s*\[(\d+),(\d+),([^,\]]+),(-?\d+),(.*),(-?\d+)\]\s*$")
LMKD = re.compile(r"lowmemorykiller:\s*Kill '([^']+)' \((\d+)\)")
PROC_DIED = re.compile(r"am_proc_died\s*:\s*\[(\d+),(\d+),([^,\]]+),(-?\d+),(-?\d+)\]")
ZYGOTE_SIG = re.compile(r"Process (\d+) exited due to signal (\d+)")
TARGET_HINTS = ("am_kill", "am_proc_died", "lowmemorykiller", "exited due to signal")


def round_dirs(run_dir):
    dirs = []
    for p in glob.glob(os.path.join(run_dir, "round_*")):
        tail = p.rsplit("_", 1)[-1]
        dirs.append((int(tail) if tail.isdigit() else 10**9, p))
    dirs.sort()
    return [p for _, p in dirs] if dirs else [run_dir]


def find_launch_types(rd):
    p = os.path.join(rd, "memstress", "launch_types.tsv")
    return p if os.path.isfile(p) else None


def find_logcats(rd, run_dir):
    pats = [os.path.join(rd, "logcat_*.txt")]
    if rd != run_dir:
        pats.append(os.path.join(run_dir, "logcat_*.txt"))
    out = []
    for pat in pats:
        out.extend(sorted(glob.glob(pat)))
    return out


def launch_stats(path):
    per = defaultdict(lambda: {"launch": 0, "cold": 0, "hot": 0})
    with open(path, errors="ignore") as fh:
        for line in fh:
            f = line.rstrip("\n").split("\t")
            if len(f) < 4:
                continue
            pkg = f[2].split("/")[0]
            typ = f[3]
            d = per[pkg]
            d["launch"] += 1
            if typ == "cold":
                d["cold"] += 1
            elif typ == "hot":
                d["hot"] += 1
    return per


def scan_logs(paths):
    kill = {}      # pid -> (pkg, reason)
    lmkd = {}      # pid -> pkg
    died = {}      # pid -> pkg
    sig = {}       # pid -> signal
    evidence = defaultdict(list)
    for path in paths:
        try:
            fh = open(path, errors="ignore")
        except OSError:
            continue
        with fh:
            for line in fh:
                if not any(h in line for h in TARGET_HINTS):
                    continue
                if "am_kill" in line:
                    m = AM_KILL.search(line)
                    if m:
                        _, pid, pkg, _adj, reason, _ts = m.groups()
                        kill[int(pid)] = (pkg, reason.strip())
                        evidence["am_kill"].append(line.strip())
                        continue
                if "lowmemorykiller" in line:
                    m = LMKD.search(line)
                    if m:
                        pkg, pid = m.groups()
                        lmkd[int(pid)] = pkg
                        evidence["lmkd"].append(line.strip())
                        continue
                if "am_proc_died" in line:
                    m = PROC_DIED.search(line)
                    if m:
                        _, pid, pkg, _state, _adj = m.groups()
                        died[int(pid)] = pkg
                        continue
                if "exited due to signal" in line:
                    m = ZYGOTE_SIG.search(line)
                    if m:
                        pid, signo = m.groups()
                        sig[int(pid)] = int(signo)
    return kill, lmkd, died, sig, evidence


def classify(pkg, pid, kill, lmkd, sig):
    if ":" in pkg:
        return "sub"
    if pid in lmkd:
        return "lmkd"
    if pid in kill:
        reason = kill[pid][1]
        low = reason.lower()
        if "frozen" in low:
            return "freezer"
        if (reason.startswith("stop ")
                or "kill all background" in low
                or "isolated not needed" in low
                or "depends on provider" in low):
            return "system"
        return "other"
    if sig.get(pid) == 9:
        return "sigkill"
    return "self_exit"


def load_meta(run_dir):
    meta = {}
    try:
        with open(os.path.join(run_dir, "run_manifest.json")) as fh:
            m = json.load(fh)
        ctx = (m.get("config") or {}).get("exp_ctx") or {}
        meta["exp_id"] = ctx.get("exp_name") or m.get("exp_id")
        meta["serial"] = ctx.get("serial") or m.get("serial")
    except Exception:
        pass
    return meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", default=os.environ.get("EXPF_RUN_DIR") or os.getcwd())
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--min-extra-cold", type=float, default=1.0,
                    help="额外 cold / 轮 达到该值就建议排除（默认 1.0）")
    ap.add_argument("--min-freezer-kills", type=float, default=1.0,
                    help="freezer 杀 / 轮 达到该值就建议排除（默认 1.0）")
    args = ap.parse_args()

    run_dir = os.path.abspath(args.run_dir)
    out_dir = os.path.abspath(args.out_dir or run_dir)
    os.makedirs(out_dir, exist_ok=True)

    agg = defaultdict(lambda: {
        "rounds": 0, "launch": 0, "cold": 0, "hot": 0, "extra": 0,
        "freezer": 0, "lmkd": 0, "sigkill": 0, "self_exit": 0,
        "system": 0, "other": 0, "sub": 0,
    })
    evidence_pool = defaultdict(list)
    log_missing = []

    for rd in round_dirs(run_dir):
        lt = find_launch_types(rd)
        if not lt:
            continue
        stats = launch_stats(lt)
        logs = find_logcats(rd, run_dir)
        if not logs:
            log_missing.append(rd)
            kill, lmkd, died, sig, evidence = {}, {}, {}, {}, defaultdict(list)
        else:
            kill, lmkd, died, sig, evidence = scan_logs(logs)
            for k, v in evidence.items():
                evidence_pool[k].extend(v[:20])

        for pkg, st in stats.items():
            a = agg[pkg]
            a["rounds"] += 1
            a["launch"] += st["launch"]
            a["cold"] += st["cold"]
            a["hot"] += st["hot"]
            a["extra"] += max(0, st["cold"] - 1) if st["launch"] else 0

        for pid, pkg in died.items():
            base = pkg.split(":")[0]
            if base not in stats:
                continue
            cat = classify(pkg, pid, kill, lmkd, sig)
            if cat == "sub":
                agg[base]["sub"] += 1
            else:
                agg[base][cat] += 1

    rows = []
    for pkg, a in agg.items():
        rounds = max(1, a["rounds"])
        extra_rate = a["extra"] / rounds
        freezer_rate = a["freezer"] / rounds
        suggest = extra_rate >= args.min_extra_cold or freezer_rate >= args.min_freezer_kills
        reasons = []
        if extra_rate >= args.min_extra_cold:
            reasons.append("extra cold %.2f/轮" % extra_rate)
        if freezer_rate >= args.min_freezer_kills:
            reasons.append("freezer 杀 %.2f/轮" % freezer_rate)
        rows.append(dict(
            app=pkg, rounds=a["rounds"], launch=a["launch"], cold=a["cold"], hot=a["hot"],
            extra=a["extra"], extra_rate=extra_rate,
            freezer=a["freezer"], freezer_rate=freezer_rate,
            lmkd=a["lmkd"], sigkill=a["sigkill"], self_exit=a["self_exit"],
            system=a["system"], other=a["other"], sub=a["sub"],
            suggest=suggest, reason="; ".join(reasons) if reasons else "",
        ))
    rows.sort(key=lambda r: (-r["extra_rate"], -r["freezer_rate"], r["app"]))

    meta = load_meta(run_dir)
    exclude = [r["app"] for r in rows if r["suggest"]]

    tsv = os.path.join(out_dir, "app_kill_report.tsv")
    cols = ["app", "rounds", "launch", "cold", "hot", "extra", "extra_rate",
            "freezer", "freezer_rate", "lmkd", "sigkill", "self_exit",
            "system", "other", "sub", "suggest", "reason"]
    with open(tsv, "w") as fh:
        fh.write("\t".join(cols) + "\n")
        for r in rows:
            fh.write("\t".join(str(r[c]) if not isinstance(r[c], float) else "%.2f" % r[c]
                               for c in cols) + "\n")

    payload = {
        "generated_at": int(__import__("time").time()),
        "exp_id": meta.get("exp_id"),
        "serial": meta.get("serial"),
        "run_dir": run_dir,
        "rule": {
            "min_extra_cold_per_round": args.min_extra_cold,
            "min_freezer_kills_per_round": args.min_freezer_kills,
        },
        "suggested_exclude": exclude,
        "apps": {r["app"]: {c: r[c] for c in cols if c not in ("app", "suggest", "reason")}
                 for r in rows},
        "logcat_missing_rounds": log_missing,
    }
    with open(os.path.join(out_dir, "exclude_apps.json"), "w") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)

    md = []
    md.append("# app kill advisor")
    md.append("")
    if meta:
        md.append("- exp: `%s`  serial: `%s`" % (meta.get("exp_id"), meta.get("serial")))
    md.append("- run_dir: `%s`" % run_dir)
    md.append("- rule: extra_cold/round >= %.2f 或 freezer_kills/round >= %.2f"
              % (args.min_extra_cold, args.min_freezer_kills))
    md.append("")
    md.append("| app | rounds | cold | extra/轮 | freezer/轮 | lmkd | sigkill | self_exit | 建议 |")
    md.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for r in rows:
        md.append("| %s | %d | %d | %.2f | %.2f | %d | %d | %d | %s |" % (
            r["app"], r["rounds"], r["cold"], r["extra_rate"], r["freezer_rate"],
            r["lmkd"], r["sigkill"], r["self_exit"],
            ("排除（%s）" % r["reason"]) if r["suggest"] else ""))
    md.append("")
    if exclude:
        md.append("## 建议排除集")
        md.append("")
        md.append("```json")
        md.append(json.dumps({"packages": exclude}, ensure_ascii=False))
        md.append("```")
        md.append("")
    if log_missing:
        md.append("> 没有找到 logcat 的轮次: %s" % ", ".join(os.path.basename(p) for p in log_missing))
        md.append("")
    md.append("## 口径")
    md.append("")
    md.append("- 只看主进程死亡；`:xxx` 子进程单独计入 sub。")
    md.append("- freezer: `am_kill` reason 含 `frozen`；lmkd: `lowmemorykiller: Kill`。")
    md.append("- sigkill: 只有 `Zygote ... signal 9`、没有 `am_kill`/lmkd 记录。")
    md.append("- self_exit: 只有 `am_proc_died`。")
    md.append("- 建议只是建议，不会自动改配置。")
    with open(os.path.join(out_dir, "app_kill_report.md"), "w") as fh:
        fh.write("\n".join(md) + "\n")

    print("freeze_kill_advisor: %d apps, suggested exclude=%s"
          % (len(rows), ",".join(exclude) if exclude else "(none)"))
    for r in rows:
        print("  %-36s extra/轮=%5.2f freezer/轮=%5.2f lmkd=%d sigkill=%d self=%d %s"
              % (r["app"], r["extra_rate"], r["freezer_rate"], r["lmkd"],
                 r["sigkill"], r["self_exit"], "<- " + r["reason"] if r["suggest"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
