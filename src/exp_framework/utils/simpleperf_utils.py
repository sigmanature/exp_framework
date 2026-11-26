"""simpleperf 采集（设备端 /system/bin/simpleperf），按 tasktime 的约定。

配置写在 `sample_config.simpleperf`，字段与 simpleperf 命令行一一对应，
读起来就像在写命令：

    "simpleperf": {
      "enabled": true,
      "target": "kswapd0",        # -> -p <pid>（进程名；纯数字则当 tid）
      "event": "cpu-clock:k",     # -> -e
      "callgraph": "fp",          # -> --call-graph（fp|dwarf|"" 关闭）
                                  #    内核事件(:k)用 fp：dwarf 只展开用户栈，
                                  #    且其后处理在有样本时会失败（mv: bad <out>）
      "duration_s": 0,            # >0 -> --duration N；0 -> 跟随本轮（stop 时 SIGINT）
      "wait_s": 0,                # >0: 目标进程/pidfile 还没出现时最多等这么多秒
      "target_pid_file": "",      # 可选：设备端文件，backend 写入 PID 后 sampler 轮询并 attach
      "out": "simpleperf.data",   # -> -o，并被 pull 到 round_N/<out>
      "extra_args": ""            # 原样透传给 simpleperf record
    }

- start()：解析 pid → 后台 `simpleperf record`（pidfile 记录）。
- stop()：duration_s==0 时 `kill -INT`（simpleperf 收到 SIGINT 会正常收尾写完 data），
  等 data 落盘后 pull 到 out_dir/<out>。
- cleanup_remote()/residuals()：与 sample_start 启动的设施一一对应。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from exp_framework import transport

DEV_DIR = "/data/local/tmp"
SCRIPT = f"{DEV_DIR}/simpleperf_probe.sh"
PIDF = f"{DEV_DIR}/simpleperf.pid"
LOGF = f"{DEV_DIR}/simpleperf.log"
_SCRIPT_STAGE = "/tmp/opencode/simpleperf_probe_gen.sh"


_PRIV_DONE: set = set()


def _root(serial: str, cmd: str, timeout_s: int = 30, retries: int = 2) -> str:
    """adb_shell_root 是探测后 rebind 的模块属性；未探测会抛错，所以先确保。

    每个 serial 只探测一次（ensure_privilege 每次都会重新 `shell id` 甚至
    尝试 `adb root`，放在轮询热路径里既慢又可能重启 adbd）。
    """
    if serial not in _PRIV_DONE:
        transport.ensure_privilege(serial)
        _PRIV_DONE.add(serial)
    last = ""
    for attempt in range(max(1, retries)):
        try:
            out = transport.shell_root(serial, cmd, timeout_s=timeout_s,
                                           check=False)
        except Exception as error:  # noqa: BLE001
            last = str(error)
            time.sleep(1 + attempt)
            continue
        last = out
        if out.strip():
            return out
        time.sleep(1 + attempt)
    return last


def is_enabled(cfg: Optional[Dict[str, Any]]) -> bool:
    return bool((cfg or {}).get("enabled"))


def _out_name(cfg: Dict[str, Any]) -> str:
    return str(cfg.get("out") or "simpleperf.data")


def dev_out(cfg: Dict[str, Any]) -> str:
    return f"{DEV_DIR}/{_out_name(cfg)}"


def _build_script(cfg: Dict[str, Any]) -> str:
    target = str(cfg.get("target") or "kswapd0")
    event = str(cfg.get("event") or "cpu-clock:k")
    callgraph = str(cfg.get("callgraph") or "")
    duration = int(cfg.get("duration_s") or 0)
    wait_s = int(cfg.get("wait_s") or 0)
    pid_file = str(cfg.get("target_pid_file") or "").strip()
    extra = str(cfg.get("extra_args") or "")
    system_wide = bool(cfg.get("system_wide"))
    if pid_file and wait_s <= 0:
        wait_s = 30

    args = [f'-e {event}']
    if callgraph:
        args.append(f"--call-graph {callgraph}")
    if duration > 0:
        args.append(f"--duration {duration}")
    if extra:
        args.append(extra)
    argv = " ".join(args)

    if system_wide:
        # -a avoids the per-thread record corruption seen on the 6.18 kernel;
        # the report side filters by the kswapd pid instead of comm.
        pid_line = ""
    elif pid_file:
        # backend 在 spawn 进程后写 PID 文件；sampler 轮询到后 attach。
        # 不依赖 comm 名，也不怕进程在 sampler.start() 之后才启动。
        pid_line = (
            f'PID=""\n'
            f'i=0\n'
            f'while [ "$i" -lt {wait_s * 5} ]; do\n'
            f'    PID=$(cat {pid_file} 2>/dev/null)\n'
            f'    [ -n "$PID" ] && break\n'
            f'    sleep 0.2\n'
            f'    i=$((i + 1))\n'
            f'done\n'
            f'if [ -z "$PID" ]; then echo "target pid file {pid_file} '
            f'empty after {wait_s}s" >> {LOGF}; exit 1; fi')
    elif target.isdigit():
        pid_line = f'PID={target}'
    elif wait_s > 0:
        # 目标进程可能在 sampler.start() 之后才由 backend 拉起：先等它出现，
        # 再 exec simpleperf attach。pidfile 记录的是本 wrapper 的 $$，exec 后
        # 仍是 simpleperf 的 PID，stop 的 SIGINT 语义不变。
        pid_line = (
            f'PID=""\n'
            f'i=0\n'
            f'while [ "$i" -lt {wait_s * 5} ]; do\n'
            f'    PID=$(/system/bin/pgrep -x {target} 2>/dev/null | head -1)\n'
            f'    [ -n "$PID" ] && break\n'
            f'    sleep 0.2\n'
            f'    i=$((i + 1))\n'
            f'done\n'
            f'if [ -z "$PID" ]; then echo "target {target} not running '
            f'after {wait_s}s" >> {LOGF}; exit 1; fi')
    else:
        # NOTE: pidof can't see kernel threads on Android; pgrep -x can.
        pid_line = (f'PID=$(/system/bin/pgrep -x {target} 2>/dev/null | head -1)\n'
                    f'if [ -z "$PID" ]; then echo "target {target} not running" '
                    f'>> {LOGF}; exit 1; fi')

    target_args = "-a" if system_wide else '-p "$PID"'
    return f"""#!/system/bin/sh
