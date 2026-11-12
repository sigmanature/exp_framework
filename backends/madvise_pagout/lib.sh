#!/bin/bash
# madvise_pagout 打包后端的公共部分：默认值、参数解析、mode 解析、device.env 生成。
#
# 这个后端是 host 模式（runs_on: host）：prepare.sh / run.sh 都在跑 expf 的机器上执行，
# 自己用 adb 连设备。因此只支持 android + adb（backend.json 的 requires_os 已声明）。
#
# 取值方式：prepare 钩子从 EXPF_BACKEND_* 环境变量取值，entry 从命令行 --key value
# 取值；两条路最后落到同一组变量，脚本本身的行为完全一致。

set -u

die() { echo "FATAL: $*" >&2; exit 2; }
say() { echo ">>> $*"; }
warn() { echo "WARN: $*" >&2; }

# ---- 默认值（与 backend.json 的 params 保持一致；test_packaged_madvise_pagout 核对关键项）----
MODE=""
GROUP=""
ROUNDS=10
PATTERN=period2k
SIZE_MB=100
SEED=""
SWAPIN=0
FAULT_PROBE=0
BENCH_FILE=""
PIN_CPU=0x80
BENCH_PID_FILE=""
BENCH_START_DELAY_S=0
FRAMEWORK_STOP=0
LOCK_FREQ_MODE=global
LOCK_FREQ_LITTLE=1803000
LOCK_FREQ_MID=2253000
LOCK_FREQ_BIG=2630000
ZRAM_ALG=lzo-rle
ZRAM_DISKSIZE=8589934592
ZRAM_RESET=auto
SETTLE_S=5
BENCH_REMOTE=/data/local/tmp/madvise_pagout_bench
REMOTE_DIR=/data/local/tmp/mpbench
BENCH_SRC=""
BENCH_OUT=""
BUILD=0
NDK_ARG="${NDK:-}"
SERIAL="${EXPF_SERIAL:-}"
DRY_RUN=0

# 设备上 wrapper pid 的位置由 REMOTE_DIR 决定（在 gen_device_env / 清理命令里
# 现算：REMOTE_DIR 可能被 --remote-dir 改掉，不能在这里提前展开）。

# resolve_mode 填的派生值
WANT_THP=""
WANT_BYPASS=""
BIN=""

