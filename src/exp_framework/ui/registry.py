"""后端 / 平台注册表查询 + 入队前两轴校验（UI 各面板共用，无 Qt 依赖）。"""
from __future__ import annotations

from typing import Any, Dict, Optional

_REG_CACHE: Optional[Dict[str, Any]] = None
_PLATFORM_REG_CACHE: Optional[Dict[str, Any]] = None


def backend_registry() -> Dict[str, Any]:
    """已注册后端表（import 副作用注册；失败返回空表并在 UI 标注）。"""
    global _REG_CACHE
    if _REG_CACHE is None:
        try:
            import exp_framework.backend  # noqa: F401 (注册副作用)
            from exp_framework.experiment.experiment import REGISTRY
            _REG_CACHE = dict(REGISTRY)
        except Exception:
            _REG_CACHE = {}
    return _REG_CACHE


def platform_registry() -> Dict[str, Any]:
    """已注册平台表（import 副作用注册；失败返回空表并在 UI 标注）。"""
    global _PLATFORM_REG_CACHE
    if _PLATFORM_REG_CACHE is None:
        try:
            import exp_framework.platform  # noqa: F401 (注册副作用)
            from exp_framework.experiment.platform import PLATFORM_REGISTRY
            _PLATFORM_REG_CACHE = dict(PLATFORM_REGISTRY)
        except Exception:
            _PLATFORM_REG_CACHE = {}
    return _PLATFORM_REG_CACHE


def validate_case_platform(cfg: Dict[str, Any]) -> Optional[str]:
    """入队前两轴注册表校验：None 放行，否则返回错误文案（纯函数，可单测）。

    - case 轴：config.backend.name 必须存在且已注册。
    - platform 轴：仅当配置显式带 config.platform 块时校验其 name；
      老 backend-only 模板无 platform 块时放行（runner 的 shim 补 pixel）。
    """
    conf = cfg.get("config") or {}
    name = (conf.get("backend") or {}).get("name")
    reg = backend_registry()
    if not name:
        return "最终配置缺少 config.backend.name（检查 backend 是否被勾选）"
    if name not in reg:
        return f"后端 {name!r} 未注册。已注册: {sorted(reg) or '(注册失败)'}"
    platform = conf.get("platform")
    if platform is not None:
        pname = (platform or {}).get("name")
        preg = platform_registry()
        if not pname:
            return "最终配置缺少 config.platform.name（检查 platform 块）"
        if pname not in preg:
            return (f"平台 {pname!r} 未注册。已注册: "
                    f"{sorted(preg) or '(注册失败)'}")
    return None
