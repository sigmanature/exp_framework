#!/system/bin/sh
# app_swapin probe: cold start -> baseline hot start -> pageout -> hot start.
# usage: app_swapin_probe.sh <pkg> [settle_s] [gap_s] [activity]
pkg=$1
settle=${2:-8}
gap=${3:-2}
act=${4:-}
bind_mode=${5:-none}
bind_cpu=${6:-7}
bind_mask=${7:-}
target_mb=${8:-0}

echo $$ > /data/local/tmp/app_swapin_probe.pid
wm dismiss-keyguard
input keyevent KEYCODE_WAKEUP

if [ -z "$act" ]; then
	act=$(cmd package resolve-activity --brief -c android.intent.category.LAUNCHER "$pkg" 2>/dev/null | tail -1)
fi
if [ -z "$act" ]; then
	echo "APP_SWAPIN_RESULT pkg=$pkg error=no_launcher"
	exit 1
fi

am force-stop "$pkg"
timeout 30 am start -W -n "$act" >/dev/null 2>&1
sleep "$settle"

TOP=$(dumpsys activity activities | grep -m1 ResumedActivity | sed 's/.*u0 //; s/ .*//')
case "$TOP" in
"$pkg"/*) ;;
*) TOP=$act ;;
esac

PIDS=$(ps -A -o PID,NAME | awk -v p="$pkg" '$2 == p || index($2, p ":") == 1 {print $1}')
sum_swap() {
	t=0
	for q in $PIDS; do
		s=$(awk '/^VmSwap:/{print $2}' /proc/$q/status 2>/dev/null)
		t=$((t + ${s:-0}))
	done
	echo "$t"
}
anon=0
sw0=0
npid=0
for p in $PIDS; do
	a=$(awk '/^RssAnon:/{print $2}' /proc/$p/status 2>/dev/null)
	s=$(awk '/^VmSwap:/{print $2}' /proc/$p/status 2>/dev/null)
	anon=$((anon + ${a:-0}))
	sw0=$((sw0 + ${s:-0}))
	npid=$((npid + 1))
done

cpu_mask=$(printf '%x' $((1 << bind_cpu)))
bind_tid() { taskset -p "$cpu_mask" "$1" >/dev/null 2>&1; }
if [ -n "$bind_mask" ]; then
	for p in $PIDS; do
		for t in /proc/$p/task/*; do
			taskset -p "$bind_mask" "${t##*/}" >/dev/null 2>&1
		done
	done
else
case "$bind_mode" in
main)
	for p in $PIDS; do bind_tid "$p"; done
	;;
main_render)
	for p in $PIDS; do
		bind_tid "$p"
		for t in /proc/$p/task/*; do
			[ "$(cat "$t/comm" 2>/dev/null)" = "RenderThread" ] && bind_tid "${t##*/}"
		done
	done
	;;
all)
	for p in $PIDS; do
		for t in /proc/$p/task/*; do bind_tid "${t##*/}"; done
	done
	;;
esac
fi

input keyevent KEYCODE_HOME
wm dismiss-keyguard
sleep "$gap"
ps0=$(awk '/^pswpin/{print $2}' /proc/vmstat)
t0=$(timeout 30 am start -W -n "$TOP" | awk '/TotalTime:/{print $2}')
ps1=$(awk '/^pswpin/{print $2}' /proc/vmstat)

input keyevent KEYCODE_HOME
wm dismiss-keyguard
sleep "$gap"
sw0=$(sum_swap)
target_kb=$((target_mb * 1024))
if [ "$target_kb" -gt 0 ]; then
	for p in $PIDS; do
		/data/local/tmp/pageout_pid "$p" >/dev/null 2>&1 &
		pp=$!
		while kill -0 "$pp" 2>/dev/null; do
			cur=$(sum_swap)
			if [ $((cur - sw0)) -ge "$target_kb" ]; then
				kill "$pp" 2>/dev/null
				break
			fi
			sleep 0.05
		done
		wait "$pp" 2>/dev/null
		cur=$(sum_swap)
		[ $((cur - sw0)) -ge "$target_kb" ] && break
	done
else
	for p in $PIDS; do
		/data/local/tmp/pageout_pid "$p" >/dev/null 2>&1
	done
fi
sw1=0
alive=0
for p in $PIDS; do
	s=$(awk '/^VmSwap:/{print $2}' /proc/$p/status 2>/dev/null)
	sw1=$((sw1 + ${s:-0}))
	kill -0 "$p" 2>/dev/null && alive=$((alive + 1))
done

ps2=$(awk '/^pswpin/{print $2}' /proc/vmstat)
t1=$(timeout 30 am start -W -n "$TOP" | awk '/TotalTime:/{print $2}')
ps3=$(awk '/^pswpin/{print $2}' /proc/vmstat)

echo "APP_SWAPIN_RESULT pkg=$pkg anon_kb=$anon base_ms=${t0:--1} base_pswpin=$((ps1 - ps0)) pageout_kb=$((sw1 - sw0)) po_ms=${t1:--1} po_pswpin=$((ps3 - ps2)) alive=$alive npid=$npid bind=$bind_mode bind_cpu=$bind_cpu bind_mask=$bind_mask target_mb=$target_mb"
am force-stop "$pkg"
rm -f /data/local/tmp/app_swapin_probe.pid
