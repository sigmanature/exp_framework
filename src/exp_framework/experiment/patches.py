"""补丁对应：把“这个开关对应哪个补丁”留在运行结果里，随结果一起带走。

配置里 sysctl_nodes 的每一项、vendor_hooks 的每个模块都可以写 `patch`（补丁文件路径）和 `description`（说明）。
运行开始时，框架把配置里引用到的补丁文件**快照**进 `<run_dir>/patches/`，算 sha256，在 `run_manifest.json` 的 `patches` 里记下
“哪个补丁、什么内容（哈希）、被哪几个开关引用”。这样：

  - 事后看一次运行，能直接看到它用的是哪个版本的补丁（路径之后可能移动、改动，快照和哈希不会）；
  - 把运行目录打包给别人，补丁就在里面；
  - 反过来，“这个补丁影响了哪些开关”也能从 `used_by` 查到。

边界（诚实地说清楚）：
  - 路径在入队时已经被快照成 run_specs/*.json，原配置文件的位置丢了，所以相对路径只能依次试：绝对路径 → 仓库根 → 当前目录。
  - **找不到补丁文件不会让实验失败**：补丁追溯是辅助信息，不该因为补丁文件挪了位置就中止一次昂贵的实验；
    但会在 manifest 里标 `missing: true` 并在运行日志里打一行，不静默。
  - 能证明的只有“配置里引用了这个补丁文件，当时内容的哈希是 X”。**不能**证明设备上跑的内核真的包含这个补丁——
    那要靠设备身份（内核版本 / 构建指纹，另一项工作）和开关节点本身存在（回读成功）来间接说明。
"""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[3]
MAX_BYTES = 8 * 1024 * 1024          # 单个补丁快照上限：补丁是文本，8MB 已远超正常；防止误把大文件当补丁复制


def references(config: Dict[str, Any]) -> List[Tuple[str, str]]:
    """配置里所有 (补丁路径, 引用者) 对，按出现顺序。引用者形如 `sysctl_nodes.kfragd_enabled` / `vendor_hooks.vendor_hook_b`。"""
    out: List[Tuple[str, str]] = []
    for n in config.get("sysctl_nodes") or []:
        if isinstance(n, dict) and isinstance(n.get("patch"), str) and n["patch"].strip():
            out.append((n["patch"].strip(), f"sysctl_nodes.{n.get('param', '?')}"))
    for n in config.get("boot_params") or []:
        if isinstance(n, dict) and isinstance(n.get("patch"), str) and n["patch"].strip():
            out.append((n["patch"].strip(), f"boot_params.{n.get('param', '?')}"))
    vh = config.get("vendor_hooks") or {}
    if isinstance(vh, dict):
        for mod, item in vh.items():
            if isinstance(item, dict) and isinstance(item.get("patch"), str) and item["patch"].strip():
                out.append((item["patch"].strip(), f"vendor_hooks.{mod}"))
    return out


def resolve(path: str, extra_roots: Iterable[Path] = ()) -> Optional[Path]:
    """补丁路径 -> 真实文件。绝对路径、`~`、仓库根、当前目录、额外目录，依次试；都不是普通文件返回 None。"""
    p = Path(path).expanduser()
    cands = [p] if p.is_absolute() else [_REPO_ROOT / p, Path.cwd() / p, *(Path(r) / p for r in extra_roots)]
    for c in cands:
        try:
            if c.is_file():
                return c.resolve()
        except OSError:
            continue
    return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_name(src: Path) -> str:
    return "".join(c if (c.isalnum() or c in "._-") else "_" for c in src.name) or "patch"


def snapshot(config: Dict[str, Any], run_dir: Path, extra_roots: Iterable[Path] = ()) -> List[Dict[str, Any]]:
    """把配置引用的补丁快照进 run_dir/patches/，返回写进 manifest 的列表。同一个补丁被多个开关引用只存一份。

    每项：{path 配置里写的, resolved 实际找到的绝对路径, snapshot 相对 run_dir 的路径, sha256, bytes, used_by [..]}；
    找不到：{path, missing: true, used_by}；太大：{path, resolved, skipped: "...", used_by}。永不抛（见模块说明）。
    """
    refs = references(config)
    if not refs:
        return []
    by_path: Dict[str, List[str]] = {}
    for p, who in refs:
        by_path.setdefault(p, []).append(who)
    out: List[Dict[str, Any]] = []
    seen_hash: Dict[str, str] = {}              # sha256 -> 已存的快照相对路径（不同写法指向同一文件时只存一份）
    for i, (p, used_by) in enumerate(by_path.items(), 1):
        src = resolve(p, extra_roots)
        if src is None:
            out.append({"path": p, "missing": True, "used_by": used_by})
            continue
        size = src.stat().st_size
        if size > MAX_BYTES:
            out.append({"path": p, "resolved": str(src), "skipped": f"超过 {MAX_BYTES} 字节，没有快照（补丁应是文本）",
                        "bytes": size, "used_by": used_by})
            continue
        digest = _sha256(src)
        if digest in seen_hash:
            rel = seen_hash[digest]
        else:
            dest_dir = Path(run_dir) / "patches"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"{i:02d}_{_safe_name(src)}"
            shutil.copyfile(src, dest)
            rel = f"patches/{dest.name}"
            seen_hash[digest] = rel
        out.append({"path": p, "resolved": str(src), "snapshot": rel, "sha256": digest, "bytes": size, "used_by": used_by})
    return out


def summary_lines(entries: List[Dict[str, Any]]) -> List[str]:
    """运行日志里的几行：每个补丁一行，找不到的明说。"""
    lines = []
    for e in entries:
        who = "、".join(e["used_by"])
        if e.get("missing"):
            lines.append(f"  补丁 {e['path']}  找不到（被 {who} 引用）—— 没有快照，结果里只有路径")
        elif e.get("skipped"):
            lines.append(f"  补丁 {e['path']}  {e['skipped']}（被 {who} 引用）")
        else:
            lines.append(f"  补丁 {e['path']}  sha256={e['sha256'][:12]}…  {e['bytes']}B  → {e['snapshot']}（被 {who} 引用）")
    return lines
