#!/usr/bin/env python3
"""生成 madvise_pagout 压缩算法 × 压缩粒度 × 数据 pattern 的配置矩阵。

示例：
  python3 scripts/gen_madvise_matrix.py \
    --serial SERIAL_PLACEHOLDER \
    --algorithms lzo-rle,lzo,lz4,zstd \
    --modes 4k,16k_bypass,16k_no_bypass \
    --patterns period2k \
    --bench-rounds 10 --size-mb 100

输出：<out-dir>/configs/*.json、matrix_manifest.json、queue.sh
不自动跑实验；检查 queue.sh 后再执行。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework.backend.madvise_pagout import MODES, PATTERNS  # noqa: E402

DEFAULT_BENCH_SRC = (
    "/home/user/workspace/.worklog/madvise_pagout_bench/src/bench.c")
DEFAULT_BENCH_OUT = (
    "/home/user/workspace/.worklog/madvise_pagout_bench/out/"
    "madvise_pagout_bench")
DEFAULT_OUT_DIR = (
    "/home/user/workspace/.worklog/zram_compress_matrix_20261028/configs")
DEFAULT_RUN_BASE = (
    "/home/user/workspace/.worklog/zram_compress_matrix_20261028/runs")

THP16K = "/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled"
THP_DEFRAG = "/sys/kernel/mm/transparent_hugepage/defrag"


def split_csv(raw: str):
    return [x.strip() for x in raw.split(",") if x.strip()]


def sanitize(name: str) -> str:
    return name.replace("-", "_").replace("/", "_")


def refuse_tmp(path: Path, what: str) -> None:
    if str(path).startswith("/tmp"):
        raise SystemExit(f"{what} 不能放 /tmp（实验配置/数据需保留）：{path}")


def build_config(args, *, algorithm: str, mode: str, pattern: str,
                 exp_name: str, index: int, bench_file: str = ""):
    mode_cfg = MODES[mode]
    backend_cfg = {
        "mode": mode,
        "group": mode,
        "bench_rounds": args.bench_rounds,
        "pattern": pattern,
        "size_mb": args.size_mb,
        "seed": args.seed,
        "bench_file": bench_file,
        "bench_src": args.bench_src,
        "bench_out": args.bench_out,
        "bench_remote": args.bench_remote,
        "pin_cpu": args.pin_cpu,
        "framework_stop": args.framework_stop,
        "swapin": args.swapin,
        "lock_freq": {
            "little": args.lock_freq_little,
            "mid": args.lock_freq_mid,
            "big": args.lock_freq_big,
        },
    }
    sysctl_nodes = [
        {
            "param": "kfragd_enabled",
            "path": "/proc/sys/vm/kfragd_enabled",
            "expected": "0",
        },
        {
            "param": "mthp_16k",
            "path": THP16K,
            "expected": f"[{mode_cfg['thp16k']}]",
        },
    ]
    if args.thp_defrag:
        sysctl_nodes.append({
            "param": "thp_defrag",
            "path": THP_DEFRAG,
            "expected": f"[{args.thp_defrag}]",
        })

    cfg = {
        "config_version": 2,
        "config": {
            "exp_ctx": {
                "serial": args.serial,
                "platform": args.platform,
                "exp_name": exp_name,
            },
            "sysctl_nodes": sysctl_nodes,
            "backend": {
                "name": "madvise_pagout",
                "config": backend_cfg,
            },
            "platform": {
                "cooldown": False,
                "lock_freq": False,
            },
            "zram": {
                "device": "zram0",
                "disksize": args.disksize,
                "comp_algorithm": algorithm,
                "multi_pages_bypass": int(mode_cfg["bypass"]),
                "swap_priority": 100,
                "reset": "always",
            },
        },
        "sample_config": {
            "enabled": False,
        },
    }
    if args.restart_each:
        cfg["config"]["precondition"] = {
            "mode": "per_round",
            "restart": True,
        }
    return cfg


def main() -> int:
    ap = argparse.ArgumentParser(
        description="generate madvise_pagout compression matrix configs")
    ap.add_argument("--serial", required=True)
    ap.add_argument("--platform", default="pixel")
    ap.add_argument("--algorithms", default="lzo-rle,lzo,lz4,zstd",
                    help="逗号分隔，例如 lzo-rle,lzo,lz4,zstd")
    ap.add_argument("--modes", default="4k,16k_bypass,16k_no_bypass")
    ap.add_argument("--patterns", default="period2k")
    ap.add_argument("--bench-file", action="append", default=[],
                    help="设备端 corpus 文件；可重复，指定后走 --file 模式")
    ap.add_argument("--bench-rounds", type=int, default=10,
                    help="bench 二进制内部 --rounds；框架顶层 rounds 固定为 1")
    ap.add_argument("--size-mb", type=int, default=100)
    ap.add_argument("--seed", type=lambda x: int(x, 0), default=0x5EED1234,
                    help="random pattern 的种子，支持 0x")
    ap.add_argument("--disksize", type=int, default=8589934592)
    ap.add_argument("--pin-cpu", default="80")
    ap.add_argument("--lock-freq-little", type=int, default=1803000)
    ap.add_argument("--lock-freq-mid", type=int, default=2253000)
    ap.add_argument("--lock-freq-big", type=int, default=2802000)
    ap.add_argument("--thp-defrag", default="",
                    help="可选：写并回读 /sys/.../defrag，例如 madvise/always")
    ap.add_argument("--restart-each", action="store_true",
                    help="每个 cell 前重启（更干净但慢）")
    ap.add_argument("--framework-stop", action=argparse.BooleanOptionalAction,
                    default=True,
                    help="stop Android framework before bench; never auto-start")
    ap.add_argument("--swapin", action=argparse.BooleanOptionalAction,
                    default=False,
                    help="pageout 后读回区域测 swapin（zram slot 必须保留到"
                         "读回之后；bench 会在轮间 DONTNEED 前完成）")
    ap.add_argument("--bench-src", default=DEFAULT_BENCH_SRC)
    ap.add_argument("--bench-out", default=DEFAULT_BENCH_OUT)
    ap.add_argument("--bench-remote",
                    default="/data/local/tmp/madvise_pagout_bench")
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    ap.add_argument("--run-base", default=DEFAULT_RUN_BASE)
    ap.add_argument("--enqueue", action="store_true",
                    help="生成后直接按顺序 expf enqueue（默认只生成）")
    args = ap.parse_args()

    algorithms = split_csv(args.algorithms)
    modes = split_csv(args.modes)
    patterns = split_csv(args.patterns)
    if not algorithms:
        raise SystemExit("--algorithms 不能为空")
    bad_modes = [m for m in modes if m not in MODES]
    if bad_modes:
        raise SystemExit(f"bad modes {bad_modes}; expect {list(MODES)}")
    bad_patterns = [p for p in patterns if p not in PATTERNS]
    if bad_patterns:
        raise SystemExit(f"bad patterns {bad_patterns}; expect {list(PATTERNS)}")
    if args.bench_rounds < 1 or args.size_mb < 1:
        raise SystemExit("--bench-rounds/--size-mb 必须 > 0")
    if not os.path.exists(args.bench_src):
        raise SystemExit(f"bench_src 不存在: {args.bench_src}")

    out_dir = Path(args.out_dir).resolve()
    run_base = Path(args.run_base).resolve()
    refuse_tmp(out_dir, "out-dir")
    refuse_tmp(run_base, "run-base")
    cfg_dir = out_dir / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    bench_snapshot = out_dir / "bench.c.snapshot"
    shutil.copyfile(args.bench_src, bench_snapshot)
    bench_sha256 = hashlib.sha256(bench_snapshot.read_bytes()).hexdigest()
    try:
        framework_commit = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        framework_commit = ""

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    swap_tag = "_swapin" if args.swapin else ""
    cells = []
    index = 0
    bench_files = args.bench_file or [""]
    for bench_file in bench_files:
        for algorithm in algorithms:
            for mode in modes:
                pats = patterns[:1] if bench_file else patterns
                for pattern in pats:
                    index += 1
                    corpus_tag = (sanitize(os.path.basename(bench_file)
                                           .removesuffix(".pages"))
                                  if bench_file else "")
                    exp_name = (f"madvise_{sanitize(algorithm)}_{mode}_"
                                f"{pattern}_{args.bench_rounds}r{swap_tag}_"
                                f"{ts}_{index:02d}")
                    if corpus_tag:
                        exp_name += f"_{corpus_tag}"
                    cfg = build_config(
                        args, algorithm=algorithm, mode=mode, pattern=pattern,
                        exp_name=exp_name, index=index,
                        bench_file=bench_file)
                    name = (f"{index:02d}_{sanitize(algorithm)}_{mode}_"
                            f"{pattern}{swap_tag}")
                    if corpus_tag:
                        name += f"_{corpus_tag}"
                    path = cfg_dir / f"{name}.json"
                    path.write_text(
                        json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
                    cells.append({
                        "index": index,
                        "config": str(path),
                        "exp_name": exp_name,
                        "algorithm": algorithm,
                        "mode": mode,
                        "pattern": pattern,
                        "bench_file": bench_file,
                        "out_base": str(run_base),
                    })

    manifest = {
        "generated_at": ts,
        "serial": args.serial,
        "platform": args.platform,
        "exp_framework_commit": framework_commit,
        "bench": {
            "src": args.bench_src,
            "snapshot": str(bench_snapshot),
            "sha256": bench_sha256,
        },
        "dimensions": {
            "algorithms": algorithms,
            "modes": modes,
            "patterns": patterns,
            "bench_files": args.bench_file,
            "framework_rounds": 1,
            "bench_rounds": args.bench_rounds,
            "size_mb": args.size_mb,
            "seed": args.seed,
            "swapin": args.swapin,
        },
        "cells": cells,
        "notes": [
            "4k: THP16K=never, bypass=1",
            "16k_bypass: THP16K=always, bypass=1 (16K folio split 4K, no large block)",
            "16k_no_bypass: THP16K=always, bypass=0 (16K large block)",
            "framework_rounds=1; rounds are bench-internal (bench_rounds)",
            "framework is stopped once and never auto-started",
            "period2k: 2KB random block repeated; same pattern for 4k and 16k",
            "each cell resets zram; algorithm is written before disksize",
            "swapin=on: read back between MADV_PAGEOUT and the round-end "
            "MADV_DONTNEED; DONTNEED frees the swap slots so the read must "
            "come first",
        ],
    }
    manifest_path = out_dir / "matrix_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8")

    queue = out_dir / "queue.sh"
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "# 顺序 enqueue；expf 调度器会按设备串行执行。",
    ]
    for cell in cells:
        lines.append(
            "expf enqueue "
            f"--serial {args.serial} "
            f"--config {cell['config']} "
            f"--out-base {cell['out_base']}")
    lines += [
        "",
        "# framework 只在第一个 cell stop，之后一直保持 stopped；不会自动 start。",
        "# 整个矩阵结束后手动恢复：",
        f"# adb -s {args.serial} shell su -c start",
        "",
    ]
    queue.write_text("\n".join(lines), encoding="utf-8")
    queue.chmod(0o755)

    print(f"generated {len(cells)} configs -> {cfg_dir}")
    print(f"manifest: {manifest_path}")
    print(f"queue:    {queue}")
    print(f"bench:    {bench_snapshot} sha256={bench_sha256[:16]}…")
    print(f"restore:  adb -s {args.serial} shell su -c start")
    if args.enqueue:
        for cell in cells:
            cmd = ["expf", "enqueue", "--serial", args.serial,
                   "--config", cell["config"],
                   "--out-base", cell["out_base"]]
            print("+", " ".join(cmd), flush=True)
            subprocess.run(cmd, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
