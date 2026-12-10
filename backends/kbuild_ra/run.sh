#!/bin/bash
# kbuild_ra：内核实验主机上的负载脚本（自洽，可手动跑；expf 通过 --参数 调用）。
#   用法: run.sh [--mode smoke|build|read] [--rounds N] [--jobs N] [--src DIR]
#                [--kconfig FILE] [--out_dir_base PREFIX] [--target "bzImage"]
#                [--mods_n N] [--swap disk|zram|both] [--zram_mb M] [--zram_algo A]
# 产物（写进 $EXPF_OUT）：meta.txt / rounds.csv / swapstate.txt / time-<i>.txt
#                         / build-<i>.log / ra_stats_before|after-<i>.txt
set -u

mode=smoke; rounds=1; jobs=10
src=/home/test/kexp-src
obase=/home/test/expf-kbuild
kconfig=/home/test/linux-mm-new/linux-arm64/.config
kconfig_mode=file
config_fragments=""
extra_configs=""
target=bzImage
arch=arm64
mods_n=0
swap=disk; zram_mb=4096; zram_algo=zstd
read_files=""; read_mb=0

# 架构与交叉工具链：默认 arm64 交叉；arch=x86 走本机原生 x86_64。
CROSS=""

while [ $# -gt 0 ]; do
    case "$1" in
        --mode)       mode="$2"; shift 2;;
        --rounds)     rounds="$2"; shift 2;;
        --jobs)       jobs="$2"; shift 2;;
        --src)        src="$2"; shift 2;;
        --kconfig)    kconfig="$2"; shift 2;;
        --kconfig_mode) kconfig_mode="$2"; shift 2;;
        --config_fragments) config_fragments="$2"; shift 2;;
        --extra_configs) extra_configs="$2"; shift 2;;
        --out_dir_base) obase="$2"; shift 2;;
        --target)     target="$2"; shift 2;;
        --arch)       arch="$2"; shift 2;;
        --mods_n)     mods_n="$2"; shift 2;;
        --swap)       swap="$2"; shift 2;;
        --zram_mb)    zram_mb="$2"; shift 2;;
        --zram_algo)  zram_algo="$2"; shift 2;;
        --read_files) read_files="$2"; shift 2;;
        --read_mb)    read_mb="$2"; shift 2;;
        *) echo "未知参数: $1" >&2; exit 2;;
    esac
done

case "$arch" in
    arm64) CROSS="ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu-";;
    x86)   CROSS="ARCH=x86_64";;
    *)     echo "未知 arch: $arch（arm64 / x86）" >&2; exit 2;;
esac

OUT="${EXPF_OUT:?EXPF_OUT 未设置}"
mkdir -p "$OUT"

trap 'echo "[kbuild_ra] interrupted"; exit 0' INT TERM

alloc_sum() { grep -E '^allocstall' /proc/vmstat | awk '{s+=$2} END{print s+0}'; }
vkey() { awk -v k="$1" '$1==k{v=$2} END{print v+0}' /proc/vmstat; }
# zram 多页计数器（v3 的 debug_stat 是文本，这里只取其中的数字，顺序：
# write read failed_write failed_read partial_write partial_read miss_free）
mp_raw() { tr -cs '0-9' ' ' < /sys/block/zram0/multi_pages_debug_stat 2>/dev/null; }
psi_some() { awk '/^some/{for(i=1;i<=NF;i++) if($i ~ /^total=/){sub("total=","",$i); print $i; exit}}' /proc/pressure/memory; }
meminfo() { awk -v k="$1:" '$1==k{print $2}' /proc/meminfo; }
buddy_o9() { awk '{s+=$14} END{print s+0}' /proc/buddyinfo; }
extfrag() { cat /sys/kernel/debug/extfrag/extfrag_index 2>/dev/null | tr '\n' ' '; }

