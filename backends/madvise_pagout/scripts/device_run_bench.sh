#!/system/bin/sh
# 设备侧执行一次实验：同一个 bench 进程跑完 ROUNDS 轮，前后各抓一次统计快照。
#
# 用法（主机侧）：
#   adb shell su -c "sh /data/local/tmp/mpbench/device_run_bench.sh /data/local/tmp/mpbench/device.env"
#
# 产物（$OUT_DIR）：
#   env.txt              本次实测的 alg / thp16k / swap / kernel
#   bench.log            bench 原始 stdout（每轮一行 + avg）
#   fault_probe.log      FAULT_PROBE=1 时才有
#   mm_stat.{before,after}.txt
#   mp_stat.{before,after}.txt      内核没有多页压缩痕迹时为空文件
#   zs_classes.{before,after}.txt   zsmalloc 原始统计表
set -u

ENVF=${1:-/data/local/tmp/mpbench/device.env}
[ -r "$ENVF" ] || { echo "FATAL: 读不到 $ENVF"; exit 2; }
. "$ENVF"

OUT=${OUT_DIR:?device.env 里没有 OUT_DIR}
BENCH=${BENCH_BIN:?device.env 里没有 BENCH_BIN}
ROUNDS=${ROUNDS:-10}
SIZE_MB=${SIZE_MB:-100}
PATTERN=${PATTERN:-period2k}
SWAPIN=${SWAPIN:-0}
FAULT_PROBE=${FAULT_PROBE:-0}
PIN_CPU=${PIN_CPU:-0x80}
# toybox 的 taskset 不认 0x 前缀，但接受十六进制字符串；统一去掉前缀
PIN_MASK=${PIN_CPU#0x}
BENCH_PID_FILE=${BENCH_PID_FILE:-}
BENCH_START_DELAY_S=${BENCH_START_DELAY_S:-0}
BENCH_FILE=${BENCH_FILE:-}
ZRAM_DEV=${ZRAM_DEV:-zram0}
GROUP=${GROUP:-$MODE}
REMOTE_DIR=${REMOTE_DIR:-/data/local/tmp/mpbench}
BENCH_WRAPPER_PID=${BENCH_WRAPPER_PID:-$REMOTE_DIR/bench.pid}

MTHP16K=/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled
ZPATH=/sys/block/$ZRAM_DEV
DEVPATH=/dev/block/$ZRAM_DEV
ZS_CLASSES=/sys/kernel/debug/zsmalloc/$ZRAM_DEV/classes

die() { echo "FATAL: $*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "需要 root；请用 adb shell su -c 调用"
[ -x "$BENCH" ] || die "$BENCH 不存在或不可执行"
mkdir -p "$OUT" || die "建不了 $OUT_DIR"

# ---------------- 校验 mode 真的生效（不信 prepare，回读为准） ----------------
case "$MODE" in
    4k)             want=never;  want_bypass=1 ;;
    16k|16k_bypass) want=always; want_bypass=1 ;;
    16k_no_bypass)  want=always; want_bypass=0 ;;
    *) die "未知 MODE=$MODE（只支持 4k / 16k_bypass / 16k_no_bypass）" ;;
esac
[ -n "${WANT_THP:-}" ] && want=$WANT_THP
[ -n "${WANT_BYPASS:-}" ] && want_bypass=$WANT_BYPASS
grep -q "\[$want\]" "$MTHP16K" 2>/dev/null || \
    die "MODE=$MODE 要求 16K mTHP=$want，实测 $(cat "$MTHP16K" 2>/dev/null)"

if [ -r /proc/sys/vm/zram_multi_pages_bypass ]; then
    got_bypass=$(cat /proc/sys/vm/zram_multi_pages_bypass)
    [ "$got_bypass" = "$want_bypass" ] || die \
        "MODE=$MODE 要求 zram_multi_pages_bypass=$want_bypass，实测 $got_bypass；检查 config.zram.multi_pages_bypass"
else
    case "$MODE" in
        16k_no_bypass) die "MODE=$MODE 需要 /proc/sys/vm/zram_multi_pages_bypass，本内核没有" ;;
        *) : ;;
    esac
fi

# ---------------- 环境快照 ----------------
read_alg() {
    awk '{for(i=1;i<=NF;i++){if($i ~ /^\[.*\]$/){gsub(/[\[\]]/,"",$i);print $i;exit}}}' \
        "$ZPATH/comp_algorithm"
}

