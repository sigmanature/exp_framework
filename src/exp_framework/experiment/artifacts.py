"""产物索引：run_dir/artifacts.json —— 这次运行的每个文件是什么、谁产出的。

谁写了文件，谁用 `outputs`（类属性：{匹配模式: 角色}）声明；运行结束时框架把整个目录和全部声明对一遍，写出索引。
消费者（log_view、agent、脚本）读索引就知道每个文件的角色和来源，不再靠文件名猜。规范见 docs/spec/artifacts.md。

  - 模式相对"一轮的目录"：多轮实验的 `round_N/` 前缀先剥掉再匹配（单轮实验没有这一层），所以只写 `vmstat_*.csv`。
  - 匹配用 fnmatch（`*` 可以跨目录）；多个声明都匹配同一个文件时，字面量字符最多的（最具体的）赢。
  - **没有声明者的文件不丢**：照样列进索引，role=other、producer=null，并在运行结束时打印一行提示。
    这是给插件作者的信号：你的插件写了文件却没声明。

`python3 -m exp_framework.experiment.artifacts` 打印当前注册的全部声明（文档里的表以它为准）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

INDEX_NAME = "artifacts.json"
VERSION = 1

# 角色词汇（固定；写错在注册时就报）。"other" 不能声明，它表示“没有声明者”。
ROLES = ("config", "sample", "result", "log", "evidence", "script")
OTHER = "other"
ROLE_HELP = {
    "config": "这次运行的输入与参数（run_manifest.json、解析出的活动列表…）",
    "sample": "采样器/后端抓回来的原始数据（时间序列、trace、logcat…）",
    "result": "算出来的结果（summary.md、derived.csv、各种 delta/timing 汇总）",
    "log": "给人看的过程日志（runner.log、设备准备日志、脚本自己的日志）",
    "evidence": "说明“发生了什么”的证据（退出码、outcome、崩溃签名、卡死快照）",
    "script": "框架生成并推到设备/主机上执行的脚本（留档复现用）",
    OTHER: "没有任何声明者认领的文件（插件写了文件却没声明 outputs）",
}

# 框架自己写的文件（产出者 "framework"）
FRAMEWORK_OUTPUTS: Dict[str, str] = {
    "run_manifest.json": "config",
    "runner.log": "log",
    "events.jsonl": "log",      # 生命周期 hook 的事件流，见 docs/spec/hooks.md
    "hooks.log": "log",         # hook 的命令与 stdout/stderr
    "state/*": "evidence",
    "patches/*": "config",      # 配置里引用的补丁的快照（输入的一部分），见 experiment/patches.py
}

_KIND_BY_SUFFIX = {
    ".csv": "csv", ".tsv": "tsv", ".json": "json", ".jsonl": "jsonl", ".md": "markdown",
    ".txt": "text", ".log": "text", ".sh": "shell", ".py": "python",
    ".data": "binary", ".img": "binary", ".bin": "binary", ".zip": "binary", ".gz": "binary",
    ".png": "image", ".jpg": "image", ".svg": "image", ".html": "html",
}
_ROUND_RE = re.compile(r"^round_(\d+)/(.*)$", re.S)


def normalize_outputs(raw: Any, where: str) -> Dict[str, str]:
    """校验一份 outputs 声明；写错是程序错误，在注册时抛 ManifestError。"""
    from exp_framework.experiment.manifest import ManifestError
    if not isinstance(raw, Mapping):
        raise ManifestError(f"{where}: outputs 必须是对象 {{匹配模式: 角色}}，得到 {type(raw).__name__}")
    out: Dict[str, str] = {}
    for pat, role in raw.items():
        if not isinstance(pat, str) or not pat or pat.startswith("/") or ".." in Path(pat).parts:
            raise ManifestError(f"{where}: outputs 的模式 {pat!r} 必须是非空的相对路径模式（不能以 / 开头、不能含 ..）")
        if role not in ROLES:
            hint = ""
            if role == OTHER:
                hint = "（other 表示“没有声明者”，不能声明）"
            raise ManifestError(f"{where}: outputs[{pat!r}] 的角色 {role!r} 不合法{hint}；可选: {list(ROLES)}")
        out[pat] = role
    return out


def kind_of(rel_path: str) -> str:
    """按后缀判断文件格式；没有后缀（如 state/exit_code）当文本。"""
    suffix = Path(rel_path).suffix.lower()
    if not suffix:
        return "text"
    return _KIND_BY_SUFFIX.get(suffix, "unknown")


def split_round(rel_path: str):
    """'round_3/a/b.csv' → (3, 'a/b.csv')；没有轮次前缀 → (None, 原路径)。"""
    m = _ROUND_RE.match(rel_path)
    return (int(m.group(1)), m.group(2)) if m else (None, rel_path)


@dataclass(frozen=True)
class Decl:
    pattern: str
    role: str
    producer: str

    @property
    def specificity(self) -> int:
        return len(re.sub(r"[*?\[\]]", "", self.pattern))


def declarations() -> List[Decl]:
    """全部声明：框架 + 当前已注册的平台/后端/采样器（内置、清单型包、Python 插件一视同仁）。"""
    import exp_framework.backend  # noqa: F401  (注册副作用)
    import exp_framework.experiment.samplers  # noqa: F401
    import exp_framework.platform  # noqa: F401
    from exp_framework.experiment import pyplugins
    out = [Decl(p, r, "framework") for p, r in FRAMEWORK_OUTPUTS.items()]
    for kind in ("platform", "backend", "sampler"):
        for name, cls in pyplugins.registry(kind).items():
            fn = getattr(cls, "declared_outputs", None)
            for pat, role in (fn() if callable(fn) else {}).items():
                out.append(Decl(pat, role, f"{kind}:{name}"))
    return out


def classify(inner_path: str, decls: List[Decl]) -> Optional[Decl]:
    """最具体（字面量最多）的匹配；并列取先声明的。"""
    best: Optional[Decl] = None
    for d in decls:
        if fnmatchcase(inner_path, d.pattern) and (best is None or d.specificity > best.specificity):
            best = d
    return best


def build_index(run_dir: Path) -> Dict[str, Any]:
    """扫描 run_dir，对全部声明，返回索引（不写盘）。"""
    run_dir = Path(run_dir)
    decls = declarations()
    files: List[Dict[str, Any]] = []
    for dirpath, _dirs, names in os.walk(run_dir):          # 不跟符号链接
        for fn in names:
            p = Path(dirpath) / fn
            rel = p.relative_to(run_dir).as_posix()
            if rel == INDEX_NAME or rel.endswith(".tmp") and rel[:-4] == INDEX_NAME:
                continue
            try:
                size = p.lstat().st_size
            except OSError:
                continue                                    # 扫描时被删了：当它不存在
            rnd, inner = split_round(rel)
            d = classify(inner, decls)
            files.append({
                "path": rel,
                "size": size,
                "kind": kind_of(rel),
                "role": d.role if d else OTHER,
                "producer": d.producer if d else None,
                "round": rnd,
            })
    files.sort(key=lambda f: f["path"])
    by_role: Dict[str, int] = {}
    for f in files:
        by_role[f["role"]] = by_role.get(f["role"], 0) + 1
    return {
        "version": VERSION,
        "generated_at": int(time.time()),
        "counts": {"files": len(files), "by_role": by_role, "unclassified": by_role.get(OTHER, 0)},
        "files": files,
    }


def write_index(run_dir: Path) -> Dict[str, Any]:
    """生成并原子写入 run_dir/artifacts.json，返回索引。"""
    run_dir = Path(run_dir)
    idx = build_index(run_dir)
    tmp = run_dir / (INDEX_NAME + ".tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, run_dir / INDEX_NAME)
    return idx


def summary_line(idx: Mapping[str, Any], limit: int = 5) -> str:
    """一行说明：多少个文件、多少个没有声明者（点名前几个）。"""
    c = idx["counts"]
    line = f"{INDEX_NAME}: {c['files']} 个文件 " + "、".join(f"{r} {n}" for r, n in sorted(c["by_role"].items()))
    if c["unclassified"]:
        names = [f["path"] for f in idx["files"] if f["role"] == OTHER]
        more = f" 等{len(names)}个" if len(names) > limit else ""
        line += (f"；{c['unclassified']} 个没有声明者（role=other）: "
                 f"{', '.join(names[:limit])}{more}（写这些文件的插件需要声明 outputs，见 docs/spec/artifacts.md）")
    return line


def main() -> int:
    """打印当前注册的全部声明。"""
    rows = sorted(declarations(), key=lambda d: (d.producer != "framework", d.producer, -d.specificity, d.pattern))
    width = max(len(d.pattern) for d in rows)
    print(f"{'模式':<{width}}  {'角色':<9} 产出者")
    for d in rows:
        print(f"{d.pattern:<{width}}  {d.role:<9} {d.producer}")
    print(f"\n{len(rows)} 条声明。角色: " + "；".join(f"{r}={ROLE_HELP[r]}" for r in (*ROLES, OTHER)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
