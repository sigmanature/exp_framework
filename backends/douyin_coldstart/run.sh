#!/bin/bash
# douyin_coldstart 后端入口（host 侧）：把 douyin_coldstart.sh 包装成 expf 后端。
# 约定：
#   - 脚本自己负责 reboot / 锁频 / drop_caches / perfetto / mmaplock_latency
#   - expf 只给 serial、轮次和参数；precondition.restart 必须为 false
# 参数由 expf 按 --key value 传入；输出写到 $EXPF_OUT。
set -u

PKG="$(cd "$(dirname "$0")" && pwd)"
SRC=/mnt/hdd/douyin-mmap-coldstart/scripts
OUT="${EXPF_OUT:-/tmp/douyin_backend_out}"
SERIAL="${EXPF_SERIAL:-}"

GROUP=16k
APP_PKG=com.ss.android.ugc.aweme.lite
SETTLE=45
LOCK_PCT=75
LOCK_CPU=1
STRIP_DR=1
STRIP_KSWAPD=1
EEXIST_SKIP=1
RETRY_MIN=1
MIN_ORDER=2
FADVISE_ORDER2=1
PGLIFE=1
PGL_DUR=60
PGL_READY_POLLS=200
SMAPS2=0
SMAPS2_MS=5
SMAPS2_TAIL_MS=1000,3000
SMAPS2_STOP_S=4
QUALITY_CHECK=1
BACKGROUND_AFTER_S=0
BACKGROUND_HOLD_S=20
EXTRA_SNAP=0
EXTRA_SNAP_MS=5000,10000,15000,20000
OFFBIG=1
CPU_LIST=0,1,2,3,4,5,6

while [ $# -gt 0 ]; do
  case "$1" in
    --group) GROUP="$2"; shift 2;;
    --app_pkg) APP_PKG="$2"; shift 2;;
    --settle_s) SETTLE="$2"; shift 2;;
    --lock_pct) LOCK_PCT="$2"; shift 2;;
    --lock_cpu) LOCK_CPU="$2"; shift 2;;
    --strip_dr) STRIP_DR="$2"; shift 2;;
    --strip_kswapd) STRIP_KSWAPD="$2"; shift 2;;
    --eexist_skip) EEXIST_SKIP="$2"; shift 2;;
    --retry_min) RETRY_MIN="$2"; shift 2;;
    --min_order) MIN_ORDER="$2"; shift 2;;
    --fadvise_order2) FADVISE_ORDER2="$2"; shift 2;;
    --pglife) PGLIFE="$2"; shift 2;;
    --pgl_dur) PGL_DUR="$2"; shift 2;;
    --smaps2) SMAPS2="$2"; shift 2;;
    --smaps2_ms) SMAPS2_MS="$2"; shift 2;;
    --smaps2_tail_ms) SMAPS2_TAIL_MS="$2"; shift 2;;
    --smaps2_stop_s) SMAPS2_STOP_S="$2"; shift 2;;
    --quality_check) QUALITY_CHECK="$2"; shift 2;;
    --background_after_s) BACKGROUND_AFTER_S="$2"; shift 2;;
    --background_hold_s) BACKGROUND_HOLD_S="$2"; shift 2;;
    --extra_snap) EXTRA_SNAP="$2"; shift 2;;
    --extra_snap_ms) EXTRA_SNAP_MS="$2"; shift 2;;
    --offbig) OFFBIG="$2"; shift 2;;
    --cpu_list) CPU_LIST="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

[ -n "$SERIAL" ] || { echo "EXPF_SERIAL is empty" >&2; exit 2; }

