"""打包后端：把一个脚本/二进制作为实验“工作负载”（backends/<名>/backend.json）。

契约（框架隐式约定）：
  - prepare：默认什么都不做；清单可选 `prepare` 脚本（与 entry 同目标端、同工作目录约定），
    非 0 退出码 → 在采样启动前中止实验。
  - run：启动 entry 并**等它自己跑完**；stop_event 置位（Ctrl-C/cancel/看门狗）→ 发 SIGINT，
    超时升级 TERM → KILL。**非 0 退出码 = 实验失败**（用户主动停止除外），退出码、日志文件
    列表写进 manifest。工作目录整个收回 round_dir/<后端名>/。
  - cleanup：清单可选 `cleanup` 脚本；其失败记为清理错误（收尾阶段，不中断其他清理）。
  - 后端轮：脚本自己打印 `round <i>/<N> <ok|FAIL> [key=value]...`（日志即契约，不引入
    expf 前缀），框架解析成 `backend_rounds[]`，与框架轮分开记录；不打印就没有这一层。
  - 没有 progress()，所以没有停滞看门狗（未知脚本的进度无从判断），也没有总时长上限；只有存活心跳。
    这是**已接受的风险**（用户决定）：脚本死锁/死循环会一直占着设备直到 expf cancel。
用户 config：`"backend": {"name": "<包名>", "config": {参数}}`，参数按清单 params 校验并映射成命令行。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Type

from exp_framework.experiment import manifest as mf
from exp_framework.experiment.experiment import REGISTRY, Experiment, register
from exp_framework.utils import exec_proc

POLL_S = 0.5
HOOK_TIMEOUT_S = 600.0
# 脚本输出实时回显进 runner.log（前台 `expf run` 靠它看到进度）。host 读本地文件很便宜；
# 设备端每次要 adb 一趟、在设备上从头数行，降低频率。
RELAY_S_HOST = 0.5
RELAY_S_DEVICE = 2.0
NO_OUTPUT_HINT_S = 600.0   # 这么久没有新输出就提示一行
MAX_SILENCE_S = 1800.0     # 这么久没有新输出判定卡死：抓诊断 -> 杀后端 -> 让本轮失败
                           # 可用后端 config 的 max_silence_s 覆盖
RELAY_MAX_LINES = 500      # 单次回显上限；超出只显示最后这么多行并明说省略了多少（完整输出在 stdout.log）

# ---- 后端轮日志契约（日志即契约，不引入额外前缀） ----
#
# 后端脚本自己打印的这一行既是给人看的日志，也是框架解析的契约：
#
#     round <i>/<N> <ok|FAIL> [key=value]...
#
# 例（"round" 后的空格可省，<i>/<N> 是区分于普通日志的关键）：
#     round1/3 ok   wall=123.4s rc=0
#     round2/3 FAIL wall=118.0s rc=2 reason=oom
#
# 只认行首的 "round i/N ok|FAIL"，后面的 key=value 原样收进 manifest；
# 不解析、也不要求 stdout 里有任何 expf 专有标记，贴到邮件列表里就是普通日志。
ROUND_LINE_RE = re.compile(r"^round\s*(\d+)/(\d+)\s+(ok|FAIL)\b(.*)$")
_ROUND_KV_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([^\s]+)")
_ROUND_RESERVED = frozenset({"round", "of", "valid"})


def parse_round_line(line: str) -> Optional[Dict[str, Any]]:
    """解析一行后端轮日志；不是契约行返回 None。"""
    m = ROUND_LINE_RE.match((line or "").strip())
    if not m:
        return None
    i, n = int(m.group(1)), int(m.group(2))
    if n < 1 or i < 1 or i > n:
        return None
    item: Dict[str, Any] = {"round": i, "of": n, "valid": m.group(3) == "ok"}
    for k, v in _ROUND_KV_RE.findall(m.group(4) or ""):
        if k not in _ROUND_RESERVED:
            item[k] = v
    return item


class RoundLog:
    """收集后端打印的 round i/N 行；重复/总轮数不一致都不静默。"""

    def __init__(self, name: str = "", serial: str = ""):
        self._name = name
        self._serial = serial
        self._items: Dict[int, Dict[str, Any]] = {}
        self._total: Optional[int] = None

    def feed(self, line: str) -> Optional[Dict[str, Any]]:
        item = parse_round_line(line)
        if item is None:
            return None
        if self._total is None:
            self._total = item["of"]
        elif item["of"] != self._total:
            print(f"[{self._serial}] {self._name}: round 行里的总轮数不一致"
                  f"（{item['of']} != {self._total}），以第一行为准", file=sys.stderr)
        if item["round"] in self._items:
            print(f"[{self._serial}] {self._name}: 重复的 round {item['round']}"
                  f" 行，忽略", file=sys.stderr)
            return None
        self._items[item["round"]] = item
        return item

    def summary(self) -> Dict[str, Any]:
        """并入 backend.run() 的返回值；没有契约行时返回空 dict。"""
        if not self._items:
            return {}
        items = [self._items[k] for k in sorted(self._items)]
        planned = self._total
        done = len(items)
        out: Dict[str, Any] = {
            "backend_rounds": items,
            "backend_rounds_planned": planned,
            "backend_rounds_done": done,
            "backend_rounds_valid": sum(1 for it in items if it["valid"]),
        }
        if planned is not None and done < planned:
            out["backend_rounds_missing"] = planned - done
        return out


DISCOVERY_ERRORS: Dict[str, str] = {}
MANIFESTS: Dict[str, mf.Manifest] = {}


class BackendHangError(RuntimeError):
    """后端卡死（静默超过 max_silence_s）。带诊断目录；runner 会据此重试。"""

    def __init__(self, msg: str, diag_dir: Path, panic: bool = False):
        super().__init__(msg)
        self.diag_dir = diag_dir
        self.panic = panic


def _capture_hang_diag(self, m):
    """卡死时抓一份现场：host 端进程树/卡住的 adb + 设备端 logcat/ANR/vmstat/pstore。"""
    from exp_framework import transport

    stamp = time.strftime("%Y%m%d_%H%M%S")
    d = Path(self.work_dir) / f"hang_diag_{stamp}"
    d.mkdir(parents=True, exist_ok=True)

    pid = ""
    try:
        pid = Path(self.handle.pidfile).read_text(encoding="utf-8").strip()
    except Exception:
        pass

    host_cmds = {
        "host_ps": f"ps -o pid,ppid,etime,stat,wchan:25,args -p {pid} --ppid {pid} 2>&1",
    }
    for name, cmd in host_cmds.items():
        try:
            out = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                 timeout=20).stdout
        except Exception as exc:
            out = f"<failed: {exc}>"
        (d / f"{name}.txt").write_text(out, encoding="utf-8")

    # 后端 pid 的整棵子进程树（bash -> timeout -> adb），卡住的那条 adb 会在里面
    try:
        table = subprocess.run("ps -eo pid,ppid,etime,stat,wchan:25,args",
                               shell=True, capture_output=True, text=True,
                               timeout=20).stdout.splitlines()
        rows = []
        for ln in table[1:]:
            f = ln.split(None, 6)
            if len(f) >= 7 and f[0].isdigit() and f[1].isdigit():
                rows.append(f)
        keep = set()
        if pid.isdigit():
            keep.add(pid)
            changed = True
            while changed:
                changed = False
                for f in rows:
                    if f[1] in keep and f[0] not in keep:
                        keep.add(f[0]); changed = True
        out = "\n".join(" ".join(f) for f in rows if f[0] in keep)
    except Exception as exc:
        out = f"<failed: {exc}>"
    (d / "host_descendants.txt").write_text(out, encoding="utf-8")

    if self.serial:
        dev_cmds = {
            "logcat": "logcat -d -b all -v threadtime",
            "lastanr": "dumpsys activity lastanr",
            "activities": "dumpsys activity activities",
            "dmesg": "dmesg",
            "vmstat": "cat /proc/vmstat",
            "meminfo": "cat /proc/meminfo",
            "ps": "ps -A -o PID,PPID,STAT,NAME,ARGS",
            "uptime": "uptime; cat /proc/uptime",
            "pstore": "ls -la /sys/fs/pstore 2>&1; "
                      "tail -200 /sys/fs/pstore/console-ramoops-0 2>/dev/null",
        }
        for name, cmd in dev_cmds.items():
            try:
                out = transport.shell(self.serial, cmd, timeout_s=25, check=False)
            except Exception as exc:
                out = f"<failed: {exc}>"
            (d / f"device_{name}.txt").write_text(out or "", encoding="utf-8")

    # 是否像 kernel panic：pstore 里有 panic/oops/watchdog 字样
    panic = False
    try:
        sig = transport.shell(
            self.serial,
            "grep -aiE 'Kernel panic|Unable to handle|BUG:|watchdog|hard LOCKUP' "
            "/sys/fs/pstore/console-ramoops* 2>/dev/null | tail -5",
            timeout_s=15, check=False) or ""
        panic = bool(sig.strip())
        (d / "pstore_panic_signature.txt").write_text(sig, encoding="utf-8")
    except Exception:
        pass
    return d, panic


def make_packaged_backend(m: mf.Manifest) -> Type[Experiment]:
    class PackagedBackend(Experiment):
        manifest = m
        requires_root = m.requires_root
        requires_os = m.requires_os

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.handle = None
            self._round_log = RoundLog(m.name, self.serial)

        def argv(self) -> List[str]:
            return exec_proc.build_argv(
                {k: v for k, v in self.backend_config.items() if k != "enabled"}, m.params)

        def _run_hook(self, hook: str, script) -> int:
            name = f"{m.name}_{hook}"
            # prepare/cleanup 钩子也要能读后端参数（如 wait_s）：用 EXPF_BACKEND_<KEY>
            # 环境变量传入，避免要求钩子脚本解析所有 run 参数。
            def _env_value(v):
                if isinstance(v, bool):
                    return "1" if v else "0"
                if isinstance(v, (list, tuple)):
                    return ",".join(str(x) for x in v)
                return str(v)
            hook_env = {
                f"EXPF_BACKEND_{k.upper()}": _env_value(v)
                for k, v in self.backend_config.items() if k != "enabled"
            }
            h = exec_proc.start(m.runs_on, self.serial, name, script, [],
                                env=hook_env)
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
            # 先解析再截断显示：截断只影响屏幕，不能让轮次标记跟着被丢掉。
            for ln in lines:
                self._round_log.feed(ln)
            omitted = max(0, len(lines) - RELAY_MAX_LINES)
            if omitted:
                lines = lines[-RELAY_MAX_LINES:]
                print(f"[{self.serial}] {m.name}| …… 省略前 {omitted} 行（完整输出见 {self.work_dir / m.name / 'stdout.log'}）",
                      file=sys.stderr, flush=True)
            for ln in lines:
                print(f"[{self.serial}] {m.name}| {ln}", file=sys.stderr, flush=True)

        def run(self) -> Dict[str, Any]:
            # 框架层多轮会复用同一个后端实例：每轮重新收集 round 行，
            # 否则第二轮的 "round 1/N" 会被当成重复而丢弃。
            self._round_log = RoundLog(m.name, self.serial)
            argv = self.argv()
            print(f"[{self.serial}] {m.name}: 运行 {m.runs_on}:{m.entry.name} {' '.join(argv)}"
                  f"（看门狗：无新输出超过 max_silence_s 会抓诊断并杀掉本轮；默认 1800s）",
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
                _max_silence = float(
                    (getattr(self, "backend_config", None) or {}).get(
                        "max_silence_s", MAX_SILENCE_S) or MAX_SILENCE_S)
                if now - last_output >= _max_silence:
                    diag, panic = _capture_hang_diag(self, m)
                    print(f"[{self.serial}] {m.name}: 已 {(now - last_output) / 60:.1f} 分钟没有新输出，"
                          f"判定卡死；诊断目录 {diag}", file=sys.stderr, flush=True)
                    stopped = True
                    exec_proc.stop(self.handle, "INT")
                    time.sleep(3)
                    if exec_proc.is_alive(self.handle):
                        exec_proc.cleanup(m.runs_on, self.serial, m.name)
                    raise BackendHangError(
                        f"后端 {m.name} 卡死：{(now - last_output):.0f}s 没有新输出；"
                        f"诊断已保存 {diag}；卡住的 adb 命令行见 host_descendants.txt",
                        diag, panic)
                time.sleep(POLL_S)
            self._relay(tail.read(final=True))        # 进程已退出：把最后的输出（含不完整的末行）也给出
            code = exec_proc.read_exit_code(self.handle)
            files = exec_proc.collect(self.handle, self.work_dir)
            result = {"backend_exit_code": code, "backend_files": files,
                      "backend_runs_on": m.runs_on,
                      "backend_wall_s": round(time.monotonic() - t0, 3),
                      "workload_started": True}
            # packaged 后端的结构化结果（valid/invalid_reason/timing 等）。
            # run.sh 负责从质量门禁产物聚合；缺失时保持原有字段，不影响其它打包后端。
            _res_path = Path(self.work_dir) / m.name / "backend_result.json"
            if _res_path.is_file():
                try:
                    _extra = json.loads(_res_path.read_text(encoding="utf-8"))
                    if isinstance(_extra, dict):
                        result.update(_extra)
                except Exception as exc:
                    print(f"[{self.serial}] {m.name}: backend_result.json 解析失败: {exc}",
                          file=sys.stderr)
            # 日志即契约：round i/N 行是逐轮粒度，比整场的 backend_result.json 更细，优先采用。
            result.update(self._round_log.summary())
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
