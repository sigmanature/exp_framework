#!/bin/sh
# 在设备上只对 lzo1x_decompress_safe 开 function_graph，测每次解压的耗时。
set -u
SERIAL=${1:-${EXPF_SERIAL:-}}
[ -n "$SERIAL" ] || exit 0
adb -s "$SERIAL" shell 'su -c "
T=/sys/kernel/tracing
echo 0 > \$T/tracing_on
echo nop > \$T/current_tracer
echo > \$T/set_graph_function
echo 16384 > \$T/buffer_size_kb
echo lzo1x_decompress_safe > \$T/set_graph_function
echo function_graph > \$T/current_tracer
echo 1 > \$T/tracing_on
"' >/dev/null 2>&1
exit 0
