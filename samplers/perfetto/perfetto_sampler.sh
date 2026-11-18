#!/system/bin/sh
# Perfetto 采样器：起 perfetto 后台采集，收到 INT 时 flush 并把 trace 收进 EXPF_OUT。
# 配置模板由 assets 推到同一工作目录（perfetto_round.cfg.txt）。
set -u

APP_PKG=com.ss.android.ugc.aweme.lite
DURATION_MS=60000
BUFFER_KB=65536
while [ $# -gt 0 ]; do
  case "$1" in
    --app_pkg) APP_PKG="$2"; shift 2;;
    --duration_ms) DURATION_MS="$2"; shift 2;;
    --buffer_kb) BUFFER_KB="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

OUT="${EXPF_OUT:-/data/local/tmp/perfetto_out}"
mkdir -p "$OUT" || exit 1
NAME="expf_$(basename "$OUT")_$$"
CFG="/data/misc/perfetto-configs/$NAME.cfg"
TRACE="/data/misc/perfetto-traces/$NAME.pftrace"

# traced 需要能读配置；配置里的包名和 duration 用命令行参数替换
mkdir -p /data/misc/perfetto-configs
sed -e "s#__APP_PKG__#$APP_PKG#g" \
    -e "s#^duration_ms:.*#duration_ms: $DURATION_MS#" \
    -e "s#^  size_kb:.*#  size_kb: $BUFFER_KB#" \
    "$OUT/perfetto_round.cfg.txt" > "$CFG" || exit 1
chmod 644 "$CFG"

perfetto --txt --background -c "$CFG" -o "$TRACE" >/dev/null 2>&1
echo "perfetto started: cfg=$CFG trace=$TRACE duration_ms=$DURATION_MS" > "$OUT/meta.txt"

stop_perfetto(){
  perfetto --flush -c "$CFG" >/dev/null 2>&1
  sleep 1
  pid=$(pidof perfetto 2>/dev/null)
  [ -n "$pid" ] && kill $pid 2>/dev/null
  sleep 1
  [ -f "$TRACE" ] && cp "$TRACE" "$OUT/trace.pftrace"
  rm -f "$CFG" "$TRACE"
  exit 0
}
trap stop_perfetto INT TERM

while :; do sleep 1; done
