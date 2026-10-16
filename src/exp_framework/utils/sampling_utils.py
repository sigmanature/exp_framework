from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

import subprocess


DEFAULT_STATS_DIR = "/sys/kernel/mm/transparent_hugepage/hugepages-16kB/stats"

FOLIO_ALLOC_KEYS = [f"order_{i}" for i in range(16)] + ["folio_large_total", "folio_alloc_total"]


@dataclass
class Sample:
    host_ts: int
    device_ts: Optional[int]
    values: Dict[str, Optional[int]]
    error: str = ""


def parse_kv_lines(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def run_derive_metrics(*, scripts_dir: Path, out_dir: Path,
                       vmstat_start: Optional[Path] = None,
                       vmstat_end: Optional[Path] = None) -> None:
    derive = scripts_dir / "derive_metrics.py"
    cmd = [sys.executable, str(derive), str(out_dir / "raw_samples.csv"), "--out-dir", str(out_dir)]
    if vmstat_start and vmstat_start.exists():
        cmd.extend(["--vmstat-start", str(vmstat_start)])
    if vmstat_end and vmstat_end.exists():
        cmd.extend(["--vmstat-end", str(vmstat_end)])
    cp = subprocess.run(cmd, timeout=120, check=False, capture_output=True, text=True)
    (out_dir / "derive_stdout.txt").write_text(cp.stdout or "", encoding="utf-8")
    (out_dir / "derive_stderr.txt").write_text(cp.stderr or "", encoding="utf-8")
    if cp.returncode != 0:
        raise RuntimeError(f"derive_metrics failed rc={cp.returncode}. See derive_stderr.txt")


def write_run_manifest(path: Path, obj: Dict) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

