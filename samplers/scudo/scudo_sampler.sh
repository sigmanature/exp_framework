#!/system/bin/sh
# Native allocator（scudo）统计抓取。
#
# dumpsys meminfo --logstats <pid> 会让目标 app 进程通过 ActivityThread 调用
# Debug.logAllocatorStats()，把 scudo 的 config / size class / region / release
# 明细写到 logcat 的 scudo tag。这里用 logcat -T <触发时间> 只收这一次触发的行，
# 不用 logcat -c 去清整个日志缓冲区。
#
# 只对带 ActivityThread 的 app 进程有效：surfaceflinger / zygote64 这类纯 native
# 进程不会执行 logAllocatorStats，产物是空文件。
#
# 产物：scudo_<name>_<n>.log、missing.txt、meta.txt
set -u

NAMES="system_server,com.android.systemui"
DELAY_S=0
SAMPLES=1
INTERVAL_S=0
FLUSH_MS=1000
WAIT_PID_S=0
POLL_MS=50
PIDFILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --names) NAMES="$2"; shift 2;;
    --delay_s) DELAY_S="$2"; shift 2;;
    --samples) SAMPLES="$2"; shift 2;;
    --interval_s) INTERVAL_S="$2"; shift 2;;
    --flush_ms) FLUSH_MS="$2"; shift 2;;
    --wait_pid_s) WAIT_PID_S="$2"; shift 2;;
    --poll_ms) POLL_MS="$2"; shift 2;;
    --pidfile) PIDFILE="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/scudo_out}"
mkdir -p "$OUT" || exit 1
echo "names=$NAMES delay_s=$DELAY_S samples=$SAMPLES interval_s=$INTERVAL_S flush_ms=$FLUSH_MS wait_pid_s=$WAIT_PID_S poll_ms=$POLL_MS pidfile=$PIDFILE" > "$OUT/meta.txt"

first=$(echo "$NAMES" | tr ',' ' ' | awk '{print $1}')

# 进程存活检查：排除 zombie（和框架 device_targets._ALIVE 同口径）
alive_pid(){
  [ -n "$1" ] && [ -d "/proc/$1" ] && \
    [ "$(cut -d' ' -f3 "/proc/$1/stat" 2>/dev/null)" != "Z" ]
}

# 等目标进程出现再开始计数：否则 am start 之前的空转会把 samples 预算吃掉。
# 轮询粒度 poll_ms（默认 50ms），优先读 backend 写的 pidfile，其次 pgrep -x。
wait_target(){
  local name=$1
  local pm=${POLL_MS:-50}; [ "$pm" -gt 0 ] 2>/dev/null || pm=50
  local loops=$(( WAIT_PID_S * 1000 / pm ))
  local i=0 p
  while [ "$i" -lt "$loops" ]; do
    if [ -n "$PIDFILE" ] && [ "$name" = "$first" ] && [ -s "$PIDFILE" ]; then
      p=$(cat "$PIDFILE" 2>/dev/null)
      alive_pid "$p" && echo "$p" && return 0
    fi
    p=$(pgrep -x "$name" 2>/dev/null | head -1)
    alive_pid "$p" && echo "$p" && return 0
    usleep $((pm * 1000)) 2>/dev/null || sleep 0.05
    i=$((i + 1))
  done
  return 1
}

if [ "${WAIT_PID_S:-0}" -gt 0 ] 2>/dev/null; then
  wait_target "$first" >/dev/null 2>&1 || true
fi

sleep "$DELAY_S"

n=0
while [ "$n" -lt "$SAMPLES" ]; do
  n=$((n + 1))
  for name in $(echo "$NAMES" | tr ',' ' '); do
    pid=""
    if [ -n "$PIDFILE" ] && [ "$name" = "$first" ] && [ -s "$PIDFILE" ]; then
      pid=$(cat "$PIDFILE" 2>/dev/null)
      alive_pid "$pid" || pid=""
    fi
    if [ -z "$pid" ]; then
      pid=$(pgrep -x "$name" 2>/dev/null | head -1)
      [ -z "$pid" ] && pid=$(pidof -s "$name" 2>/dev/null)
    fi
    if [ -z "$pid" ]; then
      echo "missing pid: $name" >> "$OUT/missing.txt"
      continue
    fi
    t0=$(date '+%m-%d %H:%M:%S.000')
    timeout 10 dumpsys meminfo --logstats "$pid" >/dev/null 2>&1
    if [ "${FLUSH_MS:-1000}" -gt 0 ] 2>/dev/null; then
      usleep $((FLUSH_MS * 1000)) 2>/dev/null || sleep 1
    fi
    log=$(logcat -d -s scudo -T "$t0" 2>/dev/null)
    if [ -z "$log" ]; then
      echo "# no scudo lines: pid=$pid name=$name (native process, or logAllocatorStats unavailable)" \
        > "$OUT/scudo_${name}_${n}.log"
    else
      echo "$log" > "$OUT/scudo_${name}_${n}.log"
    fi
  done
  [ "$n" -lt "$SAMPLES" ] && sleep "$INTERVAL_S"
done

echo done > "$OUT/done"
exit 0
