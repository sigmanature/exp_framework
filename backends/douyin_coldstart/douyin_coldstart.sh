#!/bin/bash
# ============================================================
# 贴吧冷启动 A/B 测试脚本 (单应用模式, 通用交接版)
#
# 每轮流程:
#   reboot(含 A/B 镜像交错 fastboot flash) → boot 等待 → 关大核(可选)
#   → governor=performance + 锁频到 max (标准内核接口, 无模块依赖)
#   → 解锁 → killall → drop cache
#   → perfetto 启动 (am start 之前, 覆盖完整冷启动窗)
#   → mmaplock_latency 启动 (setsid 设备端落盘, 与 perfetto 同窗)
#   → am start 冷启动目标应用
#   → 等 Displayed 首帧 → 收尾 (pull trace/mlat) → CSV 记录
#   → 轮间降温 (纯 bash 温度轮询, 无外部依赖) → 删应用账号(防自启) → 下一轮
#
# 用法: SERIAL=xxx bash douyin_coldstart.sh [轮数]
# 配置: 同目录 config.env (唯一手改点)
# ============================================================
set -u

ROOTDIR=$(cd "$(dirname "$0")" && pwd)
source "$ROOTDIR/config.env"
GROUP=${GROUP:-}       # 16k | 4k | 空=不动
STRIP_DR=${STRIP_DR:-}; STRIP_KSWAPD=${STRIP_KSWAPD:-}; EEXIST_SKIP=${EEXIST_SKIP:-}; RETRY_MIN=${RETRY_MIN:-}; FADVISE_ORDER2=${FADVISE_ORDER2:-1}
SMAPS=${SMAPS:-1}; SMAPS_MS=${SMAPS_MS:-500}; SMAPS_N=${SMAPS_N:-24}
SMAPS2=${SMAPS2:-0}; SMAPS2_MS=${SMAPS2_MS:-5}
SMAPS2_TAIL_MS=${SMAPS2_TAIL_MS:-1000,3000}; SMAPS2_STOP_S=${SMAPS2_STOP_S:-4}
EXTRA_SNAP=${EXTRA_SNAP:-0}; EXTRA_SNAP_MS=${EXTRA_SNAP_MS:-5000,10000,15000,20000}; EXTRA_SNAP_PID=""
# 后台窗：首帧锚点 + BACKGROUND_AFTER_S 按 HOME，保持 BACKGROUND_HOLD_S。
# 0 = 不切后台（默认，保持旧行为）
BG_AFTER_S=${BACKGROUND_AFTER_S:-0}
BG_HOLD_S=${BACKGROUND_HOLD_S:-20}
ANCHOR_T0=""
PREPARE_ONLY=${PREPARE_ONLY:-0}; SKIP_PREP=${SKIP_PREP:-0}
STATE_FILE=${STATE_FILE:-/tmp/opencode/expf_prepare_state_${SERIAL:-unknown}.env}
MIN_ORDER=${MIN_ORDER:-2}
LOCK_PCT=${LOCK_PCT:-0}  # 0=脚本默认(cpuinfo_max)，50/75/100=global_freq_lock
QUALITY_CHECK=${QUALITY_CHECK:-1}  # 0=跳过页面冷检查（system app 的 odex 可能被 system_server 长期映射）
SERIAL=${SERIAL:-}
[ -n "$SERIAL" ] && A=" -s $SERIAL" || A=""

# ---------------------------------------------------------------------------
# 统一 adb 封装：超时 + 指数退避重试 + 只在传输层错误时重试
#   ADB_T0=20  ADB_RETRIES=5  ADB_TMAX=240  -> 20/40/80/160/240
#   非幂等命令（reboot / am start / kill）只试一次
# ---------------------------------------------------------------------------
ADB_T0=${ADB_T0:-20}
ADB_RETRIES=${ADB_RETRIES:-5}
ADB_TMAX=${ADB_TMAX:-240}

adbx() {
  local idem=1 t=$ADB_T0 n=1 rc msg serial=$SERIAL ef
  [ "$1" = "-s" ] && { serial=$2; shift 2; }

  case "$1" in
    reboot)          idem=0; t=30 ;;
    wait-for-device) idem=0; t=300 ;;
    push)            t=60 ;;
    pull)            t=120 ;;
    shell)
      case "$*" in
        *"am start"*)       idem=0; t=90 ;;
        *"input keyevent"*) t=10 ;;
        *"pkill"*|*"kill "*) idem=0; t=15 ;;
      esac ;;
  esac

  while :; do
    ef=$(mktemp)
    timeout "$t" adb -s "$serial" "$@" 2>"$ef"
    rc=$?
    if [ $rc -eq 0 ]; then rm -f "$ef"; return 0; fi
    msg=$(cat "$ef" 2>/dev/null); rm -f "$ef"
    log "adb rc=$rc t=${t}s try=$n/$ADB_RETRIES: adb $*"
    if [ $idem -eq 0 ]; then
      [ $rc -eq 124 ] && log "ERROR: adb timeout on non-idempotent call: adb $*"
      return $rc
    fi
    case "$msg" in
      *"device offline"*|*"device not found"*|*"no devices"*|\
      *"protocol fault"*|*closed*|"") ;;
      *) return $rc ;;
    esac
    if [ $n -ge $ADB_RETRIES ]; then
      log "ERROR: adb failed after $ADB_RETRIES attempts: adb $*"
      return $rc
    fi
    n=$((n + 1))
    t=$((t * 2)); [ $t -gt $ADB_TMAX ] && t=$ADB_TMAX
    sleep 2
  done
}

# 启动组件：这里不强制解析。
# 设备刚 reboot 时 PackageManager 可能还没就绪，解析会拿到空；
# 真正解析放在 reboot_and_prep() 的 boot_completed 之后（见下方）。
N=${1:-${ROUNDS:-1}}
mkdir -p "$ROOTDIR/logs" "$ROOTDIR/results"
OUT=$ROOTDIR/results/coldstart_$(date +%Y%m%d_%H%M%S).csv
# CSV 列: 轮次/时间戳/启动状态/总耗时/等待/首帧
echo "round,ts,launch_state,total_ms,wait_ms,displayed_ms" > "$OUT"

log(){ echo "[coldstart $(date +%H:%M:%S)] $*" | tee -a "$ROOTDIR/logs/coldstart.log"; }

# ---------- 以首帧锚点为原点的绝对偏移等待 ----------
# 目的：前台等待/切后台/收尾都按"首帧 + N 秒"排，前面 adb 调用的耗时不累积到相位上。
mark_anchor(){ ANCHOR_T0=$(date +%s.%N); }
sleep_to_anchor(){
  local off=${1:-0} d
  if [ -z "${ANCHOR_T0:-}" ]; then sleep "$off"; return 0; fi
  d=$(awk -v a="$ANCHOR_T0" -v o="$off" -v n="$(date +%s.%N)" 'BEGIN{d=a+o-n; if(d<0)d=0; printf "%.3f",d}')
  sleep "$d"
}