{
    echo "mode=$MODE"
    echo "group=$GROUP"
    echo "thp16k=$(awk '{for(i=1;i<=NF;i++){if($i ~ /^\[.*\]$/){gsub(/[\[\]]/,"",$i);print $i;exit}}}' "$MTHP16K")"
    echo "bypass=$(cat /proc/sys/vm/zram_multi_pages_bypass 2>/dev/null || echo n/a)"
    echo "zram_alg=$(read_alg)"
    echo "zram_disksize=$(cat "$ZPATH/disksize" 2>/dev/null)"
    echo "swap=$(grep "^$DEVPATH " /proc/swaps 2>/dev/null)"
    echo "kernel=$(uname -r)"
    echo "rounds=$ROUNDS"
    echo "size_mb=$SIZE_MB"
    echo "pattern=$PATTERN"
    echo "swapin=$SWAPIN"
    echo "bench_file=$BENCH_FILE"
    echo "pin_cpu=$PIN_CPU"
} > "$OUT/env.txt"

# ---------------- 前后快照 ----------------
snap() {
    cat "$ZPATH/mm_stat" > "$OUT/mm_stat.$1.txt" 2>/dev/null || :
    cat "$ZPATH/multi_pages_stat" > "$OUT/mp_stat.$1.txt" 2>/dev/null || :
    cat "$ZS_CLASSES" > "$OUT/zs_classes.$1.txt" 2>/dev/null || :
}

# ---------------- 组装参数 ----------------
if [ -n "$BENCH_FILE" ]; then
    [ -f "$BENCH_FILE" ] || die "BENCH_FILE 不存在: $BENCH_FILE"
    COMMON="--file $BENCH_FILE"
else
    COMMON="--size-mb $SIZE_MB --pattern $PATTERN"
    [ -n "${SEED:-}" ] && COMMON="$COMMON --seed $SEED"
fi

ROUND_ARGS="$COMMON --rounds $ROUNDS"
[ "$SWAPIN" = "1" ] && ROUND_ARGS="$ROUND_ARGS --swapin"

# ---------------- 可选：fault probe（不测 pageout） ----------------
if [ "$FAULT_PROBE" = "1" ]; then
    echo ">>> fault-probe: $BENCH $COMMON --fault-probe"
    taskset "$PIN_MASK" "$BENCH" $COMMON --fault-probe > "$OUT/fault_probe.log" 2>&1
    echo ">>> fault_probe rc=$?"
fi

# ---------------- 正式跑 ----------------
snap before

echo ">>> $(date '+%F %T') bench start: rounds=$ROUNDS size_mb=$SIZE_MB pattern=$PATTERN swapin=$SWAPIN pin=$PIN_CPU"

# 总是经过一层 sh：把 exec 后的 pid 写到固定位置（停止/清理时按它 kill），
# 顺带支持用户自己的 pidfile 和启动延迟。exec 之后 PID 不变，采样器 attach 到的
# 就是真正的 bench 进程。
rm -f "$BENCH_WRAPPER_PID"
inner="echo \$\$ > $BENCH_WRAPPER_PID; "
[ -n "$BENCH_PID_FILE" ] && inner="$inner echo \$\$ > $BENCH_PID_FILE; "
[ "${BENCH_START_DELAY_S:-0}" -gt 0 ] 2>/dev/null && inner="$inner sleep $BENCH_START_DELAY_S; "
inner="$inner exec $BENCH $ROUND_ARGS"
taskset "$PIN_MASK" sh -c "$inner" > "$OUT/bench.log" 2>&1
rc=$?

snap after

n=$(grep -c '^round ' "$OUT/bench.log" 2>/dev/null)
echo ">>> $(date '+%F %T') bench rc=$rc rounds_parsed=$n expected=$ROUNDS"
head -2 "$OUT/bench.log"
tail -2 "$OUT/bench.log"

if [ "$rc" != "0" ]; then
    die "bench 退出码 $rc，完整输出见 $OUT/bench.log"
fi
[ "$n" = "$ROUNDS" ] || die "轮数不符：解析到 $n 轮，期望 $ROUNDS 轮（见 $OUT/bench.log）"

exit 0
