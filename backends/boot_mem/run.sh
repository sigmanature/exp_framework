#!/bin/bash
# boot_mem 的 run：不跑负载，只保持采样窗 hold_s 秒。
set -u

HOLD_S=60
while [ $# -gt 0 ]; do
  case "$1" in
    --hold_s) HOLD_S="$2"; shift 2;;
    --wait_s|--reboot|--group|--memcg) shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

echo "[boot_mem.run $(date +%H:%M:%S)] hold ${HOLD_S}s"
sleep "$HOLD_S"
echo "[boot_mem.run $(date +%H:%M:%S)] done"
