#!/bin/bash
# kbuild_ra：内核实验主机上的负载脚本（自洽，可手动跑；expf 通过 --参数 调用）。
#   用法: run.sh [--mode smoke|build|read] [--rounds N] [--jobs N] [--src DIR]
#                [--kconfig FILE] [--target "bzImage modules"]
#                [--read_files a,b] [--read_mb N]
# 产物（写进 $EXPF_OUT，框架会整包拉回）：meta.txt / rounds.csv / time-<i>.txt / build-<i>.log
set -u

mode=smoke; rounds=1; jobs=10
src=/tmp/kexp-src
obase=/tmp/expf-kbuild
kconfig=/home/test/linux-mm-new/linux-arm64/.config
target=bzImage
read_files=""
read_mb=0

while [ $# -gt 0 ]; do
    case "$1" in
        --mode)       mode="$2"; shift 2;;
        --rounds)     rounds="$2"; shift 2;;
        --jobs)       jobs="$2"; shift 2;;
        --src)        src="$2"; shift 2;;
        --kconfig)    kconfig="$2"; shift 2;;
        --out_dir_base) obase="$2"; shift 2;;
        --target)     target="$2"; shift 2;;
        --read_files) read_files="$2"; shift 2;;
        --read_mb)    read_mb="$2"; shift 2;;
        *) echo "未知参数: $1" >&2; exit 2;;
    esac
done

OUT="${EXPF_OUT:?EXPF_OUT 未设置}"
mkdir -p "$OUT"

# —— 被 Ctrl-C / expf cancel 停止时干净退出（框架发 SIGINT）——
trap 'echo "[kbuild_ra] interrupted"; exit 0' INT TERM

alloc_sum() { grep -E '^allocstall' /proc/vmstat | awk '{s+=$2} END{print s+0}'; }
psi_some() {
    awk '/^some/{for(i=1;i<=NF;i++) if($i ~ /^total=/){sub("total=","",$i); print $i; exit}}' \
        /proc/pressure/memory
}

{
    echo "mode=$mode rounds=$rounds jobs=$jobs"
    echo "kernel=$(uname -r)"
    echo "mem_total_kb=$(awk '/MemTotal/{print $2}' /proc/meminfo)"
    echo "src=$src kconfig=$kconfig target=$target"
    echo "read_files=$read_files read_mb=$read_mb"
    for k in filemap_nodr readahead_nodr readahead_enomem_continue; do
        [ -r "/proc/sys/vm/$k" ] && echo "knob[$k]=$(cat /proc/sys/vm/$k)"
    done
} | tee "$OUT/meta.txt"

echo "round,real_s,user_s,sys_s,allocstall_sum,psi_mem_some_us,rc" > "$OUT/rounds.csv"

case "$mode" in
smoke)
    a0=$(alloc_sum); p0=$(psi_some)
    t0=$(date +%s%N)
    # 做一点点真实工作：读一个内核源文件 + 短暂等待，验证产物能回收
    head -c 1048576 "$src/Makefile" > /dev/null 2>&1 || true
    sleep 2
    t1=$(date +%s%N)
    a1=$(alloc_sum); p1=$(psi_some)
    awk -v t0="$t0" -v t1="$t1" -v a0="$a0" -v a1="$a1" -v p0="$p0" -v p1="$p1" \
        'BEGIN{printf "1,%.2f,0,0,%d,%d,0\n", (t1-t0)/1e9, a1-a0, p1-p0}' >> "$OUT/rounds.csv"
    ;;
build)
    TIMEFORMAT='%R %U %S'
    i=1
    while [ "$i" -le "$rounds" ]; do
        O="$obase-$i"
        rm -rf "$O"; mkdir -p "$O"
        cp "$kconfig" "$O/.config"
        ( cd "$src" && make O="$O" olddefconfig >/dev/null 2>&1 )
        sync; echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true
        cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_before-$i.txt" 2>/dev/null || true
        a0=$(alloc_sum); p0=$(psi_some)
        { time make -C "$src" O="$O" -j"$jobs" $target > "$OUT/build-$i.log" 2>&1 ; } 2> "$OUT/time-$i.txt"
        rc=$?
        cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_after-$i.txt" 2>/dev/null || true
        a1=$(alloc_sum); p1=$(psi_some)
        read -r real user sys < "$OUT/time-$i.txt"
        echo "$i,$real,$user,$sys,$((a1-a0)),$((p1-p0)),$rc" >> "$OUT/rounds.csv"
        echo "round $i rc=$rc real=${real}s user=${user}s sys=${sys}s allocstall=$((a1-a0))"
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
        echo "round $i read done allocstall=$((a1-a0))"
        i=$((i+1))
    done
    ;;
*)
    echo "未知 mode: $mode" >&2; exit 2;;
esac

echo "DONE" | tee -a "$OUT/meta.txt"
