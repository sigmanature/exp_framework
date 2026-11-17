#!/bin/bash
# boot_mem 的 prepare：按内存标准 V5.0 的开机内存口径准备被测的那次 boot。
#
#   clear-recent-apps + am write -> reboot -> 等 boot_completed
#   -> 关 WiFi/数据、关自动亮度、锁屏 10min、保持亮屏、解锁回桌面
#   -> 校验 recents 只剩 home、校验 boot arg 组别和 memcg -> 静置 wait_s
#
# 清最近任务必须在 reboot 之前：被测的这次 boot 要从空任务列表开始，
# 而不是 boot 后再清掉已经恢复过的任务。后端自己完成唯一一次 reboot，
# 框架侧不要开 precondition.restart。
set -u

SERIAL="${EXPF_SERIAL:-}"
WAIT_S="${EXPF_BACKEND_WAIT_S:-30}"
REBOOT="${EXPF_BACKEND_REBOOT:-1}"
GROUP="${EXPF_BACKEND_GROUP:-none}"
MEMCG="${EXPF_BACKEND_MEMCG:-none}"

log() { echo "[boot_mem.prepare $(date +%H:%M:%S)] $*"; }
sh_() { adb -s "$SERIAL" shell "$@"; }

[ -n "$SERIAL" ] || { echo "EXPF_SERIAL is empty" >&2; exit 2; }

# 最近任务里除 launcher home 之外还有几个 task
non_home_recents() {
  sh_ "dumpsys activity recents" 2>/dev/null | tr -d '\r' |
    awk '/\* Recent #[0-9]+:/ { n++; if ($0 !~ /type=home/) bad++ } END { print bad + 0 }'
}