# ---------- 轮间降温 (纯 bash): 轮询各温区, 全部降到阈值以下或超时为止 ----------
# 温区: zone0=BIG核, zone2=中核, zone25=电池; 阈值来自 config (毫摄氏度)
cool_down(){
  local t0=$((COOL_BIG_C * 1000)) t2=$((COOL_MID_C * 1000)) deadline=$((SECONDS + COOLDOWN_MAX_S))
  while [ $SECONDS -lt $deadline ]; do
    local big mid bat
    big=$(adbx shell "su -c 'cat /sys/class/thermal/thermal_zone0/temp'" 2>/dev/null | tr -d '\r')
    mid=$(adbx shell "su -c 'cat /sys/class/thermal/thermal_zone2/temp'" 2>/dev/null | tr -d '\r')
    bat=$(adbx shell "su -c 'cat /sys/class/thermal/thermal_zone25/temp'" 2>/dev/null | tr -d '\r')
    # 三个温区都达标才算冷; 温度读不到(空)也放行, 避免死等
    if { [ -z "$big" ] || [ "$big" -le "$t0" ]; } && \
       { [ -z "$mid" ] || [ "$mid" -le "$t2" ]; } && \
       { [ -z "$bat" ] || [ "$bat" -le 40000 ]; }; then
      log "cool_down ok: BIG=$((big/1000))C MID=$((mid/1000))C BAT=$((bat/1000))C"
      return 0
    fi
    sleep 10
  done
  log "cool_down TIMEOUT (${COOLDOWN_MAX_S}s), proceed anyway"
}

# ---------- 解锁屏幕: 唤醒 + dismiss-keyguard + 上滑, 校验 keyguard 真消失 ----------
unlock_keyguard(){
  log "unlock: wake + dismiss-keyguard + swipe, verify isKeyguardShowing"
  adbx shell "input keyevent 224" >/dev/null 2>&1
  sleep 1
  local t=0 KG=""
  while [ "$t" -lt 8 ]; do
    t=$((t+1))
    adbx shell "cmd window dismiss-keyguard" >/dev/null 2>&1
    adbx shell "wm dismiss-keyguard" >/dev/null 2>&1
    adbx shell "input swipe 540 2000 540 500 200" >/dev/null 2>&1
    sleep 2
    # 校验: keyguard 还在就重试 (锁屏未解锁会导致 am start 拿不到 COLD/TotalTime)
    KG=$(adbx shell "dumpsys window 2>/dev/null | grep -o 'isKeyguardShowing=[a-z]*' | head -1" | tr -d '\r')
    [ "$KG" = "isKeyguardShowing=false" ] && { log "unlock ok (${KG})"; return 0; }
  done
  log "WARNING: keyguard STILL showing (KG=$KG) - PIN/secure lock? launch will be polluted"
  return 1
}

# ---------- 锁频 (标准内核接口, 无模块依赖):
#   每核 governor=performance + scaling_max/min 都写到 cpuinfo_max.
#   先写 max 再写 min (防 min>max EINVAL); boot 会恢复默认, 所以每轮重做. ----------
lock_cpufreq(){
  for c in $(echo "$CPU_LIST" | tr ',' ' '); do
    local base="/sys/devices/system/cpu/cpu$c/cpufreq"
    local max=$(adbx shell "su -c 'cat $base/cpuinfo_max_freq'" 2>/dev/null | tr -d '\r')
    [ -z "$max" ] && continue
    adbx shell "su -c 'echo performance > $base/scaling_governor; echo $max > $base/scaling_max_freq; echo $max > $base/scaling_min_freq'" >/dev/null 2>&1
    local cur=$(adbx shell "su -c 'cat $base/scaling_cur_freq'" 2>/dev/null | tr -d '\r')
    log "cpu$c locked: cur=$cur kHz"
  done
}

# ---------- 应用 4K/16K 组设置（重启后、settle 前） ----------
apply_group(){
  [ -z "${GROUP:-}" ] && return 0
  case "$GROUP" in
    16k) FS=0; MTHP=always;;
    4k)  FS=1; MTHP=never;;
    *) log "ERROR: unknown GROUP=$GROUP"; return 1;;
  esac
  adbx shell "su -c 'echo $FS > /sys/module/kernel/parameters/fs_disable_large_folio'" >/dev/null 2>&1
  # readahead min_order（sysfs，重启恢复默认，每轮重写）
  if [ -n "${MIN_ORDER:-}" ]; then
    adbx shell "su -c 'echo $MIN_ORDER > /sys/kernel/mm/readahead/min_order'" >/dev/null 2>&1
  fi
  if [ -n "${FADVISE_ORDER2:-}" ]; then
    adbx shell "su -c 'echo $FADVISE_ORDER2 > /sys/module/kernel/parameters/readahead_fadvise_order2'" >/dev/null 2>&1
  fi
  # readahead 优化（模块参数，重启会丢，所以每轮在这里重写）
  for kv in strip_dr:${STRIP_DR:-} strip_kswapd:${STRIP_KSWAPD:-} eexist_skip:${EEXIST_SKIP:-} retry_min:${RETRY_MIN:-}; do
    node=${kv%%:*}; val=${kv#*:}
    [ -z "$val" ] && continue
    adbx shell "su -c 'echo $val > /sys/module/kernel/parameters/readahead_$node'" >/dev/null 2>&1
  done
  adbx shell "su -c 'echo $MTHP > /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled'" >/dev/null 2>&1
  local got_fs got_mthp
  got_fs=$(adbx shell "su -c 'cat /sys/module/kernel/parameters/fs_disable_large_folio'" 2>/dev/null | tr -d '\r')
  got_mthp=$(adbx shell "su -c 'cat /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled'" 2>/dev/null | tr -d '\r')
  local got_dr got_ee got_rm
  got_dr=$(adbx shell "su -c 'cat /sys/module/kernel/parameters/readahead_strip_dr'" 2>/dev/null | tr -d '\r')
  got_ks=$(adbx shell "su -c 'cat /sys/module/kernel/parameters/readahead_strip_kswapd'" 2>/dev/null | tr -d '\r')
  got_ee=$(adbx shell "su -c 'cat /sys/module/kernel/parameters/readahead_eexist_skip'" 2>/dev/null | tr -d '\r')
  got_rm=$(adbx shell "su -c 'cat /sys/module/kernel/parameters/readahead_retry_min'" 2>/dev/null | tr -d '\r')
  local got_mo
  got_mo=$(adbx shell "su -c 'cat /sys/kernel/mm/readahead/min_order 2>/dev/null'" 2>/dev/null | tr -d '\r')
  local got_fa
  got_fa=$(adbx shell "su -c 'cat /sys/module/kernel/parameters/readahead_fadvise_order2 2>/dev/null'" 2>/dev/null | tr -d '\r')
  log "GROUP=$GROUP fs_disable_large_folio=$got_fs mthp16k=$got_mthp min_order=$got_mo strip_dr=$got_dr strip_kswapd=$got_ks eexist_skip=$got_ee retry_min=$got_rm fadvise_order2=$got_fa"
}

