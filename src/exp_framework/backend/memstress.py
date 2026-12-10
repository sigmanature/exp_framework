"""memstress 实验后端：app 冷启动压力循环。

私有逻辑：包解析/活动解析、设备端 cycle runner 生成与推送、完成轮询、
产物拉取与 cycle_timing/launch gate 解析。
采样/设备准备/信号清理全部由前端框架提供。
"""
import json
import os
import random
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Dict, Any, List, Optional, Sequence

from exp_framework import transport
from exp_framework.transport.adb import start_logcat_stream
from exp_framework.utils.signal_utils import sleep_interruptible

from exp_framework.experiment.experiment import Experiment, register
from .memstress_parse import parse_launch_types, write_lmkd_summary


# ---------------- 包/活动解析（memstress 私有） ----------------

def validate_packages(serial: str, pkgs: Sequence[str]) -> List[str]:
    """返回设备上已安装的包子集。"""
    out = transport.shell(serial, "pm list packages", timeout_s=30, check=False)
    installed = set()
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            installed.add(line.split(":", 1)[1])
    return [p for p in pkgs if p in installed]


def _extract_component_from_line(line: str, pkg: str) -> Optional[str]:
    for token in line.split():
        if "/" not in token:
            continue
        token = token.rstrip(":")
        if (token.startswith(pkg + "/") or token.startswith(pkg + ".")
                or token.startswith(pkg + "$")):
            return token
        if re.match(r"^[A-Za-z0-9_.]+/", token):
            return token
    return None


def _resolve_activity_from_dumpsys(output: str, pkg: str) -> Optional[str]:
    lines = output.splitlines()
    for index, raw_line in enumerate(lines):
        if "android.intent.action.MAIN:" not in raw_line:
            continue
        search_end = min(len(lines), index + 80)
        candidate: Optional[str] = None
        for next_line in lines[index + 1:search_end]:
            stripped = next_line.strip()
            if not stripped:
                continue
            if stripped.endswith(":") and not stripped.startswith("Category:"):
                break
            extracted = _extract_component_from_line(stripped, pkg)
            if extracted is not None:
                candidate = extracted
                continue
            if (candidate is not None
                    and 'Category: "android.intent.category.LAUNCHER"' in stripped):
                return candidate
    return None


def resolve_activity(serial: str, pkg: str) -> Optional[str]:
    """解析包的 LAUNCHER 组件（多级回退）。"""
    out = transport.shell(serial, f"pm resolve-activity --brief {pkg}",
                    timeout_s=10, check=False)
    for line in out.splitlines():
        line = line.strip()
        if "/" in line and not line.startswith("Error"):
            return line
    out2 = transport.shell(
        serial,
        f"cmd package resolve-activity --brief -a android.intent.action.MAIN "
        f"-c android.intent.category.LAUNCHER {pkg}",
        timeout_s=10, check=False)
    for line in out2.splitlines():
        line = line.strip()
        if "/" in line:
            return line
    out3 = transport.shell(serial, f"dumpsys package {pkg}", timeout_s=20,
                     check=False)
    resolved = _resolve_activity_from_dumpsys(out3, pkg)
    if resolved is not None:
        return resolved
    return None



# ---------------- 设备端 cycle runner 脚本生成 ----------------