# —— swap 形态（disk / zram / both）：整场设置一次，记录到 swapstate.txt ——
setup_swap() {
    case "$swap" in
        zram|both)
            modprobe zram 2>/dev/null || { echo "modprobe zram 失败"; return 1; }
            [ "$swap" = zram ] && swapoff -a 2>/dev/null
            if [ -e /sys/block/zram0 ]; then
                swapoff /dev/zram0 2>/dev/null || true
                echo 1 > /sys/block/zram0/reset 2>/dev/null || true
                echo "$zram_algo" > /sys/block/zram0/comp_algorithm 2>/dev/null || true
                echo "${zram_mb}M" > /sys/block/zram0/disksize || return 1
                mkswap /dev/zram0 >/dev/null 2>&1
                swapon /dev/zram0 || return 1
            fi
            ;;
        disk)
            swapoff /dev/zram0 2>/dev/null || true
            grep -q '/swap.img' /proc/swaps || swapon /swap.img 2>/dev/null || true
            ;;
    esac
    {
        echo "== swap=$swap zram_mb=$zram_mb zram_algo=$zram_algo =="
        cat /proc/swaps
        grep -E '^MemTotal' /proc/meminfo
    } > "$OUT/swapstate.txt"
}

{
    echo "mode=$mode rounds=$rounds jobs=$jobs"
    echo "kernel=$(uname -r)"
    echo "mem_total_kb=$(meminfo MemTotal)"
    echo "src=$src kconfig=$kconfig target=$target out_dir_base=$obase"
    echo "arch=$arch cross_compile=${CROSS#ARCH=* }"
    echo "mods_n=$mods_n swap=$swap zram_mb=$zram_mb zram_algo=$zram_algo"
    echo "kconfig_mode=$kconfig_mode fragments=[$config_fragments] extra=[$extra_configs]"
    echo "read_files=$read_files read_mb=$read_mb"
    for k in filemap_nodr readahead_nodr readahead_enomem_continue; do
        [ -r "/proc/sys/vm/$k" ] && echo "knob[$k]=$(cat /proc/sys/vm/$k)"
    done
} | tee "$OUT/meta.txt"

echo "round,real_s,user_s,sys_s,allocstall_sum,psi_mem_some_us,rc,allocstall_normal,allocstall_movable,oom_kill,pgscan_direct,pgsteal_direct,compact_stall,compact_success,memfree_kb,anon_kb,cached_kb,buddy9_free,ko_count,alloc_stall_wmark,alloc_stall_fragment,pswpout,pswpin,mp_write,mp_read,mp_fail_write,mp_fail_read,mp_partial_write,mp_partial_read,mp_miss_free" > "$OUT/rounds.csv"

# mods_n>0：裁剪 config 只保留前 N 个 =m 模块（+依赖），构建目标改为 vmlinux+modules
trim_config() {
    local O="$1" n="$2"
    grep -E '^CONFIG_[A-Z0-9_]+=m$' "$O/.config" | head -n "$n" | cut -d= -f1 > "$OUT/keep_modules.txt"
    sed -i 's/^CONFIG_\([A-Z0-9_]*\)=m$/CONFIG_\1=n/' "$O/.config"
    while read -r s; do
        [ -n "$s" ] && ( cd "$src" && scripts/config --file "$O/.config" --module "$s" )
    done < "$OUT/keep_modules.txt"
    ( cd "$src" && make $CROSS O="$O" olddefconfig >/dev/null 2>&1 )
    echo "kept_m=$(grep -c '=m' "$O/.config")"
}

case "$mode" in
smoke)
    a0=$(alloc_sum); p0=$(psi_some)
    t0=$(date +%s%N)
    head -c 1048576 "$src/Makefile" > /dev/null 2>&1 || true
    sleep 2
    t1=$(date +%s%N)
    a1=$(alloc_sum); p1=$(psi_some)
    awk -v t0="$t0" -v t1="$t1" -v a0="$a0" -v a1="$a1" -v p0="$p0" -v p1="$p1" \
        'BEGIN{printf "1,%.2f,0,0,%d,%d,0\n", (t1-t0)/1e9, a1-a0, p1-p0}' >> "$OUT/rounds.csv"
    ;;
