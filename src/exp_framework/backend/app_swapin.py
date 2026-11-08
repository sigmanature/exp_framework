"""app_swapin 后端：真实应用 pageout -> 热启动 swapin 微基准。

流程（每轮一个完整进程生命周期，避免上一轮残留污染基线）：
  冷启动目标应用 -> 等 settle -> 回桌面
  baseline: am start -W 记录 TotalTime 与 pswpin
  回桌面 -> process_madvise(MADV_PAGEOUT) 换出目标进程 anon 页
  pageout : am start -W 记录 TotalTime 与 pswpin
  记录 anon / pageout 量 / 存活进程数，force-stop。

模式（backend.config.mode）决定 THP16K 与 zram multi_pages_bypass：
  4k            : THP16K=never,  bypass=1
  16k_bypass    : THP16K=always, bypass=1
  16k_no_bypass : THP16K=always, bypass=0

本后端不 stop framework，因为被测对象就是 Android 应用；prepare 会确保
system_server 已启动。zram 生命周期仍由 config.zram 管理。
"""
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from exp_framework import transport
from exp_framework.experiment.experiment import Experiment, register
from exp_framework.utils.stop_control import StopModel, StopSpec

MODES = {
    "4k": ("never", "1"),
    "16k_bypass": ("always", "1"),
    "16k_no_bypass": ("always", "0"),
}

THP_16K = "/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled"
BYPASS = "/proc/sys/vm/zram_multi_pages_bypass"
ZRAM_ALG = "/sys/block/zram0/comp_algorithm"
ZRAM_SWAP = "/dev/block/zram0"

DEFAULT_LOCK = {"little": 1328000, "mid": 1663000, "big": 2048000}
TOOLS = Path(__file__).resolve().with_name("app_tools")
REMOTE_PAGEOUT = "/data/local/tmp/pageout_pid"
REMOTE_PROBE = "/data/local/tmp/app_swapin_probe.sh"
STOP_TOKEN = "/data/local/tmp/app_swapin_probe.stop"
STOP_PIDFILE = "/data/local/tmp/app_swapin_probe.pid"

FW_START_TIMEOUT_S = 120


def _token(text: str) -> str:
    for tok in (text or "").split():
        if tok.startswith("[") and tok.endswith("]"):
            return tok[1:-1]
    parts = (text or "").split()
    return parts[0] if parts else "?"