usage() {
    cat <<'EOF'
用法: run.sh [--modes MODE] [--rounds N] ... [--dry-run]

参数（与 backend.json 同名，下划线换成连字符）：
  --modes 4k|16k_bypass|16k_no_bypass   folio 粒度 / 压缩方式（必填）
  --group NAME                         产物标签；默认 = mode
  --rounds N                           bench 内部轮数（默认 10）
  --pattern legacy|period2k|counter4k  合成数据 pattern（默认 period2k）
  --size-mb N                          每轮匿名内存（默认 100）
  --seed N                             随机种子（默认用 bench 内置值）
  --swapin                             pageout 后读回并计时
  --fault-probe                        额外跑一次 fault/写拆分
  --file PATH                          设备上的 corpus 文件（给了就忽略 size/pattern/seed）
  --pin MASK                           taskset 掩码（默认 0x80）
  --pid-file PATH                      bench 启动前写 pid 再 sleep，供采样器 attach
  --start-delay N                      上面那个 sleep 的秒数
  --framework-stop                     进测试前 stop framework（只停，不 start）
  --lock-freq global|scaling_max|none  锁频方式（默认 global）
  --lock-freq-little|mid|big KHZ       global 模式的三档频点
  --alg NAME                           zram 压缩算法（默认 lzo-rle）
  --disksize BYTES                     zram 容量（默认 8G）
  --reset always|auto|never            zram 重建策略（默认 auto）
  --settle N                           设备准备完静置秒数（默认 5）
  --bench-remote PATH                  设备上的 bench 绝对路径
  --remote-dir PATH                    设备工作目录
  --bench-src PATH                     本地 bench.c（默认包内 src/bench.c）
  --bench-out PATH                     本地编译产物路径
  --ndk PATH                           NDK 根目录
  --build                              强制重新编译
  --serial S                           设备序列号（默认取 EXPF_SERIAL）
  --dry-run                            只打印将执行的命令，不连设备
EOF
}

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --modes)             [ $# -ge 2 ] || die "--modes 缺参数"; MODE=$2; shift 2 ;;
            --group)             [ $# -ge 2 ] || die "--group 缺参数"; GROUP=$2; shift 2 ;;
            --rounds)            [ $# -ge 2 ] || die "--rounds 缺参数"; ROUNDS=$2; shift 2 ;;
            --pattern)           [ $# -ge 2 ] || die "--pattern 缺参数"; PATTERN=$2; shift 2 ;;
            --size-mb)           [ $# -ge 2 ] || die "--size-mb 缺参数"; SIZE_MB=$2; shift 2 ;;
            --seed)              [ $# -ge 2 ] || die "--seed 缺参数"; SEED=$2; shift 2 ;;
            --swapin)            SWAPIN=1; shift ;;
            --fault-probe)       FAULT_PROBE=1; shift ;;
            --file)              [ $# -ge 2 ] || die "--file 缺参数"; BENCH_FILE=$2; shift 2 ;;
            --pin)               [ $# -ge 2 ] || die "--pin 缺参数"; PIN_CPU=$2; shift 2 ;;
            --pid-file)          [ $# -ge 2 ] || die "--pid-file 缺参数"; BENCH_PID_FILE=$2; shift 2 ;;
            --start-delay)       [ $# -ge 2 ] || die "--start-delay 缺参数"; BENCH_START_DELAY_S=$2; shift 2 ;;
            --framework-stop)    FRAMEWORK_STOP=1; shift ;;
            --lock-freq)         [ $# -ge 2 ] || die "--lock-freq 缺参数"; LOCK_FREQ_MODE=$2; shift 2 ;;
            --lock-freq-little)  [ $# -ge 2 ] || die "--lock-freq-little 缺参数"; LOCK_FREQ_LITTLE=$2; shift 2 ;;
            --lock-freq-mid)     [ $# -ge 2 ] || die "--lock-freq-mid 缺参数"; LOCK_FREQ_MID=$2; shift 2 ;;
            --lock-freq-big)     [ $# -ge 2 ] || die "--lock-freq-big 缺参数"; LOCK_FREQ_BIG=$2; shift 2 ;;
            --alg)               [ $# -ge 2 ] || die "--alg 缺参数"; ZRAM_ALG=$2; shift 2 ;;
            --disksize)          [ $# -ge 2 ] || die "--disksize 缺参数"; ZRAM_DISKSIZE=$2; shift 2 ;;
            --reset)             [ $# -ge 2 ] || die "--reset 缺参数"; ZRAM_RESET=$2; shift 2 ;;
            --settle)            [ $# -ge 2 ] || die "--settle 缺参数"; SETTLE_S=$2; shift 2 ;;
            --bench-remote)      [ $# -ge 2 ] || die "--bench-remote 缺参数"; BENCH_REMOTE=$2; shift 2 ;;
            --remote-dir)        [ $# -ge 2 ] || die "--remote-dir 缺参数"; REMOTE_DIR=$2; shift 2 ;;
            --bench-src)         [ $# -ge 2 ] || die "--bench-src 缺参数"; BENCH_SRC=$2; shift 2 ;;
            --bench-out)         [ $# -ge 2 ] || die "--bench-out 缺参数"; BENCH_OUT=$2; shift 2 ;;
            --ndk)               [ $# -ge 2 ] || die "--ndk 缺参数"; NDK_ARG=$2; shift 2 ;;
            --build)             BUILD=1; shift ;;
            --serial)            [ $# -ge 2 ] || die "--serial 缺参数"; SERIAL=$2; shift 2 ;;
            --dry-run)           DRY_RUN=1; shift ;;
            -h|--help)           usage; exit 0 ;;
            *)                   die "未知参数: $1（--help 看帮助）" ;;
        esac
    done
}

