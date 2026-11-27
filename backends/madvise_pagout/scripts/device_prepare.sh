#!/system/bin/sh
# 设备侧准备（需 root）。只设置并回读，绝不 start framework。
#
# 顺序：能力检测 -> framework 相关设置 ->(可选) stop framework -> zram 生命周期
#       -> 16K mTHP -> 锁频 -> 静置 -> 基线快照
#
# 用法（主机侧）：
#   adb shell su -c "sh /data/local/tmp/mpbench/device_prepare.sh /data/local/tmp/mpbench/device.env"
#
# 只支持两个 mode：
#   4k  -> hugepages-16kB/enabled = never
#   16k -> hugepages-16kB/enabled = always
set -u

ENVF=${1:-/data/local/tmp/mpbench/device.env}
[ -r "$ENVF" ] || { echo "FATAL: 读不到 $ENVF"; exit 2; }
. "$ENVF"

LOG=${PREPARE_LOG:-/data/local/tmp/mpbench/prepare.log}
mkdir -p "${LOG%/*}" 2>/dev/null
: > "$LOG"

log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }
note() { echo "$*" >> "$LOG"; }
die() { log "FATAL: $*"; exit 1; }

[ "$(id -u)" = "0" ] || die "需要 root（当前 uid=$(id -u)）；请用 adb shell su -c 调用"

MODE=${MODE:?device.env 里没有 MODE}
case "$MODE" in
    4k)            _thp=never;  _bypass=1 ;;
    16k|16k_bypass) _thp=always; _bypass=1 ;;
    16k_no_bypass) _thp=always; _bypass=0 ;;
    *) echo "FATAL: 未知 MODE=$MODE（只支持 4k / 16k_bypass / 16k_no_bypass）" >&2; exit 2 ;;
esac
WANT_THP=${WANT_THP:-$_thp}
WANT_BYPASS=${WANT_BYPASS:-$_bypass}
GROUP=${GROUP:-$MODE}
REMOTE_DIR=${REMOTE_DIR:-/data/local/tmp/mpbench}
ZRAM_DEV=${ZRAM_DEV:-zram0}
ZRAM_DISKSIZE=${ZRAM_DISKSIZE:-8589934592}
ZRAM_ALG=${ZRAM_ALG:-lzo-rle}
ZRAM_RESET=${ZRAM_RESET:-always}
SWAP_PRIO=${SWAP_PRIO:-100}
LOCK_FREQ_MODE=${LOCK_FREQ_MODE:-scaling_max}
SETTLE_S=${SETTLE_S:-5}
FRAMEWORK_STOP=${FRAMEWORK_STOP:-0}

MTHP16K=/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled
TOP_THP=/sys/kernel/mm/transparent_hugepage/enabled
ZPATH=/sys/block/$ZRAM_DEV
DEVPATH=/dev/block/$ZRAM_DEV
ZS_CLASSES=/sys/kernel/debug/zsmalloc/$ZRAM_DEV/classes

log "=== prepare start mode=$MODE ==="
note "[param] mode = $MODE"

# ---------------- 0. 能力检测 ----------------
# zsmalloc 统计要先有 debugfs 才看得见；只挂载，不依赖已有 pool。
grep -q ' /sys/kernel/debug ' /proc/mounts || \
    mount -t debugfs debugfs /sys/kernel/debug 2>/dev/null

have_mthp16k=no
[ -e "$MTHP16K" ] && have_mthp16k=yes
have_mpstat=no
[ -e "$ZPATH/multi_pages_stat" ] && have_mpstat=yes
have_zsstat=no
[ -e "$ZS_CLASSES" ] && have_zsstat=yes
have_bypass=no
[ -e /proc/sys/vm/zram_multi_pages_bypass ] && have_bypass=yes

log "[feature] mthp16k=$have_mthp16k multi_pages_stat=$have_mpstat zsmalloc_stat=$have_zsstat multi_pages_bypass=$have_bypass"
note "[param] feature_mthp16k = $have_mthp16k"
note "[param] feature_multi_pages_stat = $have_mpstat"
note "[param] feature_zsmalloc_stat = $have_zsstat"
note "[param] feature_multi_pages_bypass = $have_bypass"

