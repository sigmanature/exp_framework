#!/system/bin/sh
# 系统关键进程内存采样器：按进程名解析 pid，读 /proc/<pid>/smaps_rollup。
#
# 产物：
#   proc_mem_samples.csv  mono_ns,uptime_s,name,pid,rss_kb,pss_kb,pss_anon_kb,pss_file_kb,pss_shmem_kb,swap_pss_kb
#   meta.txt / started / done
#
# 独立用法：
#   adb push proc_mem_sampler.sh /data/local/tmp/ && adb shell su -c \
#     'EXPF_OUT=/data/local/tmp/procmem sh /data/local/tmp/proc_mem_sampler.sh \
#      --names system_server,com.android.systemui --interval_ms 1000 --max_samples 5'
set -u

NAMES="system_server,com.android.systemui,surfaceflinger,zygote64"
INTERVAL_MS=1000
DURATION_S=0
MAX_SAMPLES=0

while [ $# -gt 0 ]; do
  case "$1" in
    --names) NAMES="$2"; shift 2;;
    --interval_ms) INTERVAL_MS="$2"; shift 2;;
    --duration_s) DURATION_S="$2"; shift 2;;
    --max_samples) MAX_SAMPLES="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/procmem_out}"
mkdir -p "$OUT" || exit 1
CSV="$OUT/proc_mem_samples.csv"
echo "mono_ns,uptime_s,name,pid,rss_kb,pss_kb,pss_anon_kb,pss_file_kb,pss_shmem_kb,swap_pss_kb" > "$CSV"
echo "names=$NAMES interval_ms=$INTERVAL_MS duration_s=$DURATION_S max_samples=$MAX_SAMPLES" > "$OUT/meta.txt"
touch "$OUT/started"

STOP=0
trap 'STOP=1' INT TERM
START=$(date +%s)
i=0

while [ "$STOP" = "0" ]; do
  ts=$(date +%s%N)
  up=$(cut -d' ' -f1 /proc/uptime)
  for name in $(echo "$NAMES" | tr ',' ' '); do
    pid=$(pidof "$name" 2>/dev/null | awk '{print $1}')
    if [ -n "$pid" ] && [ -r "/proc/$pid/smaps_rollup" ]; then
      roll=$(cat "/proc/$pid/smaps_rollup" 2>/dev/null)
      rss=$(echo "$roll" | awk '/^Rss:/{print $2; exit}')
      pss=$(echo "$roll" | awk '/^Pss:/{print $2; exit}')
      pa=$(echo "$roll" | awk '/^Pss_Anon:/{print $2; exit}')
      pf=$(echo "$roll" | awk '/^Pss_File:/{print $2; exit}')
      ps=$(echo "$roll" | awk '/^Pss_Shmem:/{print $2; exit}')
      sw=$(echo "$roll" | awk '/^SwapPss:/{print $2; exit}')
      echo "$ts,$up,$name,$pid,${rss:-},${pss:-},${pa:-},${pf:-},${ps:-},${sw:-}" >> "$CSV"
    else
      echo "$ts,$up,$name,,,,,,," >> "$CSV"
    fi
  done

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
echo "proc_mem_sampler: done samples=$i"
