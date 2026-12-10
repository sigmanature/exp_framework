"""XDG 用户目录解析：配置集群的唯一真源。

对用户可见的契约（同时用于 CLI、UI、文档）：

    配置根      $XDG_CONFIG_HOME/<tool>        （默认 ~/.config/<tool>）
    配置集合    $XDG_CONFIG_HOME/<tool>/configs/
    插件目录    $XDG_CONFIG_HOME/<tool>/{platforms,backends,samplers,transports}/
    整体换根    <TOOL>_CONFIG_HOME=<目录>
    追加根      <TOOL>_CONFIG_DIRS=<目录1>:<目录2>（pathsep，左→右，先于默认根）

`XDG_CONFIG_HOME` 是相对路径时按 XDG 规范视为无效，回落 `~/.config`。
仓库里不保存个人配置：`expf run NAME` 只在配置集合里按名字找；显式路径
（绝对路径，或以 `.` / `~` 开头）照旧直接读，不查集群。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List

TOOL = "expf"


class ConfigNotFound(FileNotFoundError):
    """按名字找不到配置；`tried` 是实际找过的完整路径，供 CLI 原样打印。"""

    def __init__(self, arg: str, tried: List[Path]):
        self.arg = arg
        self.tried = list(dict.fromkeys(tried))
        lines = "\n".join(f"    {p}" for p in self.tried)
        msg = f"找不到配置 {arg!r}"
        if lines:
            msg += "\n  找过这些位置:\n" + lines
        msg += ("\n  用 `expf configs path` 看配置集群目录；"
                "显式路径（绝对路径或以 ./ ~/ 开头）可以直接给。")
        super().__init__(msg)


def _abs(value: str) -> Path | None:
    """展开 ~ 后只接受绝对路径；空值/相对路径返回 None（后者按 XDG 规范视为无效）。"""
    if not value:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else None


def config_home(tool: str = TOOL) -> Path:
    """工具配置根：<TOOL>_CONFIG_HOME > $XDG_CONFIG_HOME/<tool> > ~/.config/<tool>。"""
    override = _abs(os.environ.get(f"{tool.upper()}_CONFIG_HOME", ""))
    if override is not None:
        return override
    base = _abs(os.environ.get("XDG_CONFIG_HOME", "")) or (Path.home() / ".config")
    return base / tool


def configs_dir(tool: str = TOOL) -> Path:
    """默认配置集合目录（唯一默认写入位置）。"""
    return config_home(tool) / "configs"


def configs_dirs(tool: str = TOOL) -> List[Path]:
    """配置查找根：<TOOL>_CONFIG_DIRS 从左到右，最后是默认配置集合。"""
    out: List[Path] = []
    for extra in os.environ.get(f"{tool.upper()}_CONFIG_DIRS", "").split(os.pathsep):
        path = _abs(extra)
        if path is not None:
            out.append(path)
    out.append(configs_dir(tool))
    return out


def resolve_config(arg: str, tool: str = TOOL) -> Path:
    """把命令行的配置参数解析成真实文件；找不到抛 ConfigNotFound。

    - 已存在的文件/目录：原样返回（相对当前目录）；
    - 绝对路径或以 `.` / `~` 开头：只当路径，不去集群里猜；
    - 其它：在 configs_dirs() 里依次试 `NAME` 和 `NAME.json`（含子目录写法）。
    """
    raw = Path(arg).expanduser()
    if raw.is_file():
        return raw
    explicit = raw.is_absolute() or arg.startswith((".", "~"))
    tried: List[Path] = []
    if not explicit:
        names = [arg] if arg.endswith(".json") else [arg, arg + ".json"]
        for root in configs_dirs(tool):
            for name in names:
                cand = root / name
                tried.append(cand)
                if cand.is_file():
                    return cand
    raise ConfigNotFound(arg, tried or [raw])
