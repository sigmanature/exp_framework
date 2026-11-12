#!/bin/bash
# madvise_pagout 的实验入口：采样窗口内只做“启动 bench -> 拉结果 -> 转表”。
# 设备准备（zram / mTHP / 锁频 / stop framework / 编译推送）全部在 prepare.sh 里完成。
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
. "$HERE/lib.sh"

parse_args "$@"
resolve_mode
validate_cfg
setup_out

LABEL=$(artifact_label)
RUN=$OUT/$LABEL

if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] mode=$MODE group=$GROUP label=$LABEL rounds=$ROUNDS pattern=$PATTERN size_mb=$SIZE_MB swapin=$SWAPIN"
    gen_device_env "$OUT/device.env"
    echo "[dry-run] device.env:"
    sed 's/^/    /' "$OUT/device.env"
    echo "[dry-run] adb push scripts + device.env -> $REMOTE_DIR"
    echo "[dry-run] adb shell su -c 'sh $REMOTE_DIR/device_run_bench.sh $REMOTE_DIR/device.env'"
    echo "[dry-run] adb pull $REMOTE_DIR/out/$MODE/. -> $RUN/"
    echo "[dry-run] awk parse -> $RUN/$LABEL.tsv ; zs gap ; summary.md ; round i/$ROUNDS 契约行"
    exit 0
fi

init_adb
push_device_scripts
push_device_env

# prepare 阶段应该已经推过二进制；单独跑 run.sh 时补推一次。
if [ "$(dsh "[ -x $BENCH_REMOTE ] && echo yes || echo no" | tr -d '\r')" != "yes" ]; then
    ensure_bench
    push_bench
fi

mkdir -p "$RUN" || die "建不了 $RUN"

cleanup_remote_bench() {
    # device_run_bench.sh 总是把 exec 后的 bench pid 写到固定位置；先核对
    # /proc/$pid/cmdline 确实是本包的 bench（防 pid 复用误杀），再 kill。
    _cmd="p=\$(cat $REMOTE_DIR/bench.pid 2>/dev/null); "
    _cmd="$_cmd if [ -n \"\$p\" ] && tr \"\\0\" \" \" < /proc/\$p/cmdline 2>/dev/null | grep -qF $BENCH_REMOTE; then kill -9 \$p; fi; "
    _cmd="$_cmd rm -f $REMOTE_DIR/bench.pid; true"
    droot "$_cmd" >/dev/null 2>&1 || true
}

on_signal() {
    warn "收到停止信号，清理设备上的 bench"
    cleanup_remote_bench
    exit 130
}
trap on_signal INT TERM

say "bench start: mode=$MODE group=$GROUP rounds=$ROUNDS size_mb=$SIZE_MB pattern=$PATTERN swapin=$SWAPIN"
droot "sh $REMOTE_DIR/device_run_bench.sh $REMOTE_DIR/device.env"
_rc=$?
if [ "$_rc" != "0" ]; then
    cleanup_remote_bench
    die "device_run_bench.sh 退出码 $_rc（看 $REMOTE_DIR/out/$MODE/bench.log）"
fi

"${ADB[@]}" pull "$REMOTE_DIR/out/$MODE/." "$RUN/" >/dev/null 2>&1 || \
    die "拉取产物失败（$REMOTE_DIR/out/$MODE）"
[ -s "$RUN/bench.log" ] || die "没有拉到 bench.log"

kv() { awk -F= -v k="$2" '$1==k{sub(/^[^=]*=/,""); print; exit}' "$1" 2>/dev/null; }
_alg=$(kv "$RUN/env.txt" zram_alg);        _alg=${_alg:-?}
_thp=$(kv "$RUN/env.txt" thp16k);          _thp=${_thp:-?}
_bypass=$(kv "$RUN/env.txt" bypass);       _bypass=${_bypass:-?}

# corpus 模式的真实大小 / 标签：配置里的 size_mb 对 --file 不成立，
# 沿用 py 后端的行为，用设备上的实际文件大小（按 4K 向下取整）写进 TSV。
PATTERN_LABEL=$PATTERN
if [ -n "$BENCH_FILE" ]; then
    _sz=$(dsh "stat -c %s $BENCH_FILE" 2>/dev/null | tr -d '\r')
    case "$_sz" in
        ''|*[!0-9]*) die "读不到 corpus 大小: $BENCH_FILE" ;;
    esac
    SIZE_MB=$(( (_sz / 4096) * 4096 / 1048576 ))
    PATTERN_LABEL=$(basename "$BENCH_FILE")
    PATTERN_LABEL=${PATTERN_LABEL%.pages}
fi

awk -f "$HERE/tools/parse_bench.awk" \
    -v group="$GROUP" -v mode="$MODE" -v pattern="$PATTERN_LABEL" \
    -v size_mb="$SIZE_MB" -v alg="$_alg" -v thp="$_thp" -v bypass="$_bypass" \
    "$RUN/bench.log" > "$RUN/$LABEL.tsv" || die "解析 bench.log 失败"

