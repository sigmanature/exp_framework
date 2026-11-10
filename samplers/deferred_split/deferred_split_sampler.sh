#!/system/bin/sh
# deferred split 队列高频采样：读 /sys/kernel/debug/deferred_split_stats。
#
# 产物：
#   deferred_split_samples.csv
#     mono_ns,uptime_s,total_folios,node_folios,memcg_folios,total_pages,mapped,retained,queues
#   meta.txt / started / done
set -u

INTERVAL_MS=100
DURATION_S=0
MAX_SAMPLES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --interval_ms) INTERVAL_MS="$2"; shift 2;;
    --duration_s) DURATION_S="$2"; shift 2;;
    --max_samples) MAX_SAMPLES="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/deferred_split_out}"
mkdir -p "$OUT" || exit 1
STATS=/sys/kernel/debug/deferred_split_stats
if [ ! -r "$STATS" ]; then
  mount -t debugfs none /sys/kernel/debug 2>/dev/null || true
fi
[ -r "$STATS" ] || { echo "deferred_split_stats not readable: $STATS" >&2; exit 2; }

CSV="$OUT/deferred_split_samples.csv"
echo "mono_ns,uptime_s,total_folios,node_folios,memcg_folios,total_pages,mapped,retained,queues" > "$CSV"
echo "interval_ms=$INTERVAL_MS duration_s=$DURATION_S max_samples=$MAX_SAMPLES" > "$OUT/meta.txt"
touch "$OUT/started"

STOP=0
trap 'STOP=1' INT TERM
START=$(date +%s)
i=0

while [ "$STOP" = "0" ]; do
  ts=$(date +%s%N)
  up=$(cut -d' ' -f1 /proc/uptime)
  line=$(cat "$STATS" 2>/dev/null | awk '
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
    END { printf "%d,%d,%d,%d,%d,%d,%d\n", total, node, memcg, pages, mapped, retained, queues }
  ')
  echo "$ts,$up,$line" >> "$CSV"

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
echo "deferred_split_sampler: done samples=$i"
