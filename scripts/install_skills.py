#!/usr/bin/env python3
"""把仓库 skills/ 下的 skill 装给本机的 AI 工具（符号链接，不复制）。

约定与已有的 skill 一致：`~/.agents/skills/<名>` 是统一源，指向仓库里的目录；
kiro / claude / codex 各自的 skills 目录里放 `../../.agents/skills/<名>` 的相对链接。

    python3 scripts/install_skills.py --dry-run     # 只打印会做什么
    python3 scripts/install_skills.py               # 安装
    python3 scripts/install_skills.py --uninstall   # 只移除指向本仓库的链接

只创建/移除符号链接：目标位置已有别的东西（真实目录、指向别处的链接）一律不动，只报告。
某个工具的 skills 目录不存在（多半是没装这个工具）就跳过，不替你创建。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

REPO = Path(__file__).resolve().parents[1]
SOURCE = ".agents/skills"
TOOLS = (".kiro/skills", ".claude/skills", ".codex/skills")


def skill_dirs(repo: Path = REPO) -> List[Path]:
    root = repo / "skills"
    return sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file()) if root.is_dir() else []


def _same(link: Path, target: Path) -> bool:
    try:
        return link.is_symlink() and link.resolve() == target.resolve()
    except OSError:
        return False


def _plan_link(link: Path, want: Path) -> str:
    """返回 ok(已就绪) / create / conflict:<原因>。want 是链接应当解析到的真实路径。"""
    if link.is_symlink():
        return "ok" if _same(link, want) else f"conflict:已是指向 {os.readlink(link)} 的链接"
    if link.exists():
        return "conflict:那里已有真实文件或目录"
    return "create"


def install(home: Path, repo: Path = REPO, dry_run: bool = False, out=sys.stdout) -> int:
    skills = skill_dirs(repo)
    if not skills:
        print(f"{repo}/skills 下没有 skill", file=out)
        return 1
    if str(repo.resolve()).startswith(tempfile.gettempdir() + os.sep) and not dry_run:
        print(f"拒绝安装：仓库在 {repo}（临时目录）。链接会在临时目录被清理或重启后悬空，AI 工具就加载不到了。\n"
              f"请在长期存放的仓库副本里运行这个脚本。", file=out)
        return 1
    problems = 0
    unified = home / SOURCE
    if not unified.is_dir():
        if dry_run:
            print(f"[将创建目录] {unified}", file=out)
        else:
            unified.mkdir(parents=True, exist_ok=True)
    for sk in skills:
        link = unified / sk.name
        state = _plan_link(link, sk)
        if state == "create":
            print(f"{'[将链接]' if dry_run else '[链接]'} {link} -> {sk}", file=out)
            if not dry_run:
                link.symlink_to(sk)
        elif state == "ok":
            print(f"[已就绪] {link}", file=out)
        else:
            problems += 1
            print(f"[跳过] {link}：{state[9:]}", file=out)
        for tool in TOOLS:
            tdir = home / tool
            if not tdir.is_dir():
                continue
            tlink = tdir / sk.name
            rel = os.path.relpath(unified / sk.name, tdir)
            tstate = _plan_link(tlink, sk)
            if tstate == "create":
                print(f"{'[将链接]' if dry_run else '[链接]'} {tlink} -> {rel}", file=out)
                if not dry_run:
                    tlink.symlink_to(rel)
            elif tstate == "ok":
                print(f"[已就绪] {tlink}", file=out)
            else:
                problems += 1
                print(f"[跳过] {tlink}：{tstate[9:]}", file=out)
    return 2 if problems else 0


def uninstall(home: Path, repo: Path = REPO, dry_run: bool = False, out=sys.stdout) -> int:
    """只移除“解析后指向本仓库 skills/<名>”的链接；别的一律不动。"""
    removed = 0
    for sk in skill_dirs(repo):
        for base in (SOURCE, *TOOLS):
            link = home / base / sk.name
            if link.is_symlink() and _same(link, sk):
                print(f"{'[将移除]' if dry_run else '[移除]'} {link}", file=out)
                if not dry_run:
                    link.unlink()
                removed += 1
    if not removed:
        print("没有指向本仓库的链接可移除", file=out)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="把本仓库的 skill 以符号链接装给 kiro / claude / codex")
    ap.add_argument("--dry-run", action="store_true", help="只打印会做什么，不改任何东西")
    ap.add_argument("--uninstall", action="store_true", help="移除指向本仓库的链接（不碰别的）")
    ap.add_argument("--home", default=str(Path.home()), help="家目录（默认当前用户；测试用）")
    a = ap.parse_args(argv)
    home = Path(a.home)
    return (uninstall if a.uninstall else install)(home, REPO, a.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
