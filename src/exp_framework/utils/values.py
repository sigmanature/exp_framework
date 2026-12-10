"""写进内核节点的值：配置里写数字、布尔、字符串都行，统一转成文本；回读时 1/0 与 Y/N 视为同一个值。

sysctl_nodes 和 vendor_hooks 共用这一份转换，写法和比较方式一致。
"""
from __future__ import annotations

from typing import Any

_TRUE = ("1", "y", "yes", "true", "on")
_FALSE = ("0", "n", "no", "false", "off")


def as_text(value: Any) -> str:
    """配置值 → 写给内核的文本；布尔写成 1/0。"""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value).strip()


def same_value(actual: str, expected: str) -> bool:
    """回读值与期望值是否一致：先比文本，再把 1/0/true/false 与内核布尔参数的 Y/N 互认。"""
    if actual == expected:
        return True
    a, e = actual.strip().lower(), expected.strip().lower()
    return (a in _TRUE and e in _TRUE) or (a in _FALSE and e in _FALSE)