_rows=$(( $(wc -l < "$RUN/$LABEL.tsv") - 1 ))
[ "$_rows" = "$ROUNDS" ] || \
    die "轮数不符：解析到 $_rows 轮，期望 $ROUNDS 轮（见 $RUN/bench.log）"

for _phase in before after; do
    if [ -s "$RUN/zs_classes.$_phase.txt" ]; then
        awk -f "$HERE/tools/zs_gap.awk" "$RUN/zs_classes.$_phase.txt" \
            > "$RUN/zs_gap.$_phase.txt" 2>/dev/null || true
    fi
done

# swapin 覆盖率门禁（沿用 py 后端）：全部 swap_before_kb=0 说明 pageout 根本没换出，
# 这时 swapin_s 测到的是内存读，不是 zram 换入 → 直接判失败；只残留少量 swap entry 则告警。
if [ "$SWAPIN" = "1" ]; then
    _gate=$(awk -F'\t' '
        NR == 1 { for (i = 1; i <= NF; i++) c[$i] = i; next }
        {
            n++
            sb = $(c["swap_before_kb"]) + 0
            sa = $(c["swap_after_kb"]) + 0
            if (sb == 0) zero++
            lim = sb / 20
            if (lim < 4096) lim = 4096
            if (sa > lim) { left++; msg = msg " r" $(c["round"]) "(after=" sa "KB)" }
        }
        END {
            if (n > 0 && zero == n) { print "ALLZERO " n; exit 3 }
            if (zero > 0) print "ZERO " zero "/" n
            if (left > 0) print "LEFT " left msg
        }' "$RUN/$LABEL.tsv")
    _grc=$?
    if [ "$_grc" = "3" ]; then
        die "swapin=on 但所有轮次 swap_before_kb=0：MADV_PAGEOUT 没有把页换出去（swap 未开或空间不足？）"
    fi
    case "$_gate" in
        *ZERO*) warn "部分轮次 swap_before_kb=0，这些轮的 swapin 数据不可用：${_gate#*ZERO }" ;;
        *LEFT*) warn "swapin 后仍有 swap entry 残留：${_gate#*LEFT }" ;;
    esac
fi

cat "$RUN/$LABEL.tsv" > "$RUN/all.tsv"
awk -F'\t' -v rounds="$ROUNDS" -f "$HERE/tools/summarize.awk" "$RUN/all.tsv" \
    > "$RUN/summary.md" 2>/dev/null || warn "生成 summary.md 失败（TSV 本身仍然可用）"

{
    echo "time=$(date +%Y%m%d_%H%M%S)"
    echo "serial=${SERIAL:-auto}"
    echo "mode=$MODE"
    echo "group=$GROUP"
    echo "pattern=$PATTERN_LABEL"
    echo "size_mb=$SIZE_MB"
    echo "seed=$SEED"
    echo "rounds=$ROUNDS"
    echo "swapin=$SWAPIN"
    echo "fault_probe=$FAULT_PROBE"
    echo "bench_file=$BENCH_FILE"
    echo "pin_cpu=$PIN_CPU"
    echo "bench_remote=$BENCH_REMOTE"
    echo "zram=$ZRAM_ALG/$ZRAM_DISKSIZE/reset=$ZRAM_RESET"
    echo "lock_freq=$LOCK_FREQ_MODE"
    echo "framework_stop=$FRAMEWORK_STOP"
    echo "kernel=$(dsh 'uname -r' 2>/dev/null | tr -d '\r')"
} > "$RUN/run.meta"

cat > "$OUT/backend_result.json" <<EOF
{
  "mode": "$MODE",
  "group": "$GROUP",
  "pattern": "$PATTERN_LABEL",
  "size_mb": $SIZE_MB,
  "bench_rounds": $ROUNDS,
  "swapin": $([ "$SWAPIN" = "1" ] && echo true || echo false),
  "bench_file": "$BENCH_FILE",
  "zram_alg": "$_alg",
  "bypass": "$_bypass",
  "thp16k": "$_thp",
  "tsv": "$LABEL.tsv"
}
EOF

# 日志即契约：每轮一行，框架解析成 backend_rounds[]。
awk -F'\t' -v n="$ROUNDS" '
    NR == 1 { for (i = 1; i <= NF; i++) c[$i] = i; next }
    { printf "round %d/%d ok fill_s=%s pageout_s=%s swapin_s=%s\n",
             $(c["round"]), n, $(c["fill_s"]), $(c["pageout_s"]), $(c["swapin_s"]) }
' "$RUN/$LABEL.tsv"

say "完成：$_rows 轮 -> $RUN/$LABEL.tsv；汇总 $RUN/summary.md"