# ---------- 可选：用 global_freq_lock 按百分比锁频 ----------
lock_freq_pct(){
  [ "${LOCK_PCT:-0}" = "0" ] && return 0
  local lit mid big
  case "$LOCK_PCT" in
    30) lit=574000;  mid=696000;  big=851000;;
    40) lit=738000;  mid=910000;  big=1106000;;
    50) lit=930000;  mid=1197000; big=1426000;;
    75) lit=1328000; mid=1663000; big=2048000;;
    100) lit=1803000; mid=2253000; big=2802000;;
    *) log "ERROR: unknown LOCK_PCT=$LOCK_PCT"; return 1;;
  esac
  for c in 0 1 2 3; do adbx shell "su -c 'echo $lit > /sys/devices/system/cpu/cpu$c/cpufreq/global_freq_lock'" >/dev/null 2>&1; done
  for c in 4 5;   do adbx shell "su -c 'echo $mid > /sys/devices/system/cpu/cpu$c/cpufreq/global_freq_lock'" >/dev/null 2>&1; done
  for c in 6 7;   do adbx shell "su -c 'echo $big > /sys/devices/system/cpu/cpu$c/cpufreq/global_freq_lock'" >/dev/null 2>&1; done
  log "LOCK_PCT=$LOCK_PCT global_freq_lock=$lit/$mid/$big"
}

# ---------- 冷启动质量门禁: t0 无进程 + page cache 真冷 ----------
# vmtouch 是可选工具：存在就按文件驻留页判定，不存在则只按进程判定并标
# resident_check=unavailable（不因为工具缺失而误判 invalid）。
VMTOUCH=${VMTOUCH:-/data/local/tmp/vmtouch}
HAVE_VMTOUCH=0
VMTOUCH_CHECKED=0
APP_CODE=""
APP_DIR=""

vm_resident_pages(){
  local f=$1 out
  out=$(adbx shell "su -c '$VMTOUCH -v \"$f\" 2>/dev/null || true'" 2>/dev/null | tr -d '\r' \
        | awk '/Resident Pages:/{print $3}' | tail -1)
  echo "${out%%/*}"
}

write_quality(){
  local valid=$1 reason=$2 pid=$3 mode=$4 od=$5 vd=$6 apk=$7
  {
    printf '{\n'
    printf '  "valid": %s,\n' "$valid"
    printf '  "reason": "%s",\n' "$reason"
    printf '  "pid": "%s",\n' "$pid"
    printf '  "resident_check": "%s",\n' "$mode"
    printf '  "resident_pages": {"base.odex": %s, "base.vdex": %s, "base.apk": %s},\n' \
           "${od:-null}" "${vd:-null}" "${apk:-null}"
    printf '  "ts": "%s"\n' "$(date +%s)"
    printf '}\n'
  } > "$ROOTDIR/quality.json"
}

check_launch_quality(){
  local pid="" reason="" valid=true mode="unavailable"
  local r_od="" r_vd="" r_apk="" sum=0
  pid=$(adbx shell "pidof $APP_PKG || true" 2>/dev/null | tr -d '\r')
  if [ -n "$pid" ]; then
    valid=false; reason="app_process_alive"
  fi
  if [ "$VMTOUCH_CHECKED" = "0" ]; then
    VMTOUCH_CHECKED=1
    _vmyes=$(adbx shell "su -c 'test -x $VMTOUCH && echo yes || echo no'" 2>/dev/null | tr -d '\r')
    [ "$_vmyes" = "yes" ] && HAVE_VMTOUCH=1
  fi
  if [ "${QUALITY_CHECK:-1}" != "1" ]; then
    mode="skipped"
  elif [ "$HAVE_VMTOUCH" = "1" ] && [ -n "$APP_DIR" ]; then
    mode="vmtouch"
    r_od=$(vm_resident_pages "$APP_DIR/oat/arm64/base.odex")
    r_vd=$(vm_resident_pages "$APP_DIR/oat/arm64/base.vdex")
    r_apk=$(vm_resident_pages "$APP_DIR/base.apk")
    sum=$(( ${r_od:-0} + ${r_vd:-0} ))
    # apk 常被 PackageManager 留少量页，不计入：只看 odex/vdex。
    if [ "$valid" = "true" ] && [ "$sum" -gt 64 ]; then
      valid=false; reason="page_cache_not_cold"
    fi
  elif [ -z "$APP_CODE" ]; then
    mode="no_code_path"
  fi
  write_quality "$valid" "$reason" "$pid" "$mode" "$r_od" "$r_vd" "$r_apk"
  [ "$valid" = "true" ]
}

# ---------- force-stop 所有三方应用：消除 reboot 后后台驻留集合的 boot-to-boot 差异 ----------
force_stop_all_thirds(){
  local n
  n=$(adbx shell "su -c 'pm list packages -3 | wc -l'" 2>/dev/null | tr -d '\r')
  if [ -z "$n" ] || [ "$n" = "0" ]; then
    log "WARNING: pm list packages -3 returned n=${n:-empty}; force-stop all skipped"
    return 0
  fi
  log "force-stop all third-party apps (n=$n)"
  adbx shell "su -c 'pm list packages -3 | sed \"s/^package://\" | while read p; do am force-stop \$p; done'" >/dev/null 2>&1
  sleep 2
  log "force-stop all done"
}

