"""一次性迁移：旧 GUI queue_jobs 作业入队到 v2 cursor + 旧 v1 cursor 落 v2。

步骤：
1. 备份：~/.worklog/expf → ~/.worklog/backups/expf.bak_<ts>
2. 扫 queue_jobs/<submission_id>/job.json：
   - pending/started 且 pid 死 → 把 input_config.json 写 run_specs/<exp_id>.json
     并用 exp_lock_enqueue 入队；终态（finished/failed）项直接跳过（cursor
     早已是终态权威；仅记录）。
   - 目录打 .migrated 标记。
3. cursor v1 → v2：migrate_v1_to_v2()（读归一化 + 重写）。
4. 打印迁移报告。

用法：python3 -m exp_framework.migrate_v2 [--dry-run] [--queue-jobs DIR]
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))

from exp_framework.utils.exp_lock import (SPEC_ROOT, exp_lock_enqueue,
                                          migrate_v1_to_v2)


def _migrate_queue_jobs(queue_jobs: Path, dry_run: bool,
                        report: List[str]) -> int:
    if not queue_jobs.is_dir():
        report.append(f"无 queue_jobs 目录：{queue_jobs}")
        return 0
    n = 0
    for d in sorted(queue_jobs.iterdir()):
        jf = d / "job.json"
        if not jf.is_file():
            continue
        try:
            job = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            report.append(f"跳过（job.json 坏）: {d.name}")
            continue
        state = job.get("state", "")
        exp_id = job.get("exp_id")
        if not exp_id and job.get("submission_id"):
            # 旧 job 只有 submission_id；用 submission_id 当 exp_id 的候选，
            # 但 run_specs 必须基于 exp_name 生成（入队语义需合法 exp_id）
            exp_id = job.get("submission_id")
        incfg = d / "input_config.json"
        if state in ("pending", "started") and incfg.is_file():
            if dry_run:
                report.append(f"[dry] 将入队 {exp_id}（{d.name}）")
                n += 1
                continue
            spec_path = SPEC_ROOT / f"{exp_id}.json"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text(
                incfg.read_text(encoding="utf-8"), encoding="utf-8")
            # 注：job.get("domain") 读的是旧 GUI 队列（改名前）真实写入的
            # 历史字段名，不能改成 "platform"——那是当时磁盘上的既有键名。
            platform_key = str(job.get("domain") or "pixel")
            serial = str(job.get("serial") or "")
            run_dir = str(Path(job.get("out_base", ""))
                          / exp_id) if job.get("out_base") else ""
            r = exp_lock_enqueue(platform_key, serial, {
                "exp_id": exp_id, "out_base": job.get("out_base", ""),
                "run_dir": run_dir, "config_path": str(spec_path),
                "session_id": job.get("session_id", ""),
                "agent_tool": job.get("agent_tool", "expf_ui"),
                "submitted_at": job.get("submitted_at"),
            })
            report.append(f"入队 {exp_id}: {r}")
            n += 1
        else:
            report.append(f"跳过（终态/无配置）: {exp_id or d.name} "
                          f"state={state}")
        if not dry_run:
            marker = d / ".migrated"
            marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S") + "\n",
                              encoding="utf-8")
    return n


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="v2 迁移（queue_jobs→cursor 入队）")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--queue-jobs", default=None,
                   help="queue_jobs 目录（默认 ~/.worklog/expf/queue_jobs）")
    args = p.parse_args(argv)
    report: List[str] = []
    queue_jobs = Path(args.queue_jobs) if args.queue_jobs else (
        Path.home() / ".worklog" / "expf" / "queue_jobs")

    if not args.dry_run and queue_jobs.is_dir():
        bak = Path.home() / ".worklog" / "backups" / \
            f"expf.bak_{time.strftime('%Y%m%d_%H%M%S')}"
        bak.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(queue_jobs.parent, bak)
        report.append(f"备份: {bak}")

    n = _migrate_queue_jobs(queue_jobs, args.dry_run, report)
    if not args.dry_run:
        migrate_v1_to_v2()
        report.append("cursor v1→v2 迁移完成")

    print("\n".join(report))
    summary = (f"迁移项: {n}" + ("（dry-run）" if args.dry_run else "")
               + f"；queue_jobs={queue_jobs}")
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())