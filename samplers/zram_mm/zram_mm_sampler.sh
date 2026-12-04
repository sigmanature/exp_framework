#!/system/bin/sh
# /sys/block/zram0/mm_stat 周期采样。
#
# 字段顺序按本内核 drivers/block/zram/zram_drv.c::mm_stat_show() 的实参顺序：
#   orig_data_size compr_data_size mem_used_total mem_limit mem_used_max
#   same_pages pages_compacted huge_pages huge_pages_since
# 注意 mem_used_total 在第 3 位、mem_limit 在第 4 位（与 mainline 文档的顺序相反）。
# mem_used_total 就是 zsmalloc 实际吃掉的物理内存，和 /proc/vmstat 的 nr_zspages×4KB 相等。
#
# 可选 --classes：同一时间戳额外读 /sys/kernel/debug/zsmalloc/zram0/classes，
# 记录每个 size class 里按 inuse 比例（10%..90%、99%、100%）分桶的 zspage 数量。
# 这是 zsmalloc 自带的 CONFIG_ZSMALLOC_STAT 接口，不修改内核；debugfs 未挂载时尝试挂载。
# 产物（原始 + 派生同时保留）：
#   zram_mm_samples.csv        mm_stat 时间线
#   zram_classes_raw.txt       classes 原文，每个采样点前有 "#SAMPLE ts=... up=..." 标记
#   zram_classes_samples.csv   classes 长表：每个 class 每个采样点一行
#   zram_classes_summary.csv   每个采样点一行：zspage 总数/满/部分、对象槽位、pages、freeable
#   meta.txt
set -u

INTERVAL_MS=1000
MAX_SAMPLES=0
COMPACT_AT_END=0
CLASSES=0
COMPACT_TRACE=0
CLASSES_PATH=/sys/kernel/debug/zsmalloc/zram0/classes
while [ $# -gt 0 ]; do
  case "$1" in
    --interval_ms) INTERVAL_MS="$2"; shift 2;;
    --max_samples) MAX_SAMPLES="$2"; shift 2;;
    --compact_at_end) COMPACT_AT_END=1; shift;;
    --classes) CLASSES=1; shift;;
    --classes_path) CLASSES_PATH="$2"; shift 2;;
    --compact_trace) COMPACT_TRACE=1; shift;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/zram_mm_out}"
mkdir -p "$OUT" || exit 1
CSV="$OUT/zram_mm_samples.csv"
echo "mono_ns,uptime_s,orig_data_size,compr_data_size,mem_used_total,mem_limit,mem_used_max,same_pages,pages_compacted,huge_pages,huge_pages_since" > "$CSV"

CLASSES_OK=0
if [ "$CLASSES" = "1" ]; then
  if [ ! -r "$CLASSES_PATH" ]; then
    mkdir -p /sys/kernel/debug 2>/dev/null
    mount -t debugfs none /sys/kernel/debug 2>/dev/null
  fi
  [ -r "$CLASSES_PATH" ] && CLASSES_OK=1
  CLASSES_RAW="$OUT/zram_classes_raw.txt"
  CLASSES_CSV="$OUT/zram_classes_samples.csv"
  CLASSES_SUM="$OUT/zram_classes_summary.csv"
  echo "# path=$CLASSES_PATH available=$CLASSES_OK" > "$CLASSES_RAW"
  echo "mono_ns,uptime_s,class,size,fg10,fg20,fg30,fg40,fg50,fg60,fg70,fg80,fg90,fg99,fg100,obj_allocated,obj_used,pages_used,pages_per_zspage,freeable" > "$CLASSES_CSV"
  echo "mono_ns,uptime_s,total_zspages,full_zspages,partial_zspages,partial_pct,obj_allocated,obj_used,obj_free_slots,pages_used,freeable" > "$CLASSES_SUM"
  if [ "$CLASSES_OK" = "0" ]; then
    echo "zram_mm_sampler: classes path not readable: $CLASSES_PATH" >&2
  fi
fi

TRACE=/sys/kernel/tracing/trace
TRACE_PIPE=/sys/kernel/tracing/trace_pipe
TRACE_PID=0
TRACE_MODE=none
TRACE_OK=0
if [ "$COMPACT_TRACE" = "1" ]; then
  if [ -e "$TRACE" ]; then
    echo 0 > /sys/kernel/tracing/tracing_on 2>/dev/null
    echo > "$TRACE" 2>/dev/null
    echo 1 > /sys/kernel/tracing/tracing_on 2>/dev/null
    if [ -e "$TRACE_PIPE" ]; then
      # 流式消费：事件一产生就过滤落盘，不等 buffer 满后覆盖
      awk '/ZRAMCMP/ {print; fflush()}' "$TRACE_PIPE" > "$OUT/zram_compact_trace.txt" &
      TRACE_PID=$!
      TRACE_MODE=pipe
    else
      TRACE_MODE=file
    fi
    TRACE_OK=1
  else
    echo "zram_mm_sampler: tracefs not found: $TRACE" >&2
  fi
