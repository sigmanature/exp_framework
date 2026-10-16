"""打包后端：把一个脚本/二进制作为实验“工作负载”（backends/<名>/backend.json）。

契约（框架隐式约定）：
  - prepare：默认什么都不做；清单可选 `prepare` 脚本（与 entry 同目标端、同工作目录约定），
    非 0 退出码 → 在采样启动前中止实验。
  - run：启动 entry 并**等它自己跑完**；stop_event 置位（Ctrl-C/cancel/看门狗）→ 发 SIGINT，
    超时升级 TERM → KILL。**非 0 退出码 = 实验失败**（用户主动停止除外），退出码、日志文件
    列表写进 manifest。工作目录整个收回 round_dir/<后端名>/。
  - cleanup：清单可选 `cleanup` 脚本；其失败记为清理错误（收尾阶段，不中断其他清理）。
  - 没有 progress()，所以没有停滞看门狗（未知脚本的进度无从判断），也没有总时长上限；只有存活心跳。
    这是**已接受的风险**（用户决定）：脚本死锁/死循环会一直占着设备直到 expf cancel。
用户 config：`"backend": {"name": "<包名>", "config": {参数}}`，参数按清单 params 校验并映射成命令行。
"""
from __future__ import annotations

import sys
import time
from typing import Any, Dict, List, Type

from exp_framework.experiment import manifest as mf
from exp_framework.experiment.experiment import REGISTRY, Experiment, register
from exp_framework.utils import exec_proc

POLL_S = 0.5
HOOK_TIMEOUT_S = 600.0
# 脚本输出实时回显进 runner.log（前台 `expf run` 靠它看到进度）。host 读本地文件很便宜；
# 设备端每次要 adb 一趟、在设备上从头数行，降低频率。
RELAY_S_HOST = 0.5
RELAY_S_DEVICE = 2.0
NO_OUTPUT_HINT_S = 600.0   # 脚本这么久没有新输出就提示一行（只提示，不杀；挂死与否由人判断）
RELAY_MAX_LINES = 500      # 单次回显上限；超出只显示最后这么多行并明说省略了多少（完整输出在 stdout.log）

DISCOVERY_ERRORS: Dict[str, str] = {}
MANIFESTS: Dict[str, mf.Manifest] = {}


