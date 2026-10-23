"""Qt 平台插件预检 + 成功结果缓存。

背景：xcb 缺系统库（最常见是 `libxcb-cursor0`）时，**创建 QApplication 会直接 abort**，
Python 层捕获不到，用户只看到“进程没了”。所以启动前用子进程摸一次：失败能拿到 stderr，
给出可读的修复提示。

代价：这次探测要重新 import PySide6 + 创建 QApplication，实测约 385ms——每次启动都付。
本模块把**成功**结果按环境签名缓存起来：同一台机器、同一个 Python/PySide6/显示环境，
后续启动直接跳过；系统环境变了或 `--force-preflight` 才重新探测。失败不缓存。

缓存位置：`$XDG_CACHE_HOME/expf/qt_preflight.json`（或 `~/.cache/expf/...`）；
`EXPF_QT_PREFLIGHT_CACHE` 可指定文件（测试/多套环境），`EXPF_QT_PREFLIGHT_TTL_S` 可改有效期。
缓存读写任何异常都当作“没有缓存”，绝不影响启动。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_TTL_S = 7 * 24 * 3600.0
_CACHE_VERSION = 1


def cache_path() -> Path:
    override = os.environ.get("EXPF_QT_PREFLIGHT_CACHE")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "expf" / "qt_preflight.json"


def ttl_s() -> float:
    raw = os.environ.get("EXPF_QT_PREFLIGHT_TTL_S")
    if raw is None or not str(raw).strip():
        return DEFAULT_TTL_S
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TTL_S


def signature(platform: str) -> Dict[str, Any]:
    """缓存失效签名：任一维度变化都要重新探测。

    除了 Python/PySide6/显示环境，还带上 Qt platforms 插件目录的 mtime——
    换 Qt 版本或重装插件时缓存自动作废。系统库被单独卸载无法自动感知，
    靠 TTL（默认 7 天）兜底，`--force-preflight` 可随时强制重检。
    """
    try:
        import PySide6
        version = str(getattr(PySide6, "__version__", ""))
        plugin_root = Path(os.path.abspath(PySide6.__file__)).parent / "Qt" / "plugins" / "platforms"
        plugin_stamp = int(plugin_root.stat().st_mtime)
    except Exception:                                  # 没装 Qt / 路径异常：仍允许探测并缓存
        version, plugin_stamp = "", 0
    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "pyside6": version,
        "platform": platform or os.environ.get("QT_QPA_PLATFORM", "") or "auto",
        "display": os.environ.get("DISPLAY", ""),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY", ""),
        "session_type": os.environ.get("XDG_SESSION_TYPE", ""),
        "platform_plugin_mtime": plugin_stamp,
    }


def is_cached(platform: str, *, now: Optional[float] = None) -> bool:
    """成功缓存是否仍然有效。任何读取/格式问题都返回 False（当作没缓存）。"""
    ttl = ttl_s()
    if ttl <= 0:
        return False
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
        if data.get("version") != _CACHE_VERSION:
            return False
        if data.get("signature") != signature(platform):
            return False
        age = (time.time() if now is None else now) - float(data["checked_at"])
        return 0 <= age <= ttl
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def remember_success(platform: str) -> None:
    """原子写成功标记；写不了就算了（下次再探测，不能因此影响启动）。"""
    path = cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": _CACHE_VERSION, "signature": signature(platform),
                           "checked_at": time.time()}, f, ensure_ascii=False)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass


def preflight(platform: str, *, force: bool = False) -> None:
    """确认 Qt 能在当前环境启动。成功返回（并缓存）；失败打印修复提示后 SystemExit(2)。"""
    if not force and is_cached(platform):
        return
    env = dict(os.environ)
    if platform:
        env["QT_QPA_PLATFORM"] = platform
    probe = subprocess.run(
        [sys.executable, "-c",
         "from PySide6.QtWidgets import QApplication; "
         "a = QApplication([]); print(a.platformName())"],
        capture_output=True, text=True, timeout=30, env=env)
    if probe.returncode != 0:
        tail = [ln for ln in (probe.stderr or probe.stdout or "")
                .strip().splitlines() if ln.strip()][-3:]
        print("Qt 平台插件初始化失败（预检）：", file=sys.stderr)
        print("\n".join(tail), file=sys.stderr)
        print("常见修复：\n"
              "  sudo apt install libxcb-cursor0     # xcb 提示缺 cursor 库\n"
              "  expf ui --platform offscreen        # 无显示环境\n"
              "  或用 --platform wayland|offscreen 指定平台\n"
              "  环境修好后如果仍报错，用 expf ui --force-preflight 强制重检",
              file=sys.stderr)
        raise SystemExit(2)
    remember_success(platform)
