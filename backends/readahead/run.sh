#!/bin/bash
# readahead 微基准（精简版）：单文件、mmap 顺序触碰、可绑核。
#   用法: run.sh --file /mnt/kexp-ext4/ra5g.bin --rounds 3 [--mb 0] [--cpu 2]
#                [--drop_caches 1] [--read_ahead_kb 2048] [--make_mb 5120]
#                [--mount_img /home/test/kexp-ext4.img --mount_dir /mnt/kexp-ext4]
# 每轮：drop_caches → 存“起点状态”(meminfo/buddyinfo/vmstat/psi) → 快照内核 readahead 计数
#       → mmap 顺序读 → 再快照 → 记一行 CSV。
# 产物（$EXPF_OUT）：meta.txt / rounds.csv / startstate-<i>.txt / reader-<i>.pid
#                    / ra_stats_before-<i>.txt / ra_stats_after-<i>.txt / round-<i>.log
set -u

file=""; rounds=3; mb=0; mb_list=""; cpu=-1; drop=1; ra_kb=0; make_mb=0; mount_img=""; mount_dir=""
while [ $# -gt 0 ]; do
    case "$1" in
        --file)          file="$2"; shift 2;;
        --rounds)        rounds="$2"; shift 2;;
        --mb)            mb="$2"; shift 2;;
        --mb_list)       mb_list="$2"; shift 2;;
        --cpu)           cpu="$2"; shift 2;;
        --drop_caches)   drop="$2"; shift 2;;
        --read_ahead_kb) ra_kb="$2"; shift 2;;
        --make_mb)       make_mb="$2"; shift 2;;
        --mount_img)     mount_img="$2"; shift 2;;
        --mount_dir)     mount_dir="$2"; shift 2;;
        *) echo "未知参数: $1" >&2; exit 2;;
    esac
done

OUT="${EXPF_OUT:?EXPF_OUT 未设置}"
mkdir -p "$OUT"
[ -n "$file" ] || { echo "--file 不能为空" >&2; exit 2; }

cleanup() {
    [ -n "${ra_dev:-}" ] && [ -n "${ra_old:-}" ] && \
        echo "$ra_old" > "/sys/block/$ra_dev/queue/read_ahead_kb" 2>/dev/null
}
trap 'cleanup; exit 0' INT TERM EXIT

# 可选：实验镜像还没挂就挂上（root 的 data=journal 不允许 large folio）
if [ -n "$mount_img" ] && [ -n "$mount_dir" ]; then
    mkdir -p "$mount_dir"
    mountpoint -q "$mount_dir" || mount -o loop,noatime "$mount_img" "$mount_dir"
fi

# 可选：文件不存在就造一个非稀疏文件
if [ ! -f "$file" ] && [ "$make_mb" -gt 0 ]; then
    mkdir -p "$(dirname "$file")"
    dd if=/dev/zero of="$file" bs=1M count="$make_mb" status=none
    sync
fi
[ -f "$file" ] || { echo "文件不存在: $file" >&2; exit 2; }

# 可选：设置预读窗口（记录原值，EXIT 时恢复）。loopN 没有父盘，名字要原样用。
ra_dev=""; ra_old=""
if [ "$ra_kb" -gt 0 ]; then
    src=$(df --output=source "$file" 2>/dev/null | tail -1)
    ra_dev=$(lsblk -no PKNAME "$src" 2>/dev/null | head -1)
    [ -n "$ra_dev" ] || ra_dev=$(basename "$src")
    if [ -e "/sys/block/$ra_dev/queue/read_ahead_kb" ]; then
        ra_old=$(cat "/sys/block/$ra_dev/queue/read_ahead_kb")
        echo "$ra_kb" > "/sys/block/$ra_dev/queue/read_ahead_kb"
    fi
fi

# 读法：单线程 mmap 顺序触碰（整份，或前 mb MB）；每 4KB 触一页
cat > "$OUT/reader.py" <<'PY'
import mmap, sys
f = sys.argv[1]
mb = int(sys.argv[2]) if len(sys.argv) > 2 else 0
with open(f, "rb") as fh:
    mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    mm.madvise(mmap.MADV_SEQUENTIAL)
    end = len(mm) if mb <= 0 else min(len(mm), mb * 1024 * 1024)
    s = 0
    for off in range(0, end, 4096):
        s += mm[off]
    print("touched_bytes=%d page0=%d" % (end, mm[0]))
PY

