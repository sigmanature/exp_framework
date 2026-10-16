"""收尾序列的错误隔离。

契约:后端/采样器/平台的 stop、cleanup、teardown、residuals 等收尾钩子"可以
直接抛",由框架在调用点用 safe_call 隔离——一步失败不影响后面各步,错误作为
数据记下来(进 manifest / 锁的 cleanup_failed 原因),而不是只 print 到
stderr 就丢了。钩子作者不需要自己写 try/except。

这是全框架收尾序列里唯一的宽泛 catch(只捕获 Exception;KeyboardInterrupt/
SystemExit 照常向上传播,由 runner 最外层的 _close_session 统一兜底放锁)。
"""
from __future__ import annotations

from typing import Any, Callable, List, Optional


def safe_call(label: str, fn: Callable[..., Any], *args: Any,
              errors: List[str], default: Optional[Any] = None,
              **kwargs: Any) -> Any:
    """调用 fn(*args, **kwargs);出错则把 "label: 异常类型: 信息" 追加进
    errors 并返回 default。永不因 fn 抛 Exception 而抛。"""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — 隔离点,见模块文档
        errors.append(f"{label}: {type(exc).__name__}: {exc}")
        return default
