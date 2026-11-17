#!/system/bin/sh
# /sys/block/zram0/mm_stat 周期采样。
#
# 字段顺序按本内核 drivers/block/zram/zram_drv.c::mm_stat_show() 的实参顺序：
#   orig_data_size compr_data_size mem_used_total mem_limit mem_used_max
#   same_pages pages_compacted huge_pages huge_pages_since
# 注意 mem_used_total 在第 3 位、mem_limit 在第 4 位（与 mainline 文档的顺序相反）。
# mem_used_total 就是 zsmalloc 实际吃掉的物理内存，和 /proc/vmstat 的 nr_zspages×4KB 相等。
#
# 产物：zram_mm_samples.csv、meta.txt
set -u

INTERVAL_MS=1000
MAX_SAMPLES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --interval_ms) INTERVAL_MS="$2"; shift 2;;
    --max_samples) MAX_SAMPLES="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/zram_mm_out}"
mkdir -p "$OUT" || exit 1
CSV="$OUT/zram_mm_samples.csv"
echo "mono_ns,uptime_s,orig_data_size,compr_data_size,mem_used_total,mem_limit,mem_used_max,same_pages,pages_compacted,huge_pages,huge_pages_since" > "$CSV"
echo "interval_ms=$INTERVAL_MS max_samples=$MAX_SAMPLES dev=/sys/block/zram0/mm_stat" > "$OUT/meta.txt"

STOP=0
trap 'STOP=1' INT TERM
i=0
while [ "$STOP" = "0" ]; do
  ts=$(date +%s%N)
  up=$(cut -d' ' -f1 /proc/uptime)
  stat=$(cat /sys/block/zram0/mm_stat 2>/dev/null)
  if [ -n "$stat" ]; then
    set -- $stat
    echo "$ts,$up,${1:-},${2:-},${3:-},${4:-},${5:-},${6:-},${7:-},${8:-},${9:-}" >> "$CSV"
  else
    echo "$ts,$up,,,,,,,,," >> "$CSV"
  fi
  i=$((i + 1))
  [ "$MAX_SAMPLES" -gt 0 ] && [ "$i" -ge "$MAX_SAMPLES" ] && break
  if [ "$INTERVAL_MS" -ge 1000 ]; then
    sleep $((INTERVAL_MS / 1000))
  else
    usleep $((INTERVAL_MS * 1000)) 2>/dev/null || sleep 1
  fi
done

echo done > "$OUT/done"
echo "zram_mm_sampler: done samples=$i"
