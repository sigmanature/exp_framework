"""sysctl / sysfs / procfs 节点 utils：设置 + 回读自检（仿 trace_utils 风格）。

供 memstress 后端 verify 使用：节点路径由配置（PARAMS.md 值列 `期望值@路径`）传入，
本模块只提供"写节点 / 读节点 / 设置后回读自检 / 只读自检"四个原子操作。
"""
from __future__ import annotations


from exp_framework import transport


def resolve_path(serial: str, path: str) -> str:
    """展开路径里的通配符（如 /sys/fs/f2fs/dm-*/max_folio_order_cap）。

    设备侧 shell 展开，取第一个存在的匹配；无通配符或无匹配时原样返回。
    dm-XX 这类块设备运行时编号会随刷机/重建变化，配置里写 dm-* 即可跨设备稳定。
    """
    if "*" not in path and "?" not in path:
        return path
    out = transport.shell_root(
        serial,
        f'for f in {path}; do [ -e "$f" ] && {{ echo "$f"; break; }}; done',
        timeout_s=10, tty=True, check=False)
    first = (out or "").replace("\r", "").strip().splitlines()
    return first[0].strip() if first and first[0].strip() else path


def read_node(serial: str, path: str) -> str:
    """读节点当前值：cat <path>，去 \r 与首尾空白。"""
    out = transport.shell_root(
        serial, f"cat {path}", timeout_s=15, tty=True, check=False)
    return (out or "").replace("\r", "").strip()


def set_node(serial: str, path: str, value) -> None:
    """写节点：echo <value> > <path>。"""
    transport.shell_root(
        serial, f"echo {value} > {path}", timeout_s=15, tty=True, check=False)


