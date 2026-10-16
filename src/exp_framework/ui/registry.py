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
    """入队前校验：None 放行，否则返回错误文案（纯函数，可单测）。

    委托 experiment.validation.validate_config（CLI 入队与 runner 认领前
    共用同一份），UI 只负责把 ConfigError 转成文案。
    """
    from exp_framework.experiment.validation import (ConfigError,
                                                     validate_config)
    try:
        validate_config(cfg)
    except ConfigError as exc:
        return str(exc)
    return None