# ---------- 每轮开头: reboot(含 A/B 镜像交错) → boot 等待 → 关大核 → 锁频
#            → gate 自启检查 → 解锁 → settle → force-stop all thirds → drop cache ----------
reboot_and_prep(){
  ROUND_NO=${1:-1}
  # ---- A/B 镜像交错: 奇数轮用第一档, 偶数轮用第二档.
  # 判据: /sys/module/kernel/parameters/vma_retry_patch 存在=patched, 不存在=base.
  # 与期望档不符才 fastboot flash, 相同则普通 reboot (省 ~20s/轮).
  DESIRED=""; DESIRED_IMG=""
  if [ -n "${AL_TAGS:-}" ] && [ -n "${AL_IMGS:-}" ]; then
    TAGA=${AL_TAGS%%,*}; TAGB=${AL_TAGS#*,}
    IMGA=${AL_IMGS%%,*}; IMGB=${AL_IMGS#*,}
    if [ $(((ROUND_NO - 1) % 2)) -eq 0 ]; then
      DESIRED="$TAGA"; DESIRED_IMG="$IMGA"
    else
      DESIRED="$TAGB"; DESIRED_IMG="$IMGB"
    fi
    CURRENT=$(adbx shell 'su -c "cat /sys/module/kernel/parameters/vma_retry_patch 2>/dev/null"' 2>/dev/null | tr -d '\r')
    if [ -n "$CURRENT" ]; then CURRENT=patched; else CURRENT=base; fi
    if [ "$CURRENT" != "$DESIRED" ]; then
      log "A/B: boot=$CURRENT -> flash $DESIRED ($DESIRED_IMG)"
      adbx reboot bootloader
      sleep 8
      fastboot -s "$SERIAL" flash boot "$DESIRED_IMG" 2>&1 | tail -2
      fastboot -s "$SERIAL" reboot 2>/dev/null
      adbx wait-for-device
    else
      log "A/B: boot already $DESIRED, plain reboot"
      adbx reboot
    fi
  else
    adbx reboot
  fi
  # ---- 等 boot 完成 (最长 180s, 超时即失败退出) ----
  adbx wait-for-device
  n=0
  while [ "$(adbx shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" != "1" ]; do
    sleep 3; n=$((n+1))
    [ "$n" -ge 60 ] && { log "ERROR: boot not completed in 180s"; exit 1; }
  done
  log "boot completed"
  # ---- debugfs：deferred_split_stats 快照需要它；每轮 reboot 后重新确认 ----
  adbx shell "su -c 'grep -q \" /sys/kernel/debug \" /proc/mounts || mount -t debugfs none /sys/kernel/debug'" >/dev/null 2>&1
  _dsready=$(adbx shell "su -c 'test -e /sys/kernel/debug/deferred_split_stats && echo yes || echo no'" 2>/dev/null | tr -d '\r')
  if [ "$_dsready" = "yes" ]; then
    log "debugfs ready: deferred_split_stats present"
  else
    log "WARNING: deferred_split_stats absent (debugfs mount or kernel patch missing)"
  fi
  # ---- 启动 Activity 解析：必须在 boot 完成、PM 就绪之后 ----
  if [ -z "${APP_ENTRY:-}" ]; then
    for _k in 1 2 3 4 5; do
      APP_ENTRY=$(adbx shell "cmd package resolve-activity --brief $APP_PKG" 2>/dev/null | tail -1 | tr -d '\r')
      case "$APP_ENTRY" in
        "$APP_PKG"/*) break;;
        *) APP_ENTRY=""; sleep 3;;
      esac
    done
    if [ -z "$APP_ENTRY" ]; then
      log "ERROR: cannot resolve launch activity for $APP_PKG after boot"
      exit 1
    fi
    log "resolved APP_ENTRY=$APP_ENTRY"
  fi
  apply_group || exit 1
  # ---- 解析代码路径（质量门禁用 vmtouch；必须在 drop 之前，避免 pm path 自己回填 cache） ----
  if [ -z "$APP_CODE" ]; then
    APP_CODE=$(adbx shell "pm path $APP_PKG" 2>/dev/null | tr -d '\r' \
               | sed -n 's/^package://p' | head -1)
    [ -n "$APP_CODE" ] && APP_DIR=$(dirname "$APP_CODE")
  fi
  # ---- 关大核 (OFFBIG=1 时): 每轮 reboot 会恢复全核, 所以每轮重做 ----
  if [ "${OFFBIG:-0}" = "1" ]; then
    for c in $(echo "${OFFBIG_CPUS:-6,7}" | tr ',' ' '); do
      adbx shell "su -c 'echo 0 > /sys/devices/system/cpu/cpu$c/online'" >/dev/null 2>&1
    done
    sleep 1
    log "OFFBIG: cpus online now $(adbx shell "su -c 'cat /sys/devices/system/cpu/online'" 2>/dev/null | tr -d '\r')"
  fi
  # ---- 锁频: LOCK_CPU=1 时 governor=performance + max/min 锁到 cpuinfo_max ----
  if [ "${LOCK_CPU:-1}" = "1" ]; then
    lock_cpufreq
  else
    log "LOCK_CPU=0: skip lock_cpufreq (natural frequency scaling)"
  fi
  lock_freq_pct || exit 1
  # ---- push 本轮要用的工具 (mlat BPF 采集器 + 设备端 wrapper) ----
  adbx push "$ROOTDIR/mmaplock_latency" /data/local/tmp/mmaplock_latency >/dev/null 2>&1
  adbx shell "su -c 'chmod 755 /data/local/tmp/mmaplock_latency'"
  adbx push "$ROOTDIR/mlat_start.sh" /data/local/tmp/mlat_start.sh >/dev/null 2>&1
  adbx shell "su -c 'chmod 755 /data/local/tmp/mlat_start.sh'"
  # ---- pg_lifecycle: 分配/释放 + madvise DONTNEED 归因采集器 ----
  if [ "${PGLIFE:-0}" = "1" ]; then
    adbx push "$ROOTDIR/pg_lifecycle" /data/local/tmp/pg_lifecycle >/dev/null 2>&1
    adbx push "$ROOTDIR/pgl_start.sh" /data/local/tmp/pgl_start.sh >/dev/null 2>&1
    adbx shell "su -c 'chmod 755 /data/local/tmp/pg_lifecycle /data/local/tmp/pgl_start.sh'" >/dev/null 2>&1
  fi
  # ---- gate 自启检查（硬门禁）: 先 force-stop，避免自启动进程把 odex/vdex 留在 cache ----
  # 不用 am kill-all + pkill: 它们不设置 stopped 标志，应用会在 drop_caches 期间重启，
  # 把刚 drop 掉的页重新读回来，使本轮变成半温启动（eexist 高、inserted 低）。
  adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
  sleep 1
  DYSELF=$(adbx shell "pidof $APP_PKG || true" 2>/dev/null | tr -d '\r')
  if [ -n "$DYSELF" ]; then
    log "WARNING: $APP_PKG still running after force-stop (pid=$DYSELF)"
    adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
    sleep 1
  else
    log "gate ok: $APP_PKG force-stopped after boot"
  fi
  # ---- 解锁屏幕 + settle (解锁动作本身会拉起 system/launcher 负载, 等 settle_s 消化) ----
  unlock_keyguard
  log "unlock settle wait ${UNLOCK_SETTLE_S}s"
  sleep "$UNLOCK_SETTLE_S"
  # ---- settle 期间可能被系统重新拉起: 再 force-stop，确认无进程后再 drop ----
  adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
  sleep 1
  DYSELF=$(adbx shell "pidof $APP_PKG || true" 2>/dev/null | tr -d '\r')
  if [ -n "$DYSELF" ]; then
    log "WARNING: $APP_PKG restarted during settle (pid=$DYSELF); force-stop again"
    adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
    sleep 1
  fi
  # ---- force-stop 所有三方应用: 消除 boot-to-boot 后台驻留集合差异 ----
  force_stop_all_thirds
  # ---- drop page cache: 进程已死，so/dex 页才能真的被丢掉 ----
  adbx shell "su -c 'echo 3 > /proc/sys/vm/drop_caches'" >/dev/null 2>&1
  if ! check_launch_quality; then
    _qreason=$(sed -n 's/.*"reason": "\([^"]*\)".*/\1/p' "$ROOTDIR/quality.json" 2>/dev/null)
    log "WARNING: launch quality invalid ($_qreason); retry force-stop + drop"
    adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
    sleep 1
    adbx shell "su -c 'echo 3 > /proc/sys/vm/drop_caches'" >/dev/null 2>&1
    sleep 1
    if check_launch_quality; then
      log "quality gate ok after retry"
    else
      log "WARNING: launch quality still invalid; round will be marked invalid"
    fi
  else
    log "quality gate ok: no app process, odex/vdex resident<=64 pages"
  fi
  log "force-stop + drop_caches done"
}

snap_vmstat(){
  mkdir -p "$ROOTDIR/results/$1"
  adbx shell "su -c 'grep -E \"^(file_alloc|readahead_)\" /proc/vmstat'" > "$ROOTDIR/results/$1/vmstat_$2.txt" 2>/dev/null
  # 系统级匿名/文件页（page cache 不能靠 RSS 看，只能看 meminfo/vmstat）
  adbx shell "su -c 'cat /proc/meminfo'" > "$ROOTDIR/results/$1/meminfo_$2.txt" 2>/dev/null
  adbx shell "su -c 'grep -E \"^(nr_anon_pages|nr_file_pages|nr_shmem|nr_dirty|nr_writeback|nr_slab)\" /proc/vmstat'" > "$ROOTDIR/results/$1/vmstat_pages_$2.txt" 2>/dev/null
  # 水线读数: 用来证明 kswapd 为什么(不)在该时刻醒来 —— free 与 high/low 的比较
  adbx shell "su -c 'printf \"wm_scale=\"; cat /proc/sys/vm/watermark_scale_factor; printf \" min_free_kbytes=\"; cat /proc/sys/vm/min_free_kbytes; printf \" boost_factor=\"; cat /proc/sys/vm/watermark_boost_factor 2>/dev/null; echo'" > "$ROOTDIR/results/$1/vm_sysctl_$2.txt" 2>/dev/null
  adbx shell "su -c 'grep -A70 \"zone   Normal\" /proc/zoneinfo'" > "$ROOTDIR/results/$1/zoneinfo_$2.txt" 2>/dev/null
  # deferred_split 队列快照（需要内核带 deferred_split_stats debugfs；没有则空文件）
  adbx shell "su -c 'cat /sys/kernel/debug/deferred_split_stats 2>/dev/null'" > "$ROOTDIR/results/$1/deferred_split_stats_$2.txt" 2>/dev/null
  # per-app memcg（cgroup v2 memory.current + memory.stat 全文）与 swap 活动：
  # 用来判断后台 trim 掉的是匿名页还是文件页，以及是否发生过换页（zram/swap）。
  adbx shell "su -c 'sh /data/local/tmp/snap_scene.sh $APP_PKG'" > "$ROOTDIR/results/$1/memcg_$2.txt" 2>/dev/null
  # 回收活动与压力：判断“settle 后回收是否稳定”，以及后台文件页下降里内核回收占多少
  adbx shell "su -c 'grep -E \"^(pgscan|pgsteal|allocstall|workingset_refault|pswp|nr_free_pages|nr_file_pages)\" /proc/vmstat'" > "$ROOTDIR/results/$1/vmscan_$2.txt" 2>/dev/null
  adbx shell "su -c 'cat /proc/pressure/memory'" > "$ROOTDIR/results/$1/psi_mem_$2.txt" 2>/dev/null
}

# ---------- 部署 perfetto 配置并后台启动 (必须在 am start 之前!) ----------
# 原因: 冷启动窗口从 am start (甚至 zygote fork) 就开始, 若等 pid poll 找到
# tgid 再启动, 最初 1-3s 的 mmap_lock 活动会落在 trace 覆盖之外 (实测账不平).
start_perfetto(){
  # duration 默认 15s；切后台时自动延长到“冷启动 + 后台窗 + 余量”，避免 trace 在后台窗中途截断
  local dur_ms=${PERFETTO_DURATION_MS:-0}
  if [ "$dur_ms" -le 0 ] 2>/dev/null; then
    dur_ms=15000
    if [ "${BG_AFTER_S:-0}" -gt 0 ] 2>/dev/null; then
      dur_ms=$(( (BG_AFTER_S + BG_HOLD_S + 8) * 1000 ))
    fi
  fi
  # 1) 生成配置 (占位符替换包名) 并推到设备 traced 可读位置
  sed -e "s#__APP_PKG__#$APP_PKG#g" -e "s#^duration_ms:.*#duration_ms: $dur_ms#" "$ROOTDIR/perfetto_round.cfg.txt" \
    | adbx shell "su -c 'cat > /data/misc/perfetto-configs/p.cfg; chmod 644 /data/misc/perfetto-configs/p.cfg'" >/dev/null 2>&1
  # 2) 后台启动采集 (write_into_file)
  adbx shell "perfetto --txt --background -c /data/misc/perfetto-configs/p.cfg -o /data/misc/perfetto-traces/$1.pftrace" >/dev/null 2>&1
  log "perfetto started ($1, duration=${dur_ms}ms) - BEFORE am start, covers full cold start"
}

# ---------- smaps 采样：am start 之前起，轮询 pid，进程出现后按间隔 dump VMA ----------
start_smaps(){
  [ "${SMAPS:-0}" = "1" ] || return 0
  adbx push "$ROOTDIR/smaps_dump.sh" /data/local/tmp/smaps_dump.sh >/dev/null 2>&1
  adbx shell "su -c 'chmod 755 /data/local/tmp/smaps_dump.sh'" >/dev/null 2>&1
  adbx shell "su -c 'rm -rf /data/local/tmp/smaps_$1'" >/dev/null 2>&1
  adbx shell "su -c 'EXPF_OUT=/data/local/tmp/smaps_$1 setsid sh /data/local/tmp/smaps_dump.sh --pkg $APP_PKG --interval_ms ${SMAPS_MS:-500} --max_files ${SMAPS_N:-24} >/data/local/tmp/smaps_$1.log 2>&1 &'" >/dev/null 2>&1
  log "smaps started ($1, interval=${SMAPS_MS:-500}ms, max=${SMAPS_N:-24})"
}

stop_smaps(){
  [ "${SMAPS:-0}" = "1" ] || return 0
  adbx shell "su -c 'pkill -INT -f smaps_dump.sh'" >/dev/null 2>&1
  sleep 1
  mkdir -p "$ROOTDIR/results/$1/smaps"
  adbx pull "/data/local/tmp/smaps_$1" "$ROOTDIR/results/$1/smaps" >/dev/null 2>&1 \
    && log "smaps pulled ($1)" || log "smaps pull FAILED"
  adbx shell "su -c 'rm -rf /data/local/tmp/smaps_$1'" >/dev/null 2>&1
}

# ---------- smaps v2：5ms status 时间线 + 锚点 full smaps ----------
start_smaps2(){
  [ "${SMAPS2:-0}" = "1" ] || return 0
  adbx push "$ROOTDIR/smaps_sampler" /data/local/tmp/smaps_sampler >/dev/null 2>&1
  adbx shell "su -c 'chmod 755 /data/local/tmp/smaps_sampler'" >/dev/null 2>&1
  adbx shell "su -c 'rm -rf /data/local/tmp/smaps2_$1 /data/local/tmp/smaps2_$1.anchor /data/local/tmp/smaps2_$1.stop'" >/dev/null 2>&1
  adbx shell "su -c 'setsid /data/local/tmp/smaps_sampler --pkg $APP_PKG --out /data/local/tmp/smaps2_$1 --anchor /data/local/tmp/smaps2_$1.anchor --stop /data/local/tmp/smaps2_$1.stop --interval-ms ${SMAPS2_MS:-5} --duration-s 90 --tail-ms ${SMAPS2_TAIL_MS:-1000,3000} > /data/local/tmp/smaps2_$1.log 2>&1 &'" >/dev/null 2>&1
  for k in $(seq 1 100); do adbx shell "su -c 'test -f /data/local/tmp/smaps2_$1/started'" >/dev/null 2>&1 && break; sleep 0.1; done
  log "smaps2 started ($1, interval=${SMAPS2_MS:-5}ms, tail=${SMAPS2_TAIL_MS:-1000,3000})"
}

anchor_smaps2(){
  [ "${SMAPS2:-0}" = "1" ] || return 0
  adbx shell "su -c 'touch /data/local/tmp/smaps2_$1.anchor'" >/dev/null 2>&1
  log "smaps2 first-frame anchor ($1)"
}

stop_smaps2(){
  [ "${SMAPS2:-0}" = "1" ] || return 0
  adbx shell "su -c 'touch /data/local/tmp/smaps2_$1.stop'" >/dev/null 2>&1
  for k in $(seq 1 400); do adbx shell "su -c 'test -f /data/local/tmp/smaps2_$1/done'" >/dev/null 2>&1 && break; sleep 0.05; done
  mkdir -p "$ROOTDIR/results/$1/smaps2"
  adbx pull "/data/local/tmp/smaps2_$1" "$ROOTDIR/results/$1/smaps2" >/dev/null 2>&1 \
    && log "smaps2 pulled ($1)" || log "smaps2 pull FAILED"
  adbx shell "su -c 'rm -rf /data/local/tmp/smaps2_$1 /data/local/tmp/smaps2_$1.anchor /data/local/tmp/smaps2_$1.stop'" >/dev/null 2>&1
}

# ---------- 调试用：首帧后抓 mm_probe 快照（app present PTE vs 文件 page cache） ----------
start_extra_snap(){
  [ "${EXTRA_SNAP:-0}" = "1" ] || return 0
  local rid=$1
  mkdir -p "$ROOTDIR/results/$rid/probe"
  adbx push "$ROOTDIR/mm_probe" /data/local/tmp/mm_probe >/dev/null 2>&1
  adbx shell "su -c 'chmod 755 /data/local/tmp/mm_probe; rm -rf /data/local/tmp/probe_$rid; mkdir -p /data/local/tmp/probe_$rid'" >/dev/null 2>&1
  (
    T0=$(date +%s.%N)
    for ms in ${EXTRA_SNAP_MS//,/ }; do
      st=$(awk -v a="$T0" -v b="$ms" -v n="$(date +%s.%N)" 'BEGIN{d=a+b/1000-n; if(d<0)d=0; printf "%.3f",d}')
      sleep "$st"
      pid=$(adbx shell "pidof $APP_PKG" 2>/dev/null | tr -d '\r' | awk '{print $1}')
      [ -z "$pid" ] && continue
      adbx shell "su -c '/data/local/tmp/mm_probe snapshot $pid /data/local/tmp/probe_$rid/$ms'" >/dev/null 2>&1
      adbx pull "/data/local/tmp/probe_$rid/$ms" "$ROOTDIR/results/$rid/probe/$ms" >/dev/null 2>&1
    done
    adbx shell "su -c 'rm -rf /data/local/tmp/probe_$rid'" >/dev/null 2>&1
  ) &
  EXTRA_SNAP_PID=$!
  log "extra snap started ($rid, ms=$EXTRA_SNAP_MS)"
}
stop_extra_snap(){
  [ -n "${EXTRA_SNAP_PID:-}" ] || return 0
  wait "$EXTRA_SNAP_PID" 2>/dev/null
  EXTRA_SNAP_PID=""
  log "extra snap done"
}

# ---------- 启动 mlat (设备端 setsid 脱离会话, -o 落盘设备文件) ----------
# 必须设备端 setsid: adb-stdout 重定向和 su+nohup& 在 perfetto 高负载下都不可靠
start_mlat(){
  adbx shell "rm -f /data/local/tmp/mlat_$1.txt" >/dev/null 2>&1
  adbx shell "su -c '/data/local/tmp/mlat_start.sh $1 ${MLAT_S:-8} ${MLAT_T_US:-100}'" >/dev/null 2>&1
  log "mmaplock_latency started ($1, ${MLAT_S:-8}s, >=${MLAT_T_US:-100}us)"
}

# ---------- pg_lifecycle：分配/free + madvise DONTNEED 归因 ----------
# 必须在 am start 之前起，并且等 ready 文件出现（attach 完成后才会有），
# 否则冷启动最早的分配会漏掉。停止用 stop 文件，避免固定 -d 的竞态。
start_pgl(){
  [ "${PGLIFE:-0}" = "1" ] || return 0
  adbx shell "su -c 'rm -rf /data/local/tmp/pgl_$1 /data/local/tmp/pgl_$1.ready /data/local/tmp/pgl_$1.stop'" >/dev/null 2>&1
  adbx shell "su -c '/data/local/tmp/pgl_start.sh $1 ${PGL_DUR:-60}'" >/dev/null 2>&1
  if adbx shell "su -c 'i=0; while [ \$i -lt ${PGL_READY_POLLS:-200} ]; do [ -f /data/local/tmp/pgl_$1.ready ] && exit 0; sleep 0.1; i=\$((i+1)); done; exit 1'" >/dev/null 2>&1; then
    log "pg_lifecycle ready ($1) - before am start"
  else
    log "WARNING: pg_lifecycle ready file not seen within ${PGL_READY_POLLS:-200} polls; continuing"
  fi
}

stop_pgl(){
  [ "${PGLIFE:-0}" = "1" ] || return 0
  adbx shell "su -c 'touch /data/local/tmp/pgl_$1.stop'" >/dev/null 2>&1
  adbx shell "su -c 'i=0; while [ \$i -lt 200 ]; do [ -f /data/local/tmp/pgl_$1/madvise_dontneed.csv ] && exit 0; sleep 0.1; i=\$((i+1)); done; exit 1'" >/dev/null 2>&1
  adbx pull "/data/local/tmp/pgl_$1" "$ROOTDIR/results/$1/" >/dev/null 2>&1
  if [ -d "$ROOTDIR/results/$1/pgl_$1" ]; then
    mv "$ROOTDIR/results/$1/pgl_$1" "$ROOTDIR/results/$1/pg_lifecycle"
    log "pg_lifecycle pulled ($1)"
  else
    log "pg_lifecycle pull FAILED ($1)"
  fi
  adbx shell "su -c 'rm -rf /data/local/tmp/pgl_$1 /data/local/tmp/pgl_$1.ready /data/local/tmp/pgl_$1.stop'" >/dev/null 2>&1
}

# ============================================================
# 主循环
# ============================================================
# 场景快照脚本（memcg + swap）设备端只需部署一次
adbx push "$ROOTDIR/snap_scene.sh" /data/local/tmp/snap_scene.sh >/dev/null 2>&1
adbx shell "su -c 'chmod 755 /data/local/tmp/snap_scene.sh'" >/dev/null 2>&1

for i in $(seq 1 "$N"); do
  RID=$(date +%Y%m%d_%H%M%S)
  adbx shell "su -c 'rm -f /data/local/tmp/expf_app.pid'" >/dev/null 2>&1
  log "==== round $i (rid=$RID) ===="

  # -- Step 1: reboot + 环境准备。prepare.sh 已做过时用 SKIP_PREP 跳过 --
  if [ "${SKIP_PREP:-0}" = "1" ]; then
    if [ -f "$STATE_FILE" ]; then
      source "$STATE_FILE"
      log "skip reboot_and_prep (state=$STATE_FILE APP_ENTRY=$APP_ENTRY APP_DIR=$APP_DIR)"
    else
      log "ERROR: SKIP_PREP=1 but state file missing: $STATE_FILE"
      exit 1
    fi
  else
    reboot_and_prep "$i"
  fi

  # -- Step 1.5: prepare-only 模式：写状态后退出，不进入采集/启动 --
  if [ "${PREPARE_ONLY:-0}" = "1" ]; then
    mkdir -p "$(dirname "$STATE_FILE")"
    {
      echo "APP_ENTRY=$APP_ENTRY"
      echo "APP_CODE=$APP_CODE"
      echo "APP_DIR=$APP_DIR"
    } > "$STATE_FILE"
    log "prepare only done -> $STATE_FILE"
    exit 0
  fi

  # -- Step 2: 保持亮屏 (稳定的显示信号, 避免 suspend 噪声)
  adbx shell "input keyevent 224" >/dev/null 2>&1
  adbx shell "su -c 'svc power stayon true'" >/dev/null 2>&1

  # -- Step 3: 清 logcat 缓冲 (本轮 Displayed 行从干净缓冲里读)
  adbx logcat -c >/dev/null 2>&1
  # -- Step 4: 兜底杀目标应用 (确保本轮是冷进程启动)
  adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
  # -- Step 4.1: 采集启动前最后确认一次（防止 Step1 之后系统又把它拉起来）
  if ! check_launch_quality; then
    _qreason=$(sed -n 's/.*"reason": "\([^"]*\)".*/\1/p' "$ROOTDIR/quality.json" 2>/dev/null)
    log "WARNING: pre-start quality invalid ($_qreason); force-stop + drop again"
    adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
    sleep 1
    adbx shell "su -c 'echo 3 > /proc/sys/vm/drop_caches'" >/dev/null 2>&1
    sleep 1
    check_launch_quality || log "WARNING: pre-start quality still invalid"
  fi

  # -- Step 5: 记录轮初温度 (观测用)
  TBIG=$(adbx shell "su -c 'cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null'" 2>/dev/null | tr -d '\r')
  log "round $i temps: BIG=$((TBIG / 1000))C"

  # -- Step 6: 启动双源采集 (都必须在 am start 之前!)
  #    perfetto: sched 全事件+atrace, 15s 覆盖完整冷启动窗
  #    mlat:     BPF 抓主线程 mmap_lock 获取窗口, 8s, 设备端落盘
  snap_vmstat "$RID" before
  start_perfetto "$RID"
  if [ "${SMAPS2:-0}" = "1" ]; then start_smaps2 "$RID"; else start_smaps "$RID"; fi
  start_mlat "$RID"
  start_pgl "$RID"

  # -- Step 7: 冷启动目标应用 (am start -W 等到返回, 含 LaunchState/TotalTime)
  adbx shell "am start -W -n $APP_ENTRY" > "$ROOTDIR/logs/coldstart_$i.txt" 2>&1 &
  SEQ_PID=$!

  # -- Step 8: 轮询等 tgid 出现 (只用于日志/记录 pid, 采集窗已经开着)
  DYPID=""
  for k in $(seq 1 150); do
    P=$(adbx shell "pidof $APP_PKG || true" 2>/dev/null | tr -d '\r')
    [ -n "$P" ] && { DYPID=$P; break; }
    sleep 0.2
  done
  if [ -z "$DYPID" ]; then
    log "ERROR: $APP_PKG pid not found"
    echo "$i,$(date +%s),pidna,," >> "$OUT"; continue
  fi
  log "$APP_PKG pid=$DYPID"
  # 给设备端采样器（scudo）一个确定的主进程 pid，避免它们自己按名字等/猜
  adbx shell "su -c 'echo $DYPID > /data/local/tmp/expf_app.pid'" >/dev/null 2>&1

  # -- Step 9: 等 am start -W 返回, 解析 LaunchState/TotalTime/WaitTime
  wait "$SEQ_PID" 2>/dev/null
  STATE=$(awk '/LaunchState/{print $2}' "$ROOTDIR/logs/coldstart_$i.txt")
  TT=$(awk '/TotalTime/{print $2}' "$ROOTDIR/logs/coldstart_$i.txt")
  WT=$(awk '/WaitTime/{print $2}' "$ROOTDIR/logs/coldstart_$i.txt")

  # -- Step 10: 轮询 logcat 拿 Displayed 首帧行 (主指标; am -W 可能提前返回)
  #    一行同时拿: +XsYms (首帧耗时 DISP) 和 monotonic 时刻 (DISP_UPT)
  DISP=""; DISPLINE=""
  for k in $(seq 1 "${DISP_WAIT_S:-60}"); do
    DISPLINE=$(adbx logcat -d -v monotonic 2>/dev/null | grep "Displayed" | grep "$APP_PKG" | head -1)
    [ -n "$DISPLINE" ] && break
    sleep 1
  done
  if [ -n "$DISPLINE" ]; then
    DISP=$(echo "$DISPLINE" | python3 -c "
import sys, re
m = re.search(r'\+(\d+)(?:s(\d+)ms|ms)', sys.stdin.read())
print(int(m.group(1))*1000 + int(m.group(2)) if m and m.group(2) else (int(m.group(1)) if m else ''))" | tr -d '\r')
    log "first frame: $DISPLINE"
  else
    log "WARNING: no Displayed line for $APP_PKG within ${DISP_WAIT_S:-60}s"
  fi

  # 首帧锚点：smaps v2 会在这里 dump 完整 VMA，并按 tail-ms 自己补 +1s/+3s 锚点
  mark_anchor
  anchor_smaps2 "$RID"
  start_extra_snap "$RID"

  # Displayed 时刻的系统级快照：与首帧+5s 的 after 分开，回答"匿名页是首帧时就有，还是之后长出来"
  snap_vmstat "$RID" displayed

  # -- Step 10.5: 可选前台→后台窗（BACKGROUND_AFTER_S>0）
  #    时序固定：首帧锚点 +N 秒按 HOME，保持 M 秒；切换前后各留一个系统级快照。
  if [ "${BG_AFTER_S:-0}" -gt 0 ] 2>/dev/null; then
    sleep_to_anchor "$BG_AFTER_S"
    snap_vmstat "$RID" bg_pre
    adbx shell "input keyevent KEYCODE_HOME" >/dev/null 2>&1
    _bg_actual=$(awk -v a="$ANCHOR_T0" -v n="$(date +%s.%N)" 'BEGIN{printf "%.1f", n-a}')
    log "background: HOME sent at first-frame +${BG_AFTER_S}s (actual +${_bg_actual}s, hold ${BG_HOLD_S}s)"
    sleep 1
    snap_vmstat "$RID" bg_post
    sleep_to_anchor $((BG_AFTER_S + BG_HOLD_S))
    snap_vmstat "$RID" bg_end
    # 后台期被 lmkd 杀掉的证据（进程不在就是有效数据，不是失败）
    _BG_PID=$(adbx shell "pidof $APP_PKG || true" 2>/dev/null | tr -d '\r' | awk '{print $1}')
    if [ -z "$_BG_PID" ]; then
      log "WARNING: $APP_PKG gone after background window (lmkd killed it)"
    else
      log "background: $APP_PKG still alive pid=$_BG_PID"
    fi
  fi

  # -- Step 11: 等冷启动后段 (首帧后的加载高峰也在分析窗内), 然后收尾采集
  if [ "${SMAPS2:-0}" = "1" ]; then
    if [ "${BG_AFTER_S:-0}" -gt 0 ] 2>/dev/null; then
      # 采样窗必须覆盖后台窗：stop 不早于“后台结束 +2s”，也不早于 SMAPS2_STOP_S
      _bg_end=$((BG_AFTER_S + BG_HOLD_S))
      _stop_s=${SMAPS2_STOP_S:-4}
      [ "$_stop_s" -lt $((_bg_end + 2)) ] && _stop_s=$((_bg_end + 2))
      sleep_to_anchor "$_stop_s"
    else
      sleep "${SMAPS2_STOP_S:-4}"
    fi
    snap_vmstat "$RID" after
    stop_smaps2 "$RID"
    stop_extra_snap
  else
    if [ "${BG_AFTER_S:-0}" -gt 0 ] 2>/dev/null; then
      sleep_to_anchor $((BG_AFTER_S + BG_HOLD_S + 2))
    else
      sleep "${DSTATE_FINISH_S:-5}"
    fi
    snap_vmstat "$RID" after
    stop_smaps "$RID"
  fi
  stop_pgl "$RID"

  # -- Step 12: 停 perfetto (先 flush 再杀, 保数据完整), 拉 trace
  adbx shell "perfetto --flush -c /data/misc/perfetto-configs/p.cfg" >/dev/null 2>&1 || true
  sleep 2
  adbx shell "su -c 'pkill -f perfetto'" >/dev/null 2>&1
  sleep 2
  mkdir -p "$ROOTDIR/results/$RID"
  adbx pull "/data/misc/perfetto-traces/$RID.pftrace" "$ROOTDIR/results/$RID/trace.pftrace" >/dev/null 2>&1 \
    && log "perfetto trace pulled ($RID)" || log "perfetto pull FAILED"

  # -- Step 13: mlat 已自动退出 (-d8s), 拉槽位文件 + 摘要
  sleep 2
  adbx pull "/data/local/tmp/mlat_$RID.txt" "$ROOTDIR/results/$RID/mmaplock_latency.txt" >/dev/null 2>&1 \
    && log "mmaplock_latency pulled ($RID)" || log "mlat pull FAILED"
  adbx shell "rm -f /data/local/tmp/mlat_$RID.txt" >/dev/null 2>&1
  grep -E "READ|WRITE|slots dumped" "$ROOTDIR/results/$RID/mmaplock_latency.txt" 2>/dev/null \
    | while IFS= read -r ln; do log "  mlat: $ln"; done

  # -- Step 14: 存本轮 Displayed 行 (排查哪个 app 拉起过)
  adbx logcat -d -v time 2>/dev/null | grep "Displayed" | tail -30 > "$ROOTDIR/results/$RID/logcat_displayed.txt" || true

  # -- Step 15: 记录本轮指标到 CSV
  log "round $i: LaunchState=$STATE TotalTime=${TT:-NA}ms WaitTime=${WT:-NA}ms Displayed=${DISP:-NA}ms"
  echo "$i,$(date +%s),${STATE},${TT},${WT},${DISP}" >> "$OUT"

  # -- Step 16: 轮间降温 (非最后一轮): 杀干净应用, 纯 bash 温度轮询到冷机
  if [ "${ROUND_GAP_COOLDOWN:-1}" = "1" ] && [ "$i" -lt "$N" ]; then
    adbx shell "am force-stop $APP_PKG" >/dev/null 2>&1
    adbx shell "su -c 'pkill -9 -f $APP_PKG'" >/dev/null 2>&1
    sleep 2
    log "round gap cool_down (device idle)"
    cool_down
  fi

  # -- Step 17: 删目标应用系统账号 (AccountManager 会在下轮 boot 拉起它 -> 自启污染)
  if [ "${DELETE_ACCOUNT:-1}" = "1" ]; then
    adbx shell "su -c '/data/local/tmp/sqlite3 /data/system_de/0/accounts_de.db \"DELETE FROM accounts WHERE type=\\\"$APP_PKG\\\";\"'" >/dev/null 2>&1 \
      && log "deleted $APP_PKG system account (prevents next-boot self-start)" \
      || log "WARNING: account delete failed"
  fi
done

log "==== done, results: $OUT ===="
