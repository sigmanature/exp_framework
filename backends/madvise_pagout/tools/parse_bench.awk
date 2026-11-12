# 把 bench 的原始 round 行转成固定列 TSV（表头由本脚本打印，是列定义的唯一真源）。
#
# 输入行格式（bench.c）：
#   round 0 fill=0.123 pageout=0.456 orig_delta=... swapin=...
# 输出：制表符分隔，第一行表头。
#
# 用法：
#   awk -f parse_bench.awk -v group=4k -v mode=4k -v pattern=period2k \
#       -v size_mb=100 -v alg=lzo-rle -v thp=never bench.log
BEGIN {
    n = split("group mode pattern size_mb round " \
              "fill_s pageout_s " \
              "orig_delta compr_delta huge_delta same_delta mm_mem_delta " \
              "mp_write_delta mp_write_partial_delta mp_failed_writes_delta " \
              "mp_read_delta mp_read_partial_delta mp_failed_reads_delta " \
              "zs_class_cap_delta zs_mem_delta zs_mem_raw_delta " \
              "zs_internal_frag_delta zs_class_rounding_delta zs_obj_delta " \
              "swapin_s swapin_minflt swapin_majflt " \
              "swap_before_kb swap_after_kb rss_before_kb rss_after_kb " \
              "swapin_zram_mem swapin_zs_obj swapin_chk " \
              "po_start_ns po_end_ns zram_alg thp16k bypass", C, " ")
    for (i = 1; i <= n; i++) {
        col[i] = C[i]
        idx[C[i]] = i
    }
    # bench 的键名与列名不一致的三处
    rev["fill_s"] = "fill"
    rev["pageout_s"] = "pageout"
    rev["swapin_s"] = "swapin"

    hdr = ""
    for (i = 1; i <= n; i++) hdr = hdr (i > 1 ? "\t" : "") col[i]
    print hdr
    rows = 0
}

/^round / {
    # 清空上一轮的值
    split("", v)
    for (i = 2; i <= NF; i++) {
        p = index($i, "=")
        if (p > 1) {
            k = substr($i, 1, p - 1)
            v[k] = substr($i, p + 1)
        }
    }

    line = ""
    for (i = 1; i <= n; i++) {
        c = col[i]
        k = (c in rev) ? rev[c] : c
        if (c == "group") val = group
        else if (c == "mode") val = mode
        else if (c == "pattern") val = pattern
        else if (c == "size_mb") val = size_mb
        else if (c == "round") val = $2 + 1
        else if (c == "zram_alg") val = alg
        else if (c == "thp16k") val = thp
        else if (c == "bypass") val = bypass
        else if (k in v) val = v[k]
        else val = "-1"
        line = line (i > 1 ? "\t" : "") val
    }
    print line
    rows++
}

END {
    if (rows == 0) {
        print "ERROR: 输入里没有 'round ' 行" > "/dev/stderr"
        exit 3
    }
}
