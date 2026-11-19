"""打包采样器（entry 型）：运行一个程序作为采样器。

契约（框架隐式约定，作者无需在清单里声明）：
  - start：把入口放到目标端（device 经 adb push）并后台启动；用户 config 里的参数按
    清单 params 的 flag 映射成命令行（key v → --key v；bool 真 → 仅 flag；列表逗号拼接）；
    环境变量 EXPF_OUT（专用工作目录）与 EXPF_SERIAL；启动后短暂等待，**立即退出就中止
    并带上日志尾部**，不让一个启动即死的采样器悄悄“启用”整场实验。
  - stop：先发 SIGINT（perf/simpleperf/perfetto/bpftrace 的通用惯例），超时升级 TERM → KILL；
    随后把**整个工作目录**收回 round_dir/<名字>/（含 stdout.log、pid、exit_code），
    工具往里写什么都会留下，所以清单里不需要 pull 列表。
  - 中断清理只杀进程、不删工作目录（先 INT 收尾落盘再收，与 sample_end 不竞争）。
启动失败默认只告警不中止（required=False，错误进 manifest），因为多数外部观测工具
缺失不应让实验作废；需要“必须成功”的观测请用内置采样器。
"""
from __future__ import annotations

import sys
import time
from typing import Any, Dict, List, Type

from exp_framework.experiment import manifest as mf
from exp_framework.experiment.sampler import Sampler
from exp_framework.utils import exec_proc

STARTUP_CHECK_S = 1.0      # 启动后等多久检查是否立即退出


def _tail(path_text: str, n: int = 8) -> str:
    return " | ".join(path_text.strip().splitlines()[-n:])


def make_exec_sampler(m: mf.Manifest) -> Type[Sampler]:
    class PackagedExec(Sampler):
        name = config_key = m.name
        required = False
        order = 35          # 外部工具：先于所有基线快照（与 tasktime/trace/simpleperf 同类）
        manifest = m
        requires_root = m.requires_root
        requires_os = m.requires_os
        light = m.light
        outputs = {f"{m.name}/*": "sample"}                     # exec_proc.collect 把产物收进 <运行目录>/<包名>/

        def __init__(self, sess):
            super().__init__(sess)
            self.handle = None

        @classmethod
        def param_defaults(cls) -> Dict[str, Any]:
            return mf.param_defaults(m)

        @classmethod
        def param_names(cls) -> frozenset:
            return frozenset(m.params or {})

        def argv(self) -> List[str]:
            values = {k: v for k, v in self.cfg.items() if k != "enabled"}
            return exec_proc.build_argv(values, m.params)

        def start(self) -> None:
            serial = self.sess.serial
            argv = self.argv()
            print(f"[{serial}] {m.name}: 启动 {m.runs_on}:{m.entry.name} {' '.join(argv)}",
                  file=sys.stderr)
            self.handle = exec_proc.start(m.runs_on, serial, m.name, m.entry, argv,
                                       assets=m.assets)
            time.sleep(STARTUP_CHECK_S)
            if not exec_proc.is_alive(self.handle):
                code = exec_proc.read_exit_code(self.handle)
                log = exec_proc.collect(self.handle, self.sess.out_dir)
                raise RuntimeError(
                    f"{m.name} 启动后立即退出 (exit_code={code})，工作目录已收回 "
                    f"{self.sess.out_dir / m.name}（{', '.join(log) or '空'}）")

        def stop(self) -> None:
            if self.handle is None:
                return
            res = exec_proc.stop(self.handle, "INT")
            files = exec_proc.collect(self.handle, self.sess.out_dir)
            print(f"[{self.sess.serial}] {m.name}: 已停止 signal={res['signal']} "
                  f"exited={res['exited']} exit_code={res['exit_code']}; "
                  f"产物 {len(files)} 个文件 → {self.sess.out_dir / m.name}", file=sys.stderr)
            if not res["exited"]:
                raise RuntimeError(f"{m.name} 在 INT/TERM/KILL 之后仍未退出")

        @classmethod
        def cleanup_remote(cls, serial: str) -> None:
            exec_proc.cleanup(m.runs_on, serial, m.name)

        @classmethod
        def residuals(cls, serial: str) -> List[str]:
            return exec_proc.residuals(m.runs_on, serial, m.name)

    PackagedExec.__name__ = f"PackagedExec_{m.name}"
    PackagedExec.__doc__ = m.description
    return PackagedExec
