#!/system/bin/sh
# Deferred split queue sampling.
#
# Two paths:
#   fast (10-100 ms): /sys/kernel/debug/deferred_split_fast
#     lockless: sum of split_queue_len + per-CPU page counters
#   slow (default 1 s): /sys/kernel/debug/deferred_split_stats
#     exact queue walk: folios/pages/mapped/retained per queue
#
# The slow path is debug-only and takes each queue's split_queue_lock; the
# fast path is what should be used for high-frequency curves.  If the kernel
# has no deferred_split_fast file, the sampler falls back to the old behavior
# (full stats every sample) and leaves the fast columns empty.
set -u

INTERVAL_MS=100
SLOW_INTERVAL_MS=1000
DURATION_S=0
MAX_SAMPLES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --interval_ms) INTERVAL_MS="$2"; shift 2;;
    --slow_interval_ms) SLOW_INTERVAL_MS="$2"; shift 2;;
    --duration_s) DURATION_S="$2"; shift 2;;
    --max_samples) MAX_SAMPLES="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/deferred_split_out}"
mkdir -p "$OUT" || exit 1
STATS=/sys/kernel/debug/deferred_split_stats
FAST=/sys/kernel/debug/deferred_split_fast
if [ ! -r "$STATS" ]; then
  mount -t debugfs none /sys/kernel/debug 2>/dev/null || true
fi
[ -r "$STATS" ] || { echo "deferred_split_stats not readable: $STATS" >&2; exit 2; }

HAVE_FAST=0
[ -r "$FAST" ] && HAVE_FAST=1

CSV="$OUT/deferred_split_samples.csv"
echo "mono_ns,uptime_s,total_folios,node_folios,memcg_folios,total_pages,mapped,retained,queues,fast_len,fast_enq_folios,fast_deq_folios,fast_enq_pages,fast_deq_pages,fast_enq_mapped,fast_deq_mapped,fast_deq_retained,fast_unmapped_pages,fast_remapped_pages,fast_split_folios,fast_split_retained" > "$CSV"
echo "interval_ms=$INTERVAL_MS slow_interval_ms=$SLOW_INTERVAL_MS duration_s=$DURATION_S max_samples=$MAX_SAMPLES have_fast=$HAVE_FAST" > "$OUT/meta.txt"
touch "$OUT/started"

STOP=0
trap 'STOP=1' INT TERM
START=$(date +%s)
i=0
SLOW_EVERY=$((SLOW_INTERVAL_MS / INTERVAL_MS))
[ "$SLOW_EVERY" -lt 1 ] && SLOW_EVERY=1
LAST_FULL=",,,,,,"
LAST_FAST=",,,,,,,,,,,"

read_full() {
  cat "$STATS" 2>/dev/null | awk '
    {
      tag=$1; f=0; p=0; m=0; r=0
      for (i=2; i<=NF; i++) {
        split($i, a, "=")
        if (a[1]=="folios") f=a[2]+0
        else if (a[1]=="pages") p=a[2]+0
        else if (a[1]=="mapped") m=a[2]+0
        else if (a[1]=="retained") r=a[2]+0
      }
      total+=f; pages+=p; mapped+=m; retained+=r; queues++
      if (tag ~ /^node/) node+=f; else memcg+=f
    }
    END { printf "%d,%d,%d,%d,%d,%d,%d", total, node, memcg, pages, mapped, retained, queues }
  '
}

read_fast() {
  cat "$FAST" 2>/dev/null | awk '
    {
      for (i=1; i<=NF; i++) {
        split($i, a, "=")
        v[a[1]]=a[2]+0
      }
      printf "%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d", \
        v["len"], v["enq_folios"], v["deq_folios"], \
        v["enq_pages"], v["deq_pages"], \
        v["enq_mapped"], v["deq_mapped"], v["deq_retained"], \
        v["unmapped_pages"], v["remapped_pages"], \
        v["split_folios"], v["split_retained"]
    }
  '
}

while [ "$STOP" = "0" ]; do
  ts=$(date +%s%N)
  up=$(cut -d' ' -f1 /proc/uptime)

  if [ "$HAVE_FAST" = "1" ]; then
    LAST_FAST=$(read_fast)
  fi
  # full walk only every slow interval (or always on the fallback path)
  if [ "$HAVE_FAST" = "0" ] || [ $((i % SLOW_EVERY)) -eq 0 ]; then
    LAST_FULL=$(read_full)
  fi

  echo "$ts,$up,$LAST_FULL,$LAST_FAST" >> "$CSV"

  i=$((i + 1))
  [ "$MAX_SAMPLES" -gt 0 ] && [ "$i" -ge "$MAX_SAMPLES" ] && break
  [ "$DURATION_S" -gt 0 ] && [ $(( $(date +%s) - START )) -ge "$DURATION_S" ] && break

  if [ "$INTERVAL_MS" -ge 1000 ]; then
    sleep $((INTERVAL_MS / 1000))
  else
    usleep $((INTERVAL_MS * 1000)) 2>/dev/null || sleep 1
  fi
done

touch "$OUT/done"
echo "deferred_split_sampler: done samples=$i have_fast=$HAVE_FAST"