fi

echo "interval_ms=$INTERVAL_MS max_samples=$MAX_SAMPLES dev=/sys/block/zram0/mm_stat classes=$CLASSES classes_path=$CLASSES_PATH classes_ok=$CLASSES_OK compact_trace=$COMPACT_TRACE trace_ok=$TRACE_OK trace_mode=$TRACE_MODE" > "$OUT/meta.txt"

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

  if [ "$CLASSES_OK" = "1" ]; then
    # 一次读取：tee 落原文，awk 同时写长表与每采样点汇总（awk 的 >> 是追写）。
    {
      echo "#SAMPLE ts=$ts up=$up"
      cat "$CLASSES_PATH"
    } | tee -a "$CLASSES_RAW" | awk -v ts="$ts" -v up="$up" \
        -v long="$CLASSES_CSV" -v sum="$CLASSES_SUM" 'BEGIN{OFS=","}
      $1 ~ /^[0-9]+$/ && NF >= 18 {
        print ts,up,$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18 >> long
        zs=0; for (k=3; k<=13; k++) zs+=$k;
        total+=zs; full+=$13; cap+=$14; used+=$15; pages+=$16; freeable+=$18
      }
      END {
        if (total > 0)
          print ts,up,total,full,total-full,sprintf("%.2f",100*(total-full)/total),cap,used,cap-used,pages,freeable >> sum
      }'
  fi

  i=$((i + 1))
  [ "$MAX_SAMPLES" -gt 0 ] && [ "$i" -ge "$MAX_SAMPLES" ] && break
  if [ "$INTERVAL_MS" -ge 1000 ]; then
    sleep $((INTERVAL_MS / 1000))
  else
    usleep $((INTERVAL_MS * 1000)) 2>/dev/null || sleep 1
  fi
done

if [ "$COMPACT_AT_END" = "1" ]; then
  # 收尾探针一开始就不再响应 INT/TERM：compact 可能要数秒，
  # 被中断会留下半套 before/after，反而看不出变化。
  trap '' INT TERM
  before=$(cat /sys/block/zram0/mm_stat 2>/dev/null)
  echo "$before" > "$OUT/zram_mm_compact_before.txt"
  [ "$CLASSES_OK" = "1" ] && cat "$CLASSES_PATH" > "$OUT/zram_classes_compact_before.txt" 2>/dev/null
  echo 1 > /sys/block/zram0/compact 2> "$OUT/zram_mm_compact_error.txt"
  compact_rc=$?
  after=$(cat /sys/block/zram0/mm_stat 2>/dev/null)
  echo "$after" > "$OUT/zram_mm_compact_after.txt"
  [ "$CLASSES_OK" = "1" ] && cat "$CLASSES_PATH" > "$OUT/zram_classes_compact_after.txt" 2>/dev/null
  {
    echo "compact_write_rc=$compact_rc"
    echo "compact_error=$(cat "$OUT/zram_mm_compact_error.txt" 2>/dev/null)"
  } > "$OUT/zram_mm_compact_meta.txt"
  awk -v b="$before" -v a="$after" 'BEGIN {
    n = split("orig_data_size compr_data_size mem_used_total mem_limit mem_used_max same_pages pages_compacted huge_pages huge_pages_since", name, " ");
    nb = split(b, B, " "); na = split(a, A, " ");
    printf "field\tbefore\tafter\tdelta\n";
    for (i = 1; i <= n; i++) {
      bv = (i <= nb ? B[i] : ""); av = (i <= na ? A[i] : "");
      d = (bv ~ /^[0-9]+$/ && av ~ /^[0-9]+$/) ? (av - bv) : "";
      printf "%s\t%s\t%s\t%s\n", name[i], bv, av, d;
    }
  }' > "$OUT/zram_mm_compact.tsv"
  echo "zram_mm_sampler: compact probe before=[$before] after=[$after] rc=$compact_rc"
fi

if [ "$TRACE_PID" != "0" ]; then
  kill "$TRACE_PID" 2>/dev/null
  wait "$TRACE_PID" 2>/dev/null
fi
if [ "$TRACE_OK" = "1" ]; then
  echo 0 > /sys/kernel/tracing/tracing_on 2>/dev/null
  if [ "$TRACE_MODE" = "file" ]; then
    cat "$TRACE" > "$OUT/zram_compact_trace.txt" 2>/dev/null
  fi
fi

echo done > "$OUT/done"
echo "zram_mm_sampler: done samples=$i"