def _generate_device_cycle_script(
    *,
    packages: List[str],
    components: List[str],
    max_cycles: int,
    burst_size: int,
    hold_ms: int,
    launch_gap_ms: int,
    cycle_sleep_ms: int,
    seed: Optional[int],
    mode: str,
    home_after_launch: bool = True,
    home_before_launch: bool = False,
    pre_launch_settle_ms: int = 300,
    post_home_cmd: str = "",
    float_extras: Dict[str, float],
    stop_path: str = "/data/local/tmp/memstress_stop",
) -> str:
    """生成设备端 memstress cycle 脚本（Android sh）。"""
    extras_args = ""
    for k, v in float_extras.items():
        extras_args += " --ef " + shlex.quote(k) + " " + shlex.quote(f"{v:.8g}")

    # home_after_launch=False -> launch 后不切走（配合大 hold_ms 等价 memory_test
    # 的“启动后停留 N 秒”：让本次启动的内存申请走完一轮回收，测稳态而非瞬时冲刷）。
    home_cmd = ("input keyevent KEYCODE_HOME >/dev/null 2>&1"
                if home_after_launch else "true  # home_after_launch=false")

    # HOME 之后的可选设备端命令（例如 echo 1 > /sys/block/zram0/compact）。
    # 只在 am start 成功且 home_after_launch=true 的分支执行；命令以 root 运行。
    # 每次执行把 (cycle, pos, pkg, wall_ns, rc) 追加到 post_home.tsv。
    post_home_block = """if [ -n "$POST_HOME_CMD" ]; then
      _ph0=$(date +%s%N)
      eval "$POST_HOME_CMD"
      _phrc=$?
      _ph1=$(date +%s%N)
      printf '%s\\t%s\\t%s\\t%s\\t%s\\n' "$cycle" "$pos" "$_pkg" "$((_ph1-_ph0))" "$_phrc" >> "$POST_HOME_LOG"
    fi"""

    # home_before_launch=True -> 每次 launch 前把前台归零（HOME）+ 关系统弹窗。
    # 动机：不按 HOME 时，上一个 app 的欢迎/插件页或系统授权弹窗会占着前台，
    # 导致本次 am start -W 等不到目标 Activity resumed -> 10s 超时（实测
    # mobileqq 被微信 com.tencent.mm/.plugin.account.ui.WelcomeActivity 挡住）。
    # 因为 HOME 在 launch *之前*，launch 之后的 hold_ms 驻留语义不受影响。
    pre_launch_cmd = (
        "input keyevent KEYCODE_HOME >/dev/null 2>&1\n"
        "    am broadcast -a android.intent.action.CLOSE_SYSTEM_DIALOGS "
        ">/dev/null 2>&1\n"
        "    sleep_ms $PRE_LAUNCH_MS"
    ) if home_before_launch else "true  # home_before_launch=false"

    # seed 为 None -> 顺序启动：每 cycle 取连续 burst_size 个，跨到末尾环绕。
    # 否则保持历史行为：persistent random.Random(seed) 每 cycle 洗牌取前 burst_size。
    cycle_cases: List[str] = []
    if seed is None:
        n = len(components)
        step = max(1, burst_size)
        for cycle in range(1, max_cycles + 1):
            start = ((cycle - 1) * step) % n
            selected = [components[(start + k) % n] for k in range(step)]
            argv = " ".join(shlex.quote(comp) for comp in selected)
            cycle_cases.append(f"  {cycle}) set -- {argv} ;;")
    else:
        rng = random.Random(seed)
        for cycle in range(1, max_cycles + 1):
            order = list(components)
            rng.shuffle(order)
            selected = order[:max(1, burst_size)]
            argv = " ".join(shlex.quote(comp) for comp in selected)
            cycle_cases.append(f"  {cycle}) set -- {argv} ;;")
    cycle_case_body = "\n".join(cycle_cases)

    script = f"""#!/system/bin/sh
# Auto-generated memstress cycle runner
echo -1000 > /proc/self/oom_score_adj

SELF=/data/local/tmp/runner_self.log
echo "start pid=$$ adj=$(cat /proc/self/oom_score_adj 2>/dev/null) ppid=$PPID up=$(awk '{{print $1}}' /proc/uptime)" >> "$SELF"
echo $$ > /data/local/tmp/memstress_pid
trap 'echo "trap EXIT up=$(cat /proc/uptime)" >> "$SELF"' EXIT
trap 'echo "trap TERM/INT up=$(cat /proc/uptime)" >> "$SELF"; echo "terminated_by_signal up=$(cat /proc/uptime)" > "$DONE"; exit 143' TERM INT

LOG=/data/local/tmp/memstress_cycles.tsv
EVENTS=/data/local/tmp/memstress_events.tsv
LTYPES=/data/local/tmp/memstress_launch_types.tsv
LMETRICS=/data/local/tmp/memstress_launch_metrics.tsv
RMETRICS=/data/local/tmp/memstress_launch_rss.tsv
POST_HOME_LOG=/data/local/tmp/memstress_post_home.tsv
WEND=/data/local/tmp/memstress_workload_end
DONE=/data/local/tmp/memstress_done
POST_HOME_CMD={shlex.quote(post_home_cmd)}
STOP={shlex.quote(stop_path)}
rm -f "$LOG" "$EVENTS" "$LTYPES" "$LMETRICS" "$RMETRICS" "$POST_HOME_LOG" "$WEND" "$DONE" /data/local/tmp/hang_snapshot.log
if [ -e "$STOP" ]; then echo "stopped_before_start" > "$DONE"; exit 143; fi

MAX_CYCLES={max_cycles}
BURST_SIZE={burst_size}
HOLD_MS={hold_ms}
LAUNCH_GAP_MS={launch_gap_ms}
PRE_LAUNCH_MS={pre_launch_settle_ms}
CYCLE_SLEEP_MS={cycle_sleep_ms}
SEED={seed}
MODE={shlex.quote(mode)}

sanitize_one_line() {{
  printf '%s' "$1" | tr '\\015\\012\\011' '   ' | cut -c 1-400
}}

sleep_ms() {{
  # local 是关键：POSIX sh 无函数作用域，而 sleep_ms_check() 会调用本函数。
  # 两边任一变量同名（如 `ms`/`_ms`）都会被内层赋值清掉，5s 直接退化成
  # 一次 200ms（实测踩过两次，第二次是"都改名成 _ms"仍同名）。
  local _wait_ms=$1
  [ "$_wait_ms" -le 0 ] && return 0
  if command -v usleep >/dev/null 2>&1; then
    usleep $((_wait_ms * 1000))
    return $?
  fi
  if command -v toybox >/dev/null 2>&1; then
    toybox usleep $((_wait_ms * 1000))
    return $?
  fi
  echo "missing_usleep ms=$_wait_ms" >> "$EVENTS"
  return 97
}}

# 读进程累计 minflt/majflt/utime/stime（utime/stime 单位=clock tick, 100Hz）
# 输出: "minflt majflt utime stime"（pid 不存在则全 0）
procstat() {{
  [ -z "$1" ] && {{ echo "0 0 0 0"; return 0; }}
  _s=$(cat /proc/$1/stat 2>/dev/null) || {{ echo "0 0 0 0"; return 0; }}
  _r=${{_s#*) }}
  set -- $_r
  echo "${{8:-0}} ${{10:-0}} ${{12:-0}} ${{13:-0}}"
}}

# 读进程驻留内存: "rss_kb hwm_kb pss_kb"（PSS 需要 root，读不到填 0）
procmem() {{
  [ -z "$1" ] && {{ echo "0 0 0"; return 0; }}
  _st=$(cat /proc/$1/status 2>/dev/null)
  _rss=$(echo "$_st" | awk '/^VmRSS:/ {{print $2}}')
  _hwm=$(echo "$_st" | awk '/^VmHWM:/ {{print $2}}')
  _pss=$(awk '/^Pss:/ {{print $2}}' /proc/$1/smaps_rollup 2>/dev/null | head -1)
  echo "${{_rss:-0}} ${{_hwm:-0}} ${{_pss:-0}}"
}}

# sleep in 200ms slices, aborting as soon as STOP appears
sleep_ms_check() {{
  local _left_ms=$1 _slice_ms=200
  [ "$_left_ms" -le 0 ] && return 0
  while [ "$_left_ms" -gt 0 ]; do
    [ -e "$STOP" ] && {{ echo "stopped cycle=$cycle" > "$DONE"; exit 143; }}
    if [ "$_left_ms" -ge "$_slice_ms" ]; then
      sleep_ms "$_slice_ms" || return $?
      _left_ms=$((_left_ms - _slice_ms))
    else
      sleep_ms "$_left_ms" || return $?
      _left_ms=0
    fi
  done
}}

if [ "$MODE" != "launch_only" ]; then
  echo "unsupported_mode=$MODE" > "$DONE"
  exit 96
fi

total_ok=0
total_err=0
# am start -W 汇总：SUM_UP=uptime 墙钟累加(s)，SUM_TT=am -W 自报 TotalTime 累加(ms)
SUM_UP=0.00
SUM_TT=0
SUM_TT_N=0

for cycle in $(seq 1 $MAX_CYCLES); do
  [ -e "$STOP" ] && {{ echo "stopped cycle=$cycle" > "$DONE"; exit 143; }}
  echo "hb cycle=$cycle up=$(awk '{{print $1}}' /proc/uptime)" >> "$SELF"
  cycle_start_ts=$(awk '{{print $1}}' /proc/uptime)
  human_ts=$(date '+%Y-%m-%d %H:%M:%S')

  case "$cycle" in
{cycle_case_body}
  *) set -- ;;
  esac

  ok=0
  err=0
  pos=0
  total_this_cycle=$#

  for comp in "$@"; do
    [ -e "$STOP" ] && {{ echo "stopped cycle=$cycle" > "$DONE"; exit 143; }}
    pos=$((pos + 1))
    AM_OUT=/data/local/tmp/am_last.out
    rm -f "$AM_OUT"
    # cold/hot 判定：以 PID 是否存在为准（不改设备状态），与同事口径一致。
    # 收益（大页）应主要体现在 cold 启动上，必须把两类分开看。
    _pkg=${{comp%/*}}
    if [ -n "$(pidof "$_pkg" 2>/dev/null)" ]; then _ltype=hot; else _ltype=cold; fi
    _pid0=$(pidof "$_pkg" 2>/dev/null | head -1)
    {pre_launch_cmd}
    # 计时窗口只包住 am start -W：pre-launch 的 settle/置前台属于环境准备，
    # 不能算进启动耗时（否则 45s settle 会让 elapsed 变成 48s）。
    ts_start=$(awk '{{print $1}}' /proc/uptime)
    timeout 10 am start -W -n "$comp"{extras_args} > "$AM_OUT" 2>&1
    rc=$?
    output=$(cat "$AM_OUT" 2>/dev/null)
    if [ $rc -eq 124 ]; then
      # am start hung: take a targeted state snapshot (who blocks the launch),
      # nudge the UI once (mimics a finger touch), then move on immediately.
      ts_timeout=$(awk '{{print $1}}' /proc/uptime)
      comp_pkg=${{comp%/*}}
      echo "=== cycle=$cycle comp=$comp hang @${{ts_timeout}}s ===" >> /data/local/tmp/hang_snapshot.log
      DUMPSYS_OUT=/data/local/tmp/dump_act.txt
      DMESG_OUT=/data/local/tmp/dmesg.txt
      timeout 5 dumpsys activity activities > "$DUMPSYS_OUT" 2>/dev/null
      timeout 5 dmesg > "$DMESG_OUT" 2>/dev/null
      {{ echo ---pidof---; pidof "$comp_pkg" 2>/dev/null; echo ---proc-stat---; ps -A -o PID,STAT,NAME 2>/dev/null | awk -v p="$comp_pkg" '$3 ~ p {{print}}'; echo ---resumed---; awk '/mResumedActivity|mFocusedApp/ {{print}}' "$DUMPSYS_OUT"; echo ---dropbox-anr---; ls -t /data/system/dropbox 2>/dev/null | head -5; echo ---dmesg---; tail -10 "$DMESG_OUT"; }} >> /data/local/tmp/hang_snapshot.log 2>&1
      input keyevent KEYCODE_HOME >/dev/null 2>&1
      am broadcast -a android.intent.action.CLOSE_SYSTEM_DIALOGS >/dev/null 2>&1
      sleep 1
      ts_end=$(awk '{{print $1}}' /proc/uptime)
      elapsed=$(awk -v a="$ts_start" -v b="$ts_end" 'BEGIN {{printf "%.2f", b - a}}')
      printf '%s\ttimeout\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$comp" "$rc" "$elapsed" "$ts_start" "timeout10 nudged" >> "$EVENTS"
      continue
    fi
    ts_end=$(awk '{{print $1}}' /proc/uptime)
    elapsed=$(awk -v a="$ts_start" -v b="$ts_end" 'BEGIN {{printf "%.2f", b - a}}')
    # am start -W 自报的 TotalTime（ms），和上面的 uptime elapsed 分开累计
    _tt=$(printf '%s\n' "$output" | awk -F: '/TotalTime/ {{gsub(/[^0-9]/,"",$2); print $2; exit}}')
    [ -z "$_tt" ] && _tt=0
    # 第 7 列 = am TotalTime（ms，AMS 首帧口径）；旧产物只有前 6 列。
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$pos" "$comp" "$_ltype" "$ts_start" "$elapsed" "$_tt" >> "$LTYPES"
    SUM_UP=$(awk -v a="$SUM_UP" -v b="$elapsed" 'BEGIN {{printf "%.2f", a + b}}')
    SUM_TT=$(awk -v a="$SUM_TT" -v b="$_tt" 'BEGIN {{printf "%.0f", a + b}}')
    [ "$_tt" -gt 0 ] && SUM_TT_N=$((SUM_TT_N + 1))
    _pid1=$(pidof "$_pkg" 2>/dev/null | head -1)
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$pos" "$_pkg" "$_ltype" post_launch "${{_pid1:-0}}" "$(procstat "${{_pid1:-}}")" "$elapsed" >> "$LMETRICS"
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$pos" "$_pkg" "$_ltype" post_launch "$(procmem "${{_pid1:-}}")" >> "$RMETRICS"
    bad=0
    is_timeout=0
    case "$output" in
      *"Error:"*|*"Exception"*|*"not found"*|*"does not exist"*|*"result="*) bad=1 ;;
      *"Status: timeout"*|*"ANR"*|*"not responding"*) is_timeout=1 ;;
    esac
    if [ $rc -eq 0 ] && [ $bad -eq 0 ] && [ $is_timeout -eq 0 ]; then
      ok=$((ok+1))
      printf '%s\tok\t%s\t%s\t%s\t%s\t\n' "$cycle" "$comp" "$rc" "$elapsed" "$ts_start" >> "$EVENTS"
      if ! sleep_ms_check "$HOLD_MS"; then
        echo "missing_sleep_helper hold_ms=$HOLD_MS" > "$DONE"
        exit 97
      fi
      printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$pos" "$_pkg" "$_ltype" post_dwell "${{_pid1:-0}}" "$(procstat "${{_pid1:-}}")" "$elapsed" >> "$LMETRICS"
      printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$pos" "$_pkg" "$_ltype" post_dwell "$(procmem "${{_pid1:-}}")" >> "$RMETRICS"
      {home_cmd}
      {post_home_block}
    elif [ $is_timeout -eq 1 ]; then
      msg=$(sanitize_one_line "$output")
      printf '%s\ttimeout\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$comp" "$rc" "$elapsed" "$ts_start" "$msg" >> "$EVENTS"
    else
      err=$((err+1))
      msg=$(sanitize_one_line "$output")
      printf '%s\terror\t%s\t%s\t%s\t%s\t%s\n' "$cycle" "$comp" "$rc" "$elapsed" "$ts_start" "$msg" >> "$EVENTS"
    fi
    if [ $pos -lt $total_this_cycle ]; then
      if ! sleep_ms_check "$LAUNCH_GAP_MS"; then
        echo "missing_sleep_helper launch_gap_ms=$LAUNCH_GAP_MS" > "$DONE"
        exit 97
      fi
    fi
  done

  printf '%s\t%s\t%s\t%s\t%s\n' "$cycle" "$cycle_start_ts" "$human_ts" "$ok" "$err" >> "$LOG"

  total_ok=$((total_ok + ok))
  total_err=$((total_err + err))

  if [ $err -gt 0 ] || [ $ok -eq 0 ]; then
    echo "failed_launch_gate cycle=$cycle ok=$ok err=$err" > "$DONE"
    exit 11
  fi

  if [ $cycle -lt $MAX_CYCLES ]; then
    if ! sleep_ms_check "$CYCLE_SLEEP_MS"; then
      echo "missing_sleep_helper cycle_sleep_ms=$CYCLE_SLEEP_MS" > "$DONE"
      exit 97
    fi
  fi
done

awk '{{print $1}}' /proc/uptime > "$WEND"

# ---- am start -W 汇总：uptime 墙钟 vs am -W 自报 TotalTime ----
_ratio=$(awk -v u="$SUM_UP" -v t="$SUM_TT" 'BEGIN {{ if (t > 0) printf "%.2f", u * 1000 / t; else print "n/a" }}')
{{
  echo "=== am start -W timing summary ==="
  echo "launches_with_totaltime=$SUM_TT_N"
  echo "sum_uptime_elapsed_s=$SUM_UP"
  echo "sum_am_total_ms=$SUM_TT"
  echo "ratio_uptime_over_totaltime=$_ratio"
}} | tee /data/local/tmp/memstress_timing_summary.txt

echo "total_cycles=$MAX_CYCLES total_ok=$total_ok total_err=$total_err" > "$DONE"
"""
    return script


