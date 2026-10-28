"""madvise_pagout 实验后端：MADV_PAGEOUT micro-bench（压缩粒度 × 算法 × pattern）。

模式（backend_config["mode"]，决定 THP16K 与 zram bypass 两个受控变量）：
  4k            : THP16K=never,  zram multi_pages_bypass=1（纯 4K folio）
  16k_bypass    : THP16K=always, bypass=1（16K folio 写回时拆成 4K，不开大块压缩）
  16k_no_bypass : THP16K=always, bypass=0（16K folio 整块压缩，开大块压缩）

数据 pattern（backend_config["pattern"]）：
  legacy / ones / repeat1234 / random
  其中 ones 是全 0x11；repeat1234 是 32-bit word 0x12341234；
  random 是 xorshift64（可配 seed）。ones 可能命中 zram same-filled 快路径，
  bench 会输出 same_delta 并告警。

框架职责：设备准备编排（ensure_awake）、tasktime/odpm/vmstat 采样、
信号清理、manifest 归档（sample_config 驱动）。
本后端职责：锁 max 覆盖、绑核 bench 循环、multi_pages 前后快照、tsv 产物。
zram 生命周期（swapoff/reset/算法/bypass/disksize/mkswap/swapon）由 config.zram
统一管理，本后端不再自己 reset。
run() 一次调用 `bench --rounds N`，N 是 backend_config["bench_rounds"]；
复用 bench 自己的轮间 `MADV_DONTNEED` 清理。顶层框架 rounds 必须为 1，
不允许框架层多轮（否则每轮会 stop/start framework，污染 micro-bench）。

可选 `backend_config["framework_stop"] = true`：prepare 末尾执行 init 的
`stop`（停 Android framework），回读 system_server 消失后才进入测试。
本后端**不恢复** framework：cleanup 只打印手动 start 命令，连续多个
micro-bench 保持 stopped，避免 start 带来的后台/热状态扰动。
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

MODES = {
    "4k": {"thp16k": "never", "bypass": "1"},
    "16k_bypass": {"thp16k": "always", "bypass": "1"},
    "16k_no_bypass": {"thp16k": "always", "bypass": "0"},
}

MODE_ALIASES = {
    "4k_bypass": "16k_bypass",
    "4k_largeblock": "16k_no_bypass",
}

# 兼容旧 config 的 group 命名。
LEGACY_GROUP_MODE = {
    "4k_nokcompressd": "4k",
    "4k_kcompressd": "4k",
    "4k_singlepage": "4k",
    "16k_nokcompressd": "16k_bypass",
    "16k_kcompressd": "16k_bypass",
    "16k_singlepage": "16k_bypass",
    "16k_multipage": "16k_no_bypass",
}

GROUPS = list(LEGACY_GROUP_MODE) + list(MODES) + list(MODE_ALIASES)
PATTERNS = ("legacy", "ones", "repeat1234", "random")

THP_16K = "/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled"
BYPASS_PATH = "/proc/sys/vm/zram_multi_pages_bypass"
KCD = "/sys/module/kcompressd/parameters/kcompressd_enabled"
ZRAM = "/sys/block/zram0"
ALG_PATH = ZRAM + "/comp_algorithm"
MP_STAT = ZRAM + "/multi_pages_stat"
MM_STAT = ZRAM + "/mm_stat"

# framework_stop：只 stop，不 start；等待 system_server 消失。
_FW_STOP_TIMEOUT_S = 30
_FW_POLL_S = 0.5


@register("madvise_pagout")
class MadvisePagout(Experiment):
    requires_os = ("android",)

    def _cfg(self, key: str, default=None):
        return self.backend_config.get(key, default)

    # ---------------- prepare ----------------

    def prepare(self) -> Dict[str, Any]:
        self.mode = self._resolve_mode()
        raw_group = self._cfg("group", self.mode)
        group = MODE_ALIASES.get(str(raw_group), str(raw_group))
        if group not in GROUPS:
            raise RuntimeError(f"bad group {group!r} (expect {GROUPS})")
        if group in LEGACY_GROUP_MODE and LEGACY_GROUP_MODE[group] != self.mode:
            raise RuntimeError(
                f"group {group!r} 对应 mode "
                f"{LEGACY_GROUP_MODE[group]!r}，与 mode {self.mode!r} 冲突")
        if group in MODES and group != self.mode:
            raise RuntimeError(
                f"group {group!r} 与 mode {self.mode!r} 冲突")
        self.group = group
        self.pattern = self._resolve_pattern()
        self.size_mb = self._resolve_size_mb()
        self.seed = self._resolve_seed()
        self.defeat_same_filled = self._resolve_bool(
            "defeat_same_filled", False)
        framework_stop = self._framework_stop_enabled()
        framework_rounds = int(self.global_config.get("rounds", 1) or 1)
        if framework_rounds != 1:
            raise RuntimeError(
                "madvise_pagout 是 micro-bench：顶层 config.rounds 必须为 1；"
                "内部轮数用 backend.config.bench_rounds，由 bench 进程自己的 "
                "--rounds 循环执行")
        self.bench_rounds = int(
            self._cfg("bench_rounds", self._cfg("rounds", 100)))
        if self.bench_rounds < 1:
            raise RuntimeError(
                f"bench_rounds 必须 >= 1，得到 {self.bench_rounds}")
        self.pin_cpu = str(self._cfg("pin_cpu", "0x80"))
        self.bench_remote = str(self._cfg(
            "bench_remote", "/data/local/tmp/madvise_pagout_bench"))
        self.bench_pid_file = str(self._cfg("bench_pid_file", "") or "").strip()
        if self.bench_pid_file and not self.bench_pid_file.startswith("/"):
            raise RuntimeError(
                f"bench_pid_file 必须是绝对路径，得到 {self.bench_pid_file!r}")
        self.bench_start_delay_s = float(
            self._cfg("bench_start_delay_s", 0) or 0)
        if self.bench_start_delay_s < 0:
            raise RuntimeError("bench_start_delay_s 不能为负")

        # 1) 锁 max（与历史实验一致：scaling_min = scaling_max，8 核）
        self._lock_max()

        # 2) 节点设置+回读+自检 + zram：框架级通用逻辑（runner 4b 步骤），
        #    后端不再自行调用（sysctl_nodes 配置驱动，未配置则 noop）

        # 3) bench 编译推送
        self._build_and_push_bench()

        baseline = transport.shell_root(
            self.serial, f"cat {MP_STAT}", timeout_s=15, check=False).strip()
        print(f"[{self.serial}] group={group} mode={self.mode} "
              f"pattern={self.pattern} size_mb={self.size_mb} "
              f"seed={self.seed} defeat_same_filled={self.defeat_same_filled} "
              f"framework_rounds=1 bench_rounds={self.bench_rounds} "
              f"pin={self.pin_cpu} baseline_mp={baseline}", file=sys.stderr)

        # 4) 进测试前停 Android framework；本后端不恢复 framework。
        stop_fields = (self._stop_framework() if framework_stop
                       else {"framework_stopped": False})
        return {"group": group, "mode": self.mode,
                "pattern": self.pattern, "size_mb": self.size_mb,
                "seed": self.seed,
                "defeat_same_filled": self.defeat_same_filled,
                "framework_rounds": 1,
                "bench_rounds": self.bench_rounds,
                "pin_cpu": self.pin_cpu,
                "bench_pid_file": self.bench_pid_file,
                "bench_start_delay_s": self.bench_start_delay_s,
                **stop_fields}

    # ---------------- 参数解析 ----------------

    def _resolve_mode(self) -> str:
        mode = self._cfg("mode")
        group = self._cfg("group")
        if group is not None:
            group = MODE_ALIASES.get(str(group), str(group))
        if mode is None:
            if group is None:
                raise RuntimeError(
                    "madvise_pagout 需要 backend.config.mode 或旧 group")
            if group in MODES:
                return group
            if group in LEGACY_GROUP_MODE:
                return LEGACY_GROUP_MODE[group]
            raise RuntimeError(f"bad group {group!r} (expect {GROUPS})")
        mode = MODE_ALIASES.get(str(mode), str(mode))
        if mode not in MODES:
            raise RuntimeError(
                f"bad mode {mode!r} (expect {list(MODES)})")
        if group is not None:
            if group in LEGACY_GROUP_MODE and \
                    LEGACY_GROUP_MODE[group] != mode:
                raise RuntimeError(
                    f"group {group!r} 对应 mode "
                    f"{LEGACY_GROUP_MODE[group]!r}，与 mode {mode!r} 冲突")
            if group in MODES and group != mode:
                raise RuntimeError(
                    f"group {group!r} 与 mode {mode!r} 冲突")
        return mode

    def _resolve_pattern(self) -> str:
        pattern = str(self._cfg("pattern", "legacy"))
        if pattern not in PATTERNS:
            raise RuntimeError(
                f"bad pattern {pattern!r} (expect {list(PATTERNS)})")
        return pattern

    def _resolve_size_mb(self) -> int:
        try:
            size_mb = int(self._cfg("size_mb", 100))
        except (TypeError, ValueError):
            raise RuntimeError(
                f"size_mb 必须是整数，得到 {self._cfg('size_mb')!r}") from None
        if size_mb < 1 or size_mb > 8192:
            raise RuntimeError(f"size_mb 必须在 1..8192，得到 {size_mb}")
        return size_mb

    def _resolve_seed(self) -> Optional[int]:
        raw = self._cfg("seed")
        if raw is None:
            return None
        try:
            seed = int(str(raw), 0)
        except (TypeError, ValueError):
            raise RuntimeError(f"seed 必须是整数，得到 {raw!r}") from None
        if seed < 0:
            raise RuntimeError(f"seed 不能为负，得到 {seed}")
        return seed

    def _resolve_bool(self, key: str, default: bool) -> bool:
        value = self._cfg(key, default)
        if not isinstance(value, bool):
            raise RuntimeError(f"{key} 必须是 boolean，得到 {value!r}")
        return value

    # ---------------- run ----------------

    def run(self) -> Dict[str, Any]:
        self._ensure_params()
        env = self._read_env()
        self._verify_mode(env)
        (self.work_dir / f"{self.group}_env.txt").write_text(
            f"mode: {self.mode}\npattern: {self.pattern}\n"
            f"size_mb: {self.size_mb}\nseed: {self.seed}\n"
            f"defeat_same_filled: {self.defeat_same_filled}\n"
            f"zram_alg: {env['zram_alg']}\n"
            f"multi_pages_bypass: {env['bypass']}\n"
            f"thp16k: {env['thp16k']}\n", encoding="utf-8")

        tsv = self.work_dir / f"{self.group}.tsv"
        with tsv.open("w", encoding="utf-8") as f:
            f.write("group round pattern size_mb write_s pageout_s "
                    "orig_delta compr_delta huge_delta same_delta "
                    "zram_alg bypass thp16k\n")

        if self.stop_event.is_set():
            print(f"[{self.serial}] stop requested before bench, skip",
                  file=sys.stderr)
            return {"rounds_done": 0, "tsv": str(tsv)}

        # 一次进程跑完所有轮次：复用 bench 自己的 --rounds N 循环和轮间
        # MADV_DONTNEED 清理，避免 expf 每轮 fork/exec 与额外 adb 读取
        # （进程启动/退出和 adb 往返会混进轮间，污染 pageout 波动对比）。
        delay = float(getattr(self, "bench_start_delay_s", 0) or 0)
        out = transport.shell_root(
            self.serial, self._bench_command(),
            timeout_s=max(120, self.bench_rounds * 10) + int(delay),
            check=False)
        rows = self._parse_bench(out)
        if not rows:
            raise RuntimeError(
                f"bench returned no round lines "
                f"(bench_rounds={self.bench_rounds}):\n{out}")

        with tsv.open("a", encoding="utf-8") as f:
            for row in rows:
                f.write(f"{self.group} {row['round']} {self.pattern} "
                        f"{self.size_mb} {row['write_s']} "
                        f"{row['pageout_s']} {row['orig_delta']} "
                        f"{row['compr_delta']} {row['huge_delta']} "
                        f"{row['same_delta']} "
                        f"{env['zram_alg']} {env['bypass']} "
                        f"{env['thp16k']}\n")

        same_sum = 0
        for row in rows:
            try:
                same_sum += int(row["same_delta"])
            except (TypeError, ValueError):
                pass
        if same_sum > 0:
            print(f"[{self.serial}] WARN: pattern={self.pattern} 命中 zram "
                  f"same-filled 快路径 same_delta={same_sum} pages；"
                  f"这部分没有走压缩算法",
                  file=sys.stderr)

        rounds_done = len(rows)
        if rounds_done != self.bench_rounds:
            raise RuntimeError(
                f"bench incomplete: {rounds_done}/{self.bench_rounds} rounds; "
                f"output tail:\n{out[-500:]}")
        print(f"[{self.serial}] {self.group} bench done "
              f"bench_rounds={rounds_done} "
              f"mode={self.mode} pattern={self.pattern} "
              f"alg={env['zram_alg']} bypass={env['bypass']}",
              file=sys.stderr)
        return {"bench_rounds_done": rounds_done,
                "bench_rounds": self.bench_rounds,
                "tsv": str(tsv),
                "mode": self.mode, "pattern": self.pattern,
                "size_mb": self.size_mb, "seed": self.seed,
                "defeat_same_filled": self.defeat_same_filled,
                "zram_env": env}

    def _ensure_params(self) -> None:
        """prepare() 未跑时（单测/直接 run）补齐参数默认值。"""
        if not hasattr(self, "mode"):
            group = getattr(self, "group", None)
            if group is None:
                self.mode = self._resolve_mode()
            elif group in MODES:
                self.mode = group
            elif group in LEGACY_GROUP_MODE:
                self.mode = LEGACY_GROUP_MODE[group]
            else:
                raise RuntimeError(
                    f"bad group {group!r} (expect {GROUPS})")
        if not hasattr(self, "group"):
            self.group = str(self._cfg("group", self.mode))
        if not hasattr(self, "pattern"):
            self.pattern = self._resolve_pattern()
        if not hasattr(self, "size_mb"):
            self.size_mb = self._resolve_size_mb()
        if not hasattr(self, "seed"):
            self.seed = self._resolve_seed()
        if not hasattr(self, "defeat_same_filled"):
            self.defeat_same_filled = self._resolve_bool(
                "defeat_same_filled", False)
        if not hasattr(self, "bench_rounds"):
            self.bench_rounds = int(getattr(
                self, "rounds",
                self._cfg("bench_rounds", self._cfg("rounds", 100))))
        if not hasattr(self, "pin_cpu"):
            self.pin_cpu = str(self._cfg("pin_cpu", "0x80"))
        if not hasattr(self, "bench_remote"):
            self.bench_remote = str(self._cfg(
                "bench_remote", "/data/local/tmp/madvise_pagout_bench"))
        if not hasattr(self, "bench_pid_file"):
            self.bench_pid_file = str(
                self._cfg("bench_pid_file", "") or "").strip()
        if not hasattr(self, "bench_start_delay_s"):
            self.bench_start_delay_s = float(
                self._cfg("bench_start_delay_s", 0) or 0)

    @staticmethod
    def _current_token(text: str) -> str:
        tokens = (text or "").split()
        for token in tokens:
            if token.startswith("[") and token.endswith("]"):
                return token[1:-1]
        return tokens[0] if tokens else "?"

    def _read_env(self) -> Dict[str, str]:
        alg = transport.shell_root(
            self.serial, f"cat {ALG_PATH}", timeout_s=15, check=False)
        bypass = transport.shell_root(
            self.serial, f"cat {BYPASS_PATH}", timeout_s=15, check=False)
        thp = transport.shell_root(
            self.serial, f"cat {THP_16K}", timeout_s=15, check=False)
        return {"zram_alg": self._current_token(alg),
                "bypass": (bypass or "").strip() or "?",
                "thp16k": self._current_token(thp)}

    def _verify_mode(self, env: Dict[str, str]) -> None:
        expect = MODES[self.mode]
        got_thp = env["thp16k"]
        got_byp = env["bypass"]
        if got_thp != expect["thp16k"]:
            raise RuntimeError(
                f"mode={self.mode!r} 要求 thp16k={expect['thp16k']!r}，"
                f"实测 {got_thp!r}；检查 config.sysctl_nodes 的 mthp_16k")
        if got_byp != expect["bypass"]:
            raise RuntimeError(
                f"mode={self.mode!r} 要求 multi_pages_bypass="
                f"{expect['bypass']!r}，实测 {got_byp!r}；"
                f"检查 config.zram.multi_pages_bypass")

    def _bench_command(self) -> str:
        """bench 启动命令；有 pid_file/delay 时注入 wrapper。

        wrapper 先写 $$（exec 后 PID 不变），再 sleep，最后 exec bench：
        采样器只看到延迟窗口内已存在的 PID，负载还没开始，可以安全 attach。
        """
        base = (f"{self.bench_remote} --rounds {self.bench_rounds} "
                f"--size-mb {self.size_mb} --pattern {self.pattern}")
        if self.seed is not None:
            base += f" --seed {self.seed}"
        if self.defeat_same_filled:
            base += " --defeat-same-filled"
        pid_file = getattr(self, "bench_pid_file", "")
        delay = float(getattr(self, "bench_start_delay_s", 0) or 0)
        if not pid_file and delay <= 0:
            return f"taskset {self.pin_cpu} {base}"
        parts = []
        if pid_file:
            parts.append(f"echo $$ > {pid_file}")
        if delay > 0:
            parts.append(f"sleep {delay:g}")
        parts.append(f"exec {base}")
        return f"taskset {self.pin_cpu} sh -c '{'; '.join(parts)}'"

    def _read_multi_pages(self) -> str:
        return transport.shell_root(
            self.serial, f"cat {MP_STAT}", timeout_s=15,
            check=False).strip()

    # ---------------- framework stop ----------------

    def _framework_stop_enabled(self) -> bool:
        val = self._cfg("framework_stop", False)
        if not isinstance(val, bool):
            raise RuntimeError(
                f"framework_stop 必须是 boolean，得到 {val!r}")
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
        # 置位只用于 cleanup 判断；cleanup 不会 start framework。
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
        """micro-bench 结束后不恢复 framework。

        连续多个 micro-bench 必须保持 framework stopped，避免每组/每轮
        start 带来的后台负载和热状态变化；需要时由操作者手动 start。
        """
        if not getattr(self, "_framework_stop_active", False):
            return
        cmd = f"adb -s {self.serial} shell su -c start"
        print(f"[{self.serial}] framework left stopped; "
              f"manual start: {cmd}", file=sys.stderr)
        try:
            (self.out_dir / "framework_manual_start.txt").write_text(
                cmd + "\n", encoding="utf-8")
        except OSError:
            pass
        self._framework_stop_active = False

    def device_residuals(self, serial: str) -> List[str]:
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
        round 0 fill=X pageout=Y orig_delta=A compr_delta=B huge_delta=C same_delta=D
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
                "same_delta": vals.get("same_delta", "-1"),
                "mp_write_delta": vals.get("mp_write_delta", "-1"),
                "mp_write_partial_delta":
                    vals.get("mp_write_partial_delta", "-1"),
                "mp_failed_writes_delta":
                    vals.get("mp_failed_writes_delta", "-1"),
            })
        return rows