boot_ok() {
  [ "$(sh_ getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ]
}

if [ "$REBOOT" = "1" ]; then
  if boot_ok; then
    sh_ am clear-recent-apps >/dev/null 2>&1
    w=$(sh_ am write 2>/dev/null | tr -d '\r')
    left=$(non_home_recents)
    [ "$left" = "0" ] || { echo "pre-boot recents still has $left non-home task(s)" >&2; exit 3; }
    log "pre-boot recents cleared ($w)"
  else
    log "device not booted yet, skip pre-boot recents clear"
  fi

  log "reboot $SERIAL"
  adb -s "$SERIAL" reboot >/dev/null 2>&1 || { echo "adb reboot failed" >&2; exit 2; }
  adb -s "$SERIAL" wait-for-device >/dev/null 2>&1 || { echo "wait-for-device failed" >&2; exit 2; }
  ok=0
  for i in $(seq 1 120); do boot_ok && { ok=1; break; }; sleep 2; done
  [ "$ok" = "1" ] || { echo "boot_completed timeout" >&2; exit 2; }
  log "boot_completed"
else
  log "reboot=0, skip reboot"
fi

# 文档前置：关 WiFi/数据、关自动亮度、锁屏 10min、保持亮屏、点亮解锁回桌面
log "preset: wifi/data off, brightness fixed, screen_off 600s, stay-on"
sh_ svc wifi disable >/dev/null 2>&1
sh_ svc data disable >/dev/null 2>&1
sh_ settings put system screen_brightness_mode 0 >/dev/null 2>&1
sh_ settings put system screen_off_timeout 600000 >/dev/null 2>&1
sh_ svc power stayon true >/dev/null 2>&1
sh_ input keyevent 224 >/dev/null 2>&1
sh_ wm dismiss-keyguard >/dev/null 2>&1
sh_ input keyevent 3 >/dev/null 2>&1
sleep 2

wifi=$(sh_ settings get global wifi_on | tr -d '\r')
bmode=$(sh_ settings get system screen_brightness_mode | tr -d '\r')
toff=$(sh_ settings get system screen_off_timeout | tr -d '\r')
stay=$(sh_ dumpsys power 2>/dev/null | tr -d '\r' | awk -F= '/mStayOn=/{print $2; exit}')
[ "$wifi" = "0" ] && [ "$bmode" = "0" ] && [ "$toff" = "600000" ] && [ "$stay" = "true" ] \
  || { echo "preset not in effect: wifi_on=$wifi brightness_mode=$bmode screen_off=$toff stay_on=$stay" >&2; exit 3; }
# mobile_data 只记录不校验：没插卡时它是残留设置值，代表不了数据连接状态；
# 文档的开机内存前置也只要求关 WiFi。
log "preset verified: wifi_on=0 brightness_mode=0 screen_off=600000 stay_on=true mobile_data=$(sh_ settings get global mobile_data | tr -d '\r')"

left=$(non_home_recents)
if [ "$REBOOT" = "1" ]; then
  # 正常情况应该只剩 home（pre-boot 的 clear + am write 会持久化）。
  # 如果 boot 后又冒出 task，多半是系统自己拉起的：记录任务名、清掉继续，
  # 但这轮标成 recents_after_boot>0，事后可以按 WARN 行筛掉。
  if [ "$left" != "0" ]; then
    tasks=$(sh_ "dumpsys activity recents" | tr -d '\r' | awk '/\* Recent #[0-9]+:/ && !/type=home/ {for (i = 1; i <= NF; i++) if ($i ~ /^A=/) print substr($i, index($i, ":") + 1)}' | tr '\n' ' ')
    log "WARN recents_after_boot=$left tasks=[$tasks]"
    sh_ am clear-recent-apps >/dev/null 2>&1
    sh_ am write >/dev/null 2>&1
    left=$(non_home_recents)
    [ "$left" = "0" ] || { echo "recents still dirty after clear: $left non-home task(s)" >&2; exit 3; }
  fi
  log "recents after boot: home only"
else
  log "reboot=0, skip recents check (left=$left)"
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
  cmdline=$(sh_ "cat /proc/cmdline" 2>/dev/null | tr -d '\r')
  echo "$cmdline" | tr ' ' '\n' | grep -qx "thp_anon=$WANT_THP" \
    || { echo "boot arg mismatch: want thp_anon=$WANT_THP; have: $(echo "$cmdline" | tr ' ' '\n' | grep -E 'thp_anon|fs_disable_large_folio' | tr '\n' ' ')" >&2; exit 3; }
  gfs=$(sh_ "su -c 'cat /sys/module/kernel/parameters/fs_disable_large_folio'" 2>/dev/null | tr -d '\r')
  [ "$gfs" = "$WANT_FS" ] \
    || { echo "fs_disable_large_folio=$gfs, want $WANT_FS (boot arg not in effect)" >&2; exit 3; }
  gmthp=$(sh_ "cat /sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled" 2>/dev/null | tr -d '\r')
  echo "$gmthp" | grep -q "\[$([ "$GROUP" = 16k ] && echo always || echo never)\]" \
    || { echo "mthp16k=[$gmthp], boot arg thp_anon did not take effect" >&2; exit 3; }
  log "group=$GROUP verified from boot arg: thp_anon=$WANT_THP fs_disable_large_folio=$gfs mthp16k=[$gmthp]"
else
  log "group=none, no boot-arg arm check"
fi

case "$MEMCG" in
  on)
    ctl=$(sh_ "su -c 'cat /sys/fs/cgroup/cgroup.controllers'" 2>/dev/null | tr -d '\r')
    echo "$ctl" | grep -qw memory \
      || { echo "memcg=on requested but cgroup.controllers='$ctl'" >&2; exit 3; }
    log "memcg=on verified: cgroup.controllers=[$ctl]"
    ;;
  off)
    ctl=$(sh_ "su -c 'cat /sys/fs/cgroup/cgroup.controllers'" 2>/dev/null | tr -d '\r')
    echo "$ctl" | grep -qw memory \
      && { echo "memcg=off requested but cgroup.controllers='$ctl'" >&2; exit 3; }
    log "memcg=off verified: cgroup.controllers=[$ctl]"
    ;;
  none) ;;
  *) echo "unknown memcg=$MEMCG" >&2; exit 2;;
esac

# 支付宝版本必须 ≥12.12.30：10.8.6 上 push 进程每 3.7s 被拉起一次再自己退出，
# 持续抖动整机 anon/swap（741s 内 199 次启动），把开机内存的稳态窗搅乱。
# 版本不够直接失败，不要产出脏数据。
aver=$(sh_ "dumpsys package com.eg.android.AlipayGphone" 2>/dev/null | tr -d '\r' | awk -F= '/versionName=/{print $2; exit}')
if [ -z "$aver" ]; then
  log "WARN alipay not installed, skip version check"
else
  echo "$aver" | awk -F. '{ if ($1+0 > 12 || ($1+0 == 12 && $2+0 > 12) || ($1+0 == 12 && $2+0 == 12 && $3+0 >= 30)) ok = 1 } END { exit (ok ? 0 : 1) }' \
    || { echo "alipay version=$aver < 12.12.30: push 进程会持续自起自退，先升级再跑" >&2; exit 3; }
  log "alipay version=$aver ok (>=12.12.30)"
fi

log "settle ${WAIT_S}s before sampling"
sleep "$WAIT_S"
log "ready; samplers may start"
