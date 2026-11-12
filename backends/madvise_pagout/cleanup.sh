#!/bin/bash
# madvise_pagout 的 cleanup 钩子：清掉可能残留的 bench 进程；不恢复 framework。
#
# 和 py 后端一致：framework 只 stop、不 start。连续多个 micro-bench 保持 stopped，
# 避免每轮 start 带来的后台负载和热状态变化；要恢复由操作者手动执行。
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
. "$HERE/lib.sh"

load_env

if [ -n "$SERIAL" ] && command -v adb >/dev/null 2>&1; then
    ADB=(adb -s "$SERIAL")
    _cmd="p=\$(cat $REMOTE_DIR/bench.pid 2>/dev/null); "
    _cmd="$_cmd if [ -n \"\$p\" ] && tr \"\\0\" \" \" < /proc/\$p/cmdline 2>/dev/null | grep -qF $BENCH_REMOTE; then kill -9 \$p; fi; "
    _cmd="$_cmd rm -f $REMOTE_DIR/bench.pid; true"
    if [ "$("${ADB[@]}" shell id -u 2>/dev/null | tr -d '\r')" = "0" ]; then
        "${ADB[@]}" shell "$_cmd" >/dev/null 2>&1 || \
            warn "清理设备上的 bench 进程失败（设备可能已离线）"
    else
        "${ADB[@]}" shell "su -c '$_cmd'" >/dev/null 2>&1 || \
            warn "清理设备上的 bench 进程失败（设备可能已离线）"
    fi
fi

if [ "$FRAMEWORK_STOP" = "1" ]; then
    _start_cmd="adb -s ${SERIAL:-<serial>} shell su -c start"
    warn "framework 仍处于 stopped（本后端不会自动 start）；恢复：$_start_cmd"
    if [ -n "${EXPF_OUT:-}" ]; then
        printf '%s\n' "$_start_cmd" > "$EXPF_OUT/framework_manual_start.txt" 2>/dev/null || true
    fi
fi

exit 0