# prepare 钩子拿不到命令行，只有 EXPF_BACKEND_<PARAM 大写> 环境变量。
load_env() {
    MODE=${EXPF_BACKEND_MODE:-$MODE}
    GROUP=${EXPF_BACKEND_GROUP:-$GROUP}
    ROUNDS=${EXPF_BACKEND_BENCH_ROUNDS:-$ROUNDS}
    PATTERN=${EXPF_BACKEND_PATTERN:-$PATTERN}
    SIZE_MB=${EXPF_BACKEND_SIZE_MB:-$SIZE_MB}
    SEED=${EXPF_BACKEND_SEED:-$SEED}
    SWAPIN=${EXPF_BACKEND_SWAPIN:-$SWAPIN}
    FAULT_PROBE=${EXPF_BACKEND_FAULT_PROBE:-$FAULT_PROBE}
    BENCH_FILE=${EXPF_BACKEND_BENCH_FILE:-$BENCH_FILE}
    PIN_CPU=${EXPF_BACKEND_PIN_CPU:-$PIN_CPU}
    BENCH_PID_FILE=${EXPF_BACKEND_BENCH_PID_FILE:-$BENCH_PID_FILE}
    BENCH_START_DELAY_S=${EXPF_BACKEND_BENCH_START_DELAY_S:-$BENCH_START_DELAY_S}
    FRAMEWORK_STOP=${EXPF_BACKEND_FRAMEWORK_STOP:-$FRAMEWORK_STOP}
    LOCK_FREQ_MODE=${EXPF_BACKEND_LOCK_FREQ:-$LOCK_FREQ_MODE}
    LOCK_FREQ_LITTLE=${EXPF_BACKEND_LOCK_FREQ_LITTLE:-$LOCK_FREQ_LITTLE}
    LOCK_FREQ_MID=${EXPF_BACKEND_LOCK_FREQ_MID:-$LOCK_FREQ_MID}
    LOCK_FREQ_BIG=${EXPF_BACKEND_LOCK_FREQ_BIG:-$LOCK_FREQ_BIG}
    ZRAM_ALG=${EXPF_BACKEND_ALG:-$ZRAM_ALG}
    ZRAM_DISKSIZE=${EXPF_BACKEND_DISKSIZE:-$ZRAM_DISKSIZE}
    ZRAM_RESET=${EXPF_BACKEND_ZRAM_RESET:-$ZRAM_RESET}
    SETTLE_S=${EXPF_BACKEND_SETTLE_S:-$SETTLE_S}
    BENCH_REMOTE=${EXPF_BACKEND_BENCH_REMOTE:-$BENCH_REMOTE}
    REMOTE_DIR=${EXPF_BACKEND_REMOTE_DIR:-$REMOTE_DIR}
    BENCH_SRC=${EXPF_BACKEND_BENCH_SRC:-$BENCH_SRC}
    BENCH_OUT=${EXPF_BACKEND_BENCH_OUT:-$BENCH_OUT}
    BUILD=${EXPF_BACKEND_BUILD:-$BUILD}
    NDK_ARG=${EXPF_BACKEND_NDK:-$NDK_ARG}
}

legacy_mode_for_group() {
    case "$1" in
        4k|4k_nokcompressd|4k_kcompressd|4k_singlepage) echo "4k" ;;
        16k_nokcompressd|16k_kcompressd|16k_singlepage) echo "16k_bypass" ;;
        16k_multipage)                                   echo "16k_no_bypass" ;;
        *) echo "" ;;
    esac
}

_mode_vars() {
    case "$MODE" in
        4k)            WANT_THP=never;  WANT_BYPASS=1 ;;
        16k_bypass)    WANT_THP=always; WANT_BYPASS=1 ;;
        16k_no_bypass) WANT_THP=always; WANT_BYPASS=0 ;;
        *) die "未知 mode=$MODE（只支持 4k / 16k_bypass / 16k_no_bypass）" ;;
    esac
}

resolve_mode() {
    case "$MODE" in
        4k_bypass)    MODE=16k_bypass ;;
        4k_largeblock) MODE=16k_no_bypass ;;
    esac
    if [ -z "$MODE" ]; then
        [ -n "$GROUP" ] || die "需要 mode（4k / 16k_bypass / 16k_no_bypass）"
        MODE=$(legacy_mode_for_group "$GROUP")
        [ -n "$MODE" ] || die "无法从 group=$GROUP 推出 mode"
        warn "未给 mode，按旧 group=$GROUP 当作 mode=$MODE"
    fi
    _mode_vars
    if [ -n "$GROUP" ]; then
        _want=$(legacy_mode_for_group "$GROUP")
        if [ -n "$_want" ] && [ "$_want" != "$MODE" ]; then
            die "group=$GROUP 对应 mode=$_want，与 mode=$MODE 冲突"
        fi
    fi
    GROUP=${GROUP:-$MODE}
}

