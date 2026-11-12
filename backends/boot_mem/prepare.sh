#!/bin/bash
# boot_mem 的 prepare 钩子：重启 + 等 boot_completed + 校验 boot arg 组状态 + wait_s。
# 该钩子在 sample_start 之前执行，所以 reboot 和等待都不计入采样窗口。
# 组状态（mTHP / fs_disable_large_folio）必须来自 boot arg；prepare 只校验不写 sysfs。
set -u

SERIAL="${EXPF_SERIAL:-}"
WAIT_S="${EXPF_BACKEND_WAIT_S:-30}"
REBOOT="${EXPF_BACKEND_REBOOT:-1}"
GROUP="${EXPF_BACKEND_GROUP:-none}"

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

# 组状态必须由 boot arg 决定（vendor_boot bootconfig 的 thp_anon /
# fs_disable_large_folio）。boot 完成后再写 sysfs 只影响新分配，不会拆掉
# boot 阶段已经进 deferred split 队列的 folio——早期 A/B 就是被这个污染的。
# 这里只读回校验，不写任何 sysfs；不匹配直接失败，避免继续产出脏数据。
case "$GROUP" in
  16k) WANT_THP="16K:always"; WANT_FS=0;;
  4k)  WANT_THP="16K:never";  WANT_FS=1;;
  none) WANT_THP=""; WANT_FS="";;
  *) echo "unknown group=$GROUP" >&2; exit 2;;
esac
if [ -n "$WANT_THP" ]; then
  cmdline=$(adb -s "$SERIAL" shell "cat /proc/cmdline" 2>/dev/null | tr -d '\r')
  echo "$cmdline" | tr ' ' '\n' | grep -qx "thp_anon=$WANT_THP" \
    || { echo "boot arg mismatch: want thp_anon=$WANT_THP; have: $(echo "$cmdline" | tr ' ' '\n' | grep -E 'thp_anon|fs_disable_large_folio' | tr '\n' ' ')" >&2; exit 3; }
  gfs=$(adb -s "$SERIAL" shell "su -c 'cat /sys/module/kernel/parameters/fs_disable_large_folio'" 2>/dev/null | tr -d '\r')
  [ "$gfs" = "$WANT_FS" ] \
    || { echo "fs_disable_large_folio=$gfs, want $WANT_FS (boot arg not in effect)" >&2; exit 3; }
  gmthp=$(adb -s "$SERIAL" shell "cat /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled" 2>/dev/null | tr -d '\r')
  echo "$gmthp" | grep -q "\[$([ "$GROUP" = 16k ] && echo always || echo never)\]" \
    || { echo "mthp16k=[$gmthp], boot arg thp_anon did not take effect" >&2; exit 3; }
  log "group=$GROUP verified from boot arg: thp_anon=$WANT_THP fs_disable_large_folio=$gfs mthp16k=[$gmthp]"
else
  log "group=none, no boot-arg arm check"
fi

MEMCG="${EXPF_BACKEND_MEMCG:-none}"
case "$MEMCG" in
  on)
    ctl=$(adb -s "$SERIAL" shell "su -c 'cat /sys/fs/cgroup/cgroup.controllers'" 2>/dev/null | tr -d '\r')
    echo "$ctl" | grep -qw memory \
      || { echo "memcg=on requested but cgroup.controllers='$ctl'" >&2; exit 3; }
    log "memcg=on verified: cgroup.controllers=[$ctl]"
    ;;
  off)
    ctl=$(adb -s "$SERIAL" shell "su -c 'cat /sys/fs/cgroup/cgroup.controllers'" 2>/dev/null | tr -d '\r')
    echo "$ctl" | grep -qw memory \
      && { echo "memcg=off requested but cgroup.controllers='$ctl'" >&2; exit 3; }
    log "memcg=off verified: cgroup.controllers=[$ctl]"
    ;;
  none) ;;
  *) echo "unknown memcg=$MEMCG" >&2; exit 2;;
esac

log "wait ${WAIT_S}s before sampling"
sleep "$WAIT_S"
log "ready; samplers may start"