build)
    TIMEFORMAT='%R %U %S'
    setup_swap || { echo "swap 设置失败" >&2; exit 3; }
    i=1
    while [ "$i" -le "$rounds" ]; do
        O="$obase-$i"
        rm -rf "$O"; mkdir -p "$O"
        case "$kconfig_mode" in
            file)       cp "$kconfig" "$O/.config" ;;
            defconfig|allmodconfig|allyesconfig)
                        ( cd "$src" && make $CROSS O="$O" "$kconfig_mode" >/dev/null 2>&1 ) ;;
            *)          echo "未知 kconfig_mode: $kconfig_mode" >&2; exit 2 ;;
        esac
        # 追加配置片段（scripts/kconfig/merge_config.sh 语义）
        if [ -n "$config_fragments" ]; then
            printf '%s' "$config_fragments" | tr ',' '\n' | while read -r frag; do
                [ -n "$frag" ] || continue
                "$src/scripts/kconfig/merge_config.sh" -O "$O" "$O/.config" "$frag" >/dev/null 2>&1 || {
                    echo "merge_config 失败: $frag" >&2; exit 3; }
            done
        fi
        # 逐条打开/关闭（CONFIG_FOO=y|n|m|<value>）
        if [ -n "$extra_configs" ]; then
            printf '%s' "$extra_configs" | tr ',' '\n' | while read -r item; do
                [ -n "$item" ] || continue
                key=${item%%=*}; val=${item#*=}
                key=${key#CONFIG_}
                case "$val" in
                    y) ( cd "$src" && scripts/config --file "$O/.config" --enable "$key" ) ;;
                    n) ( cd "$src" && scripts/config --file "$O/.config" --disable "$key" ) ;;
                    m) ( cd "$src" && scripts/config --file "$O/.config" --module "$key" ) ;;
                    *) ( cd "$src" && scripts/config --file "$O/.config" --set-val "$key" "$val" ) ;;
                esac
            done
        fi
        ( cd "$src" && make $CROSS O="$O" olddefconfig >/dev/null 2>&1 )
        echo "round $i config: cfg=$(grep -c '^CONFIG_' "$O/.config") mod=$(grep -c '=m$' "$O/.config")"
        targets="$target"
        if [ "$mods_n" -gt 0 ]; then
            trim_config "$O" "$mods_n" | tee -a "$OUT/meta.txt"
            targets="vmlinux modules"
        fi
        sync; echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true
        {
            grep -E '^(MemFree|Cached|AnonPages):' /proc/meminfo
            cat /proc/buddyinfo
            grep -E '^(allocstall|alloc_stall_wmark|alloc_stall_fragment|oom_kill|pgscan_direct|pgsteal_direct|compact_stall|compact_success|workingset_refault_file|pgpgin)' /proc/vmstat
            echo "extfrag=$(extfrag)"
        } > "$OUT/startstate-$i.txt"
        mf=$(meminfo MemFree); an=$(meminfo AnonPages); ca=$(meminfo Cached); b9=$(buddy_o9)
        a0=$(alloc_sum); n0=$(vkey allocstall_normal); m0=$(vkey allocstall_movable)
        ok0=$(vkey oom_kill); sd0=$(vkey pgscan_direct); st0=$(vkey pgsteal_direct)
        asw0=$(vkey alloc_stall_wmark); asf0=$(vkey alloc_stall_fragment)
        c0=$(vkey compact_stall); cs0=$(vkey compact_success); p0=$(psi_some)
        po0=$(vkey pswpout); pi0=$(vkey pswpin)
        set -- $(mp_raw); mpw0=${1:-0}; mpr0=${2:-0}; mpfw0=${3:-0}; mpfr0=${4:-0}; mppw0=${5:-0}; mppr0=${6:-0}; mpm0=${7:-0}
        cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_before-$i.txt" 2>/dev/null || true
        { time make -C "$src" $CROSS O="$O" -j"$jobs" $targets > "$OUT/build-$i.log" 2>&1 ; } 2> "$OUT/time-$i.txt"
        rc=$?
        cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_after-$i.txt" 2>/dev/null || true
        a1=$(alloc_sum); n1=$(vkey allocstall_normal); m1=$(vkey allocstall_movable)
        ok1=$(vkey oom_kill); sd1=$(vkey pgscan_direct); st1=$(vkey pgsteal_direct)
        asw1=$(vkey alloc_stall_wmark); asf1=$(vkey alloc_stall_fragment)
        c1=$(vkey compact_stall); cs1=$(vkey compact_success); p1=$(psi_some)
        po1=$(vkey pswpout); pi1=$(vkey pswpin)
        set -- $(mp_raw); mpw1=${1:-0}; mpr1=${2:-0}; mpfw1=${3:-0}; mpfr1=${4:-0}; mppw1=${5:-0}; mppr1=${6:-0}; mpm1=${7:-0}
        ko=$(find "$O" -name '*.ko' 2>/dev/null | wc -l)
        read -r real user sys < "$OUT/time-$i.txt"
        echo "$i,$real,$user,$sys,$((a1-a0)),$((p1-p0)),$rc,$((n1-n0)),$((m1-m0)),$((ok1-ok0)),$((sd1-sd0)),$((st1-st0)),$((c1-c0)),$((cs1-cs0)),$mf,$an,$ca,$b9,$ko,$((asw1-asw0)),$((asf1-asf0)),$((po1-po0)),$((pi1-pi0)),$((mpw1-mpw0)),$((mpr1-mpr0)),$((mpfw1-mpfw0)),$((mpfr1-mpfr0)),$((mppw1-mppw0)),$((mppr1-mppr0)),$((mpm1-mpm0))" >> "$OUT/rounds.csv"
        if [ "$rc" -eq 0 ]; then st=ok; else st=FAIL; fi
        echo "round $i/$rounds $st rc=$rc wall=${real}s user=${user}s sys=${sys}s allocstall=$((a1-a0)) oom=$((ok1-ok0)) pgscan_direct=$((sd1-sd0)) compact=$((c1-c0)) buddy9=$b9 ko=$ko pswpout=$((po1-po0)) pswpin=$((pi1-pi0)) mp_write=$((mpw1-mpw0)) mp_read=$((mpr1-mpr0)) mp_partial_w=$((mppw1-mppw0)) mp_partial_r=$((mppr1-mppr0))"
        i=$((i+1))
    done
    ;;
