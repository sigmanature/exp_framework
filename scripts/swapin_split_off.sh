#!/bin/sh
# 关闭 21 上的 swapin_split 统计（late_initcall 默认打开，重启后会复活）。
# 1A 的 7.1 内核没有这个节点，命令失败也无所谓，返回 0。
#
# 用法: swapin_split_off.sh [serial]
# 也接受环境变量 EXPF_SERIAL（expf hook 会注入）。
set -u

SERIAL=${1:-${EXPF_SERIAL:-}}
[ -n "$SERIAL" ] || exit 0

adb -s "$SERIAL" shell 'su -c "mount -t debugfs none /sys/kernel/debug 2>/dev/null; echo 0 > /sys/kernel/debug/swapin_split/enable 2>/dev/null; true"' >/dev/null 2>&1
exit 0