vkey() { awk -v k="$1" '$1==k{print $2}' /proc/vmstat; }
vsum() { grep -E "$1" /proc/vmstat 2>/dev/null | awk '{s+=$2} END{print s+0}'; }
psi_some() { awk '/^some/{for(i=1;i<=NF;i++) if($i ~ /^total=/){sub("total=","",$i); print $i; exit}}' /proc/pressure/memory; }
meminfo()  { awk -v k="$1:" '$1==k{print $2}' /proc/meminfo; }
buddy_o9() { awk '{s+=$14} END{print s+0}' /proc/buddyinfo; }   # 前 4 列是 Node/zone/name，order9 = 第 14 列

{
    echo "kernel=$(uname -r)"
    echo "mem_total_kb=$(meminfo MemTotal)"
    echo "file=$file rounds=$rounds mb=$mb mb_list=$mb_list cpu=$cpu drop_caches=$drop read_ahead_kb=$ra_kb make_mb=$make_mb"
    echo "ra_dev=$ra_dev ra_old=$ra_old"
    for k in filemap_nodr readahead_nodr readahead_enomem_continue; do
        [ -r "/proc/sys/vm/$k" ] && echo "knob[$k]=$(cat /proc/sys/vm/$k)"
    done
} | tee "$OUT/meta.txt"

echo "round,mb,real_s,allocstall_sum,allocstall_normal,allocstall_movable,oom_kill,pgscan_direct,pgsteal_direct,refault_file,compact_stall,compact_success,pgpgin,psi_mem_some_us,memfree_kb,cached_kb,anon_kb,buddy9_free,rc" > "$OUT/rounds.csv"

TIMEFORMAT='%R'
i=1
while [ "$i" -le "$rounds" ]; do
    sync
    [ "$drop" = 1 ] && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true

    # —— 起点状态（回答“两臂起点是否本来就不同”）——
    {
        grep -E '^(MemFree|Cached|AnonPages):' /proc/meminfo
        cat /proc/buddyinfo
        grep -E '^(allocstall|oom_kill|pgscan_direct|pgsteal_direct|compact_stall|compact_success|workingset_refault_file|pgpgin)' /proc/vmstat
        echo "psi_some_total=$(psi_some)"
    } > "$OUT/startstate-$i.txt"
    if [ -n "$mb_list" ]; then cur_mb=$(printf '%s' "$mb_list" | cut -d, -f"$i"); else cur_mb="$mb"; fi
    [ -n "$cur_mb" ] || cur_mb=0

    mf=$(meminfo MemFree); ca=$(meminfo Cached); an=$(meminfo AnonPages); b9=$(buddy_o9)
    a0=$(vsum '^allocstall'); n0=$(vkey allocstall_normal); m0=$(vkey allocstall_movable)
    ok0=$(vkey oom_kill); sd0=$(vkey pgscan_direct); st0=$(vkey pgsteal_direct)
    r0=$(vkey workingset_refault_file); c0=$(vkey compact_stall); cs0=$(vkey compact_success)
    g0=$(vkey pgpgin); p0=$(psi_some)
    cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_before-$i.txt" 2>/dev/null || true

    if [ "$cpu" -ge 0 ]; then PIN="taskset -c $cpu"; else PIN=""; fi
    { time ( $PIN python3 "$OUT/reader.py" "$file" "$cur_mb" > "$OUT/reader-$i.out" 2>&1 &
             rp=$!; echo "$rp" > "$OUT/reader-$i.pid"; wait "$rp" ); } 2> "$OUT/round-$i.log"
    rc=$?

    cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_after-$i.txt" 2>/dev/null || true
    a1=$(vsum '^allocstall'); n1=$(vkey allocstall_normal); m1=$(vkey allocstall_movable)
    ok1=$(vkey oom_kill); sd1=$(vkey pgscan_direct); st1=$(vkey pgsteal_direct)
    r1=$(vkey workingset_refault_file); c1=$(vkey compact_stall); cs1=$(vkey compact_success)
    g1=$(vkey pgpgin); p1=$(psi_some)
    read -r real < "$OUT/round-$i.log"
    echo "$i,$cur_mb,$real,$((a1-a0)),$((n1-n0)),$((m1-m0)),$((ok1-ok0)),$((sd1-sd0)),$((st1-st0)),$((r1-r0)),$((c1-c0)),$((cs1-cs0)),$((g1-g0)),$((p1-p0)),$mf,$ca,$an,$b9,$rc" >> "$OUT/rounds.csv"
    if [ "$rc" -eq 0 ]; then st=ok; else st=FAIL; fi
    echo "round $i/$rounds $st rc=$rc wall=${real}s mb=$cur_mb allocstall=$((a1-a0)) oom=$((ok1-ok0)) pgscan_direct=$((sd1-sd0)) buddy9=$b9"
    i=$((i+1))
done

echo "DONE" | tee -a "$OUT/meta.txt"
