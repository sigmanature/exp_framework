# all.tsv -> summary.md（按 group 聚合）。
#
# 用法：awk -F'\t' -v rounds=10 -f summarize.awk all.tsv > summary.md
BEGIN { FS = "\t" }

NR == 1 {
    for (i = 1; i <= NF; i++) col[$i] = i
    next
}

{
    g = $(col["group"])
    if (!(g in seen)) {
        seen[g] = 1
        order[++ng] = g
    }
    n[g]++

    add(g, "fill_s", $(col["fill_s"]))
    add(g, "pageout_s", $(col["pageout_s"]))
    add(g, "swapin_s", $(col["swapin_s"]))

    if ($(col["size_mb"]) + 0 > 0) smb[g] = $(col["size_mb"]) + 0

    o = $(col["orig_delta"]) + 0
    c = $(col["compr_delta"]) + 0
    if (o > 0) {
        so[g] += o
        sc[g] += c
    }

    sb = $(col["swap_before_kb"]) + 0
    if (sb < 0) unk[g]++
    else if (sb == 0) zero[g]++
    else if (smb[g] > 0 && sb < smb[g] * 1024 * 95 / 100) part[g]++

    if ($(col["same_delta"]) + 0 > 0) same[g]++
    if ($(col["zs_obj_delta"]) + 0 < 0) zsmiss[g]++
    if ($(col["mp_write_delta"]) + 0 < 0) mpmiss[g]++
}

function add(g, m, v,  k) {
    if (v == "" || v == "-") return
    if (v + 0 < 0) return
    k = g SUBSEP m
    cnt[k]++
    val[k, cnt[k]] = v + 0
    sum[k] += v + 0
}

function mean(g, m,  k) {
    k = g SUBSEP m
    if (cnt[k] == 0) return -1
    return sum[k] / cnt[k]
}

function vmin(g, m,  k, i, x) {
    k = g SUBSEP m
    if (cnt[k] == 0) return -1
    x = val[k, 1]
    for (i = 2; i <= cnt[k]; i++) if (val[k, i] < x) x = val[k, i]
    return x
}

function vmax(g, m,  k, i, x) {
    k = g SUBSEP m
    if (cnt[k] == 0) return -1
    x = val[k, 1]
    for (i = 2; i <= cnt[k]; i++) if (val[k, i] > x) x = val[k, i]
    return x
}

function pct(g, m, p,  k, i, j, t, a) {
    k = g SUBSEP m
    if (cnt[k] == 0) return -1
    for (i = 1; i <= cnt[k]; i++) a[i] = val[k, i]
    for (i = 1; i <= cnt[k]; i++)
        for (j = i + 1; j <= cnt[k]; j++)
            if (a[j] < a[i]) { t = a[i]; a[i] = a[j]; a[j] = t }
    i = int((cnt[k] - 1) * p) + 1
    return a[i]
}

function fmt(x) {
    if (x < 0) return "n/a"
    return sprintf("%.4f", x)
}

END {
    if (ng == 0) {
        print "没有数据行" > "/dev/stderr"
        exit 4
    }

    print "# madvise_pageout_bench 汇总"
    print ""
    print "| group | n | fill_s | pageout_s | p50 | min | max | MiB/s | swapin_s | 压缩比 |"
    print "|---|---|---|---|---|---|---|---|---|---|"

    for (i = 1; i <= ng; i++) {
        g = order[i]
        pm = mean(g, "pageout_s")
        mbs = (pm > 0 && smb[g] > 0) ? smb[g] / pm : -1
        ratio = (so[g] > 0) ? sc[g] / so[g] : -1

        printf "| %s | %d | %s | %s | %s | %s | %s | %s | %s | %s |\n", \
            g, n[g], \
            fmt(mean(g, "fill_s")), fmt(pm), \
            fmt(pct(g, "pageout_s", 0.5)), \
            fmt(vmin(g, "pageout_s")), fmt(vmax(g, "pageout_s")), \
            (mbs < 0 ? "n/a" : sprintf("%.1f", mbs)), \
            fmt(mean(g, "swapin_s")), \
            (ratio < 0 ? "n/a" : sprintf("%.4f", ratio))
    }

    print ""
    print "## 健康检查（每行按轮计）"
    print ""
    for (i = 1; i <= ng; i++) {
        g = order[i]
        msg = "- **" g "**：" n[g] " 轮"
        if (rounds > 0 && n[g] != rounds) msg = msg "（注意：期望 " rounds " 轮）"
        msg = msg "；swap_before_kb 未知 " (unk[g] + 0) "，为 0（未换出）" (zero[g] + 0) \
              "，未达 95% " (part[g] + 0) \
              "；same-filled 命中 " (same[g] + 0) \
              "；zs_* 缺失 " (zsmiss[g] + 0) \
              "；mp_* 缺失 " (mpmiss[g] + 0)
        print msg
    }

    print ""
    print "## 列说明"
    print ""
    print "- `fill_s`：把页写进匿名内存（触发 page fault 建页）的耗时"
    print "- `pageout_s`：`madvise(MADV_PAGEOUT)` 的耗时，本工具的主指标"
    print "- `swapin_s`：回读换入耗时；`SWAPIN=0` 时为 `-1`"
    print "- `orig_delta` / `compr_delta`：zram 收到的原始字节 / 压缩后字节，比值即压缩比"
    print "- `huge_delta`：zram `huge_pages_since` 增量（大块压缩才非 0）"
    print "- `same_delta`：命中 zram same-filled 快路径的页数，>0 表示算法被绕过"
    print "- `zs_*`：zsmalloc class 级统计的增量；`-1` = 该内核没有 zsmalloc debugfs 统计"
    print "- `mp_*`：多页压缩统计；`-1` = 该内核没有多页压缩补丁（属正常）"
    print "- `swap_before_kb`：pageout 之后进程的 Swap 占用，用来确认页真的换出去了"
}