# bypass 由框架的 config.zram.multi_pages_bypass 负责写，这里只读回校验。
# 没有这个节点的内核（没有多页压缩补丁）：4k / 16k_bypass 的语义不受影响，
# 只有 16k_no_bypass 依赖大块压缩，必须显式拒绝。
if [ "$have_bypass" = yes ]; then
    got_bypass=$(cat /proc/sys/vm/zram_multi_pages_bypass)
    # 框架在第 4 步（prepare 之后）才写 config.zram，这里读到的是上一轮遗留值，
    # 只提示不拦；权威校验在 device_run_bench.sh（那时 config.zram 已生效）。
    if [ "$got_bypass" = "$WANT_BYPASS" ]; then
        log "zram_multi_pages_bypass=$got_bypass（符合 mode=$MODE）"
    else
        log "WARN: zram_multi_pages_bypass=$got_bypass，mode=$MODE 期望 $WANT_BYPASS；以 run 前校验为准"
    fi
else
    case "$MODE" in
        16k_no_bypass) die "mode=$MODE 需要 /proc/sys/vm/zram_multi_pages_bypass，本内核没有（没有多页压缩补丁）" ;;
        *) log "WARN: 内核没有 /proc/sys/vm/zram_multi_pages_bypass，mode=$MODE 按 bypass=1 处理" ;;
    esac
fi

[ "$have_mthp16k" = yes ] || die "内核没有 $MTHP16K：无法把 folio 固定成 4K 或 16K，
  4k / 16k 两个 mode 都无法成立。
  需要 6.7+ 的 mTHP sysfs（CONFIG_TRANSPARENT_HUGEPAGE + hugepages-* 目录）。
  如果只是想测默认 THP 行为，这个工具帮不上忙，不要改 mode 硬跑。"

# ---------------- 1. framework（只 stop，不 start） ----------------
if [ "$FRAMEWORK_STOP" = "1" ]; then
    if [ -n "$(pidof system_server 2>/dev/null)" ]; then
        # 这些依赖 framework，必须在 stop 之前做完
        log "framework 相关设置（必须在 stop 之前：svc/settings/input 依赖 framework）"
        input keyevent KEYCODE_WAKEUP 2>/dev/null || true
        wm dismiss-keyguard 2>/dev/null || true
        svc power stayon true 2>/dev/null || true
        settings put global stay_on_while_plugged_in 3 2>/dev/null || true
        settings put system screen_off_timeout 1800000 2>/dev/null || true

        pid_before=$(pidof system_server 2>/dev/null)
        log "framework_stop=on: stop (system_server pid=$pid_before)"
        stop || die "执行 stop 失败"

        i=0
        while [ $i -lt 60 ]; do
            [ -z "$(pidof system_server 2>/dev/null)" ] && break
            sleep 1
            i=$((i + 1))
        done
        p=$(pidof system_server 2>/dev/null)
        [ -z "$p" ] || die "stop 后 60s 内 system_server 仍在（pid=$p）"
        log "framework stopped: system_server gone（本脚本不会 start）"
        note "[param] framework_stopped = 1"
    else
        log "framework 已经是 stopped（system_server 不存在），跳过 stop"
        note "[param] framework_stopped = 1(already)"
    fi
else
    if [ -z "$(pidof system_server 2>/dev/null)" ]; then
        log "WARN: FRAMEWORK_STOP=0，但当前 framework 是 stopped（上次没 start？）"
        log "WARN: 这组数据是在无 framework 状态跑的，跨组比较前请确认状态一致"
    else
        input keyevent KEYCODE_WAKEUP 2>/dev/null || true
        svc power stayon true 2>/dev/null || true
    fi
    note "[param] framework_stopped = 0"
fi

# ---------------- 2. zram 生命周期 ----------------
[ -e "$ZPATH/disksize" ] || die "没有 $ZPATH/disksize（内核没开 zram 或设备名不是 $ZRAM_DEV）"

