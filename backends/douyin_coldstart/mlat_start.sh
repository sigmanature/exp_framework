#!/system/bin/sh
# device-side mlat launcher
# setsid: 脱离 su/adb 会话进程组, 会话断开时后台进程不被 kill
# (验证: 手动 setsid 版成功; 普通&版在批内 adb 会话立即断开时被杀 -> "capturing"后无声死亡)
RID=$1; DUR=$2; TH=$3
echo "mlat_start: rid=$RID dur=$DUR th=$TH at $(date)" >> /data/local/tmp/mlat_start.log
setsid /data/local/tmp/mmaplock_latency -d "$DUR" -t "$TH" -o "/data/local/tmp/mlat_$RID.txt" >> /data/local/tmp/mlat_start.log 2>&1 &
echo "mlat_start: launched pid=$! at $(date)" >> /data/local/tmp/mlat_start.log
exit 0
