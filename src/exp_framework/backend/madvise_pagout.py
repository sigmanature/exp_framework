"""madvise_pagout 实验后端：4K/16K × kcompressd 开关，500MB/轮 × 100 轮/组。

框架职责：设备准备编排（ensure_awake）、tasktime/odpm/vmstat 采样、
信号清理、manifest 归档（sample_config 驱动）。
本后端职责：锁 max 覆盖、冷却（组参数设置与自检由 runner 通用逻辑承担）、
绑核 bench 循环、multi_pages 前后快照、收尾等待（kcompressd 稳定双判据）、tsv 产物。
run() 一次调用 `bench --rounds N`，复用 bench 自己的轮间
`MADV_DONTNEED` 清理；不按框架最外层 round 每轮起一个进程。
不重启模式：config.precondition.mode=once + restart=false，并设
backend_config["zram_reset"]=true，由 precondition() 做 swapoff+reset，
保证切换 bypass 前 zram 是空的。

可选 `backend_config["framework_stop"] = true`：prepare 末尾执行 init 的
`stop`（停 Android framework），回读 system_server 消失后才进入测试；
`framework_restore=true`（默认）时 cleanup 执行 `start` 并等 system_server
回来；设 `framework_restore=false` 则保持 stopped，只打印手动 start 命令，
适合连续多个 micro-bench（避免每组 start→stop 反复扰动）。
注意：framework 停掉后依赖 framework/dumpsys 的采样器（power/ODPM、
logcat）可能拿不到数据，需要自行确认或关闭。

用法：expf enqueue --serial <s> --config config/madvise_pagout_config.json
"""
import os
import subprocess
import sys
import time
from typing import Dict, Any, List, Optional

from exp_framework import transport
from exp_framework.utils import device_nodes

from exp_framework.experiment.experiment import Experiment, register

GROUPS = ["4k_nokcompressd", "4k_kcompressd",
          "16k_nokcompressd", "16k_kcompressd",
          "4k_singlepage", "16k_singlepage", "16k_multipage"]

THP_16K = "/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled"
KCD = "/sys/module/kcompressd/parameters/kcompressd_enabled"
ZRAM = "/sys/block/zram0"
MP_STAT = ZRAM + "/multi_pages_stat"
MM_STAT = ZRAM + "/mm_stat"

# framework_stop：stop/start 后的 system_server 回读超时与轮询间隔。
_FW_STOP_TIMEOUT_S = 30
_FW_START_TIMEOUT_S = 120
_FW_POLL_S = 0.5


