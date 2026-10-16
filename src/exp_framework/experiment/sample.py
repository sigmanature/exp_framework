"""采样前端：sample_start / sample_end（框架循环，不含任何采样器内部细节）。

采样器的契约与注册表见 experiment/sampler.py，内置采样器见 experiment/samplers/。
这里只做三件事：
  - sample_start：按注册顺序启动 applies() 为真的采样器；启动失败（required 采样器）
    时先倒序停掉已启动的，再把异常抛出（实验在采样启动阶段中止）
  - sample_end：按启动顺序的逆序 stop，再按启动顺序 finalize（慢的主机端后处理放最后）；
    每一步用 safe_call 隔离，错误记进 sess.errors，本函数不抛
  - sample_cleanup_remote / sample_device_residuals：遍历注册表的类方法，
    设备端残留的清理与检查（信号路径、收尾路径共用）

设备准备（唤醒/锁频/冷却）不在这里 —— 属于 Experiment.prepare() / Platform。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from exp_framework.experiment import samplers  # noqa: F401  (注册内置采样器的 import 副作用)
from exp_framework.experiment.sampler import (Sampler, SampleSession,
                                              ordered_samplers)
from exp_framework.utils.errors import safe_call


def _report(sess: SampleSession, since: int) -> None:
    """把 sess.errors[since:] 打到 stderr（同时它们已作为数据留在 sess.errors）。"""
    for msg in sess.errors[since:]:
        print(f"[{sess.serial}] sample: {msg}", file=sys.stderr)


def _start_soft(sampler: Sampler, sess: SampleSession) -> bool:
    """required=False 的采样器：启动失败只记录、不中止。返回是否启动成功。"""
    before = len(sess.errors)
    safe_call(f"{sampler.name}.start", sampler.start, errors=sess.errors)
    _report(sess, before)
    return len(sess.errors) == before


def _stop_all(sess: SampleSession) -> None:
    """倒序 stop 已启动的采样器，逐个隔离。"""
    # 先停采样线程：local_stop 置位后自然退出。注意不能 set combined_stop
    # （它包含 stop_event）——正常收尾置位 stop_event 会让 manifest
    # status=stopped、退出码 130，污染"用户停止"语义。
    sess.local_stop.set()
    for sampler in reversed(sess.samplers):
        safe_call(f"{sampler.name}.stop", sampler.stop, errors=sess.errors)


def sample_start(serial: str, out_dir: Path, sample_cfg: Dict[str, Any],
                 global_cfg: Dict[str, Any], stop_event: threading.Event,
                 resolved_pkgs: Optional[List[str]] = None) -> SampleSession:
    """启动全部采样设施。必须在后端 prepare() 之后调用。

    sample_cfg：合并后的完整 sample_config。global_cfg：config["config"]。
    resolved_pkgs：后端 prepare 解析出的包名（logcat/crash 检测用），可空。
    """
    sess = SampleSession(serial, out_dir, sample_cfg, global_cfg, stop_event,
                         resolved_pkgs)
    try:
        for cls in ordered_samplers():
            sampler = cls(sess)
            if not sampler.applies():
                continue
            if sampler.required:
                sampler.start()
            elif not _start_soft(sampler, sess):
                continue
            sess.samplers.append(sampler)
    except BaseException:
        # 中途失败：已启动的先收尾（落盘/停进程/停线程），再让异常继续上抛
        before = len(sess.errors)
        _stop_all(sess)
        _report(sess, before)
        raise
    print(f"[{serial}] 启用的采样器({len(sess.samplers)}): "
          f"{', '.join(s.name for s in sess.samplers) or '无'}", file=sys.stderr)
    return sess


def sample_end(sess: SampleSession) -> None:
    """停止全部采样设施并推导产物。必须在 backend.run() 之后（含异常路径）。不抛。"""
    before = len(sess.errors)
    _stop_all(sess)
    # 主机端后处理在所有 stop 之后：它们耗时长，不能拉长任何采样器的采集窗口
    for sampler in sess.samplers:
        safe_call(f"{sampler.name}.finalize", sampler.finalize,
                  errors=sess.errors)
    _report(sess, before)


def sample_cleanup_remote(serial: str) -> None:
    """停掉采样层设备端残留。与各采样器启动的设施一一对应；任何实验终态
    （含信号清理）调用。逐个采样器隔离。"""
    errors: List[str] = []
    for cls in ordered_samplers():
        safe_call(f"{cls.name}.cleanup_remote", cls.cleanup_remote, serial,
                  errors=errors)
    for msg in errors:
        print(f"[{serial}] sample cleanup: {msg}", file=sys.stderr)


def sample_device_residuals(serial: str) -> List[str]:
    """采样层设备端残留检查：runner 只调用不展开（与后端设备残留合并）。"""
    problems: List[str] = []
    for cls in ordered_samplers():
        problems.extend(safe_call(f"{cls.name} residual check", cls.residuals,
                                  serial, errors=problems) or [])
    return problems
