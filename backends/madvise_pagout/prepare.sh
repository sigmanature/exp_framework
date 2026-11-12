#!/bin/bash
# madvise_pagout 的 prepare 钩子：在 sample_start 之前完成所有“会污染测量窗口”的事情。
#
#   编译 bench -> 推二进制/设备脚本/device.env -> 设备侧 device_prepare.sh
#   （zram 生命周期、16K mTHP、锁频、可选 stop framework、静置、能力检测）
#
# 为什么必须在 prepare 而不是 entry 里做：framework_stop 和 zram reset 一旦发生在
# sampler 启动之后，vmstat/tasktime/logcat 会采到“准备过程”，perf100 配置的
# simpleperf 也会先 attach 到错误状态。
#
# 单独跑（不经过 expf）：
#   EXPF_SERIAL=<serial> prepare.sh --modes 4k --rounds 10
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
. "$HERE/lib.sh"

load_env
parse_args "$@"
resolve_mode
validate_cfg
setup_out

if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] mode=$MODE group=$GROUP thp=$WANT_THP bypass=$WANT_BYPASS rounds=$ROUNDS"
    echo "[dry-run] bench src=${BENCH_SRC:-$HERE/src/bench.c} bin=${BENCH_OUT:-$HERE/out/madvise_pagout_bench}"
    gen_device_env "$OUT/device.env"
    echo "[dry-run] device.env:"
    sed 's/^/    /' "$OUT/device.env"
    echo "[dry-run] adb push scripts -> $REMOTE_DIR"
    echo "[dry-run] adb push bench -> $BENCH_REMOTE"
    echo "[dry-run] adb shell su -c 'sh $REMOTE_DIR/device_prepare.sh $REMOTE_DIR/device.env'"
    echo "[dry-run] adb pull $REMOTE_DIR/prepare_$MODE.log -> $OUT/prepare.log"
    exit 0
fi

init_adb
ensure_bench

say "prepare mode=$MODE group=$GROUP thp=$WANT_THP bypass=$WANT_BYPASS"
push_device_scripts
push_bench
push_device_env

say "设备准备（zram / mTHP / 锁频 / framework_stop=$FRAMEWORK_STOP / settle=${SETTLE_S}s）"
droot "sh $REMOTE_DIR/device_prepare.sh $REMOTE_DIR/device.env" || \
    die "device_prepare.sh 失败（日志 $REMOTE_DIR/prepare_$MODE.log）"

"${ADB[@]}" pull "$REMOTE_DIR/prepare_$MODE.log" "$OUT/prepare.log" >/dev/null 2>&1 || \
    warn "拉取 prepare 日志失败（$REMOTE_DIR/prepare_$MODE.log）"

say "prepare 完成：mode=$MODE thp=$WANT_THP bypass=$WANT_BYPASS"
if [ "$FRAMEWORK_STOP" = "1" ]; then
    warn "framework 已 stop；本后端不会自动 start。恢复：adb -s ${SERIAL:-<serial>} shell su -c start"
fi