read_alg() {
    awk '{for(i=1;i<=NF;i++){if($i ~ /^\[.*\]$/){gsub(/[\[\]]/,"",$i);print $i;exit}}}' \
        "$ZPATH/comp_algorithm"
}

cur_size=$(cat "$ZPATH/disksize")
cur_alg=$(read_alg)
avail=$(tr ' ' '\n' < "$ZPATH/comp_algorithm" | tr -d '[]' | tr '\n' ' ')
log "zram before: disksize=$cur_size alg=$cur_alg avail_alg=[$avail]"

printf '%s\n' $avail | grep -qx "$ZRAM_ALG" || \
    die "comp_algorithm $ZRAM_ALG 不在可用列表 [$avail]"

need=0
[ "$cur_size" != "$ZRAM_DISKSIZE" ] && need=1
[ "$cur_alg" != "$ZRAM_ALG" ] && need=1
case "$ZRAM_RESET" in
    always) need=1 ;;
    auto) ;;
    never)
        [ "$need" = "1" ] && die "ZRAM_RESET=never，但当前 disksize/alg 与目标不一致"
        ;;
    *) die "ZRAM_RESET 只能是 always/auto/never，得到 $ZRAM_RESET" ;;
esac

if [ "$need" = "1" ]; then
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

    # 顺序不能反：disksize 一旦写入，comp_algorithm 会返回 -EBUSY
    echo "$ZRAM_ALG" > "$ZPATH/comp_algorithm" || die "写 comp_algorithm 失败"
    got=$(read_alg)
    [ "$got" = "$ZRAM_ALG" ] || die "comp_algorithm 回读 $got != $ZRAM_ALG"

    echo "$ZRAM_DISKSIZE" > "$ZPATH/disksize" || die "写 disksize 失败"
    [ "$(cat "$ZPATH/disksize")" = "$ZRAM_DISKSIZE" ] || die "disksize 回读不符"
    log "zram reset: alg=$ZRAM_ALG disksize=$ZRAM_DISKSIZE"
fi

if ! grep -q "^$DEVPATH " /proc/swaps; then
    mkswap "$DEVPATH" || die "mkswap 失败"
    swapon -p "$SWAP_PRIO" "$DEVPATH" || die "swapon 失败"
fi
grep -q "^$DEVPATH " /proc/swaps || die "swapon 后 /proc/swaps 里没有 $DEVPATH"
log "zram ready: $(grep "^$DEVPATH " /proc/swaps)"
note "[param] zram_alg = $(read_alg)"
note "[param] zram_disksize = $(cat "$ZPATH/disksize")"
note "[param] swap = $(grep "^$DEVPATH " /proc/swaps)"

# ---------------- 3. 16K mTHP ----------------
want=$WANT_THP

echo "$want" > "$MTHP16K" || die "写 $MTHP16K=$want 失败"
grep -q "\[$want\]" "$MTHP16K" || die "16K mTHP 回读不符: $(cat "$MTHP16K")"
log "mthp16k=$want（$(cat "$MTHP16K")）"
note "[param] top_thp = $(cat "$TOP_THP" 2>/dev/null)"
note "[param] mthp16k = $(cat "$MTHP16K")"