validate_cfg() {
    case "$ROUNDS" in ''|*[!0-9]*) die "bench_rounds 必须是整数，得到 $ROUNDS" ;; esac
    [ "$ROUNDS" -ge 1 ] || die "bench_rounds 必须 >= 1"
    case "$SIZE_MB" in ''|*[!0-9]*) die "size_mb 必须是整数，得到 $SIZE_MB" ;; esac
    [ "$SIZE_MB" -ge 1 ] && [ "$SIZE_MB" -le 8192 ] || die "size_mb 必须在 1..8192"
    case "$PATTERN" in legacy|period2k|counter4k) ;; *) die "未知 pattern=$PATTERN" ;; esac
    case "$LOCK_FREQ_MODE" in global|scaling_max|none) ;; *) die "lock_freq 只能是 global/scaling_max/none" ;; esac
    case "$ZRAM_RESET" in always|auto|never) ;; *) die "zram_reset 只能是 always/auto/never" ;; esac
    case "$REMOTE_DIR" in *" "*) die "remote_dir 不能包含空格" ;; esac
    case "$BENCH_REMOTE" in /*) ;; *) die "bench_remote 必须是绝对路径，得到 $BENCH_REMOTE" ;; esac
    if [ -n "$BENCH_FILE" ]; then
        case "$BENCH_FILE" in *" "*) die "bench_file 不能包含空格" ;; esac
        case "$BENCH_FILE" in /*) ;; *) die "bench_file 必须是绝对路径，得到 $BENCH_FILE" ;; esac
    fi
    if [ -n "$BENCH_PID_FILE" ]; then
        case "$BENCH_PID_FILE" in *" "*) die "bench_pid_file 不能包含空格" ;; esac
        case "$BENCH_PID_FILE" in /*) ;; *) die "bench_pid_file 必须是绝对路径，得到 $BENCH_PID_FILE" ;; esac
    fi
    if [ -n "$SEED" ]; then
        case "$SEED" in *[!0-9xXa-fA-F]*) die "seed 必须是整数（支持 0x），得到 $SEED" ;; esac
    fi
    if [ -n "$BENCH_OUT" ]; then
        case "$BENCH_OUT" in /*) ;; *) die "bench_out 必须是绝对路径，得到 $BENCH_OUT" ;; esac
    fi
}

# $1 = 输出目录；expf 下直接用 EXPF_OUT，单独跑时落到 results/run_<时间戳>。
setup_out() {
    if [ -n "${EXPF_OUT:-}" ]; then
        OUT=$EXPF_OUT
    else
        OUT=${OUT_BASE:-$HERE/results/run_$(date +%Y%m%d_%H%M%S)}
    fi
    mkdir -p "$OUT" || die "建不了输出目录 $OUT"
}

artifact_label() {
    printf '%s\n' "${GROUP:-$MODE}" | sed 's/[^A-Za-z0-9_.-]/_/g'
}

gen_device_env() {
    _f=$1
    cat > "$_f" <<EOF
MODE=$MODE
GROUP=$GROUP
WANT_THP=$WANT_THP
WANT_BYPASS=$WANT_BYPASS
ROUNDS=$ROUNDS
PATTERN=$PATTERN
SIZE_MB=$SIZE_MB
SEED=$SEED
SWAPIN=$SWAPIN
FAULT_PROBE=$FAULT_PROBE
BENCH_FILE=$BENCH_FILE
PIN_CPU=$PIN_CPU
BENCH_PID_FILE=$BENCH_PID_FILE
BENCH_START_DELAY_S=$BENCH_START_DELAY_S
ZRAM_ALG=$ZRAM_ALG
ZRAM_DISKSIZE=$ZRAM_DISKSIZE
ZRAM_RESET=$ZRAM_RESET
SWAP_PRIO=100
LOCK_FREQ_MODE=$LOCK_FREQ_MODE
LOCK_FREQ_LITTLE=$LOCK_FREQ_LITTLE
LOCK_FREQ_MID=$LOCK_FREQ_MID
LOCK_FREQ_BIG=$LOCK_FREQ_BIG
SETTLE_S=$SETTLE_S
FRAMEWORK_STOP=$FRAMEWORK_STOP
REMOTE_DIR=$REMOTE_DIR
BENCH_BIN=$BENCH_REMOTE
BENCH_WRAPPER_PID=$REMOTE_DIR/bench.pid
OUT_DIR=$REMOTE_DIR/out/$MODE
PREPARE_LOG=$REMOTE_DIR/prepare_$MODE.log
EOF
}

init_adb() {
    command -v adb >/dev/null 2>&1 || die "找不到 adb"
    if [ -n "$SERIAL" ]; then
        ADB=(adb -s "$SERIAL")
    else
        ADB=(adb)
    fi
    "${ADB[@]}" get-state >/dev/null 2>&1 || \
        die "设备 ${SERIAL:-<唯一连接的设备>} 不在线；先 adb devices 确认"
    # adbd 本身已是 root（如 userdebug / adb root 过的机器）就不需要 su；
    # 否则走 su -c（Magisk / KernelSU）。两种都要真的确认能拿到 uid 0。
    if [ "$("${ADB[@]}" shell id -u 2>/dev/null | tr -d '\r')" = "0" ]; then
        ADB_ROOT=1
    elif [ "$("${ADB[@]}" shell "su -c id -u" 2>/dev/null | tr -d '\r')" = "0" ]; then
        ADB_ROOT=0
    else
        die "拿不到 root：adbd 不是 root，su -c 也不可用；先 adb root 或确认 Magisk 授权"
    fi
}

dsh() { "${ADB[@]}" shell "$*"; }
droot() {
    if [ "$ADB_ROOT" = "1" ]; then
        "${ADB[@]}" shell "$*"
    else
        "${ADB[@]}" shell "su -c '$*'"
    fi
}

push_file() {
    "${ADB[@]}" push "$1" "$2" >/dev/null 2>&1 || die "push $1 -> $2 失败"
}

# 编译（或复用）bench 二进制，结果放在 $BIN。
#
# 有 NDK 就每次编译（和原来的 Python 后端一致：源码改了不会悄悄跑旧二进制）。
# 没有 NDK 时只能用包内预编译，但必须和 src/bench.c 的 sha256 对得上，
# 对不上就失败——宁可让人装 NDK，也不要拿旧二进制产出一批贴着新标签的数据。
ensure_bench() {
    _src=${BENCH_SRC:-$HERE/src/bench.c}
    [ -f "$_src" ] || die "bench 源码不存在: $_src"
    _ndk=${NDK_ARG:-${NDK:-/home/user/android-sdk/ndk/android-ndk-r27d}}
    _cc="$_ndk/toolchains/llvm/prebuilt/linux-x86_64/bin/aarch64-linux-android28-clang"
    if [ -x "$_cc" ]; then
        _out=${BENCH_OUT:-$OUT/madvise_pagout_bench}
        say "编译 bench: $_src -> $_out"
        "$_cc" -O2 -Wall -Wextra -o "$_out" "$_src" || die "编译失败"
        BIN=$_out
        return 0
    fi
    if [ "$BUILD" = "1" ]; then
        die "--build 需要 NDK，但找不到 $_cc"
    fi
    _pre=$HERE/out/madvise_pagout_bench
    [ -x "$_pre" ] || die "没有可用的 bench 二进制：NDK 下找不到 $_cc，包内 out/ 也没有"
    _stamp=$HERE/out/bench.c.sha256
    if command -v sha256sum >/dev/null 2>&1 && [ -f "$_stamp" ]; then
        _want=$(cat "$_stamp")
        _got=$(sha256sum "$_src" | cut -d' ' -f1)
        [ "$_got" = "$_want" ] || die \
            "NDK 不可用，且预编译 bench 与 $_src 不一致（sha256 $_got != $_want）；请装 NDK 或更新 out/"
    else
        warn "NDK 不可用，且没有 out/bench.c.sha256，无法确认预编译二进制与源码一致"
    fi
    warn "NDK 不可用（$_cc），复用包内预编译二进制: $_pre"
    BIN=$_pre
}

# 把设备侧脚本推上去（prepare 和 run 都调用，幂等）。
push_device_scripts() {
    dsh "mkdir -p $REMOTE_DIR" || die "建 $REMOTE_DIR 失败"
    for _f in device_prepare.sh device_run_bench.sh switch_zram_alg.sh; do
        push_file "$HERE/scripts/$_f" "$REMOTE_DIR/$_f"
        dsh "chmod 755 $REMOTE_DIR/$_f" >/dev/null 2>&1 || true
    done
}

push_bench() {
    dsh "mkdir -p ${BENCH_REMOTE%/*}" >/dev/null 2>&1 || true
    push_file "$BIN" "$BENCH_REMOTE"
    dsh "chmod 755 $BENCH_REMOTE" >/dev/null 2>&1 || die "chmod $BENCH_REMOTE 失败"
}

push_device_env() {
    gen_device_env "$OUT/device.env"
    push_file "$OUT/device.env" "$REMOTE_DIR/device.env"
}
