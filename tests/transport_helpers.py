"""测试辅助：给用到“设备侧暂存目录”的代码绑定一个真实的 adb 传输（不会执行任何 adb 命令，只提供 scratch_dir 等属性）。

通用引擎（exec_proc / cycle_sample / trace_utils）按设备标识向传输要暂存目录；测试里设备标识是假的，
需要先绑定。conftest 会在每个测试前后清掉绑定，所以谁用谁在 setUp 里绑。
"""
from __future__ import annotations

from exp_framework import transport


def bind_adb(*serials: str) -> None:
    for s in serials:
        transport.bind(s, transport.create_transport("adb"))
