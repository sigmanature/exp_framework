# /sys/kernel/debug/zsmalloc/zram0/classes -> 一句话结论。
#
# 表头形如：
#  class  size  10% ... 100% obj_allocated obj_used pages_used pages_per_zspage freeable
#      0    32   ...
# Total ...
#
# 输出（class_count=0 表示表不可读，通常是没开 CONFIG_ZSMALLOC_STAT 或 debugfs 没挂）：
#   class_count=...
#   min_size=...
#   max_size=...
#   max_gap=...             相邻 class 之间最大的尺寸跳变（字节）
#   max_gap_pair=...        该跳变的两端，例如 96->128
#   missing_at_max_gap=...  这两端之间缺了几个 class
BEGIN { n = 0 }

{
    if ($1 == "class" || $1 == "Total" || NF < 2) next
    size = $2 + 0
    if (size <= 0) next
    n++
    a_idx[n] = $1 + 0
    a_size[n] = size
}

END {
    if (n == 0) {
        print "class_count=0"
        print "note=zsmalloc classes 不可读（缺 CONFIG_ZSMALLOC_STAT 或 debugfs 未挂载）"
        exit 0
    }
    # 按 size 升序
    for (i = 1; i <= n; i++) {
        for (j = i + 1; j <= n; j++) {
            if (a_size[j] < a_size[i]) {
                t = a_size[i]; a_size[i] = a_size[j]; a_size[j] = t
                t = a_idx[i]; a_idx[i] = a_idx[j]; a_idx[j] = t
            }
        }
    }

    max_gap = -1
    pair = ""
    missing = -1
    for (i = 2; i <= n; i++) {
        g = a_size[i] - a_size[i - 1]
        if (g > max_gap) {
            max_gap = g
            pair = a_size[i - 1] "->" a_size[i]
            missing = a_idx[i] - a_idx[i - 1] - 1
        }
    }

    printf "class_count=%d\n", n
    printf "min_size=%d\n", a_size[1]
    printf "max_size=%d\n", a_size[n]
    printf "max_gap=%d\n", max_gap
    printf "max_gap_pair=%s\n", pair
    printf "missing_at_max_gap=%d\n", missing
}