# ---------------- memstress 后端 ----------------

@register("memstress")
class Memstress(Experiment):
    description = "app 冷启动压力循环（包解析、设备端 cycle runner、完成轮询、产物拉取）"
    requires_os = ("android",)
    params = {
        "packages": {
            "type": "array", "items": {"type": "string"}, "default": [],
            "description": "参与冷启动的应用包名列表（每 cycle 从中洗牌取 burst_size 个）"},
        "max_cycles": {
            "type": "integer", "default": 50,
            "description": "总 cycle 数；每个 cycle 启动 burst_size 个应用"},
        "burst_size": {
            "type": "integer", "default": 4,
            "description": "每 cycle 取几个应用冷启动"},
        "hold_ms": {
            "type": "integer", "default": 15,
            "description": "同一 cycle 内两次启动之间的 hold 毫秒"},
        "launch_gap_ms": {
            "type": "integer", "default": 15,
            "description": "同一 cycle 内 am start 的间隔毫秒"},
        "cycle_sleep_ms": {
            "type": "integer", "default": 1000,
            "description": "cycle 之间的间隔毫秒"},
        "pre_launch_settle_ms": {
            "type": "integer", "default": 300,
            "description": "每轮开始前静置毫秒"},
        "seed": {
            "type": "integer",
            "description": "洗牌随机种子；不写 = 每次随机"},
        "mode": {
            "type": "string", "enum": ["launch_only"], "default": "launch_only",
            "description": "负载模式（当前只支持 launch_only）"},
        "home_after_launch": {
            "type": "boolean", "default": True,
            "description": "启动后是否按 HOME 回桌面"},
        "home_before_launch": {
            "type": "boolean", "default": False,
            "description": "每次启动前是否先按 HOME"},
        "post_home_cmd": {
            "type": "string", "default": "",
            "description": "HOME 之后在设备端执行的命令（需要 home_after_launch=true；以 root 运行）。"
                           "空=不执行。例如 echo 1 > /sys/block/zram0/compact。"
                           "每个 trip 的 wall_ns/rc 记入 memstress/post_home.tsv"},
        "proact_keeper": {
            "type": "integer", "default": 0,
            "description": "每 100ms 写 compaction_proactiveness 的常驻进程；0=关闭，其他值=写入的 proactiveness"},
        "prefrag": {
            "type": "object", "default": {},
            "description": "打碎配置（enabled/mode=douyin|fragmem/app/buddy_threshold/max_swipes/gap_s/alloc_mb/chunk_kb/stride/killall_before/killall_only/lmkd_off/wifi_ssid/wifi_security）"},
        "adb_fail_timeout": {
            "type": "integer", "default": 5,
            "description": "adb 连续失败多少秒判定设备丢失"},
        "heartbeat_timeout_s": {
            "type": "integer", "default": 0,
            "description": "设备心跳超时秒数；0=不启用"},
        "stop_grace_s": {
            "type": "integer", "default": 5,
            "description": "停止时留给设备端收尾的宽限秒数"},
        "synthetic_vma_count_scale": {
            "type": "number", "default": 1.0,
            "description": "合成负载的 VMA 数量缩放（zz_mthp_vma_count_scale）"},
        "synthetic_anon_vma_size_scale": {
            "type": "number", "default": 1.0,
            "description": "合成负载的匿名 VMA 大小缩放（zz_mthp_anon_vma_size_scale）"},
        "synthetic_cow_pages_scale": {
            "type": "number", "default": 1.0,
            "description": "合成负载的 COW 页数缩放（zz_mthp_cow_pages_scale）"},
        "synthetic_filemap_size_scale": {
            "type": "number", "default": 1.0,
            "description": "合成负载的 filemap 大小缩放（zz_mthp_filemap_size_scale）"},
        "synthetic_dlopen_lib_count_scale": {
            "type": "number", "default": 1.0,
            "description": "合成负载的 dlopen 库数量缩放（zz_mthp_dlopen_lib_count_scale）"},
    }
    outputs = {
        "memstress/cycle_timing.json": "result", "memstress/cycle_timing.md": "result",
        "memstress/cycle_log.jsonl": "sample",
        "memstress/device_*.tsv": "sample", "memstress/launch_*.tsv": "sample",
        "memstress/launch_rss.tsv": "sample",
        "memstress/post_home.tsv": "sample",
        "memstress/lmkd_raw.txt": "sample",
        "memstress/lmkd_kills.tsv": "sample",
        "memstress/lmkd_summary.json": "result",
        "memstress/dumpsys_meminfo_start.txt": "sample", "memstress/workload_end.txt": "sample",
        "memstress/device_done.txt": "evidence", "memstress/hang_snapshot.log": "evidence",
        "memstress/launch_failures.txt": "evidence",
        "memstress/timing_summary.txt": "result",
        "memstress/runner_self.log": "log",
        "memstress/*.sh": "script",
        "memstress/resolved_activities.json": "config",
    }

    """app 冷启动压力实验：每 cycle 洗牌取 burst 个包启动。"""

    def _cfg(self, key: str, default=None):
        return self.backend_config.get(key, default)

    # ---- 进展探针（RunMonitor 用） ----

    def _device_progress_raw(self) -> tuple:
        """读设备端进展产物：events 行数 + 已完成 cycle 数。"""
        out = transport.shell_root(
            self.serial,
            "wc -l < /data/local/tmp/memstress_events.tsv 2>/dev/null; "
            "wc -l < /data/local/tmp/memstress_cycles.tsv 2>/dev/null",
            timeout_s=10, check=False).strip()
        lines = out.replace("\r\n", "\n").split("\n")
        ev = int(lines[0]) if len(lines) > 0 and lines[0].isdigit() else 0
        cy = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else 0
        return ev, cy

    def progress(self):
        """(单调计数, 摘要锚点)：events 行数推进 = 有工作进展。"""
        try:
            ev, cy = self._device_progress_raw()
        except Exception:
            return None
        return ev, f"cycle={cy}/{self._cfg('max_cycles', 10)}"

    def evidence(self, reason_code: str) -> List[str]:
        """progress_timeout 时最相关证据：hang_snapshot + events + runner_self。"""
        return ["hang_snapshot.log", "device_events.tsv", "runner_self.log"]

    # ---- proact_keeper：每 100ms 写 compaction_proactiveness 触发 proactive ----

    _PROACT_SH = "/data/local/tmp/proact_keep.sh"
    _PROACT_STOP = "/data/local/tmp/proact_keep_stop"

    def _start_proact_keeper(self) -> None:
        script = f"""#!/system/bin/sh
STOP={self._PROACT_STOP}
PID=/data/local/tmp/proact_keep_pid
rm -f "$STOP" "$PID"
echo $$ > "$PID"
while [ ! -e "$STOP" ]; do
  echo {self.proact_keeper} > /proc/sys/vm/compaction_proactiveness
  sleep 0.1
done
rm -f "$PID"
"""
        local = Path("/tmp/opencode/proact_keep.sh")
        local.write_text(script, encoding="utf-8")
        transport.push(self.serial, local, self._PROACT_SH, timeout_s=30)
        transport.shell_root(self.serial, f"chmod 755 {self._PROACT_SH}",
                                 timeout_s=15, check=False)
        transport.shell_root(
            self.serial,
            f"(setsid sh {self._PROACT_SH} </dev/null >/dev/null 2>&1 &)",
            timeout_s=15, check=False)

    def _stop_proact_keeper(self) -> None:
        transport.shell_root(self.serial, f"touch {self._PROACT_STOP}",
                                 timeout_s=15, check=False)
        deadline = time.time() + 15
        while time.time() < deadline:
            alive = transport.shell_root(
                self.serial,
                "pid=$(cat /data/local/tmp/proact_keep_pid 2>/dev/null); "
                "[ -n \"$pid\" ] && kill -0 $pid 2>/dev/null && echo ALIVE",
                timeout_s=15, check=False).strip()
            if "ALIVE" not in alive:
                break
            sleep_interruptible(self.stop_event, 1)
        transport.shell_root(
            self.serial, f"rm -f {self._PROACT_STOP} "
                         f"/data/local/tmp/proact_keep_pid",
            timeout_s=15, check=False)

    # ---- lmkd kill 采集：只收自己关心的 tag，负载窗口结束后立即停/解析 ----

    _LMKD_FILTERS = ("lowmemorykiller:V", "lmkd:V", "am_kill:I", "*:S")

    def _start_lmkd_capture(self) -> None:
        if getattr(self, "_lmkd_handle", None) is not None:
            return
        try:
            self._lmkd_handle = start_logcat_stream(
                self.serial, self.work_dir, clear_logcat=False,
                filename="lmkd_raw.txt", filters=self._LMKD_FILTERS)
            print(f"[{self.serial}] lmkd capture started", file=sys.stderr)
        except Exception as e:
            # 采集失败只影响 lmkd 统计，不该让整轮负载失败。
            self._lmkd_handle = None
            print(f"[{self.serial}] lmkd capture unavailable: {e}",
                  file=sys.stderr)

    def _stop_lmkd_capture(self, parse: bool = True) -> None:
        handle = getattr(self, "_lmkd_handle", None)
        self._lmkd_handle = None
        if handle is not None:
            try:
                handle.stop()
            except Exception as e:
                print(f"[{self.serial}] lmkd capture stop failed: {e}",
                      file=sys.stderr)
        raw_path = self.work_dir / "lmkd_raw.txt"
        if not parse or not raw_path.exists():
            return
        try:
            summary = write_lmkd_summary(raw_path, self.work_dir)
            print(f"[{self.serial}] lmkd kills={summary['lmkd']['total']} "
                  f"am_kill={summary['am_kill']['total']}", file=sys.stderr)
        except Exception as e:
            print(f"[{self.serial}] lmkd summary failed: {e}", file=sys.stderr)

    def cleanup(self) -> None:
        # 异常/取消路径下 run() 可能没走到解析点：兜底停流，避免 adb logcat 残留。
        self._stop_lmkd_capture(parse=False)
        super().cleanup()

    # ---- prepare：包/活动解析（平台命令式设备拉起由 platform 轴负责）----

    def prepare(self) -> Dict[str, Any]:
        packages = list(self._cfg("packages", []) or [])
        if not packages:
            raise RuntimeError("backend memstress: no packages in config")
        valid = []
        resolved: Dict[str, str] = {}
        for attempt in range(7):
            valid = validate_packages(self.serial, packages)
            skipped = [p for p in packages if p not in valid]
            resolved = {}
            for pkg in valid:
                comp = resolve_activity(self.serial, pkg)
                if comp:
                    resolved[pkg] = comp
            if resolved:
                break
            if attempt < 6:
                print(f"[{self.serial}] no launchable activities yet "
                      f"(attempt {attempt + 1}/7), retrying in 5s")
                sleep_interruptible(self.stop_event, 5)
        if skipped:
            print(f"[{self.serial}] skipped (not installed): {skipped}")
        for pkg in valid:
            if pkg not in resolved:
                print(f"[{self.serial}] could not resolve activity for {pkg}")
        if not resolved:
            raise RuntimeError("no launchable activities found")

        (self.work_dir / "resolved_activities.json").write_text(
            json.dumps(resolved, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        try:
            start_meminfo = transport.run(self.serial, "dumpsys meminfo", timeout_s=60,
                                          stop_event=self.stop_event)
            (self.work_dir / "dumpsys_meminfo_start.txt").write_text(
                start_meminfo.stdout or "", encoding="utf-8")
        except Exception:
            pass
        self._resolved = resolved
        return {"packages_resolved": resolved}

    # ---- precondition：打碎（prefrag 块配置时执行；调度模式由框架控制）----

    def precondition(self) -> Dict[str, Any]:
        """刷抖音打碎 buddy 内存（order2+ < threshold）。

        backend.config["prefrag"] 是"打碎内容"配置；调度时机（once/per_round）
        由框架层 config.config.precondition.mode 决定。
        流程：killall 清后台 → 临时关 kfragd/force_reclaim（不整理碎片，
        下一步 sysctl 自检会设回期望值）→ 网络开 → 刷抖音直到 order2+ <
        threshold（或 max_swipes 耗尽）→ 断网（冷启动等效飞行模式）。

        killall_only=True：只 killall + 断网（无抖音打碎——对照组：killall 后
        buddy 空闲是"最稳初始状态"）。
        lmkd_off：仅在显式配置 true 时关 lmkd（防它杀应用导致碎片反弹）；
        缺省/不写 = lmkd 保持开启（实验默认形态）。关过则由 platform 收尾
        （pixel teardown）恢复 start lmkd。
        返回 {"fragment": {...}} 供 manifest 记录当轮打碎结果。
        """
        pm = self._cfg("prefrag", {}) or {}
        if not pm.get("enabled"):
            return {}
        from exp_framework.utils.prefrag import (fragment_douyin_until,
                                           set_network)
        from exp_framework.utils import device_nodes as _dn

        if pm.get("killall_before", True):
            transport.shell(self.serial, "am kill-all || true",
                      timeout_s=15, check=False)
            time.sleep(2)

        if pm.get("mode") == "fragmem":
            from exp_framework.utils.fragmem_host import (push_fragmem,
                                                          start_fragmem)
            push_fragmem(self.serial)
            r = start_fragmem(
                self.serial,
                alloc_mb=int(pm.get("alloc_mb", 4000)),
                chunk_kb=int(pm.get("chunk_kb", 4)),
                stride=int(pm.get("stride", 2)),
                threshold=int(pm.get("buddy_threshold", 2000)),
                zone=str(pm.get("zone", "Normal")),
                min_order=2,
                timeout_s=int(pm.get("timeout_s", 120)))
            r["mode"] = "fragmem"
            print(f"[{self.serial}] fragment result: {r}", file=sys.stderr)
            return {"fragment": r}

        if pm.get("lmkd_off", False):
            transport.shell(self.serial, "stop lmkd", timeout_s=15, check=False)
            time.sleep(1)

        if pm.get("killall_only"):
            set_network(self.serial, enabled=False)
            r = {"killall_only": True}
        else:
            for path, val in (("/proc/sys/vm/kfragd_enabled", "0"),
                              ("/proc/sys/vm/kfragd_force_reclaim", "0")):
                _dn.set_node(self.serial, path, val)

            set_network(self.serial, enabled=True,
                        ssid=pm.get("wifi_ssid"),
                        security=str(pm.get("wifi_security", "open")),
                        password=pm.get("wifi_password"))
            r = fragment_douyin_until(
                self.serial,
                threshold=int(pm.get("buddy_threshold", 2000)),
                max_swipes=int(pm.get("max_swipes", 400)),
                gap_s=float(pm.get("gap_s", 0.1)),
                pkg=str(pm.get("app", "com.ss.android.ugc.aweme")))
            set_network(self.serial, enabled=False)
        print(f"[{self.serial}] fragment result: {r}", file=sys.stderr)
        return {"fragment": r}

    # ---- run：生成/推送 runner -> 轮询完成 -> pull/解析 ----

    def run(self) -> Dict[str, Any]:
        resolved = getattr(self, "_resolved", {})
        components = list(resolved.values())
        max_cycles = int(self._cfg("max_cycles", 50))
        # seed 缺省/为 null 时 -> 顺序启动（见 _generate_device_cycle_script）
        _raw_seed = self._cfg("seed", None)
        seed = None if _raw_seed in (None, "", "none") else int(_raw_seed)
        hold_ms = int(self._cfg("hold_ms", 15))
        launch_gap_ms = int(self._cfg("launch_gap_ms", 15))
        cycle_sleep_ms = int(self._cfg("cycle_sleep_ms", 1000))
        burst_size = max(1, int(self._cfg("burst_size", 4)))
        mode = str(self._cfg("mode", "launch_only"))
        home_after_launch = bool(self._cfg("home_after_launch", True))
        home_before_launch = bool(self._cfg("home_before_launch", False))
        pre_launch_settle_ms = int(self._cfg("pre_launch_settle_ms", 300))
        post_home_cmd = str(self._cfg("post_home_cmd", "") or "").strip()
        if post_home_cmd and not home_after_launch:
            raise RuntimeError(
                "memstress: post_home_cmd 需要 home_after_launch=true "
                "（钩子挂在每趟 am start 成功后的 HOME 之后）")
        self.proact_keeper = int(self._cfg("proact_keeper", 0) or 0)

        synthetic_float_extras: Dict[str, float] = {}
        for key, cfg_key in (
            ("zz_mthp_vma_count_scale", "synthetic_vma_count_scale"),
            ("zz_mthp_anon_vma_size_scale", "synthetic_anon_vma_size_scale"),
            ("zz_mthp_cow_pages_scale", "synthetic_cow_pages_scale"),
            ("zz_mthp_filemap_size_scale", "synthetic_filemap_size_scale"),
            ("zz_mthp_dlopen_lib_count_scale", "synthetic_dlopen_lib_count_scale"),
        ):
            val = float(self._cfg(cfg_key, 1.0))
            if val != 1.0:
                synthetic_float_extras[key] = val

        # 每次 run 用独立 STOP token：避免跨 run/跨 round 的 rm-stop 竞态。
        self._stop_path = (
            f"/data/local/tmp/memstress_stop_{os.getpid()}_{time.time_ns()}")
        # 设备端 runner 的停止/回收统一交给框架 StopModel（声明式参数）
        from exp_framework.utils.stop_control import StopModel, StopSpec
        self.stop_model = StopModel(self.serial, StopSpec(
            token=self._stop_path,
            ack="/data/local/tmp/memstress_done",
            pidfile="/data/local/tmp/memstress_pid",
            residual_cmd="ps -A | grep '[d]evice_cycle_runner'",
            grace_s=float(self._cfg("stop_grace_s", 5) or 5),
        ))
        if self.stop_event.is_set():
            self.stop_device()
            return {"stopped": True}
        # 生成并推送设备端 runner
        device_script = _generate_device_cycle_script(
            packages=list(self._cfg("packages", [])),
            components=components,
            max_cycles=max_cycles, burst_size=burst_size,
            hold_ms=hold_ms, launch_gap_ms=launch_gap_ms,
            cycle_sleep_ms=cycle_sleep_ms, seed=seed, mode=mode,
            home_after_launch=home_after_launch,
            home_before_launch=home_before_launch,
            pre_launch_settle_ms=pre_launch_settle_ms,
            post_home_cmd=post_home_cmd,
            float_extras=synthetic_float_extras,
            stop_path=self._stop_path,
        )
        local_script = self.work_dir / "device_cycle_runner.sh"
        local_script.write_text(device_script, encoding="utf-8")

        if self.proact_keeper > 0:
            self._start_proact_keeper()

        # lmkd 只关心自己的几个 tag，负载一开始就收，结束立刻停；
        # 这样统计窗口 = 本次 run，不会把前置准备/别的 round 的 kill 混进来。
        if not self.stop_event.is_set():
            self._start_lmkd_capture()

        if not self.stop_event.is_set():
            started = False
            for attempt in range(5):
                try:
                    push_cp = transport.push(
                        self.serial, local_script, "/data/local/tmp/device_cycle_runner.sh",
                        timeout_s=60, stop_event=self.stop_event)
                    if push_cp.returncode != 0:
                        raise RuntimeError((push_cp.stdout or "")
                                           + (push_cp.stderr or ""))
                    start_cmd = (
                        "chmod 755 /data/local/tmp/device_cycle_runner.sh && "
                        "rm -f /data/local/tmp/memstress_done "
                        "/data/local/tmp/memstress_cycles.tsv "
                        "/data/local/tmp/memstress_events.tsv && "
                        "(setsid /data/local/tmp/device_cycle_runner.sh "
                        "</dev/null >/dev/null 2>&1 &)")
                    transport.shell_root(self.serial, start_cmd,
                                         timeout_s=60, check=True)
                    started = True
                    break
                except Exception as e:
                    print(f"[{self.serial}] push/start attempt {attempt + 1} failed: {e}",
                          file=sys.stderr)
                    sleep_interruptible(self.stop_event, 10)
            if not started:
                raise RuntimeError(f"failed to push/start device cycle runner "
                                   f"on {self.serial}")
            print(f"[{self.serial}] device cycle runner started "
                  f"(max_cycles={max_cycles})", file=sys.stderr)

            # 轮询完成 / 进度 / heartbeat 超时；响应 stop_event
            poll_interval_s = 0.5
            last_lines = 0
            last_heartbeat_bucket = 0
            last_heartbeat_ts = time.monotonic()
            heartbeat_timeout_s = int(
                self._cfg("heartbeat_timeout_s", 0) or 0)
            # 设备断连兜底：连续 adb 失败 max 次 → 判定设备丢失，快速退出
            # （避免设备离线后无限空转的僵尸循环）
            adb_fail_streak = 0
            max_adb_fail = int(self._cfg("adb_fail_timeout", 5))
            stop_deadline = None
            while True:
                sleep_interruptible(self.stop_event, poll_interval_s)
                if self.stop_event.is_set():
                    # 用本次 run 的专用 stop token（全局固定路径设备端根本不监听）
                    if stop_deadline is None:
                        stop_deadline = time.monotonic() + float(
                            self._cfg("stop_grace_s", 5) or 5)
                        self.stop_model.request()
                    elif time.monotonic() > stop_deadline:
                        # 设备端 runner 可能已被 force_kill，DONE 永远不会出现；
                        # 过了 grace 就退出循环，别再空转 touch+cat 卡死状态。
                        print(f"[{self.serial}] stop grace expired, leaving "
                              f"device runner cleanup to teardown", file=sys.stderr)
                        break
                try:
                    done_out = transport.run(
                        self.serial, "cat /data/local/tmp/memstress_done 2>/dev/null",
                        timeout_s=15, stop_event=self.stop_event).stdout.strip()
                except Exception:
                    done_out = ""
                if done_out:
                    print(f"[{self.serial}] device cycle runner completed: {done_out}",
                          file=sys.stderr)
                    break
                try:
                    lines_out = transport.run(
                        self.serial, "wc -l < /data/local/tmp/memstress_cycles.tsv 2>/dev/null",
                        timeout_s=15, stop_event=self.stop_event).stdout.strip()
                    cur_lines = int(lines_out) if lines_out.isdigit() else 0
                except Exception:
                    cur_lines = last_lines
                if cur_lines > last_lines:
                    last_lines = cur_lines
                    bucket = cur_lines // 10
                    if bucket > last_heartbeat_bucket:
                        last_heartbeat_bucket = bucket
                        last_heartbeat_ts = time.monotonic()
                        print(f"[{self.serial}] device cycles: {cur_lines}/{max_cycles}",
                              file=sys.stderr)
                # 设备连通性探测（区分"无新进展"与"adb 真失败"）：
                # 仅统计显式探测失败，避免 cycle 慢被误判为设备丢失
                if not self.stop_event.is_set():
                    try:
                        alive = transport.run(self.serial, "echo ok", timeout_s=5,
                                              stop_event=self.stop_event).stdout.strip() == "ok"
                    except Exception:
                        alive = False
                    if alive:
                        adb_fail_streak = 0
                    else:
                        adb_fail_streak += 1
                        if adb_fail_streak >= max_adb_fail:
                            msg = (f"[{self.serial}] device lost: "
                                   f"{adb_fail_streak} consecutive adb failures "
                                   f"(device offline?)")
                            print(msg, file=sys.stderr)
                            raise RuntimeError(msg)
                if (heartbeat_timeout_s
                        and time.monotonic() - last_heartbeat_ts
                        >= heartbeat_timeout_s):
                    msg = (f"[{self.serial}] heartbeat timeout: no 10-cycle "
                           f"progress for {heartbeat_timeout_s}s "
                           f"(last_cycle={last_lines}/{max_cycles})")
                    print(msg, file=sys.stderr)
                    self.stop_model.request()
                    raise RuntimeError(msg)
        else:
            print(f"[{self.serial}] stop requested before runner start; "
                  f"skipping workload", file=sys.stderr)

        if self.proact_keeper > 0:
            self._stop_proact_keeper()

        # 负载结束：先停 lmkd 流并落 summary，再拉其余设备端产物。
        self._stop_lmkd_capture(parse=True)

        # pull 设备端产物
        for remote, local in (
            ("/data/local/tmp/memstress_cycles.tsv", "device_cycles.tsv"),
            ("/data/local/tmp/memstress_events.tsv", "device_events.tsv"),
            ("/data/local/tmp/memstress_launch_types.tsv", "launch_types.tsv"),
            ("/data/local/tmp/memstress_launch_metrics.tsv", "launch_metrics.tsv"),
            ("/data/local/tmp/memstress_launch_rss.tsv", "launch_rss.tsv"),
            ("/data/local/tmp/memstress_post_home.tsv", "post_home.tsv"),
            ("/data/local/tmp/memstress_workload_end", "workload_end.txt"),
            ("/data/local/tmp/memstress_done", "device_done.txt"),
            ("/data/local/tmp/hang_snapshot.log", "hang_snapshot.log"),
            ("/data/local/tmp/runner_self.log", "runner_self.log"),
            ("/data/local/tmp/memstress_timing_summary.txt", "timing_summary.txt"),
        ):
            try:
                transport.pull(self.serial, remote, self.work_dir / local, timeout_s=30,
                               stop_event=self.stop_event)
            except Exception:
                pass

        # am start -W 汇总（设备端已 tee 到 timing_summary.txt）
        _tsum = self.work_dir / "timing_summary.txt"
        if _tsum.exists():
            _txt = _tsum.read_text(encoding="utf-8", errors="ignore").strip()
            if _txt:
                print(f"[{self.serial}] {_txt}", file=sys.stderr)

        # 解析 cycle_log.jsonl / cycle_timing / launch gate
        launch_failures: List[str] = []
        cycle_start_ts: List[float] = []
        events_by_cycle: Dict[int, Dict[str, List[str]]] = {}
        timeout_events: List[Dict] = []
        launch_elapsed: List[float] = []
        ordered_ts: List[float] = []

        events_path = self.work_dir / "device_events.tsv"
        if events_path.exists():
            for line in events_path.read_text(
                    encoding="utf-8", errors="ignore").splitlines():
                fields = line.split("\t", 6)
                if len(fields) < 4:
                    continue
                try:
                    cycle_num = int(fields[0])
                except ValueError:
                    continue
                kind, comp, rc = fields[1], fields[2], fields[3]
                elapsed = 0.0
                mono_ts = 0.0
                try:
                    elapsed = float(fields[4]) if fields[4] else 0.0
                    mono_ts = float(fields[5]) if fields[5] else 0.0
                except ValueError:
                    pass
                output = fields[6] if len(fields) > 6 else ""
                if mono_ts > 0:
                    ordered_ts.append(mono_ts)
                entry = events_by_cycle.setdefault(
                    cycle_num, {"launched": [], "errors": []})
                if kind == "ok":
                    entry["launched"].append(comp)
                    launch_elapsed.append(elapsed)
                elif kind == "timeout":
                    timeout_events.append({"cycle": cycle_num, "comp": comp,
                                           "elapsed": elapsed, "mono_ts": mono_ts})
                elif kind == "error":
                    entry["errors"].append(
                        f"{comp}:am start failed for {comp}: rc={rc} "
                        f"output={output[:400]}")
                else:
                    entry["errors"].append(line)

        cycle_log_f = (self.work_dir / "cycle_log.jsonl").open(
            "w", encoding="utf-8")
        device_log_path = self.work_dir / "device_cycles.tsv"
        if device_log_path.exists():
            for line in device_log_path.read_text(
                    encoding="utf-8", errors="ignore").splitlines():
                fields = line.split("\t")
                if len(fields) < 5:
                    continue
                try:
                    cycle_num = int(fields[0])
                    ts_epoch = float(fields[1])
                    ok_count = int(fields[3])
                    err_count = int(fields[4])
                except ValueError:
                    continue
                ts_text = fields[2]
                cycle_start_ts.append(ts_epoch)
                event = events_by_cycle.get(cycle_num, {"launched": [], "errors": []})
                errors_list = list(event["errors"])
                if err_count > 0 and not errors_list:
                    errors_list = [f"cycle {cycle_num}: {err_count} errors"]
                cycle_row = {"cycle": cycle_num,
                             "launched": event["launched"],
                             "errors": errors_list, "ts": ts_text}
                cycle_log_f.write(json.dumps(cycle_row, ensure_ascii=False) + "\n")
                cycle_log_f.flush()
                if (errors_list or ok_count == 0
                        or not event["launched"]):
                    launch_failures.extend(errors_list
                                           or ["no components launched"])
                    print(f"[{self.serial}] launch gate failed at cycle "
                          f"{cycle_num}: launched={len(event['launched'])} "
                          f"errors={len(errors_list)}", file=sys.stderr)
                    break
        cycle_log_f.close()

        # 设备端只记了 cycle 起点，最后一个 cycle 的时长会丢；F1 修法：把
        # workload 结束 uptime 追加为最后一个时间点（旧产物无此文件则保持原行为）。
        wend_path = self.work_dir / "workload_end.txt"
        wend_appended = False
        if wend_path.exists():
            try:
                wend = float(wend_path.read_text(encoding="utf-8").strip())
                if not cycle_start_ts or wend > cycle_start_ts[-1]:
                    cycle_start_ts.append(wend)
                    wend_appended = True
            except ValueError:
                pass

        # The appended workload-end marker is an extra time point, not a cycle:
        # the real cycle count is the number of intervals between time points.
        num_cycles = len(cycle_start_ts) - (1 if wend_appended else 0)

        done_path = self.work_dir / "device_done.txt"
        if done_path.exists():
            done_text = done_path.read_text(
                encoding="utf-8", errors="ignore").strip()
            if (done_text and not done_text.startswith("total_cycles=")
                    and not launch_failures):
                launch_failures.append(done_text)

        timing: Dict[str, Any] = {}
        # 冷/热分开的启动统计（elapsed=uptime 墙钟；first_frame=am TotalTime）。
        # 旧产物的 launch_types.tsv 只有 6 列，first_frame 字段会自动缺省。
        lt_stats = parse_launch_types(self.work_dir / "launch_types.tsv")
        if lt_stats:
            timing["launch_by_type"] = lt_stats
        if len(cycle_start_ts) >= 2:
            deltas = [cycle_start_ts[i + 1] - cycle_start_ts[i]
                      for i in range(len(cycle_start_ts) - 1)]
            deltas_sorted = sorted(deltas)
            n = len(deltas_sorted)
            total_s = cycle_start_ts[-1] - cycle_start_ts[0]
            import bisect
            deduct_s = 0.0
            for t in timeout_events:
                i = bisect.bisect_left(ordered_ts, t["mono_ts"])
                if i + 1 < len(ordered_ts):
                    deduct_s += ordered_ts[i + 1] - ordered_ts[i]
                else:
                    deduct_s += t["elapsed"] + 4.0
            launch = sorted(launch_elapsed)
            launch_stats = {}
            if launch:
                launch_stats = {
                    "launch_count": len(launch),
                    "launch_p50_s": round(launch[len(launch) // 2], 3),
                    "launch_p90_s": round(launch[int(len(launch) * 0.90)], 3),
                    "launch_max_s": round(launch[-1], 3),
                }
            timing.update({
                "total_cycles": num_cycles,
                "total_elapsed_s": round(total_s, 3),
                "total_elapsed_ms": round(total_s * 1000, 1),
                "timeout_count": len(timeout_events),
                "timeout_deduct_s": round(deduct_s, 3),
                "total_effective_s": round(max(total_s - deduct_s, 0.0), 3),
                "max_cycle_s": round(max(deltas), 3),
                "min_cycle_s": round(min(deltas), 3),
                "mean_cycle_s": round(sum(deltas) / n, 3),
                "median_cycle_s": round(deltas_sorted[n // 2], 3),
                "p90_cycle_s": round(deltas_sorted[int(n * 0.90)], 3),
                "p95_cycle_s": round(deltas_sorted[int(n * 0.95)], 3),
                "deltas_s": [round(x, 3) for x in deltas],
                "unit": "seconds",
            })
            timing.update(launch_stats)
            (self.work_dir / "cycle_timing.json").write_text(
                json.dumps(timing, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            (self.work_dir / "cycle_timing.md").write_text(
                "\n".join([
                    "# cycle timing (per-cycle wall-clock)\n",
                    f"- cycles: {timing['total_cycles']}",
                    f"- total: {timing['total_elapsed_s']} s "
                    f"({timing['total_elapsed_ms']} ms)",
                    f"- hangs: {timing['timeout_count']} "
                    f"(deducted {timing['timeout_deduct_s']} s, effective "
                    f"{timing['total_effective_s']} s)",
                    f"- per-app launch: {timing.get('launch_count', 0)} ok, "
                    f"p50={timing.get('launch_p50_s', '-')} s "
                    f"p90={timing.get('launch_p90_s', '-')} s "
                    f"max={timing.get('launch_max_s', '-')} s",
                    f"- mean: {timing['mean_cycle_s']} s",
                    f"- max: {timing['max_cycle_s']} s",
                    f"- p90: {timing['p90_cycle_s']} s",
                    f"- p95: {timing['p95_cycle_s']} s",
                ]) + "\n", encoding="utf-8")

        if launch_failures:
            (self.work_dir / "launch_failures.txt").write_text(
                "\n".join(launch_failures) + "\n", encoding="utf-8")
            return {"launch_failures": launch_failures[:20],
                    "timing": timing, "total_cycles": num_cycles}
        return {"launch_failures": [], "timing": timing,
                "total_cycles": num_cycles}
