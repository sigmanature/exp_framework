#!/system/bin/sh
# 系统关键进程内存采样器：按进程名解析 pid，读 /proc/<pid>/smaps_rollup。
#
# 产物：
#   proc_mem_samples.csv  mono_ns,uptime_s,name,pid,rss_kb,pss_kb,pss_anon_kb,pss_file_kb,pss_shmem_kb,swap_pss_kb
#   vma_<name>.tsv        可选：在 vma_at_ms 时刻各读一次 /proc/<pid>/smaps，按 VMA 名聚合
#                         name  size_kb  rss_kb  pss_kb  regions
#                         （scudo/native 拆解：[anon:scudo:primary] / :secondary / :primary_reserve] 等）
#   meta.txt / started / done
#
# 独立用法：
#   adb push proc_mem_sampler.sh /data/local/tmp/ && adb shell su -c \
#     'EXPF_OUT=/data/local/tmp/procmem sh /data/local/tmp/proc_mem_sampler.sh \
#      --names system_server,com.android.systemui --interval_ms 1000 --vma_at_ms 120000'
#
# 每个进程每个采样点只起一个 awk 解析 smaps_rollup（旧的实现是 6 个 awk）。
set -u

NAMES="system_server,com.android.systemui,surfaceflinger,zygote64"
INTERVAL_MS=1000
DURATION_S=0
MAX_SAMPLES=0
VMA_AT_MS=0

while [ $# -gt 0 ]; do
  case "$1" in
    --names) NAMES="$2"; shift 2;;
    --interval_ms) INTERVAL_MS="$2"; shift 2;;
    --duration_s) DURATION_S="$2"; shift 2;;
    --max_samples) MAX_SAMPLES="$2"; shift 2;;
    --vma_at_ms) VMA_AT_MS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/procmem_out}"
mkdir -p "$OUT" || exit 1
CSV="$OUT/proc_mem_samples.csv"
echo "mono_ns,uptime_s,name,pid,rss_kb,pss_kb,pss_anon_kb,pss_file_kb,pss_shmem_kb,swap_pss_kb" > "$CSV"
echo "names=$NAMES interval_ms=$INTERVAL_MS duration_s=$DURATION_S max_samples=$MAX_SAMPLES vma_at_ms=$VMA_AT_MS" > "$OUT/meta.txt"
touch "$OUT/started"

# 按 VMA 名聚合一次 smaps：name/kb/size 从映射头算，Rss:Pss 累加。
vma_dump() {
  pid="$1"; name="$2"
  if [ -z "$pid" ] || [ ! -r "/proc/$pid/smaps" ]; then
    echo "missing or unreadable: $name pid=$pid" >> "$OUT/vma_missing.txt"
    return
  fi
  {
    echo "# name	size_kb	rss_kb	pss_kb	regions"
    cat "/proc/$pid/smaps" 2>/dev/null | awk '
      function hex(s,   i, c, v) {
        v = 0
        for (i = 1; i <= length(s); i++) {
          c = index("0123456789abcdef", tolower(substr(s, i, 1)))
          if (c < 1) return -1
          v = v * 16 + c - 1
        }
        return v
      }
      /^[0-9a-fA-F]+-[0-9a-fA-F]+ / {
        split($1, a, "-")
        cur = ""
        for (i = 6; i <= NF; i++) cur = cur (i > 6 ? " " : "") $i
        if (cur == "") cur = "[anon]"
        size[cur] += (hex(a[2]) - hex(a[1])) / 1024
        cnt[cur]++
        next
      }
      /^Rss:/ { rss[cur] += $2 }
      /^Pss:/ { pss[cur] += $2 }
      END {
        for (n in size)
          printf "%s\t%.0f\t%.0f\t%.0f\t%d\n", n, size[n], rss[n], pss[n], cnt[n]
      }
    '
  } | sort -t"	" -k4,4 -nr > "$OUT/vma_${name}.tsv"
}

STOP=0
trap 'STOP=1' INT TERM
# 用 /proc/uptime 的单调时钟算经过时间：date 是 CLOCK_REALTIME，时间同步时会跳。
START_UP=$(cut -d' ' -f1 /proc/uptime)
i=0
vma_done=0

while [ "$STOP" = "0" ]; do
  ts=$(date +%s%N)
  up=$(cut -d' ' -f1 /proc/uptime)
  elapsed_ms=$(awk -v a="$START_UP" -v b="$(cut -d' ' -f1 /proc/uptime)" 'BEGIN { printf "%d", (b - a) * 1000 }')

  for name in $(echo "$NAMES" | tr ',' ' '); do
    pid=$(pidof "$name" 2>/dev/null | awk '{print $1}')
    if [ -n "$pid" ] && [ -r "/proc/$pid/smaps_rollup" ]; then
      vals=$(awk '
        /^Rss:/       { r = $2 }
        /^Pss:/       { p = $2 }
        /^Pss_Anon:/  { pa = $2 }
        /^Pss_File:/  { pf = $2 }
        /^Pss_Shmem:/ { ps = $2 }
        /^SwapPss:/   { sw = $2 }
        END { printf "%s,%s,%s,%s,%s,%s", r, p, pa, pf, ps, sw }
      ' "/proc/$pid/smaps_rollup" 2>/dev/null)
      echo "$ts,$up,$name,$pid,$vals" >> "$CSV"
    else
      echo "$ts,$up,$name,$pid,,,,,," >> "$CSV"
    fi
  done

  # 窗口末尾的一次性 VMA 拆解（只做一次，不影响 CSV 曲线）
  if [ "$VMA_AT_MS" -gt 0 ] && [ "$vma_done" = "0" ] && [ "$elapsed_ms" -ge "$VMA_AT_MS" ]; then
    for name in $(echo "$NAMES" | tr ',' ' '); do
      vma_dump "$(pidof "$name" 2>/dev/null | awk '{print $1}')" "$name"
    done
    vma_done=1
    echo "proc_mem_sampler: vma dumped at ${elapsed_ms}ms"
  fi

  i=$((i + 1))
  [ "$MAX_SAMPLES" -gt 0 ] && [ "$i" -ge "$MAX_SAMPLES" ] && break
  [ "$DURATION_S" -gt 0 ] && [ "$elapsed_ms" -ge $((DURATION_S * 1000)) ] && break

  if [ "$INTERVAL_MS" -ge 1000 ]; then
    sleep $((INTERVAL_MS / 1000))
  else
    usleep $((INTERVAL_MS * 1000)) 2>/dev/null || sleep 1
  fi
done

touch "$OUT/done"
echo "proc_mem_sampler: done samples=$i vma_done=$vma_done"