# auto-generated simpleperf capture probe
echo $$ > {PIDF}
DEV_OUT={dev_out(cfg)}
{pid_line}
# su 的 cwd 是只读 '/'，simpleperf 需要一个可写目录
cd {DEV_DIR} || exit 1
echo "simpleperf record {target_args} {argv} -o $DEV_OUT" >> {LOGF}
exec /system/bin/simpleperf record {target_args} -o "$DEV_OUT" {argv}
"""


def start(serial: str, cfg: Dict[str, Any]) -> None:
    """部署脚本并后台启动 simpleperf record（不阻塞）。"""
    if not is_enabled(cfg):
        return
    stale = [PIDF, LOGF, dev_out(cfg)]
    pid_file = str(cfg.get("target_pid_file") or "").strip()
    if pid_file:
        stale.append(pid_file)
    _root(serial, f"mkdir -p {DEV_DIR}; rm -f {' '.join(stale)}; true")
    Path(_SCRIPT_STAGE).write_text(_build_script(cfg), encoding="utf-8")
    cp = transport.push(serial, _SCRIPT_STAGE, SCRIPT, timeout_s=60)
    if cp.returncode != 0:
        raise RuntimeError(f"simpleperf probe push failed: {cp.stderr.strip()}")
    _root(serial, f"chmod 755 {SCRIPT}")
    # 子 shell 形式启动，脱离 su 的生命周期（pidfile 由脚本自己写 $$）
    _root(serial, f"( /system/bin/sh {SCRIPT} > {LOGF} 2>&1 & )")
    time.sleep(1)
    log = _root(serial, f"cat {LOGF} 2>/dev/null")
    if "not running" in log:
        raise RuntimeError(f"simpleperf target missing: {log.strip()}")


def _pid(serial: str) -> str:
    return _root(serial, f"cat {PIDF} 2>/dev/null").strip()


def stop(serial: str, cfg: Dict[str, Any], out_dir: Path,
         wait_timeout_s: int = 180) -> Optional[Path]:
    """停采集、等 data 落盘、pull 到 out_dir/<out>。返回本地路径（失败 None）。"""
    if not is_enabled(cfg):
        return None
    pid = _pid(serial)
    if pid.isdigit():
        # duration_s==0 时进程仍在跑，SIGINT 让它收尾写文件；>0 时通常已自行退出。
        # 必须等进程真正退出（post-processing 结束）再 pull：只看文件大小会
        # 在录制中途 buffer 不变时误判为“已稳定”，拉到截断的 data。
        _root(serial, f"kill -INT {pid} 2>/dev/null; true")
        alive = ""
        deadline = time.monotonic() + wait_timeout_s
        while time.monotonic() < deadline:
            alive = _root(serial,
                          f"kill -0 {pid} 2>/dev/null && echo alive").strip()
            if not alive:
                break
            time.sleep(2)
        if alive:
            print(f"[simpleperf] still running after {wait_timeout_s}s "
                  f"(pid {pid}); pulling may be incomplete", flush=True)
    remote = dev_out(cfg)
    deadline = time.monotonic() + 15
    last_size = -1
    while time.monotonic() < deadline:
        size = _root(serial, f"stat -c %s {remote} 2>/dev/null || echo -1").strip()
        try:
            size_i = int(size)
        except ValueError:
            size_i = -1
        if size_i > 0 and size_i == last_size:
            break
        last_size = size_i
        time.sleep(1)
    local = Path(out_dir) / _out_name(cfg)
    cp = transport.pull(serial, remote, local, timeout_s=120)
    # 设备端日志随数据一起取回：失败时这是唯一能说明 simpleperf 自身原因的证据
    log = _root(serial, f"cat {LOGF} 2>/dev/null")
    (Path(out_dir) / "simpleperf.log").write_text(log, encoding="utf-8")
    if cp.returncode != 0 or not local.exists():
        errs = [ln for ln in log.splitlines()
                if " E " in ln or "Failed" in ln or "bad" in ln]
        print(f"[simpleperf] pull failed: {cp.stderr.strip()}; "
              f"device log: {' | '.join(errs) or log.strip()[-300:]}",
              flush=True)
        return None
    return local


def cleanup_remote(serial: str, cfg: Optional[Dict[str, Any]] = None,
                   wait_timeout_s: int = 15) -> None:
    """残留清理：**先停（SIGINT）并等它退出，再删文件**。

    顺序很重要：如果直接 rm 输出文件，正在 post-processing 的 simpleperf
    会 `mv <out> TemporaryFile-...` 失败（`mv: bad <out>: No such file`）
    并丢掉本次数据。
    """
    pid = _pid(serial)
    if pid.isdigit():
        _root(serial, f"kill -INT {pid} 2>/dev/null; true")
        deadline = time.monotonic() + wait_timeout_s
        while time.monotonic() < deadline:
            if not _root(serial,
                         f"kill -0 {pid} 2>/dev/null && echo alive").strip():
                break
            time.sleep(1)
    _root(serial, f"rm -f {PIDF} {LOGF} {SCRIPT}; true")
    # 只删本次配置声明的输出文件（避免误删别人的 simpleperf.data）
    if cfg and cfg.get("out"):
        _root(serial, f"rm -f {dev_out(cfg)}; true")
    # 清掉被中断的录制留下的临时文件（aborted run 的产物）
    _root(serial, f"rm -f {DEV_DIR}/TemporaryFile-*; true")


def residuals(serial: str, cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """残留检查：pidfile 存在且进程仍活 → 报告。"""
    problems: List[str] = []
    try:
        pid = _pid(serial)
        if pid.isdigit() and _root(serial, f"kill -0 {pid} 2>/dev/null && echo alive"):
            problems.append(f"simpleperf 残留 (pid {pid})")
    except Exception as error:  # noqa: BLE001
        problems.append(f"simpleperf residual check failed: {error}")
    return problems
