#!/bin/bash
# readahead：page-cache readahead 微基准（自洽；expf 通过 --参数 调用；也可手动跑）。
#   用法: run.sh --files a,b --rounds 3 --mb_per_round 4096 --readers 1 \
#                --method read|mmap --drop_caches 1 --read_ahead_kb 0
# 产物（写进 $EXPF_OUT）：meta.txt / rounds.csv / round-<i>.log
set -u

files=""; rounds=3; mb_per_round=4096; readers=1; method=read; drop=1; ra_kb=0; hog_mb=0
mount_img=""; mount_dir=""
while [ $# -gt 0 ]; do
    case "$1" in
        --files)        files="$2"; shift 2;;
        --rounds)       rounds="$2"; shift 2;;
        --mb_per_round) mb_per_round="$2"; shift 2;;
        --readers)      readers="$2"; shift 2;;
        --method)       method="$2"; shift 2;;
        --drop_caches)  drop="$2"; shift 2;;
        --read_ahead_kb) ra_kb="$2"; shift 2;;
        --hog_mb)       hog_mb="$2"; shift 2;;
        --mount_img)    mount_img="$2"; shift 2;;
        --mount_dir)    mount_dir="$2"; shift 2;;
        *) echo "未知参数: $1" >&2; exit 2;;
    esac
done

# 可选：确保实验用的 ext4 镜像已挂载（独立于 root 的 data=journal，
# 默认 ordered 才能拿到 large folio；root 不允许 remount 改 data 模式）。
ensure_mount() {
    [ -n "$mount_img" ] && [ -n "$mount_dir" ] || return 0
    mkdir -p "$mount_dir"
    mountpoint -q "$mount_dir" && return 0
    mount -o loop,noatime "$mount_img" "$mount_dir"
    echo "mounted $mount_img at $mount_dir"
}

OUT="${EXPF_OUT:?EXPF_OUT 未设置}"
mkdir -p "$OUT"
[ -n "$files" ] || { echo "--files 不能为空" >&2; exit 2; }

# Ctrl-C / expf cancel → 干净退出（框架发 SIGINT）
trap 'echo "[readahead] interrupted"; exit 0' INT TERM

vsum() { grep -E "$1" /proc/vmstat 2>/dev/null | awk '{s+=$2} END{print s+0}'; }
vkey() { awk -v k="$1" '$1==k{print $2}' /proc/vmstat; }
psi_some() {
    awk '/^some/{for(i=1;i<=NF;i++) if($i ~ /^total=/){sub("total=","",$i); print $i; exit}}' \
        /proc/pressure/memory
}
# 文件所在“整盘”块设备名（用于 /sys/block/<disk>/queue/read_ahead_kb）；
# 分区要取父盘：nvme0n1p2 → nvme0n1（简单的去尾数字会把 nvme 名字弄坏）。
bdev_of() {
    local src pk b
    src=$(df --output=source "$1" 2>/dev/null | tail -1)
    [ -n "$src" ] || return 0
    pk=$(lsblk -no PKNAME "$src" 2>/dev/null | head -1)
    if [ -n "$pk" ]; then echo "$pk"; return; fi
    b=$(basename "$src")
    case "$b" in
        loop*) echo "$b";;                      # loopN 没有父盘，名字要原样保留
        *)     echo "$b" | sed 's/p\?[0-9]*$//';;
    esac
}

# —— read_ahead_kb：设置并记录原值（收尾恢复）——
restored=0
restore_ra() {
    [ "$restored" = 1 ] && return
    restored=1
    [ "$ra_kb" -gt 0 ] || return
    for d in $ra_devs; do
        [ -n "${ra_old[$d]:-}" ] && echo "${ra_old[$d]}" > "/sys/block/$d/queue/read_ahead_kb" 2>/dev/null
    done
}

# 匿名内存压力（hog_mb>0）：整场压一块，收尾释放；用来把 free 压到低水线附近，
# 让 readahead 的高 order 分配真的会失败/进 reclaim（否则 allocstall 恒 0，看不出开关差别）。
hog_pid=""
start_hog() {
    [ "$hog_mb" -gt 0 ] || return 0
    rm -f "$OUT/hog.ready"
    # 先压满（touch 每一页）并写 READY 标记，之后才允许开始计时读——
    # 否则第 1 轮是在“边分配边读”，3 轮条件不一致（实测第 1 轮有压力、后两轮没有）。
    python3 -c '
import sys, time
mb = int(sys.argv[1]); ready = sys.argv[2]
b = bytearray(mb * 1024 * 1024)
for i in range(0, len(b), 4096):
    b[i] = 1
open(ready, "w").write("ready\n")
time.sleep(3600)
' "$hog_mb" "$OUT/hog.ready" &
    hog_pid=$!
    i=0
    while [ ! -f "$OUT/hog.ready" ] && [ "$i" -lt 900 ]; do
        sleep 1; i=$((i+1))
    done
    echo "hog_mb=$hog_mb ready_after_s=$i"
}
release_hog() {
    [ -n "$hog_pid" ] && kill "$hog_pid" 2>/dev/null
    hog_pid=""
}