# ---------------- 4. 锁频 ----------------
case "$LOCK_FREQ_MODE" in
    none)
        log "WARN: LOCK_FREQ_MODE=none，CPU 频率不受控，轮间波动会变大"
        ;;
    scaling_max)
        i=0
        while [ -e "/sys/devices/system/cpu/cpu$i/cpufreq" ]; do
            f=$(cat "/sys/devices/system/cpu/cpu$i/cpufreq/scaling_max_freq" 2>/dev/null)
            [ -n "$f" ] && echo "$f" > "/sys/devices/system/cpu/cpu$i/cpufreq/scaling_min_freq" 2>/dev/null
            i=$((i + 1))
        done
        i=0
        while [ -e "/sys/devices/system/cpu/cpu$i/cpufreq" ]; do
            note "[param] cpu${i}_min / max = $(cat /sys/devices/system/cpu/cpu$i/cpufreq/scaling_min_freq 2>/dev/null) / $(cat /sys/devices/system/cpu/cpu$i/cpufreq/scaling_max_freq 2>/dev/null)"
            i=$((i + 1))
        done
        log "lock_freq=scaling_max（scaling_min 跟随 scaling_max）"
        ;;
    global)
        tmp=$REMOTE_DIR/.freq.$$
        : > "$tmp"
        i=0
        while [ -e "/sys/devices/system/cpu/cpu$i/cpufreq" ]; do
            f=$(cat "/sys/devices/system/cpu/cpu$i/cpufreq/cpuinfo_max_freq" 2>/dev/null)
            [ -n "$f" ] && echo "$i $f" >> "$tmp"
            i=$((i + 1))
        done
        [ -s "$tmp" ] || { rm -f "$tmp"; die "读不到 cpuinfo_max_freq"; }

        # 按 cpuinfo_max_freq 分组：最低一组=little，最高一组=big，中间=mid
        awk -v L="$LOCK_FREQ_LITTLE" -v M="$LOCK_FREQ_MID" -v B="$LOCK_FREQ_BIG" '
            { cpu[NR] = $1; f[NR] = $2 + 0 }
            END {
                m = 0
                for (i = 1; i <= NR; i++) {
                    d = 0
                    for (j = 1; j <= m; j++) if (u[j] == f[i]) d = 1
                    if (!d) { m++; u[m] = f[i] }
                }
                for (i = 1; i <= m; i++)
                    for (j = i + 1; j <= m; j++)
                        if (u[j] < u[i]) { t = u[i]; u[i] = u[j]; u[j] = t }
                for (i = 1; i <= NR; i++) {
                    r = 0
                    for (j = 1; j <= m; j++) if (u[j] == f[i]) r = j
                    if (m == 1) v = B
                    else if (r == 1) v = L
                    else if (r == m) v = B
                    else v = M
                    printf "%s %s\n", cpu[i], v
                }
            }' "$tmp" > "$tmp.map"

        while read -r c v; do
            [ -n "$c" ] || continue
            node="/sys/devices/system/cpu/cpu$c/cpufreq/global_freq_lock"
            if [ ! -e "$node" ]; then
                rm -f "$tmp" "$tmp.map"
                die "cpu$c 没有 global_freq_lock；该内核不支持这种锁频，请用 LOCK_FREQ_MODE=scaling_max"
            fi
            echo "$v" > "$node" || die "写 $node 失败"
            got=$(cat "$node")
            [ "$got" = "$v" ] || die "$node 回读 $got != $v"
            note "[param] cpu${c}_global_freq_lock = $got"
        done < "$tmp.map"
        rm -f "$tmp" "$tmp.map"
        log "lock_freq=global（cluster 按 cpuinfo_max_freq 自动分组）"
        ;;
    *)
        die "LOCK_FREQ_MODE 只能是 global/scaling_max/none，得到 $LOCK_FREQ_MODE"
        ;;
esac

# ---------------- 5. 静置 + 基线快照 ----------------
if [ "${SETTLE_S:-0}" -gt 0 ] 2>/dev/null; then
    log "settle ${SETTLE_S}s"
    sleep "$SETTLE_S"
fi

log "baseline mm_stat = $(cat "$ZPATH/mm_stat" 2>/dev/null)"
[ -e "$ZPATH/multi_pages_stat" ] && \
    log "baseline multi_pages_stat = $(cat "$ZPATH/multi_pages_stat" 2>/dev/null)"
[ -e "$ZS_CLASSES" ] && \
    log "baseline zsmalloc classes = $(awk 'END{print NR" lines"}' "$ZS_CLASSES" 2>/dev/null)"
log "baseline loadavg = $(cat /proc/loadavg 2>/dev/null)"

log "=== prepare done mode=$MODE mthp16k=$want framework_stopped=${FRAMEWORK_STOP} ==="
