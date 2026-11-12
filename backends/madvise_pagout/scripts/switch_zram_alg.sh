#!/system/bin/sh
# 只换 zram 压缩算法。comp_algorithm 在 disksize 写入后会被锁死（-EBUSY），
# 所以必须先 swapoff + reset 重建。
#
# 用法（主机）：
#   adb shell su -c "sh /data/local/tmp/mpbench/switch_zram_alg.sh lz4"
#   adb shell su -c "sh /data/local/tmp/mpbench/switch_zram_alg.sh lz4 8589934592"
#
# 注意：swapoff 会丢弃 swap 里已有的页，不要在有重要进程时执行。
set -u

ALG=${1:-}
ZRAM_DEV=${ZRAM_DEV:-zram0}
ZPATH=/sys/block/$ZRAM_DEV
DEVPATH=/dev/block/$ZRAM_DEV
LOG=/data/local/tmp/mpbench/switch_zram_alg.log

log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }
die() { log "FATAL: $*"; exit 1; }

[ "$(id -u)" = "0" ] || die "需要 root；请用 adb shell su -c 调用"
[ -n "$ALG" ] || die "用法: switch_zram_alg.sh <alg> [disksize]"
[ -e "$ZPATH/disksize" ] || die "没有 $ZPATH/disksize"

DISKSIZE=${2:-$(cat "$ZPATH/disksize" 2>/dev/null)}
[ -n "$DISKSIZE" ] && [ "$DISKSIZE" != "0" ] || die "当前 disksize=0，请显式给第二个参数"

AVAIL=$(tr ' ' '\n' < "$ZPATH/comp_algorithm" | tr -d '[]' | tr '\n' ' ')
printf '%s\n' $AVAIL | grep -qx "$ALG" || die "$ALG 不在可用列表 [$AVAIL]"

mkdir -p /data/local/tmp/mpbench
log "=== switch_zram_alg $ALG disksize=$DISKSIZE ==="

if grep -q "^$DEVPATH " /proc/swaps; then
    log "swapoff $DEVPATH"
    swapoff "$DEVPATH" || die "swapoff 失败"
fi

echo 1 > "$ZPATH/reset" || die "写 reset=1 失败"
i=0
while [ $i -lt 10 ]; do
    [ "$(cat "$ZPATH/disksize" 2>/dev/null)" = "0" ] && break
    sleep 1
    i=$((i + 1))
done
[ "$(cat "$ZPATH/disksize" 2>/dev/null)" = "0" ] || die "reset 后 disksize 不为 0"

echo "$ALG" > "$ZPATH/comp_algorithm" || die "写 comp_algorithm 失败"
cur=$(awk '{for(i=1;i<=NF;i++){if($i ~ /^\[.*\]$/){gsub(/[\[\]]/,"",$i);print $i;exit}}}' "$ZPATH/comp_algorithm")
[ "$cur" = "$ALG" ] || die "comp_algorithm 回读 $cur != $ALG"

echo "$DISKSIZE" > "$ZPATH/disksize" || die "写 disksize 失败"
[ "$(cat "$ZPATH/disksize")" = "$DISKSIZE" ] || die "disksize 回读不符"

mkswap "$DEVPATH" || die "mkswap 失败"
swapon -p 100 "$DEVPATH" || die "swapon 失败"
grep -q "^$DEVPATH " /proc/swaps || die "swapon 后 /proc/swaps 里没有 $DEVPATH"

log "done: alg=$ALG disksize=$DISKSIZE swap=$(grep "^$DEVPATH " /proc/swaps)"
