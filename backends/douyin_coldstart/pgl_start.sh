#!/system/bin/sh
# device-side pg_lifecycle launcher
# 用法: pgl_start.sh <RID> <DUR_SEC>
# 握手文件: /data/local/tmp/pgl_<RID>.ready  (attach 完成后出现)
#           /data/local/tmp/pgl_<RID>.stop   (出现即退出并 dump CSV)
# setsid 原因同 mlat_start.sh: 脱离 su/adb 会话进程组
RID=$1
DUR=$2
OUT="/data/local/tmp/pgl_$RID"
READY="/data/local/tmp/pgl_$RID.ready"
STOP="/data/local/tmp/pgl_$RID.stop"

echo "pgl_start: rid=$RID dur=$DUR at $(date)" >> /data/local/tmp/pgl_start.log
rm -rf "$OUT" "$READY" "$STOP"
mkdir -p "$OUT"
setsid /data/local/tmp/pg_lifecycle -d "$DUR" -r "$READY" -s "$STOP" -o "$OUT" \
	>> "$OUT/loader.log" 2>&1 &
echo "pgl_start: launched pid=$! at $(date)" >> /data/local/tmp/pgl_start.log
exit 0
