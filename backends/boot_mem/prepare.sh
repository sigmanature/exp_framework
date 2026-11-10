#!/bin/bash
# boot_mem 的 prepare 钩子：重启 + 等 boot_completed + wait_s。
# 该钩子在 sample_start 之前执行，所以 reboot 和等待都不计入采样窗口。
set -u

SERIAL="${EXPF_SERIAL:-}"
WAIT_S="${EXPF_BACKEND_WAIT_S:-30}"
REBOOT="${EXPF_BACKEND_REBOOT:-1}"

log() { echo "[boot_mem.prepare $(date +%H:%M:%S)] $*"; }

[ -n "$SERIAL" ] || { echo "EXPF_SERIAL is empty" >&2; exit 2; }

if [ "$REBOOT" = "1" ]; then
  log "reboot $SERIAL"
  adb -s "$SERIAL" reboot >/dev/null 2>&1 || { echo "adb reboot failed" >&2; exit 2; }
  adb -s "$SERIAL" wait-for-device >/dev/null 2>&1 || { echo "wait-for-device failed" >&2; exit 2; }
  ok=0
  for i in $(seq 1 120); do
    b=$(adb -s "$SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')
    if [ "$b" = "1" ]; then ok=1; break; fi
    sleep 2
  done
  [ "$ok" = "1" ] || { echo "boot_completed timeout" >&2; exit 2; }
  log "boot_completed"
else
  log "reboot=0, skip reboot"
fi

log "wait ${WAIT_S}s before sampling"
sleep "$WAIT_S"
log "ready; samplers may start"
