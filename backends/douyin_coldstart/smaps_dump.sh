#!/system/bin/sh
# smaps 采样器：按固定间隔 dump 目标进程的 VMA 级内存（/proc/<pid>/smaps）。
# 独立用法:
#   adb push smaps_dump.sh /data/local/tmp/ && adb shell su -c \
#     'EXPF_OUT=/data/local/tmp/smaps_out sh /data/local/tmp/smaps_dump.sh --pkg <pkg> --interval_ms 1000 --max_files 10'
# expf 用法: sample_config.smaps = {"pkg": ..., "interval_ms": 1000, "max_files": 30}
set -u

PKG=com.ss.android.ugc.aweme.lite
INTERVAL_MS=1000
MAX_FILES=30
while [ $# -gt 0 ]; do
  case "$1" in
    --pkg) PKG="$2"; shift 2;;
    --interval_ms) INTERVAL_MS="$2"; shift 2;;
    --max_files) MAX_FILES="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/smaps_out}"
mkdir -p "$OUT" || exit 1
echo "smaps_dump: pkg=$PKG interval=${INTERVAL_MS}ms max=$MAX_FILES out=$OUT"

STOP=0
trap 'STOP=1' INT TERM

i=0
while [ "$i" -lt "$MAX_FILES" ] && [ "$STOP" = "0" ]; do
  PID=$(pidof "$PKG" 2>/dev/null | awk '{print $1}')
  if [ -n "$PID" ] && [ -d "/proc/$PID" ]; then
    TS=$(date +%s%N)
    cat "/proc/$PID/smaps" > "$OUT/smaps_${i}_${TS}_${PID}.txt" 2>/dev/null
    cat "/proc/$PID/status" > "$OUT/status_${i}_${TS}_${PID}.txt" 2>/dev/null
    # minflt/majflt 等计数（用于看冷启动缺页，尤其 16K 大 folio 是否减少 major fault）
    cat "/proc/$PID/stat" > "$OUT/stat_${i}_${TS}_${PID}.txt" 2>/dev/null
    # memcg 可读时额外采集（这些内核 cgroup.controllers 为空，通常没有 memory.stat）
    _cg=$(awk -F: '$1=="0"{print $3; exit}' "/proc/$PID/cgroup" 2>/dev/null)
    if [ -n "$_cg" ] && [ -f "/sys/fs/cgroup$_cg/memory.stat" ]; then
      cat "/sys/fs/cgroup$_cg/memory.stat" > "$OUT/memstat_${i}_${TS}_${PID}.txt" 2>/dev/null
      cat "/sys/fs/cgroup$_cg/memory.current" > "$OUT/memcur_${i}_${TS}_${PID}.txt" 2>/dev/null
    fi
    echo "smaps_dump: [$i] pid=$PID -> smaps_${i}_${TS}_${PID}.txt"
  else
    echo "smaps_dump: [$i] pid not found ($PKG)"
  fi
  i=$((i + 1))
  # 分片 sleep，收到 INT 尽快退出
  LEFT=$INTERVAL_MS
  while [ "$LEFT" -gt 0 ] && [ "$STOP" = "0" ]; do
    if [ "$LEFT" -ge 200 ]; then
      usleep 200000 2>/dev/null || sleep 1
      LEFT=$((LEFT - 200))
    else
      usleep $((LEFT * 1000)) 2>/dev/null || sleep 1
      LEFT=0
    fi
  done
done
echo "smaps_dump: done, files=$(ls "$OUT"/smaps_*.txt 2>/dev/null | wc -l)"