@register("madvise_pagout")
class MadvisePagout(Experiment):
    requires_os = ("android",)

    def _cfg(self, key: str, default=None):
        return self.backend_config.get(key, default)

    # ---------------- prepare ----------------

    def prepare(self) -> Dict[str, Any]:
        group = str(self._cfg("group", ""))
        if group not in GROUPS:
            raise RuntimeError(f"bad group {group!r} (expect {GROUPS})")
        framework_stop = self._framework_stop_enabled()
        framework_restore = (self._framework_restore_enabled()
                             if framework_stop else True)
        self.group = group
        self.rounds = int(self._cfg("rounds", 100))
        self.pin_cpu = str(self._cfg("pin_cpu", "0x80"))
        self.bench_remote = str(self._cfg(
            "bench_remote", "/data/local/tmp/madvise_pagout_bench"))

        # 1) 锁 max（与历史实验一致：scaling_min = scaling_max，8 核）
        self._lock_max()

        # 2) 节点设置+回读+自检 + zram：框架级通用逻辑（runner 4b 步骤），
        #    后端不再自行调用（sysctl_nodes 配置驱动，未配置则 noop）

        # 3) bench 编译推送
        self._build_and_push_bench()

        baseline = transport.shell_root(
            self.serial, f"cat {MP_STAT}", timeout_s=15, check=False).strip()
        print(f"[{self.serial}] group={group} rounds={self.rounds} "
              f"pin={self.pin_cpu} baseline_mp={baseline}", file=sys.stderr)

        # 4) 可选：进测试前停 Android framework（放在所有设备命令之后，
        #    避免 stop 后还要走 dumpsys/pm；停不下来就 fail-fast）
        stop_fields = (self._stop_framework() if framework_stop
                       else {"framework_stopped": False})
        if framework_stop:
            stop_fields["framework_restore"] = framework_restore
        return {"group": group, "rounds": self.rounds,
                "pin_cpu": self.pin_cpu, **stop_fields}

    def precondition(self) -> Dict[str, Any]:
        """不重启模式的干净起点：swapoff + reset zram0，重置多页/单页槽位。

        需要 config.precondition.mode=once/per_round 才会被框架调用；
        restart 可以为 false。reset 后由 runner 的 sysctl 阶段重新写
        disksize/bypass 并 swapon。
        """
        if not self._zram_reset_enabled():
            return {}
        print(f"[{self.serial}] zram_reset: swapoff + reset zram0",
              file=sys.stderr)
        transport.shell_root(self.serial, "swapoff /dev/block/zram0",
                             timeout_s=180, check=False)
        transport.shell_root(self.serial, "echo 1 > /sys/block/zram0/reset",
                             timeout_s=30, check=False)
        size = ""
        for _ in range(20):
            size = transport.shell_root(
                self.serial, "cat /sys/block/zram0/disksize",
                timeout_s=15, check=False).strip()
            if size == "0":
                break
            time.sleep(0.5)
        if size != "0":
            raise RuntimeError(
                f"zram_reset: disksize={size!r}, expect 0 after reset")
        print(f"[{self.serial}] zram_reset done: disksize=0",
              file=sys.stderr)
        return {"zram_reset": True, "zram_disksize_after_reset": size}

    def _zram_reset_enabled(self) -> bool:
        val = self._cfg("zram_reset", False)
        if not isinstance(val, bool):
            raise RuntimeError(
                f"zram_reset 必须是 boolean，得到 {val!r}")
        return val

    # ---------------- run ----------------

    def run(self) -> Dict[str, Any]:
        tsv = self.work_dir / f"{self.group}.tsv"
        with tsv.open("w", encoding="utf-8") as f:
            f.write("group round write_s pageout_s orig_delta "
                    "compr_delta huge_delta\n")

        if self.stop_event.is_set():
            print(f"[{self.serial}] stop requested before bench, skip",
                  file=sys.stderr)
            return {"rounds_done": 0, "tsv": str(tsv)}

        # 一次进程跑完所有轮次：复用 bench 自己的 --rounds N 循环和轮间
        # MADV_DONTNEED 清理，避免 expf 每轮 fork/exec 与额外 adb 读取
        # （进程启动/退出和 adb 往返会混进轮间，污染 pageout 波动对比）。
        mp_before = self._read_multi_pages()
        out = transport.shell_root(
            self.serial,
            f"taskset {self.pin_cpu} {self.bench_remote} "
            f"--rounds {self.rounds}",
            timeout_s=max(120, self.rounds * 10), check=False)
        rows = self._parse_bench(out)
        if not rows:
            raise RuntimeError(
                f"bench returned no round lines (rounds={self.rounds}):\n{out}")

        with tsv.open("a", encoding="utf-8") as f:
            for row in rows:
                f.write(f"{self.group} {row['round']} {row['write_s']} "
                        f"{row['pageout_s']} {row['orig_delta']} "
                        f"{row['compr_delta']} {row['huge_delta']}\n")

        mp_after = self._read_multi_pages()
        (self.work_dir / f"{self.group}_multi_pages.txt").write_text(
            f"before: {mp_before}\nafter: {mp_after}\n", encoding="utf-8")

        rounds_done = len(rows)
        if rounds_done != self.rounds:
            raise RuntimeError(
                f"bench incomplete: {rounds_done}/{self.rounds} rounds; "
                f"output tail:\n{out[-500:]}")
        print(f"[{self.serial}] {self.group} bench done rounds={rounds_done} "
              f"multi_pages before={mp_before!r} after={mp_after!r}",
              file=sys.stderr)
        return {"rounds_done": rounds_done, "tsv": str(tsv),
                "multi_pages_before": mp_before,
                "multi_pages_after": mp_after}

    def _read_multi_pages(self) -> str:
        return transport.shell_root(
            self.serial, f"cat {MP_STAT}", timeout_s=15,
            check=False).strip()

    # ---------------- framework stop/start ----------------

    def _framework_stop_enabled(self) -> bool:
        val = self._cfg("framework_stop", False)
        if not isinstance(val, bool):
            raise RuntimeError(
                f"framework_stop 必须是 boolean，得到 {val!r}")
        return val

    def _framework_restore_enabled(self) -> bool:
        val = self._cfg("framework_restore", True)
        if not isinstance(val, bool):
            raise RuntimeError(
                f"framework_restore 必须是 boolean，得到 {val!r}")
        return val

    def _system_server_pids(self) -> str:
        return transport.shell_root(
            self.serial, "pidof system_server",
            timeout_s=10, check=False).strip()

    def _wait_system_server(self, *, present: bool,
                            timeout_s: float) -> bool:
        """轮询 system_server 出现/消失；stop_event 只在等消失时提前返回。"""
        attempts = max(1, int(timeout_s / _FW_POLL_S))
        for i in range(attempts):
            if self.stop_event.is_set() and not present:
                return False
            if bool(self._system_server_pids()) == present:
                return True
            if i + 1 < attempts:
                time.sleep(_FW_POLL_S)
        return False

    def _stop_framework(self) -> Dict[str, Any]:
        print(f"[{self.serial}] framework_stop=on: stop Android framework "
              f"before workload (system_server pid="
              f"{self._system_server_pids() or 'none'})", file=sys.stderr)
        print(f"[{self.serial}] WARN: framework 停掉后 power/ODPM、logcat 等"
              f"依赖 framework 的采样可能为空", file=sys.stderr)
        # 先置位：即使 stop 命令本身失败，cleanup 也要尝试 start 恢复。
        self._framework_stop_active = True
        transport.shell_root(self.serial, "stop", timeout_s=30, check=False)
        if self._wait_system_server(present=False,
                                    timeout_s=_FW_STOP_TIMEOUT_S):
            print(f"[{self.serial}] framework stopped: system_server gone",
                  file=sys.stderr)
            return {"framework_stopped": True}
        if self.stop_event.is_set():
            print(f"[{self.serial}] framework stop wait aborted by stop "
                  f"request", file=sys.stderr)
            return {"framework_stopped": "aborted_by_stop_request"}
        pids = self._system_server_pids()
        raise RuntimeError(
            f"framework_stop: system_server still running after stop "
            f"(pidof={pids or 'empty'})")

    def cleanup(self) -> None:
        """收尾：framework_stop 打开时按 framework_restore 决定是否拉回。

        framework_restore=false 时故意让 framework 保持 stopped，并打印
        手动恢复命令；这样连续跑多个 micro-bench 时不会反复 start→stop。
        """
        if not getattr(self, "_framework_stop_active", False):
            return
        if not self._framework_restore_enabled():
            cmd = f"adb -s {self.serial} shell su -c start"
            print(f"[{self.serial}] framework left stopped "
                  f"(framework_restore=false). Restore manually: {cmd}",
                  file=sys.stderr)
            try:
                (self.out_dir / "framework_restore.txt").write_text(
                    cmd + "\n", encoding="utf-8")
            except OSError:
                pass
            return
        last_exc: Optional[BaseException] = None
        for attempt in (1, 2):
            try:
                print(f"[{self.serial}] framework start "
                      f"(attempt {attempt}/2)", file=sys.stderr)
                transport.shell_root(self.serial, "start",
                                     timeout_s=60, check=False)
                if self._wait_system_server(
                        present=True, timeout_s=_FW_START_TIMEOUT_S):
                    self._framework_stop_active = False
                    print(f"[{self.serial}] framework started: system_server "
                          f"back (pid={self._system_server_pids()})",
                          file=sys.stderr)
                    return
                last_exc = RuntimeError(
                    "system_server did not come back after start")
            except Exception as exc:
                last_exc = exc
            if attempt == 1:
                time.sleep(2)
        raise RuntimeError(
            f"framework_stop: failed to restart framework: {last_exc}")

    def device_residuals(self, serial: str) -> List[str]:
        if getattr(self, "_framework_stop_active", False) and \
                self._framework_restore_enabled():
            return ["framework 仍处于 stopped 状态（system_server 未恢复）"]
        return []

    # ---------------- 工具 ----------------

    def _lock_max(self) -> None:
        # 锁频目标（默认锁 max）：未显式配置时读每核当前 scaling_max_freq
        # 作为目标（boot 后可能已被 thermal HAL 压低，跨 run 不稳定；A/B 请
        # 显式写 lock_freq）。通过内核 global_freq_lock 锁定（屏蔽一切其他
        # 频率设置源）：写 cpuN/cpufreq/global_freq_lock = 锁定值（kHz），
        # 写 0 解除。
        # 注意：锁 max 可能触发用户态 thermal HAL 压频（BIG 2802→1745MHz），
        # 温度冲高时测量分段会劣化；若需保守档位，用 backend_config["lock_freq"]
        # = {"little": kHz, "mid": kHz, "big": kHz} 覆盖。
        lf = self._cfg("lock_freq", {}) or {}
        target = []
        for i in range(8):
            cluster = "little" if i < 4 else ("mid" if i < 6 else "big")
            if cluster in lf:
                target.append(int(lf[cluster]))
            else:
                p = f"/sys/devices/system/cpu/cpu{i}/cpufreq"
                raw = [device_nodes.read_node(self.serial, p + "/scaling_max_freq")
                       for _ in range(3)]
                target.append(int(max(set(raw), key=raw.count)))
        for i, freq in enumerate(target):
            p = f"/sys/devices/system/cpu/cpu{i}/cpufreq"
            device_nodes.set_node(self.serial, p + "/global_freq_lock", freq)

        # 自检（adb 读偶发脏值：每核读 3 次取多数值）
        def read_majority(path: str) -> str:
            vals = [device_nodes.read_node(self.serial, path)
                    for _ in range(3)]
            return max(set(vals), key=vals.count)

        ok = all(
            read_majority(f"/sys/devices/system/cpu/cpu{i}/cpufreq/global_freq_lock")
            == str(target[i])
            for i in range(8))
        print(f"[{self.serial}] lock_cpu_freq global_freq_lock: {ok} "
              f"target={target}", file=sys.stderr)

        # 防热降频（内核侧）：CPU zone passive trip 提到 115°C（shutdown 保留）
        for z in ("thermal_zone0", "thermal_zone1", "thermal_zone2"):
            device_nodes.set_node(self.serial,
                                  f"/sys/class/thermal/{z}/trip_point_2_temp",
                                  115000)
        trips = [device_nodes.read_node(self.serial,
                  f"/sys/class/thermal/{z}/trip_point_2_temp")
                 for z in ("thermal_zone0", "thermal_zone1", "thermal_zone2")]
        trips_ok = all(t == "115000" for t in trips)
        print(f"[{self.serial}] disable_thermal_downclock trip=115000: "
              f"{trips_ok} ({trips})", file=sys.stderr)

        if not (ok and trips_ok):
            msg = (f"锁频/防降频自检未全过: lock_ok={ok} "
                   f"trips_ok={trips_ok} target={target}")
            if lf:
                # 显式锁频是 A/B 的硬前提：不同 boot 的 scaling_max_freq
                # 可能被 thermal HAL 压低，静默继续会让两轮跑在不同频率上。
                raise RuntimeError(msg)
            print(f"[{self.serial}] WARN: {msg}", file=sys.stderr)

    def _build_and_push_bench(self) -> None:
        src = str(self._cfg("bench_src"))
        out_local = str(self._cfg("bench_out"))
        ndk = os.environ.get("NDK",
                             "/home/user/android-sdk/ndk/android-ndk-r27d")
        cc = (f"{ndk}/toolchains/llvm/prebuilt/linux-x86_64/bin/"
              "aarch64-linux-android28-clang")
        if not os.path.exists(cc):
            raise RuntimeError(f"clang not found: {cc}")
        subprocess.run([cc, "-O2", "-Wall", "-Wextra", "-o", out_local, src],
                       check=True)
        transport.push(self.serial, out_local, self.bench_remote, check=True)
        transport.shell_root(self.serial, f"chmod 755 {self.bench_remote}",
                                 timeout_s=15, check=False)

    @staticmethod
    def _parse_bench(out: str) -> List[Dict[str, str]]:
        """bench 输出 -> 每轮一行 dict。

        行格式（bench --rounds N，N 为 0 基）：
        round 0 fill=X pageout=Y orig_delta=A compr_delta=B huge_delta=C
        返回的 round 统一为 1 基。
        """
        rows: List[Dict[str, str]] = []
        for ln in out.splitlines():
            if not ln.startswith("round "):
                continue
            parts = ln.split()
            if len(parts) < 3:
                continue
            try:
                r = int(parts[1]) + 1
            except ValueError:
                continue
            vals = {p.split("=", 1)[0]: p.split("=", 1)[1]
                    for p in parts[2:] if "=" in p}
            rows.append({
                "round": str(r),
                "write_s": vals.get("fill", "-1"),
                "pageout_s": vals.get("pageout", "-1"),
                "orig_delta": vals.get("orig_delta", "-1"),
                "compr_delta": vals.get("compr_delta", "-1"),
                "huge_delta": vals.get("huge_delta", "-1"),
            })
        return rows