def make_packaged_backend(m: mf.Manifest) -> Type[Experiment]:
    class PackagedBackend(Experiment):
        manifest = m

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.handle = None

        def argv(self) -> List[str]:
            return exec_proc.build_argv(
                {k: v for k, v in self.backend_config.items() if k != "enabled"}, m.params)

        def _run_hook(self, hook: str, script) -> int:
            name = f"{m.name}_{hook}"
            h = exec_proc.start(m.runs_on, self.serial, name, script, [])
            deadline = time.monotonic() + HOOK_TIMEOUT_S
            while exec_proc.is_alive(h):
                if self.stop_event.is_set() or time.monotonic() > deadline:
                    exec_proc.stop(h, "INT")
                    break
                time.sleep(POLL_S)
            code = exec_proc.read_exit_code(h)
            files = exec_proc.collect(h, self.work_dir)
            print(f"[{self.serial}] {m.name}.{hook}: exit_code={code} 产物 {len(files)} 个文件 "
                  f"→ {self.work_dir / name}", file=sys.stderr)
            return -1 if code is None else code

        def prepare(self) -> Dict[str, Any]:
            if m.prepare is not None:
                code = self._run_hook("prepare", m.prepare)
                if code != 0:
                    raise RuntimeError(f"后端 {m.name} 的 prepare 脚本退出码 {code}")
            return {}

        def _relay(self, lines: List[str]) -> None:
            """把脚本新输出的行回显到 stderr（= runner.log = 前台）。带 `[serial] 包名|` 前缀，和框架自己的日志区分。"""
            if not lines:
                return
            omitted = max(0, len(lines) - RELAY_MAX_LINES)
            if omitted:
                lines = lines[-RELAY_MAX_LINES:]
                print(f"[{self.serial}] {m.name}| …… 省略前 {omitted} 行（完整输出见 {self.work_dir / m.name / 'stdout.log'}）",
                      file=sys.stderr, flush=True)
            for ln in lines:
                print(f"[{self.serial}] {m.name}| {ln}", file=sys.stderr, flush=True)

        def run(self) -> Dict[str, Any]:
            argv = self.argv()
            print(f"[{self.serial}] {m.name}: 运行 {m.runs_on}:{m.entry.name} {' '.join(argv)}"
                  f"（无超时上限、无进展看门狗：脚本挂死会一直占着设备，需 expf cancel）",
                  file=sys.stderr)
            self.handle = exec_proc.start(m.runs_on, self.serial, m.name, m.entry, argv)
            t0 = time.monotonic()
            stopped = False
            tail = exec_proc.LogTail(self.handle)
            relay_s = RELAY_S_HOST if m.runs_on == "host" else RELAY_S_DEVICE
            next_relay = 0.0
            last_output = time.monotonic()             # 最近一次看到新输出（或启动）的时刻
            hinted_at = last_output
            while exec_proc.is_alive(self.handle):
                if self.stop_event.is_set():
                    stopped = True
                    exec_proc.stop(self.handle, "INT")
                    break
                now = time.monotonic()
                if now >= next_relay:
                    new = tail.read()
                    self._relay(new)
                    if new:
                        last_output = hinted_at = time.monotonic()
                    next_relay = time.monotonic() + relay_s
                if now - max(last_output, hinted_at) >= NO_OUTPUT_HINT_S:
                    hinted_at = now
                    print(f"[{self.serial}] {m.name}: 已 {(now - last_output) / 60:.0f} 分钟没有新输出"
                          f"（进程仍在运行；不会自动终止，确认挂死请 expf cancel）", file=sys.stderr, flush=True)
                time.sleep(POLL_S)
            self._relay(tail.read(final=True))        # 进程已退出：把最后的输出（含不完整的末行）也给出
            code = exec_proc.read_exit_code(self.handle)
            files = exec_proc.collect(self.handle, self.work_dir)
            result = {"backend_exit_code": code, "backend_files": files,
                      "backend_runs_on": m.runs_on,
                      "backend_wall_s": round(time.monotonic() - t0, 3),
                      "workload_started": True}
            print(f"[{self.serial}] {m.name}: 结束 exit_code={code} stopped={stopped} "
                  f"产物 {len(files)} 个文件 → {self.work_dir / m.name}", file=sys.stderr)
            if stopped:
                return result
            if code != 0:
                raise RuntimeError(
                    f"后端 {m.name} 退出码 {code}（非 0 = 实验失败）；日志 "
                    f"{self.work_dir / m.name / 'stdout.log'}")
            return result

        def stop_device(self) -> None:
            if self.handle is not None:
                exec_proc.stop(self.handle, "INT")

        def force_kill_device(self, grace_s: float = 5.0) -> None:
            exec_proc.cleanup(m.runs_on, self.serial, m.name)

        def device_residuals(self, serial: str) -> List[str]:
            return exec_proc.residuals(m.runs_on, serial, m.name)

        def cleanup(self) -> None:
            if m.cleanup is not None:
                code = self._run_hook("cleanup", m.cleanup)
                if code != 0:
                    raise RuntimeError(f"后端 {m.name} 的 cleanup 脚本退出码 {code}")

    PackagedBackend.__name__ = f"PackagedBackend_{m.name}"
    PackagedBackend.__doc__ = m.description
    return PackagedBackend


def load_packages() -> None:
    found, errors = mf.discover("backend")
    DISCOVERY_ERRORS.clear()
    DISCOVERY_ERRORS.update(errors)
    MANIFESTS.clear()
    for name, m in found.items():
        if name in REGISTRY and getattr(REGISTRY[name], "manifest", None) is None:
            DISCOVERY_ERRORS[str(m.dir)] = (f"与已注册的同名后端 {name!r}（内置或 Python 插件）重名，包未注册"
                                            f"（不静默覆盖）")
            continue
        MANIFESTS[name] = m
        register(name)(make_packaged_backend(m))
