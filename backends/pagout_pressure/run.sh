#!/bin/bash
# 压力下的 madvise pageout / swapin 微基准。
# 后台：vmlinux 构建（-jN）跑在 memory.max=<memcg_mb> 的 cgroup 里
# 前台：bench 100MB (legacy) fill -> MADV_PAGEOUT -> swapin，逐轮计时并记录计数
set -u

memcg_mb=1024; build_jobs=20; wait_s=30; bench_rounds=10; size_mb=100
pattern=legacy; bench_bin=/home/test/pagout_bench; bench_cpu=0; build_cpus="1-27"
src=/home/test/kexp-src; kconfig=/home/test/linux-mm-new/arm64_defconfig.config
arch=arm64; target=vmlinux; obase=/home/test/pagout-build

while [ $# -gt 0 ]; do
    case "$1" in
        --memcg_mb) memcg_mb="$2"; shift 2;;
        --build_jobs) build_jobs="$2"; shift 2;;
        --wait_s) wait_s="$2"; shift 2;;
        --bench_rounds) bench_rounds="$2"; shift 2;;
        --size_mb) size_mb="$2"; shift 2;;
        --pattern) pattern="$2"; shift 2;;
        --bench_cpu) bench_cpu="$2"; shift 2;;
        --build_cpus) build_cpus="$2"; shift 2;;
        --bench_bin) bench_bin="$2"; shift 2;;
        --src) src="$2"; shift 2;;
        --kconfig) kconfig="$2"; shift 2;;
        --arch) arch="$2"; shift 2;;
        --target) target="$2"; shift 2;;
        --out_dir_base) obase="$2"; shift 2;;
        *) echo "未知参数: $1" >&2; exit 2;;
    esac
done

case "$arch" in
    arm64) CROSS="ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu-";;
    x86)   CROSS="ARCH=x86_64";;
    *)     echo "未知 arch: $arch" >&2; exit 2;;
esac

CG=/sys/fs/cgroup/pagout-pressure-$$
mkdir -p "$CG" || exit 1
echo $((memcg_mb * 1024 * 1024)) > "$CG/memory.max" || exit 1
echo $$ > "$CG/cgroup.procs" || exit 1
cleanup() {
    kill -TERM "$BPID" 2>/dev/null
    sleep 1
    kill -KILL "$BPID" 2>/dev/null
    pkill -f "make $CROSS O=" 2>/dev/null
    sleep 1
    rmdir "$CG" 2>/dev/null
}
trap cleanup INT TERM EXIT

O="$obase-$$"
rm -rf "$O"; mkdir -p "$O"
cp "$kconfig" "$O/.config"
( cd "$src" && make $CROSS O="$O" olddefconfig >/dev/null 2>&1 ) || exit 1

echo "pressure: memcg=${memcg_mb}M jobs=$build_jobs arch=$arch target=$target bench=${size_mb}MB/$pattern rounds=$bench_rounds bench_cpu=$bench_cpu build_cpus=$build_cpus"
TASKSET_BUILD=""; [ -n "$build_cpus" ] && TASKSET_BUILD="taskset -c $build_cpus"
( cd "$src" && exec $TASKSET_BUILD make $CROSS O="$O" -j"$build_jobs" "$target" >/dev/null 2>&1 ) &
BPID=$!
sleep "$wait_s"

mp() { tr -cs "0-9" " " < /sys/block/zram0/multi_pages_debug_stat 2>/dev/null; }
vk() { awk -v k="$1" '$1==k{print $2}' /proc/vmstat; }

p0=$(vk pswpout); i0=$(vk pswpin)
a0=$(vk allocstall_normal); a0m=$(vk allocstall_movable)
s0=$(vk alloc_stall_wmark); s0f=$(vk alloc_stall_fragment)
g0=$(vk pgscan_direct)
set -- $(mp); w0=${1:-0}; r0=${2:-0}; pr0=${6:-0}
mstat() { awk -v k="$1" '$1==k{print $2}' "$CG/memory.stat" 2>/dev/null; }
mg0=$(mstat pgscan_direct); mt0=$(mstat pgsteal_direct); wr0=$(mstat workingset_refault_anon)
fill_sum=0; po_sum=0; si_sum=0
ok_rounds=0
for i in $(seq 1 "$bench_rounds"); do
    TASKSET_BENCH=""; [ -n "$bench_cpu" ] && TASKSET_BENCH="taskset -c $bench_cpu"
    out=$($TASKSET_BENCH "$bench_bin" --size-mb "$size_mb" --rounds 1 --swapin --pattern "$pattern" 2>/dev/null | awk '/^round /{print; exit}')
    fill=$(sed -n "s/.* fill=\([0-9.]*\).*/\1/p" <<<"$out")
    po=$(sed -n "s/.* pageout=\([0-9.]*\).*/\1/p" <<<"$out")
    si=$(sed -n "s/.* swapin=\([0-9.]*\).*/\1/p" <<<"$out")
    echo "iter $i/$bench_rounds fill=${fill:-0} pageout=${po:-0} swapin=${si:-0}"
    [ -n "$out" ] && ok_rounds=$((ok_rounds+1))
    fill_sum=$(awk -v a="$fill_sum" -v b="${fill:-0}" "BEGIN{printf \"%.6f\", a+b}")
    po_sum=$(awk -v a="$po_sum" -v b="${po:-0}" "BEGIN{printf \"%.6f\", a+b}")
    si_sum=$(awk -v a="$si_sum" -v b="${si:-0}" "BEGIN{printf \"%.6f\", a+b}")
done
p1=$(vk pswpout); i1=$(vk pswpin)
a1=$(vk allocstall_normal); a1m=$(vk allocstall_movable)
s1=$(vk alloc_stall_wmark); s1f=$(vk alloc_stall_fragment)
g1=$(vk pgscan_direct)
set -- $(mp); w1=${1:-0}; r1=${2:-0}; pr1=${6:-0}
mg1=$(mstat pgscan_direct); mt1=$(mstat pgsteal_direct); wr1=$(mstat workingset_refault_anon)
echo "round 1/1 $([ "$ok_rounds" -eq "$bench_rounds" ] && echo ok || echo FAIL) bench_rounds=$bench_rounds ok_rounds=$ok_rounds fill_total=$fill_sum pageout_total=$po_sum swapin_total=$si_sum pswpout=$((p1-p0)) pswpin=$((i1-i0)) allocstall=$((a1-a0+a1m-a0m)) stall_wmark=$((s1-s0)) stall_fragment=$((s1f-s0f)) pgscan_direct=$((g1-g0)) mp_write=$((w1-w0)) mp_read=$((r1-r0)) mp_partial_r=$((pr1-pr0)) memcg_pgscan_direct=$((mg1-mg0)) memcg_pgsteal_direct=$((mt1-mt0)) memcg_refault_anon=$((wr1-wr0))"