# 启动组件由包名解析（换应用只改 app_pkg）
# 这里只做一次带重试的"尽力解析"：设备可能还没 boot 完（PackageManager 未就绪），
# 解析不到不算失败——脚本会在 boot_completed 之后、unlock 之前再解析一次。
APP_ENTRY=""
for _i in 1 2 3 4 5; do
  _t=$((20 * _i))
  APP_ENTRY=$(timeout "$_t" adb -s "$SERIAL" shell "cmd package resolve-activity --brief $APP_PKG" 2>/dev/null | tail -1 | tr -d '\r')
  case "$APP_ENTRY" in
    "$APP_PKG"/*) break;;
    *) APP_ENTRY=""; sleep 3;;
  esac
done
[ -n "$APP_ENTRY" ] || echo "[douyin_coldstart] warn: resolve-activity 暂时失败，脚本会在 boot 后重试"

mkdir -p "$OUT"
WORK="$OUT/work"
rm -rf "$WORK"
mkdir -p "$WORK/results" "$WORK/logs"

cp "$PKG/douyin_coldstart.sh" "$WORK/"
cp "$PKG/perfetto_round.cfg.txt" "$WORK/"
cp "$PKG/mlat_start.sh" "$WORK/"
cp "$PKG/pgl_start.sh" "$WORK/"
cp "$PKG/smaps_dump.sh" "$WORK/"
cp "$PKG/snap_scene.sh" "$WORK/"
[ -f "$PKG/mm_probe" ] && cp "$PKG/mm_probe" "$WORK/"
if [ "$SMAPS2" = "1" ]; then
  if [ ! -x "$PKG/smaps_sampler" ]; then
    echo "[douyin_coldstart] building smaps_sampler ..."
    bash "$PKG/build_smaps_sampler.sh" || { echo "build smaps_sampler failed" >&2; exit 2; }
  fi
  cp "$PKG/smaps_sampler" "$WORK/"
fi
if [ -x "$SRC/mmaplock_latency" ]; then
  ln -sf "$SRC/mmaplock_latency" "$WORK/mmaplock_latency"
else
  echo "missing $SRC/mmaplock_latency" >&2
  exit 2
fi
if [ "$PGLIFE" = "1" ]; then
  if [ -x "$SRC/pg_lifecycle" ]; then
    ln -sf "$SRC/pg_lifecycle" "$WORK/pg_lifecycle"
  else
    echo "missing $SRC/pg_lifecycle (or set --pglife 0)" >&2
    exit 2
  fi
fi

cat > "$WORK/config.env" <<EOF
SERIAL=$SERIAL
APP_PKG=$APP_PKG
APP_ENTRY=$APP_ENTRY
ROUNDS=1
AL_TAGS=""
AL_IMGS=""
CPU_LIST=$CPU_LIST
OFFBIG=$OFFBIG
OFFBIG_CPUS=7
UNLOCK_SETTLE_S=$SETTLE
DISP_WAIT_S=60
DSTATE_FINISH_S=5
MLAT_S=8
MLAT_T_US=100
ROUND_GAP_COOLDOWN=0
COOLDOWN_MAX_S=300
COOL_BIG_C=50
COOL_MID_C=55
DELETE_ACCOUNT=0
GROUP=$GROUP
LOCK_PCT=$LOCK_PCT
LOCK_CPU=$LOCK_CPU
STRIP_DR=$STRIP_DR
STRIP_KSWAPD=$STRIP_KSWAPD
EEXIST_SKIP=$EEXIST_SKIP
RETRY_MIN=$RETRY_MIN
MIN_ORDER=$MIN_ORDER
FADVISE_ORDER2=$FADVISE_ORDER2
PGLIFE=$PGLIFE
PGL_DUR=$PGL_DUR
PGL_READY_POLLS=$PGL_READY_POLLS
SMAPS2=$SMAPS2
SMAPS2_MS=$SMAPS2_MS
SMAPS2_TAIL_MS=$SMAPS2_TAIL_MS
SMAPS2_STOP_S=$SMAPS2_STOP_S
QUALITY_CHECK=$QUALITY_CHECK
BACKGROUND_AFTER_S=$BACKGROUND_AFTER_S
BACKGROUND_HOLD_S=$BACKGROUND_HOLD_S
EXTRA_SNAP=$EXTRA_SNAP
EXTRA_SNAP_MS=$EXTRA_SNAP_MS
SKIP_PREP=1
STATE_FILE=/tmp/opencode/expf_prepare_state_$SERIAL.env
EOF

echo "[douyin_coldstart] serial=$SERIAL group=$GROUP lock_pct=$LOCK_PCT settle=${SETTLE}s pglife=$PGLIFE smaps2=$SMAPS2 bg_after=${BACKGROUND_AFTER_S}s bg_hold=${BACKGROUND_HOLD_S}s"
cd "$WORK"
bash douyin_coldstart.sh 1 2>&1 | tee "$OUT/run.log"
rc=${PIPESTATUS[0]}

# ---- 把本轮质量门禁结果转成框架可消费的 backend_result.json ----
# valid=false 不改变退出码：本轮数据保留，但分析端必须剔除。
if [ -f "$WORK/quality.json" ]; then
  cp "$WORK/quality.json" "$OUT/quality.json"
  python3 - "$OUT" <<'PY'
import json, sys
from pathlib import Path
out = Path(sys.argv[1])
q = json.loads((out / "quality.json").read_text(encoding="utf-8"))
valid = bool(q.get("valid", True))
reason = "" if valid else str(q.get("reason") or "invalid")
res = {
    "valid": valid,
    "invalid_reason": reason,
    "timing": {
        "valid_rounds": 1 if valid else 0,
        "invalid_rounds": 0 if valid else 1,
        "resident_check": q.get("resident_check"),
        "resident_pages": q.get("resident_pages", {}),
    },
    "total_cycles": 1,
    "launch_failures": [] if valid else [f"invalid:{reason}"],
}
(out / "backend_result.json").write_text(
    json.dumps(res, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
PY
elif [ "$rc" -eq 0 ]; then
  python3 - "$OUT" <<'PY'
import json, sys
from pathlib import Path
out = Path(sys.argv[1])
res = {"valid": False, "invalid_reason": "quality_missing",
       "timing": {"valid_rounds": 0, "invalid_rounds": 1},
       "total_cycles": 1, "launch_failures": ["invalid:quality_missing"]}
(out / "backend_result.json").write_text(
    json.dumps(res, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
PY
fi

# 移动而不是拷贝：trace 约 38MB/轮，避免产物里出现两份
rm -rf "$OUT/results" "$OUT/logs"
mv "$WORK/results" "$OUT/results" 2>/dev/null || mkdir -p "$OUT/results"
mv "$WORK/logs" "$OUT/logs" 2>/dev/null || mkdir -p "$OUT/logs"
echo "[douyin_coldstart] exit=$rc results=$(ls "$OUT/results" 2>/dev/null | wc -l) files"
exit "$rc"