read)
    nfiles=$(printf '%s' "$read_files" | awk -F, '{print NF}')
    i=1
    while [ "$i" -le "$rounds" ]; do
        sync; echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true
        a0=$(alloc_sum); p0=$(psi_some)
        t0=$(date +%s%N)
        if [ "$read_mb" -gt 0 ] && [ "$nfiles" -gt 0 ]; then
            per=$((read_mb / nfiles)); [ "$per" -lt 1 ] && per=1
            printf '%s' "$read_files" | tr ',' '\n' | while read -r f; do
                [ -n "$f" ] && dd if="$f" of=/dev/null bs=1M count="$per" status=none 2>/dev/null
            done
        else
            printf '%s' "$read_files" | tr ',' '\n' | while read -r f; do
                [ -n "$f" ] && cat "$f" > /dev/null 2>&1
            done
        fi
        t1=$(date +%s%N)
        a1=$(alloc_sum); p1=$(psi_some)
        awk -v i="$i" -v t0="$t0" -v t1="$t1" -v a0="$a0" -v a1="$a1" -v p0="$p0" -v p1="$p1" \
            'BEGIN{printf "%d,%.2f,0,0,%d,%d,0\n", i, (t1-t0)/1e9, a1-a0, p1-p0}' >> "$OUT/rounds.csv"
        awk -v i="$i" -v n="$rounds" -v a="$((a1-a0))" \
            'BEGIN{printf "round %d/%d ok allocstall=%d\n", i, n, a}'
        i=$((i+1))
    done
    ;;
*)
    echo "未知 mode: $mode" >&2; exit 2;;
esac

echo "DONE" | tee -a "$OUT/meta.txt"
