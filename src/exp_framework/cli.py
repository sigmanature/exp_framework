"""expf：统一 CLI 入口（唯一命令，子命令见 `expf --help`）。

对外契约（docs/cli.md；数据格式 docs/queue/protocol.md）：
- 入队：expf enqueue --config <path> --serial <s> [--out-base <dir>]
- 只读：status/list/peek/wait-free
  * 不带 --serial/--platform：默认看全局（遍历所有队列），这是专业 CLI
    工具的标准默认行为（对齐 docker ps / kubectl get，先给概览再筛选，
    而不是逼用户先精确定位才能问任何问题）。
  * 默认输出人类可读表格；--json 输出结构化 JSON（单行，形状稳定，供
    agent/脚本消费，纯读无副作用）。
  * list 默认只显示活跃项（queued/running）；--all 显示含终态的全部。
- 控制：expf cancel <exp_id>... / expf clear (--serial|--platform|--all)
  / expf start-now <exp_id>...（延时项立即执行）
- 调度：expf sched / expf ensure-sched
- GUI：expf ui [--screenshot p.png ...]（懒加载 PySide6，需 extras [gui]）
- expf --version
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SRC_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(SRC_DIR))

from exp_framework.utils.exp_lock import (SPEC_ROOT,
                                          is_delayed,
                                          exp_lock_enqueue,
                                          exp_lock_iter_runs,
                                          exp_lock_peek,
                                          exp_lock_poll_until_free,
                                          exp_lock_status,
                                          exp_lock_status_all)

_ACTIVE_STATES = ("queued", "running")


def _load_config(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_spec(exp_id: str, cfg: Dict[str, Any]) -> Path:
    """把完整配置落盘到 run_specs/<exp_id>.json，返回 spec 路径。"""
    spec_path = SPEC_ROOT / f"{exp_id}.json"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1)
                         + "\n", encoding="utf-8")
    return spec_path


def _fmt_age(ts: Optional[str]) -> str:
    """相对时间简写（秒读/分读/时读），表格里比完整 ISO 时间戳好扫视。"""
    if not ts:
        return "-"
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        age_s = (datetime.now(timezone.utc) - t).total_seconds()
    except (ValueError, TypeError):
        return ts
    if age_s < 60:
        return f"{int(age_s)}s"
    if age_s < 3600:
        return f"{int(age_s // 60)}m"
    if age_s < 86400:
        return f"{age_s / 3600:.1f}h"
    return f"{age_s / 86400:.1f}d"


def _fmt_until(ts: Optional[str]) -> str:
    """剩余时长简写（延时项）。"""
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        left = (t - datetime.now(timezone.utc)).total_seconds()
    except (ValueError, TypeError):
        return "?"
    if left < 60:
        return f"{max(int(left), 0)}s"
    if left < 3600:
        return f"{int(left // 60)}m"
    return f"{left / 3600:.1f}h"


def _print_run_rows(rows: List[Dict[str, Any]]) -> None:
    """人类可读表格：一行一个 run 项，等宽列（不用第三方依赖）。"""
    if not rows:
        print("(空)")
        return
    headers = ["PLATFORM", "DEVICE", "EXP_ID", "STATE", "AGE", "REASON"]
    table = []
    for r in rows:
        outcome = r.get("outcome") or {}
        state = r.get("state", "-")
        if is_delayed(r):
            state = f"queued(delay {_fmt_until(r.get('not_before'))})"
        table.append([
            r.get("platform", "-"), r.get("device", "-"),
            r.get("exp_id", "-"), state,
            _fmt_age(r.get("submitted_at")),
            outcome.get("reason_code", "-"),
        ])
    widths = [max(len(h), *(len(row[i]) for row in table))
             for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    for row in table:
        print(fmt.format(*row))


def cmd_enqueue(args) -> int:
    cfg = _load_config(args.config)
    c = cfg.get("config", {})
    ctx = c.get("exp_ctx", {}) or {}
    exp_name = ctx.get("exp_name") or args.exp_name
    if not exp_name:
        print("exp_name 缺失（config.exp_ctx.exp_name 或 --exp-name）",
              file=sys.stderr)
        return 2
    from exp_framework.experiment.config import parse_delay
    try:
        delay_s = parse_delay(args.delay if args.delay is not None
                              else cfg.get("delay"))
    except ValueError as exc:
        print(f"delay 无效: {exc}", file=sys.stderr)
        return 2
    ts = time.strftime("%Y%m%d_%H%M%S")
    exp_id = f"{exp_name}_{ts}"
    out_base = args.out_base or str(Path.home() / ".worklog")
    run_dir = str(Path(out_base) / exp_id)
    spec_path = _write_spec(exp_id, cfg)
    spec = {
        "exp_id": exp_id,
        "out_base": out_base,
        "run_dir": run_dir,
        "config_path": str(spec_path),
        "session_id": args.session or "",
        "agent_tool": args.agent_tool or "expf",
    }
    if delay_s > 0:
        from datetime import datetime, timedelta, timezone
        spec["not_before"] = (datetime.now(timezone.utc)
                              + timedelta(seconds=delay_s)
                              ).isoformat(timespec="seconds")
    # exp_ctx.platform 是权威键；exp_ctx.domain 是改名前的旧键名，
    # 仍读一下做兼容（老模板未随之更新时不至于静默回落成默认 pixel）。
    platform = ctx.get("platform") or ctx.get("domain") or "pixel"
    r = exp_lock_enqueue(platform, args.serial, spec)
    delay_txt = ""
    if delay_s > 0:
        local = time.strftime("%H:%M:%S", time.localtime(time.time() + delay_s))
        delay_txt = f" delay={delay_s}s(not_before {local})"
    print(f"{r} exp_id={exp_id} platform={platform} device={args.serial}"
          f" run_dir={run_dir}{delay_txt}")
    if not r.startswith("queued:") and r != "running":
        return 1
    if args.no_ensure:
        return 0
    _ensure()
    return 0


def _ensure() -> None:
    from exp_framework.scheduler import ensure_scheduler
    ensure_scheduler()


def cmd_status(args) -> int:
    """--serial 给了 → 单设备；不给 → 全局（遍历所有队列，每行一个设备）。"""
    if args.serial:
        text_lines = [exp_lock_status(args.platform or "pixel", args.serial)]
    else:
        text_lines = exp_lock_status_all(args.platform) or ["(全部空闲/无历史)"]
    if args.json:
        print(json.dumps(text_lines if not args.serial else text_lines[0],
                         ensure_ascii=False))
    else:
        print("\n".join(text_lines))
    return 0


def cmd_list(args) -> int:
    """默认：活跃项（queued/running）表格；--all 含终态；--json 结构化。"""
    states = None if args.all else _ACTIVE_STATES
    rows = exp_lock_iter_runs(platform=args.platform, device=args.serial,
                              states=states)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    else:
        _print_run_rows(rows)
    return 0


def cmd_peek(args) -> int:
    """--serial 给了 → 该队列队首（或空）；不给 → 所有队列的队首表格。"""
    if args.serial:
        item = exp_lock_peek(args.platform or "pixel", args.serial)
        if args.json:
            print(json.dumps(item, ensure_ascii=False))
        elif item:
            _print_run_rows([{**item,
                             "platform": args.platform or "pixel",
                             "device": args.serial}])
        else:
            print("(无排队项)")
        return 0
    rows = exp_lock_iter_runs(platform=args.platform, states=("queued",))
    # 每个 (platform, device) 只取队首（rows 已按 submitted_at 排序）
    seen = set()
    heads = []
    for r in rows:
        k = (r["platform"], r["device"])
        if k in seen:
            continue
        seen.add(k)
        heads.append(r)
    if args.json:
        print(json.dumps(heads, ensure_ascii=False, indent=1))
    else:
        _print_run_rows(heads)
    return 0


def cmd_wait_free(args) -> int:
    ok = exp_lock_poll_until_free(args.platform or "pixel", args.serial,
                                  poll_s=args.poll_s,
                                  max_wait_s=args.timeout)
    print(json.dumps({"free": ok}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_cancel(args) -> int:
    """停止指定项：queued → 撤销；running → SIGTERM 让 runner 收尾。"""
    from exp_framework.queue_control import cancel
    rc = 0
    for exp_id in args.exp_ids:
        action = cancel(exp_id)
        print(f"{exp_id}: {action}")
        if action.startswith("error"):
            rc = 1
    return rc


def cmd_start_now(args) -> int:
    """延时项立即执行（清 not_before；仍按队列位置，不插队）。"""
    from exp_framework.queue_control import start_now
    rc = 0
    for exp_id in args.exp_ids:
        action = start_now(exp_id)
        print(f"{exp_id}: {action}")
        if action.startswith("error"):
            rc = 1
    return rc


def cmd_clear(args) -> int:
    """全杀光：范围内 queued 全撤销 + running 全停止。"""
    if not args.serial and not args.platform and not args.all:
        print("clear 需要范围：--serial <s> / --platform <p> / --all（所有队列）",
              file=sys.stderr)
        return 2
    from exp_framework.queue_control import clear
    rows = clear(platform=args.platform, device=args.serial)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    elif not rows:
        print("(无 queued/running 项)")
    for r in ([] if args.json else rows):
        print(f"{r['platform']}:{r['device']}  {r['exp_id']}  "
              f"{r['state']} -> {r['action']}")
    rc = 1 if any(r["action"].startswith("error") for r in rows) else 0
    if args.wait:
        devices = {(r["platform"], r["device"]) for r in rows
                   if r["action"].startswith("signaled")}
        for plat, dev in sorted(devices):
            free = exp_lock_poll_until_free(plat, dev, poll_s=2.0,
                                            max_wait_s=args.timeout)
            print(f"{plat}:{dev} free={free}")
            if not free:
                rc = 1
    return rc


def cmd_sched(args) -> int:
    from exp_framework.scheduler import main as sched_main
    return sched_main(["--poll-s", str(args.poll_s)])


def cmd_ensure_sched(args) -> int:
    from exp_framework.scheduler import ensure_scheduler
    ok = ensure_scheduler()
    print(json.dumps({"running": ok}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_ui(args) -> int:
    """本地 Qt GUI（配置工作台 + 队列/审计看板）。懒加载 PySide6：
    不装 GUI extras 的用户跑其他子命令不受影响。"""
    try:
        from exp_framework.ui.main_window import main as ui_main
    except ImportError as exc:
        print(f"GUI 依赖未安装（pip install \"exp-framework[gui]\"）: {exc}",
              file=sys.stderr)
        return 2
    return ui_main(args.ui_args)


def build_parser() -> argparse.ArgumentParser:
    from exp_framework import __version__
    p = argparse.ArgumentParser(prog="expf",
                                description="实验队列 CLI（见 "
                                            "docs/cli.md）")
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("enqueue", help="入队一个实验（写 run_specs + cursor）")
    q.add_argument("--config", required=True)
    q.add_argument("--serial", required=True)
    q.add_argument("--out-base", default=None)
    q.add_argument("--exp-name", default=None)
    q.add_argument("--session", default="")
    q.add_argument("--agent-tool", default="")
    q.add_argument("--delay", default=None,
                   help="启动延时，覆盖配置顶层 delay（秒或 90s/40m/1.5h）")
    q.add_argument("--no-ensure", action="store_true",
                   help="不入队后自动确保调度器在跑")
    q.set_defaults(func=cmd_enqueue)

    st = sub.add_parser("status", help="设备状态（不给 --serial=全局视图）")
    st.add_argument("--serial", default=None,
                    help="设备 serial；不给则遍历所有队列")
    st.add_argument("--platform", default=None,
                    help="限定 platform（不给 --serial 时可单独筛选）")
    st.add_argument("--json", action="store_true", help="输出结构化 JSON")
    st.set_defaults(func=cmd_status)

    ls = sub.add_parser("list", help="队列全表（默认表格，仅活跃项）")
    ls.add_argument("--serial", default=None, help="仅看该设备")
    ls.add_argument("--platform", default=None, help="仅看该 platform")
    ls.add_argument("--all", action="store_true",
                    help="含终态项（默认仅 queued/running）")
    ls.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ls.set_defaults(func=cmd_list)

    pk = sub.add_parser("peek", help="队首 queued 项（不给 --serial=全部队列）")
    pk.add_argument("--serial", default=None,
                    help="设备 serial；不给则看所有队列的队首")
    pk.add_argument("--platform", default=None, help="限定 platform")
    pk.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pk.set_defaults(func=cmd_peek)

    wf = sub.add_parser("wait-free", help="等待设备空闲（--timeout 秒）")
    wf.add_argument("--serial", required=True,
                    help="设备 serial（等待语义必须精确到单设备）")
    wf.add_argument("--platform", default=None)
    wf.add_argument("--poll-s", type=float, default=5.0)
    wf.add_argument("--timeout", type=float, default=3600.0)
    wf.set_defaults(func=cmd_wait_free)

    ca = sub.add_parser("cancel", help="停止指定实验（queued 撤销 / running 发 SIGTERM）")
    ca.add_argument("exp_ids", nargs="+", metavar="EXP_ID")
    ca.set_defaults(func=cmd_cancel)

    sn = sub.add_parser("start-now",
                        help="延时项立即执行（取消剩余延时，不插队）")
    sn.add_argument("exp_ids", nargs="+", metavar="EXP_ID")
    sn.set_defaults(func=cmd_start_now)

    cl = sub.add_parser("clear", help="清空队列：queued 全撤销 + running 全停止")
    cl.add_argument("--serial", default=None, help="仅该设备")
    cl.add_argument("--platform", default=None, help="仅该 platform")
    cl.add_argument("--all", action="store_true", help="所有队列（未给范围时必需）")
    cl.add_argument("--wait", action="store_true",
                    help="等被停止的 runner 收尾完（设备无 running）再返回")
    cl.add_argument("--timeout", type=float, default=300.0,
                    help="--wait 的每设备超时秒数")
    cl.add_argument("--json", action="store_true", help="输出结构化 JSON")
    cl.set_defaults(func=cmd_clear)

    sc = sub.add_parser("sched", help="前台跑调度器（常驻）")
    sc.add_argument("--poll-s", type=float, default=5.0)
    sc.set_defaults(func=cmd_sched)

    es = sub.add_parser("ensure-sched", help="幂等拉起调度器")
    es.set_defaults(func=cmd_ensure_sched)

    ui = sub.add_parser("ui", help="本地 Qt GUI（需 pip install \"exp-framework[gui]\"）")
    ui.add_argument("ui_args", nargs=argparse.REMAINDER,
                    help="原样透传给 GUI（如 --screenshot x.png）")
    ui.set_defaults(func=cmd_ui)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    p = build_parser()
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
