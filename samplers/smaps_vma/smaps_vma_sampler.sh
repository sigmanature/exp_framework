#!/system/bin/sh
# 读一次 /proc/<pid>/smaps，按 VMA 名聚合 Size/Rss/Pss。
#
# 这是 scudo/native 堆拆解的“笨”实现：不调 dumpsys meminfo --logstats，
# 不触发目标进程跑任何代码（那会把它 swap 出去的页整片拉回来），只做一次
# 内核页表遍历，把 smaps 流式交给 awk，产物是几 KB 的 TSV。
#
# 产物：smaps_<name>.tsv（name size_kb rss_kb pss_kb regions）、missing.txt、meta.txt
set -u

NAMES="system_server,com.android.systemui"
DELAY_S=0
while [ $# -gt 0 ]; do
  case "$1" in
    --names) NAMES="$2"; shift 2;;
    --delay_s) DELAY_S="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/smaps_vma_out}"
mkdir -p "$OUT" || exit 1
echo "names=$NAMES delay_s=$DELAY_S" > "$OUT/meta.txt"

sleep "$DELAY_S"

for name in $(echo "$NAMES" | tr ',' ' '); do
  pid=$(pidof -s "$name" 2>/dev/null)
  if [ -z "$pid" ] || [ ! -r "/proc/$pid/smaps" ]; then
    echo "missing or unreadable: $name pid=$pid" >> "$OUT/missing.txt"
    continue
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
        sz = (hex(a[2]) - hex(a[1])) / 1024
        size[cur] += sz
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
  } | sort -t"	" -k4,4 -nr > "$OUT/smaps_${name}.tsv"
  echo "smaps_vma: $name pid=$pid -> smaps_${name}.tsv ($(wc -l < "$OUT/smaps_${name}.tsv") 行)"
done

echo done > "$OUT/done"
exit 0
