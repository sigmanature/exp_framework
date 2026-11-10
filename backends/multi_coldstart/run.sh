#!/bin/bash
# 多应用连续冷启动后端（host 侧）。
#
# 与单应用 douyin_coldstart 的区别：
#   - 不看单应用冷启动时间，不解析 Displayed/TotalTime
#   - 连续 am start（不带 -W），让多个应用自然重叠启动
#   - 启动前临时降水线，等所有 pid + post_launch_s 后收 meminfo/vmstat，再恢复水线
set -u

SERIAL="${EXPF_SERIAL:-}"
OUT="${EXPF_OUT:-/tmp/multi_coldstart_out}"
APP_PKGS_CSV="com.ss.android.ugc.aweme.lite,com.phoenix.read,com.kugou.android,com.qiyi.video,com.zhihu.android"
POST_LAUNCH_S=5
SETTLE_S=10
PID_TIMEOUT_S=30
WM_SCALE=1
MIN_FREE=27386
DROP_CACHES=1
CLEANUP_APPS=1
DEXOPT_POLICY=auto
MAX_APPS_COMPILED=4
MAX_APPS_UNCOMPILED=0

while [ $# -gt 0 ]; do
  case "$1" in
    --app_pkgs) APP_PKGS_CSV="$2"; shift 2;;
    --post_launch_s) POST_LAUNCH_S="$2"; shift 2;;
    --settle_s) SETTLE_S="$2"; shift 2;;
    --pid_timeout_s) PID_TIMEOUT_S="$2"; shift 2;;
    --watermark_scale_factor) WM_SCALE="$2"; shift 2;;
    --min_free_kbytes) MIN_FREE="$2"; shift 2;;
    --drop_caches) DROP_CACHES="$2"; shift 2;;
    --cleanup_apps) CLEANUP_APPS="$2"; shift 2;;
    --dexopt_policy) DEXOPT_POLICY="$2"; shift 2;;
    --max_apps_compiled) MAX_APPS_COMPILED="$2"; shift 2;;
    --max_apps_uncompiled) MAX_APPS_UNCOMPILED="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

[ -n "$SERIAL" ] || { echo "EXPF_SERIAL is empty" >&2; exit 2; }
mkdir -p "$OUT"
IFS=',' read -r -a APP_PKGS <<< "$APP_PKGS_CSV"

log() { echo "[multi_coldstart $(date +%H:%M:%S)] $*"; }
adbx() { adb -s "$SERIAL" "$@"; }

OLD_SCALE=$(adbx shell "su -c 'cat /proc/sys/vm/watermark_scale_factor'" 2>/dev/null | tr -d '\r')
OLD_MIN=$(adbx shell "su -c 'cat /proc/sys/vm/min_free_kbytes'" 2>/dev/null | tr -d '\r')
RESTORED=0
restore_wm() {
  [ "$RESTORED" = "1" ] && return 0
  [ -n "$OLD_SCALE" ] && adbx shell "su -c 'echo $OLD_SCALE > /proc/sys/vm/watermark_scale_factor'" >/dev/null 2>&1
  [ -n "$OLD_MIN" ] && adbx shell "su -c 'echo $OLD_MIN > /proc/sys/vm/min_free_kbytes'" >/dev/null 2>&1
  RESTORED=1
}
trap restore_wm EXIT INT TERM

log "serial=$SERIAL apps=${#APP_PKGS[@]} post_launch=${POST_LAUNCH_S}s settle=${SETTLE_S}s"

# 0) dexopt 策略：auto 时看设备上这些包的实际编译状态。
#    dumpsys 的 "Dexopt state" 里 status=run-from-apk / [location is error] 视为未编译。
dexopt_status() {
  local pkg="$1" block
  block=$(adbx shell "dumpsys package $pkg 2>/dev/null | grep -A8 'Dexopt state:'" 2>/dev/null | tr -d '\r')
  case "$block" in
    *"status=run-from-apk"*|*"location is error"*) echo "not-compiled";;
    *"status="*) echo "compiled";;
    *) echo "unknown";;
  esac
}
DEXOPT_STATUS=()
ALL_COMPILED=true
for pkg in "${APP_PKGS[@]}"; do
  st=$(dexopt_status "$pkg")
  DEXOPT_STATUS+=("$pkg:$st")
  [ "$st" = "compiled" ] || ALL_COMPILED=false
done
: > "$OUT/dexopt.txt"
printf '%s\n' "${DEXOPT_STATUS[@]}" > "$OUT/dexopt.txt"
LIMIT=0
case "$DEXOPT_POLICY" in
  first4) LIMIT=$MAX_APPS_COMPILED;;
  all) LIMIT=0;;
  auto)
    if [ "$ALL_COMPILED" = "true" ]; then LIMIT=$MAX_APPS_COMPILED; else LIMIT=$MAX_APPS_UNCOMPILED; fi;;
  *) log "unknown dexopt_policy=$DEXOPT_POLICY, fallback auto"; 
     if [ "$ALL_COMPILED" = "true" ]; then LIMIT=$MAX_APPS_COMPILED; else LIMIT=$MAX_APPS_UNCOMPILED; fi;;
