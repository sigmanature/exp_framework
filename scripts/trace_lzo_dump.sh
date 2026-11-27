#!/bin/sh
# 关掉 trace，把 trace 文件拉到 run_dir。
set -u
SERIAL=${1:-${EXPF_SERIAL:-}}
OUT=${2:-${EXPF_RUN_DIR:-.}}
[ -n "$SERIAL" ] || exit 0
adb -s "$SERIAL" shell 'su -c "
T=/sys/kernel/tracing
echo 0 > \$T/tracing_on
cat \$T/trace
echo nop > \$T/current_tracer
echo > \$T/set_graph_function
"' > "$OUT/decompress_trace.txt" 2>/dev/null
exit 0