@register("app_swapin")
class AppSwapin(Experiment):
    description = ("真实应用 pageout -> 热启动 swapin 微基准（WPS/虎牙等；"
                   "process_madvise MADV_PAGEOUT + am start -W）")
    requires_os = ("android",)
    params = {
        "mode": {
            "type": "string", "enum": list(MODES), "default": "4k",
            "description": "4k / 16k_bypass / 16k_no_bypass；同时设置 THP16K 与 zram bypass"},
        "package": {
            "type": "string", "default": "",
            "description": "目标应用包名，例如 cn.wps.moffice_eng / com.duowan.kiwi"},
        "activity": {
            "type": "string", "default": "",
            "description": "热启动组件；空 = 用 launcher activity 自动解析"},
        "rounds": {
            "type": "integer", "default": 10,
            "description": "每个 cell 的冷启动->baseline->pageout->热启动 轮数"},
        "settle_s": {
            "type": "number", "default": 8,
            "description": "冷启动后等待秒数"},
        "gap_s": {
            "type": "number", "default": 2,
            "description": "HOME 后到 am start 前的等待秒数"},
        "lock_freq": {
            "type": "object", "default": DEFAULT_LOCK,
            "description": "global_freq_lock 三档频率 {little,mid,big}；false 表示不锁"},
        "pageout_cc": {
            "type": "string", "default": "aarch64-linux-gnu-gcc",
            "description": "编译 pageout_pid 的交叉编译器"},
        "backend_lock_freq": {
            "type": "boolean", "default": False,
            "description": "true = 由本后端写 global_freq_lock；false = 交给 platform.lock_freq"},
        "bind_mode": {
            "type": "string", "default": "none",
            "enum": ["none", "main", "main_render", "all"],
            "description": "绑核方式：none / main / main_render / all（对目标应用所有进程）"},
        "bind_cpu": {
            "type": "integer", "default": 7,
            "description": "绑核目标 CPU 编号"},
        "bind_mask": {
            "type": "string", "default": "",
            "description": "CPU 亲和性掩码（十六进制，如 c0=CPU6-7、f0=CPU4-7）；非空时对应用所有线程生效，忽略 bind_mode"},
        "target_mb": {
            "type": "integer", "default": 0,
            "description": "pageout 目标实际换出量（MB）；0 = 扫全部 anon。达到目标即停止"},
    }

    def _cfg(self, key: str, default=None):
        return self.backend_config.get(key, default)

    def _int_cfg(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            val = int(self._cfg(key, default))
        except (TypeError, ValueError):
            raise RuntimeError(f"{key} 必须是整数，得到 {self._cfg(key)!r}")
        if val < lo or val > hi:
            raise RuntimeError(f"{key} 必须在 {lo}..{hi}，得到 {val}")
        return val

    # ---------------- prepare ----------------

    def prepare(self) -> Dict[str, Any]:
        self.mode = str(self._cfg("mode", "4k"))
        if self.mode not in MODES:
            raise RuntimeError(
                f"bad mode {self.mode!r} (expect {list(MODES)})")
        self.package = str(self._cfg("package", "") or "").strip()
        if not self.package or any(ch.isspace() for ch in self.package):
            raise RuntimeError(f"package 非法: {self.package!r}")
        self.activity = str(self._cfg("activity", "") or "").strip()
        self.rounds = self._int_cfg("rounds", 10, 1, 100)
        self.settle_s = float(self._cfg("settle_s", 8) or 8)
        self.gap_s = float(self._cfg("gap_s", 2) or 2)
        if self.settle_s < 0 or self.gap_s < 0:
            raise RuntimeError("settle_s/gap_s 不能为负")
        self.bind_mode = str(self._cfg("bind_mode", "none"))
        if self.bind_mode not in ("none", "main", "main_render", "all"):
            raise RuntimeError(
                f"bad bind_mode {self.bind_mode!r} "
                "(expect none/main/main_render/all)")
        self.bind_cpu = self._int_cfg("bind_cpu", 7, 0, 7)
        self.bind_mask = str(self._cfg("bind_mask", "") or "").strip().lower()
        if self.bind_mask:
            try:
                int(self.bind_mask, 16)
            except ValueError:
                raise RuntimeError(
                    f"bind_mask 必须是十六进制，得到 {self.bind_mask!r}")
        self.backend_lock_freq = bool(self._cfg("backend_lock_freq", False))
        self.target_mb = self._int_cfg("target_mb", 0, 0, 8192)

        residual_cmd = (
            f"P=$(cat {STOP_PIDFILE} 2>/dev/null); "
            'if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then '
            'echo "probe pid=$P"; fi; '
            f"pidof {self.package} | sed 's/^/app pid=/'")
        self.stop_model = StopModel(
            self.serial,
            StopSpec(token=STOP_TOKEN, pidfile=STOP_PIDFILE,
                     residual_cmd=residual_cmd, grace_s=5.0,
                     poll_s=0.5, use_root=True),
            log=lambda msg: print(msg, file=sys.stderr))
        transport.shell_root(
            self.serial, f"rm -f {STOP_TOKEN} {STOP_PIDFILE}",
            timeout_s=15, check=False)

        framework_rounds = int(self.global_config.get("rounds", 1) or 1)
        if framework_rounds != 1:
            raise RuntimeError(
                "app_swapin 是 micro-bench：顶层 config.rounds 必须为 1；"
                "内部轮数用 backend.config.rounds")

        self._ensure_framework()
        self._push_tools()
        freq_fields = self._lock_freq()

        print(f"[{self.serial}] app_swapin mode={self.mode} "
              f"pkg={self.package} rounds={self.rounds} "
              f"settle={self.settle_s:g}s gap={self.gap_s:g}s "
              f"(zram/THP 在 run 前设置并回读)", file=sys.stderr)
        return {"mode": self.mode, "package": self.package,
                "activity": self.activity or "(auto)", "rounds": self.rounds,
                "settle_s": self.settle_s, "gap_s": self.gap_s,
                "bind_mode": self.bind_mode, "bind_cpu": self.bind_cpu,
                "bind_mask": self.bind_mask, "target_mb": self.target_mb,
                "freq_lock": freq_fields}

    def _ensure_framework(self) -> None:
        pid = transport.shell_root(
            self.serial, "pidof system_server", timeout_s=15,
            check=False).strip()
        if pid:
            transport.shell_root(
                self.serial, "wm dismiss-keyguard", timeout_s=15,
                check=False)
            return
        print(f"[{self.serial}] system_server absent -> start framework",
              file=sys.stderr)
        transport.shell_root(self.serial, "start", timeout_s=30, check=False)
        for _ in range(FW_START_TIMEOUT_S // 2):
            if self.stop_event.is_set():
                raise RuntimeError("stop requested while starting framework")
            pid = transport.shell_root(
                self.serial, "pidof system_server", timeout_s=15,
                check=False).strip()
            if pid:
                break
            time.sleep(2)
        else:
            raise RuntimeError("framework 启动超时：system_server 未出现")
        transport.shell_root(
            self.serial, "wm dismiss-keyguard", timeout_s=15, check=False)
        time.sleep(2)

    def _push_tools(self) -> None:
        src = TOOLS / "pageout_pid.c"
        out = self.work_dir / "pageout_pid"
        cc = (os.environ.get("APP_SWAPIN_CC")
              or str(self._cfg("pageout_cc", "") or "")
              or "aarch64-linux-gnu-gcc")
        try:
            subprocess.run([cc, "-O2", "-static", "-o", str(out), str(src)],
                           check=True, capture_output=True, text=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = getattr(exc, "stderr", "") or str(exc)
            raise RuntimeError(f"pageout_pid 编译失败 ({cc}): {detail}") from exc
        transport.push(self.serial, str(out), REMOTE_PAGEOUT, check=True)
        transport.shell_root(
            self.serial, f"chmod 755 {REMOTE_PAGEOUT}", timeout_s=15,
            check=False)
        transport.push(self.serial, str(TOOLS / "app_swapin_probe.sh"),
                       REMOTE_PROBE, check=True)
        transport.shell_root(
            self.serial, f"chmod 755 {REMOTE_PROBE}", timeout_s=15,
            check=False)

    def _apply_mode(self) -> None:
        thp, bypass = MODES[self.mode]
        transport.shell_root(
            self.serial,
            f"echo {thp} > {THP_16K}; echo {bypass} > {BYPASS}",
            timeout_s=15, check=False)

    def _read_env(self) -> Dict[str, str]:
        thp = transport.shell_root(
            self.serial, f"cat {THP_16K}", timeout_s=15, check=False)
        byp = transport.shell_root(
            self.serial, f"cat {BYPASS}", timeout_s=15, check=False)
        alg = transport.shell_root(
            self.serial, f"cat {ZRAM_ALG}", timeout_s=15, check=False)
        swaps = transport.shell_root(
            self.serial, "cat /proc/swaps", timeout_s=15, check=False)
        return {"thp16k": _token(thp),
                "bypass": (byp or "").strip() or "n/a",
                "zram_alg": _token(alg), "swaps": swaps or ""}

    def _verify_env(self, env: Dict[str, str]) -> None:
        thp, bypass = MODES[self.mode]
        if env["thp16k"] != thp:
            raise RuntimeError(
                f"mode={self.mode} 要求 thp16k={thp}，实际 {env['thp16k']}")
        if env["bypass"] != bypass:
            raise RuntimeError(
                f"mode={self.mode} 要求 bypass={bypass}，实际 {env['bypass']}")
        expect_alg = ((self.global_config.get("zram") or {})
                      .get("comp_algorithm"))
        if expect_alg and env["zram_alg"] != expect_alg:
            raise RuntimeError(
                f"zram 算法不一致：config={expect_alg}，"
                f"实际 {env['zram_alg']}")
        if ZRAM_SWAP not in env["swaps"]:
            raise RuntimeError(
                f"zram swap 未启用：/proc/swaps 里没有 {ZRAM_SWAP}")

    def _lock_freq(self) -> Dict[str, Any]:
        lf = self._cfg("lock_freq", DEFAULT_LOCK)
        if lf is False:
            print(f"[{self.serial}] WARN: lock_freq=false，频率不受控",
                  file=sys.stderr)
            return {"locked": False}
        if not isinstance(lf, dict):
            raise RuntimeError(f"lock_freq 必须是对象或 false，得到 {lf!r}")
        missing = [k for k in ("little", "mid", "big") if k not in lf]
        if missing:
            raise RuntimeError(f"lock_freq 缺 {missing}")
        if self.backend_lock_freq:
            parts = []
            for cpus, key in (((0, 1, 2, 3), "little"),
                              ((4, 5), "mid"), ((6, 7), "big")):
                for cpu in cpus:
                    parts.append(
                        f"echo {int(lf[key])} > "
                        f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/"
                        "global_freq_lock 2>/dev/null")
            transport.shell_root(
                self.serial, "; ".join(parts), timeout_s=20, check=False)
        else:
            print(f"[{self.serial}] backend_lock_freq=false："
                  f"只回读 platform.lock_freq 的结果", file=sys.stderr)

        got = {}
        for cpu in (0, 4, 6, 7):
            got[f"cpu{cpu}"] = transport.shell_root(
                self.serial,
                f"cat /sys/devices/system/cpu/cpu{cpu}/cpufreq/"
                "global_freq_lock", timeout_s=15, check=False).strip()
        print(f"[{self.serial}] lock_freq readback: "
              f"cpu0={got['cpu0']} cpu4={got['cpu4']} "
              f"cpu6={got['cpu6']} cpu7={got['cpu7']} "
              f"(want {lf['little']}/{lf['mid']}/{lf['big']})",
              file=sys.stderr)
        for cpu, key in ((0, "little"), (4, "mid"), (6, "big"),
                         (7, "big")):
            want = str(int(lf[key]))
            val = got[f"cpu{cpu}"]
            if val and val != want:
                if self.backend_lock_freq:
                    raise RuntimeError(
                        f"cpu{cpu} 锁频失败：want={want} got={val}")
                print(f"[{self.serial}] WARN: cpu{cpu} freq={val} "
                      f"!= want {want}（platform lock 可能没开）",
                      file=sys.stderr)
        return {"locked": self.backend_lock_freq, **got}

    # ---------------- run ----------------

    def run(self) -> Dict[str, Any]:
        suffix = self.package.replace(".", "_")
        tsv = self.work_dir / f"app_swapin_{suffix}_{self.mode}.tsv"
        header = ("round pkg mode zram_alg bypass thp16k anon_kb base_ms "
                  "po_ms delta_ms base_pswpin po_pswpin pageout_kb alive npid "
                  "bind_mode bind_cpu bind_mask target_mb\n")
        tsv.write_text(header, encoding="utf-8")
        rounds_done = 0
        rows: List[Dict[str, str]] = []
        self._apply_mode()
        env = self._read_env()
        self._verify_env(env)
        self.env = env

        for r in range(1, self.rounds + 1):
            if self.stop_event.is_set():
                break
            transport.shell_root(
                self.serial, f"rm -f {STOP_TOKEN} {STOP_PIDFILE}",
                timeout_s=15, check=False)
            act = self.activity or ""
            cmd = (f"sh {REMOTE_PROBE} {self.package} "
                   f"{self.settle_s:g} {self.gap_s:g} '{act}' "
                   f"{self.bind_mode} {self.bind_cpu} '{self.bind_mask}' "
                   f"{self.target_mb}")
            timeout_s = max(120, int(self.settle_s + self.gap_s * 4 + 60))
            out = transport.shell_root(
                self.serial, cmd, timeout_s=timeout_s, check=False)
            (self.work_dir / f"round_{r:02d}.log").write_text(
                out or "", encoding="utf-8")
            vals = self._parse(out)
            if not vals:
                raise RuntimeError(
                    f"round {r}: 没有 APP_SWAPIN_RESULT 行；输出尾部：\n"
                    f"{(out or '')[-500:]}")
            base_ms = int(vals.get("base_ms", -1))
            po_ms = int(vals.get("po_ms", -1))
            delta = po_ms - base_ms if base_ms >= 0 and po_ms >= 0 else -1
            row = {
                "round": str(r), "pkg": self.package, "mode": self.mode,
                "anon_kb": vals.get("anon_kb", "-1"),
                "base_ms": str(base_ms), "po_ms": str(po_ms),
                "delta_ms": str(delta),
                "base_pswpin": vals.get("base_pswpin", "-1"),
                "po_pswpin": vals.get("po_pswpin", "-1"),
                "pageout_kb": vals.get("pageout_kb", "-1"),
                "alive": vals.get("alive", "0"),
                "npid": vals.get("npid", "0"),
            }
            if int(row["po_pswpin"]) <= 0:
                print(f"[{self.serial}] WARN: round {r} launch pswpin=0，"
                      f"这一轮没有换入，delta 不可用", file=sys.stderr)
            with tsv.open("a", encoding="utf-8") as f:
                f.write(f"{row['round']} {row['pkg']} {row['mode']} "
                        f"{env.get('zram_alg', '?')} "
                        f"{env.get('bypass', '?')} "
                        f"{env.get('thp16k', '?')} "
                        f"{row['anon_kb']} {row['base_ms']} "
                        f"{row['po_ms']} {row['delta_ms']} "
                        f"{row['base_pswpin']} {row['po_pswpin']} "
                        f"{row['pageout_kb']} {row['alive']} "
                        f"{row['npid']} {self.bind_mode} "
                        f"{self.bind_cpu} {self.bind_mask} "
                        f"{self.target_mb}\n")
            rows.append(row)
            rounds_done += 1
            print(f"[{self.serial}] r{r}/{self.rounds} "
                  f"{self.package} {self.mode}: "
                  f"{row['base_ms']} -> {row['po_ms']} ms "
                  f"(delta {row['delta_ms']}), "
                  f"pswpin {row['po_pswpin']}, "
                  f"pageout {int(row['pageout_kb']) // 1024} MB",
                  file=sys.stderr)

        if rounds_done != self.rounds:
            raise RuntimeError(
                f"app_swapin incomplete: {rounds_done}/{self.rounds} rounds")

        return {"rounds_done": rounds_done, "tsv": str(tsv),
                "pkg": self.package, "mode": self.mode,
                "bind_mode": self.bind_mode, "bind_cpu": self.bind_cpu,
                "bind_mask": self.bind_mask, "target_mb": self.target_mb,
                "rows": rows}

    @staticmethod
    def _parse(out: str) -> Dict[str, str]:
        for line in (out or "").splitlines():
            if not line.startswith("APP_SWAPIN_RESULT "):
                continue
            vals = {}
            for tok in line.split()[1:]:
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    vals[k] = v
            return vals
        return {}

    # ---------------- cleanup ----------------

    def cleanup(self) -> None:
        if getattr(self, "stop_model", None) is not None:
            try:
                self.stop_model.cleanup(grace_s=5.0)
            except Exception as exc:
                print(f"[{self.serial}] WARN: stop_model.cleanup: {exc}",
                      file=sys.stderr)
        pkg = getattr(self, "package", "")
        if pkg:
            transport.shell_root(
                self.serial, f"am force-stop {pkg}", timeout_s=30,
                check=False)
        transport.shell_root(
            self.serial,
            "; ".join(
                f"echo 0 > /sys/devices/system/cpu/cpu{i}/cpufreq/"
                "global_freq_lock 2>/dev/null" for i in range(8)),
            timeout_s=15, check=False)