esac
log "dexopt status: ${DEXOPT_STATUS[*]}"
if [ "$LIMIT" -gt 0 ] && [ "$LIMIT" -lt "${#APP_PKGS[@]}" ]; then
  APP_PKGS=("${APP_PKGS[@]:0:$LIMIT}")
  log "dexopt policy=$DEXOPT_POLICY all_compiled=$ALL_COMPILED -> 只取前 $LIMIT 个应用"
else
  log "dexopt policy=$DEXOPT_POLICY all_compiled=$ALL_COMPILED -> 使用全部 ${#APP_PKGS[@]} 个应用"
fi
printf '%s\n' "${APP_PKGS[@]}" > "$OUT/selected_apps.txt"

log "watermark old scale=${OLD_SCALE:-?} min=${OLD_MIN:-?} -> scale=$WM_SCALE min=$MIN_FREE"

# 1) 清场：force-stop + drop_caches + settle
for pkg in "${APP_PKGS[@]}"; do
  adbx shell "am force-stop $pkg" >/dev/null 2>&1
done
if [ "$DROP_CACHES" = "1" ]; then
  adbx shell "su -c 'sync; echo 3 > /proc/sys/vm/drop_caches'" >/dev/null 2>&1
fi
sleep "$SETTLE_S"

# 2) 降水线（只影响启动窗，退出时恢复）
adbx shell "su -c 'echo $WM_SCALE > /proc/sys/vm/watermark_scale_factor'" >/dev/null 2>&1
adbx shell "su -c 'echo $MIN_FREE > /proc/sys/vm/min_free_kbytes'" >/dev/null 2>&1
CUR_SCALE=$(adbx shell "su -c 'cat /proc/sys/vm/watermark_scale_factor'" 2>/dev/null | tr -d '\r')
CUR_MIN=$(adbx shell "su -c 'cat /proc/sys/vm/min_free_kbytes'" 2>/dev/null | tr -d '\r')
log "watermark applied: scale=$CUR_SCALE min=$CUR_MIN"

# 3) 基线快照
adbx shell "cat /proc/meminfo" > "$OUT/meminfo_before.txt" 2>/dev/null
adbx shell "cat /proc/vmstat" > "$OUT/vmstat_before.txt" 2>/dev/null

