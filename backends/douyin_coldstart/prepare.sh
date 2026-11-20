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

# prepare_mode=none：不重启，只解析目标 entry/dir 写状态，供 run 阶段使用
if [ "${EXPF_BACKEND_PREPARE_MODE:-reboot}" = "none" ]; then
  APKG=${EXPF_BACKEND_APP_PKG:-com.eg.android.AlipayGphone}
  ENTRY=$(timeout 30 adb -s "$SERIAL" shell "cmd package resolve-activity --brief $APKG" 2>/dev/null | tail -1 | tr -d '\r')
  APATH=$(timeout 30 adb -s "$SERIAL" shell "pm path $APKG" 2>/dev/null | tr -d '\r' | sed -n 's/^package://p' | grep 'base\.apk$' | head -1)
  ADIR=${APATH%/base.apk}
  mkdir -p "$(dirname "$STATE_FILE")"
  {
    echo "APP_ENTRY=$ENTRY"
    echo "APP_CODE=$APATH"
    echo "APP_DIR=$ADIR"
  } > "$STATE_FILE"
  log "prepare_mode=none: no reboot; entry=$ENTRY dir=$ADIR state=$STATE_FILE"
  # 首启隐私/权限弹窗预处理：测量前跑一次，run 阶段会 force-stop 目标再正式启动
  ONBOARDING=${EXPF_BACKEND_ONBOARDING:-0}
  ONBOARDING_SCRIPT=${EXPF_BACKEND_ONBOARDING_SCRIPT:-}
  if [ "$ONBOARDING" = "1" ]; then
    if [ -n "$ONBOARDING_SCRIPT" ] && [ -f "$ONBOARDING_SCRIPT" ]; then
      log "onboarding: $ONBOARDING_SCRIPT serial=$SERIAL pkg=$APKG"
      bash "$ONBOARDING_SCRIPT" "$SERIAL" "$APKG" || log "WARNING: onboarding failed rc=$?"
      log "onboarding done"
    else
      log "WARNING: onboarding=1 but script missing: '${ONBOARDING_SCRIPT}'"
    fi
  fi
  exit 0
fi

mkdir -p "$(dirname "$STATE_FILE")"
cd "$WORK" || exit 2
PREPARE_ONLY=1 STATE_FILE="$STATE_FILE" ROUNDS=1 bash ./douyin_coldstart.sh
rc=$?
log "prepare exit=$rc state=$STATE_FILE"
exit "$rc"
