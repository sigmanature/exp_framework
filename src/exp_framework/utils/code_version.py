"""代码版本：src/exp_framework 下所有 *.py 的内容哈希（+ git 元信息）。

单一口径，两处使用（docs/queue/scheduler.md §4）：
- 调度器自检：自身加载的代码版本 != 磁盘版本 → 原地 re-exec；
- 每个 run 认领时打标 code_version（cursor 项 + run_manifest），
  `expf list` 据此标出用旧代码在跑的实验。

按内容而不是 mtime：touch/checkout 回同一内容不算变更；
编辑器保存了相同内容也不会触发重启。
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Dict

PKG_DIR = Path(__file__).resolve().parents[1]          # src/exp_framework
REPO_ROOT = PKG_DIR.parents[1]


def src_hash(pkg_dir: Path = PKG_DIR) -> str:
    """(相对路径, 内容) 的 sha1；忽略 __pycache__。"""
    h = hashlib.sha1()
    for p in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        h.update(str(p.relative_to(pkg_dir)).encode() + b"\0")
        h.update(hashlib.sha1(data).digest())
    return h.hexdigest()


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(REPO_ROOT), *args],
                              capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def code_version() -> Dict[str, object]:
    """{src_hash, git_head, git_dirty}。src_hash 是判等依据，git 字段仅供人读。"""
    dirty = _git("status", "--porcelain", "--", "src")
    return {"src_hash": src_hash(),
            "git_head": _git("rev-parse", "--short", "HEAD"),
            "git_dirty": bool(dirty)}