# 4) 解析每个应用的 launch activity
declare -A ENTRY
LAUNCH_FAILURES=()
for pkg in "${APP_PKGS[@]}"; do
  e=$(adbx shell "cmd package resolve-activity --brief $pkg" 2>/dev/null | tail -1 | tr -d '\r')
  case "$e" in
    "$pkg"/*) ENTRY[$pkg]="$e";;
    *) ENTRY[$pkg]=""; LAUNCH_FAILURES+=("$pkg:resolve_failed");;
  esac
done

# 5) 连续 am start，不带 -W；每条命令把启动请求交给 AMS 就返回
: > "$OUT/launch_order.txt"
for pkg in "${APP_PKGS[@]}"; do
  e="${ENTRY[$pkg]:-}"
  [ -n "$e" ] || continue
  t0=$(date +%s%N)
  adbx shell "am start -n $e" > "$OUT/start_${pkg}.log" 2>&1
  echo "$pkg $t0" >> "$OUT/launch_order.txt"
done

# 6) 等所有 pid 出现
ALL=0
deadline=$((SECONDS + PID_TIMEOUT_S))
while [ $SECONDS -lt $deadline ]; do
  ALL=1
  for pkg in "${APP_PKGS[@]}"; do
    p=$(adbx shell "pidof $pkg" 2>/dev/null | tr -d '\r')
    [ -n "$p" ] || { ALL=0; break; }
  done
  [ "$ALL" = "1" ] && break
  sleep 1
done
: > "$OUT/pids.txt"
for pkg in "${APP_PKGS[@]}"; do
  p=$(adbx shell "pidof $pkg" 2>/dev/null | tr -d '\r')
  echo "$pkg $p" >> "$OUT/pids.txt"
  [ -n "$p" ] || LAUNCH_FAILURES+=("$pkg:pid_missing")
done
log "pids: $(tr '\n' ';' < "$OUT/pids.txt")"

# 7) 启动窗结束点 + 收快照
sleep "$POST_LAUNCH_S"
adbx shell "cat /proc/meminfo" > "$OUT/meminfo_after.txt" 2>/dev/null
adbx shell "cat /proc/vmstat" > "$OUT/vmstat_after.txt" 2>/dev/null

# 8) 恢复水线并回读确认
restore_wm
trap - EXIT INT TERM
REST_SCALE=$(adbx shell "su -c 'cat /proc/sys/vm/watermark_scale_factor'" 2>/dev/null | tr -d '\r')
REST_MIN=$(adbx shell "su -c 'cat /proc/sys/vm/min_free_kbytes'" 2>/dev/null | tr -d '\r')
WM_RESTORED=true
{ [ -z "$OLD_SCALE" ] || [ "$REST_SCALE" = "$OLD_SCALE" ]; } || WM_RESTORED=false
{ [ -z "$OLD_MIN" ] || [ "$REST_MIN" = "$OLD_MIN" ]; } || WM_RESTORED=false

if [ "$CLEANUP_APPS" = "1" ]; then
  for pkg in "${APP_PKGS[@]}"; do
    adbx shell "am force-stop $pkg" >/dev/null 2>&1
  done
fi

# 9) 回收增量（pgscan/allocstall）
vm_delta() {
  local key="$1"
  awk -v k="$key" '$1==k{print $2}' "$OUT/vmstat_before.txt" 2>/dev/null | head -1
}
vm_sum_prefix() {
  local prefix="$1"
  awk -v p="$prefix" 'index($1,p)==1{s+=$2} END{print s+0}' "$OUT/vmstat_after.txt" 2>/dev/null
}
vm_sum_prefix_before() {
  local prefix="$1"
  awk -v p="$prefix" 'index($1,p)==1{s+=$2} END{print s+0}' "$OUT/vmstat_before.txt" 2>/dev/null
}
PGD_B=$(vm_delta pgscan_direct); PGK_B=$(vm_delta pgscan_kswapd)
AS_B=$(vm_sum_prefix_before allocstall)
PGD_A=$(awk '$1=="pgscan_direct"{print $2}' "$OUT/vmstat_after.txt" 2>/dev/null | head -1)
PGK_A=$(awk '$1=="pgscan_kswapd"{print $2}' "$OUT/vmstat_after.txt" 2>/dev/null | head -1)
AS_A=$(vm_sum_prefix allocstall)
PGD_B=${PGD_B:-0}; PGK_B=${PGK_B:-0}; PGD_A=${PGD_A:-0}; PGK_A=${PGK_A:-0}
AS_A=${AS_A:-0}; AS_B=${AS_B:-0}
RECLAIM_DIRECT=$((PGD_A - PGD_B)); [ $RECLAIM_DIRECT -lt 0 ] && RECLAIM_DIRECT=0
RECLAIM_KSWAPD=$((PGK_A - PGK_B)); [ $RECLAIM_KSWAPD -lt 0 ] && RECLAIM_KSWAPD=0
ALLOCSTALL=$((AS_A - AS_B)); [ $ALLOCSTALL -lt 0 ] && ALLOCSTALL=0

VALID=true
REASON=""
if [ ${#LAUNCH_FAILURES[@]} -gt 0 ]; then
  VALID=false
  REASON=$(IFS=','; echo "${LAUNCH_FAILURES[*]}")
fi
if [ "$WM_RESTORED" != "true" ]; then
  VALID=false
  REASON="${REASON:+$REASON,}watermark_restore_failed"
fi

python3 - "$OUT" "$VALID" "$REASON" "$WM_RESTORED" "$OLD_SCALE" "$CUR_SCALE" "$REST_SCALE" \
  "$OLD_MIN" "$CUR_MIN" "$REST_MIN" "$POST_LAUNCH_S" "$RECLAIM_DIRECT" "$RECLAIM_KSWAPD" "$ALLOCSTALL" <<'PY'
import json, sys
from pathlib import Path
out = Path(sys.argv[1])
valid = sys.argv[2] == "true"
reason = sys.argv[3]
wm_restored = sys.argv[4] == "true"
_wm = sys.argv[5:11] + [""] * 6
old_scale, applied_scale, restored_scale, old_min, applied_min, restored_min = _wm[:6]
post_launch, pgd, pgk, allocstall = map(int, sys.argv[11:15])
pids = {}
for line in (out / "pids.txt").read_text().splitlines():
    if line.strip():
        pkg, _, pid = line.partition(" ")
        pids[pkg] = pid.strip()
failures = [x for x in reason.split(",") if x]
selected = []
if (out / "selected_apps.txt").exists():
    selected = [x.strip() for x in (out / "selected_apps.txt").read_text().splitlines() if x.strip()]
dexopt = []
if (out / "dexopt.txt").exists():
    for line in (out / "dexopt.txt").read_text().splitlines():
        if line.strip():
            pkg, _, status = line.partition(":")
            dexopt.append({"pkg": pkg, "status": status})
result = {
    "valid": valid,
    "invalid_reason": "" if valid else reason,
    "app_pkgs": selected or list(pids),
    "dexopt": dexopt,
    "selected_apps": selected,
    "pids": pids,
    "launch_failures": failures,
    "watermark": {
        "old_scale": old_scale, "applied_scale": applied_scale,
        "restored_scale": restored_scale,
        "old_min": old_min, "applied_min": applied_min,
        "restored_min": restored_min,
        "restored": wm_restored,
    },
    "post_launch_s": post_launch,
    "reclaim": {
        "pgscan_direct_delta": pgd,
        "pgscan_kswapd_delta": pgk,
        "allocstall_delta": allocstall,
    },
}
for name in ("backend_result.json", "quality.json"):
    (out / name).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
PY

log "done valid=$VALID reason=${REASON:-none} reclaim(direct=$RECLAIM_DIRECT kswapd=$RECLAIM_KSWAPD allocstall=$ALLOCSTALL) wm_restored=$WM_RESTORED"
exit 0
