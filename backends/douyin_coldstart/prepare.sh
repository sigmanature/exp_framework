#!/bin/bash
# douyin_coldstart 的 prepare 钩子：reboot + boot + group + 锁频 + 门禁 + settle + drop。
# 该钩子在 sample_start 之前执行；trace sampler 因此能在 prepare 之后启动，
# 覆盖 am start 的冷启动窗，而不是被 backend 自己的 reboot 冲掉。
set -u

PKG="$(cd "$(dirname "$0")" && pwd)"
OUT="${EXPF_OUT:-/tmp/opencode/douyin_prepare}"
WORK="$OUT/work"
SERIAL="${EXPF_SERIAL:-}"
STATE_FILE="/tmp/opencode/expf_prepare_state_${SERIAL}.env"

log() { echo "[douyin_coldstart.prepare $(date +%H:%M:%S)] $*"; }

[ -n "$SERIAL" ] || { echo "EXPF_SERIAL is empty" >&2; exit 2; }

rm -rf "$WORK"
mkdir -p "$WORK"
cp "$PKG/douyin_coldstart.sh" "$WORK/"
cp "$PKG/snap_scene.sh" "$WORK/"
[ -f "$PKG/mm_probe" ] && cp "$PKG/mm_probe" "$WORK/"
cat > "$WORK/config.env" <<EOF
SERIAL=$SERIAL
APP_PKG=${EXPF_BACKEND_APP_PKG:-com.eg.android.AlipayGphone}
APP_ENTRY=""
ROUNDS=1
AL_TAGS=""
AL_IMGS=""
CPU_LIST=${EXPF_BACKEND_CPU_LIST:-0,1,2,3,4,5,6}
OFFBIG=${EXPF_BACKEND_OFFBIG:-1}
OFFBIG_CPUS=7
UNLOCK_SETTLE_S=${EXPF_BACKEND_SETTLE_S:-45}
DISP_WAIT_S=60
DSTATE_FINISH_S=5
ROUND_GAP_COOLDOWN=0
COOLDOWN_MAX_S=300
COOL_BIG_C=50
COOL_MID_C=55
DELETE_ACCOUNT=0
LOCK_PCT=${EXPF_BACKEND_LOCK_PCT:-75}
LOCK_CPU=${EXPF_BACKEND_LOCK_CPU:-1}
BACKGROUND_AFTER_S=${EXPF_BACKEND_BACKGROUND_AFTER_S:-0}
BACKGROUND_HOLD_S=${EXPF_BACKEND_BACKGROUND_HOLD_S:-20}
STATE_FILE=$STATE_FILE
EOF

mkdir -p "$(dirname "$STATE_FILE")"
cd "$WORK" || exit 2
PREPARE_ONLY=1 STATE_FILE="$STATE_FILE" ROUNDS=1 bash ./douyin_coldstart.sh
rc=$?
log "prepare exit=$rc state=$STATE_FILE"
exit "$rc"