trap 'restore_ra; release_hog; exit 0' EXIT
ensure_mount
declare -A ra_old
ra_devs=""
if [ "$ra_kb" -gt 0 ]; then
    printf '%s' "$files" | tr ',' '\n' | while read -r f; do
        [ -n "$f" ] && bdev_of "$f"
    done | sort -u > "$OUT/.ra_devs"
    ra_devs=$(cat "$OUT/.ra_devs")
    for d in $ra_devs; do
        [ -e "/sys/block/$d/queue/read_ahead_kb" ] || continue
        ra_old[$d]=$(cat "/sys/block/$d/queue/read_ahead_kb")
        echo "$ra_kb" > "/sys/block/$d/queue/read_ahead_kb"
    done
fi

{
    echo "kernel=$(uname -r)"
    echo "mem_total_kb=$(awk '/MemTotal/{print $2}' /proc/meminfo)"
    echo "files=$files rounds=$rounds mb_per_round=$mb_per_round readers=$readers method=$method drop_caches=$drop read_ahead_kb=$ra_kb hog_mb=$hog_mb"
    echo "mount_img=$mount_img mount_dir=$mount_dir"
    for d in $ra_devs; do echo "ra_dev[$d] old=${ra_old[$d]:-?} now=$(cat /sys/block/$d/queue/read_ahead_kb 2>/dev/null)"; done
    for k in filemap_nodr readahead_nodr readahead_enomem_continue; do
        [ -r "/proc/sys/vm/$k" ] && echo "knob[$k]=$(cat /proc/sys/vm/$k)"
    done
} | tee "$OUT/meta.txt"

echo "round,real_s,user_s,sys_s,allocstall_sum,allocstall_normal,allocstall_movable,refault_file,pgpgin,psi_mem_some_us,rc" > "$OUT/rounds.csv"

# 单个读者：从文件列表读 share_mb（read 或 mmap）
read_share() {
    local share=$1
    local nf per f
    nf=$(printf '%s' "$files" | awk -F, '{print NF}')
    [ "$nf" -gt 0 ] || return 0
    per=$((share / nf)); [ "$per" -lt 1 ] && per=1
    printf '%s' "$files" | tr ',' '\n' | while read -r f; do
        [ -n "$f" ] || continue
        if [ "$method" = mmap ]; then
            python3 - "$f" "$per" <<'PY'
import mmap, sys
f, mb = sys.argv[1], int(sys.argv[2])
try:
    with open(f, "rb") as fh:
        mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        mm.madvise(mmap.MADV_SEQUENTIAL)
        end = min(len(mm), mb * 1024 * 1024)
        s = 0
        for off in range(0, end, 4096):
            s += mm[off]
except Exception:
    pass
PY
        else
            dd if="$f" of=/dev/null bs=1M count="$per" status=none 2>/dev/null || true
        fi
    done
}

start_hog
i=1
while [ "$i" -le "$rounds" ]; do
    sync
    [ "$drop" = 1 ] && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true
    # 每轮前后各拍一次内核 readahead 计数（kexp_ra_stats，见内核补丁）→ 差分得每轮值
    cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_before-$i.txt" 2>/dev/null || true
    a0=$(vsum '^allocstall'); n0=$(vkey allocstall_normal); m0=$(vkey allocstall_movable)
    r0=$(vkey workingset_refault_file); g0=$(vkey pgpgin); p0=$(psi_some)
    TIMEFORMAT='%R %U %S'
    share=$((mb_per_round / readers)); [ "$share" -lt 1 ] && share=1
    { time ( j=1; while [ "$j" -le "$readers" ]; do read_share "$share" & j=$((j+1)); done; wait ); } \
        2> "$OUT/round-$i.log"
    rc=$?
    cat /sys/kernel/debug/kexp_ra_stats > "$OUT/ra_stats_after-$i.txt" 2>/dev/null || true
    a1=$(vsum '^allocstall'); n1=$(vkey allocstall_normal); m1=$(vkey allocstall_movable)
    r1=$(vkey workingset_refault_file); g1=$(vkey pgpgin); p1=$(psi_some)
    read -r real user sys < "$OUT/round-$i.log"
    echo "$i,$real,$user,$sys,$((a1-a0)),$((n1-n0)),$((m1-m0)),$((r1-r0)),$((g1-g0)),$((p1-p0)),$rc" >> "$OUT/rounds.csv"
    echo "round $i rc=$rc real=${real}s user=${user}s sys=${sys}s allocstall=$((a1-a0)) refault=$((r1-r0))"
    i=$((i+1))
done

restore_ra
release_hog
echo "DONE" | tee -a "$OUT/meta.txt"
