#!/bin/sh
# 把当前 boot 的 /proc/kallsyms 存到 run_dir，供 simpleperf 报告解析模块符号。
set -u
SERIAL=${1:-${EXPF_SERIAL:-}}
OUT=${2:-${EXPF_RUN_DIR:-.}}
[ -n "$SERIAL" ] || exit 0
adb -s "$SERIAL" shell 'su -c "cat /proc/kallsyms"' > "$OUT/kallsyms.txt" 2>/dev/null
exit 0
