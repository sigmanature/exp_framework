#!/system/bin/sh
# 场景快照：目标应用进程的 cgroup v2 内存账 + 系统 swap 活动（原始输出，不做字段筛选）
# 用法: snap_scene.sh <pkg>
# 输出（stdout，主机端按 phase 存成 memcg_<phase>.txt）：
#   pid=<pid|none>
#   cgroup=<cgroup v2 路径>
#   <memory.current>
#   <memory.stat 全文>
#   --- swap ---
#   <pswpin/pswpout/swap_ra/swap_ra_hit>
PKG=$1

p=$(pidof "$PKG" 2>/dev/null | awk '{print $1}')
echo "pid=${p:-none}"
if [ -n "$p" ]; then
  cg=$(awk -F: '$1=="0"{print $3}' "/proc/$p/cgroup" 2>/dev/null)
  echo "cgroup=$cg"
  if [ -n "$cg" ] && [ -d "/sys/fs/cgroup$cg" ]; then
    cat "/sys/fs/cgroup$cg/memory.current" 2>/dev/null
    echo "--- memory.stat ---"
    cat "/sys/fs/cgroup$cg/memory.stat" 2>/dev/null
  fi
fi
echo "--- swap ---"
grep -E '^(pswpin|pswpout|swap_ra|swap_ra_hit)' /proc/vmstat 2>/dev/null
