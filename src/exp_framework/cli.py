"""expf：统一 CLI 入口（唯一命令，子命令见 `expf --help`）。

对外契约（docs/cli.md；数据格式 docs/queue/protocol.md）：
- 入队：expf enqueue --config <path> --serial <s> [--out-base <dir>]
- 只读：status/list/peek/wait/wait-free
  * 不带 --serial/--platform：默认看全局（遍历所有队列），这是专业 CLI
    工具的标准默认行为（对齐 docker ps / kubectl get，先给概览再筛选，
    而不是逼用户先精确定位才能问任何问题）。
  * 默认输出人类可读表格；--json 输出结构化 JSON（单行，形状稳定，供
    agent/脚本消费，纯读无副作用）。
  * list 默认只显示活跃项（queued/running）；--all 显示含终态的全部。
- 控制：expf cancel <exp_id>... / expf clear (--serial|--platform|--all)
  / expf start-now <exp_id>...（延时项立即执行）
  / expf move <exp_id>... [--head|--tail|--before X|--after X|--index N]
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
from typing import Any, Dict, List, Optional, Tuple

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
    from exp_framework.utils.xdg import ConfigNotFound, resolve_config
    try:
        real = resolve_config(path)
    except ConfigNotFound as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
    with open(real, encoding="utf-8") as f:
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


def enqueue_config(cfg: Dict[str, Any], serial: str, *, exp_name: Optional[str] = None,
                   delay: Any = None, out_base: Optional[str] = None,
                   session: str = "", agent_tool: str = "expf",
                   ensure: bool = True) -> Tuple[int, Optional[str], Optional[str]]:
    """校验并入队一份配置。返回 (退出码, exp_id, run_dir)；退出码 0 成功 / 1 被拒 / 2 配置无效。

    `expf enqueue` 与 `expf sample` 共用，行为（含输出）完全一致。"""
    from exp_framework.experiment.validation import ConfigError, validate_config
    from exp_framework.device_platform import apply_device_platform
    err = apply_device_platform(cfg, serial)
    if err:
        print(f"配置与设备平台不匹配: {err}", file=sys.stderr)
        return 2, None, None
    try:
        validate_config(cfg)
    except ConfigError as exc:
        print(f"配置无效，未入队: {exc}", file=sys.stderr)
        return 2, None, None
    ctx = cfg["config"].get("exp_ctx") or {}
    exp_name = ctx.get("exp_name") or exp_name
    if not exp_name:
        print("exp_name 缺失（config.exp_ctx.exp_name 或 --exp-name）",
              file=sys.stderr)
        return 2, None, None
    from exp_framework.experiment.config import parse_delay
    try:
        delay_s = parse_delay(delay if delay is not None else cfg.get("delay"))
    except ValueError as exc:
        print(f"delay 无效: {exc}", file=sys.stderr)
        return 2, None, None
    ts = time.strftime("%Y%m%d_%H%M%S")
    exp_id = f"{exp_name}_{ts}"
    # 同一秒内多次入队会撞 exp_id；一旦撞上，后来的 _write_spec 会覆盖先前
    # 那份 run_specs，runner 认领时就读到别人的配置（实测事故）。先在本地
    # 规格目录里消歧义，绝不覆盖已有 spec。
    base_id = exp_id
    n = 1
    while (SPEC_ROOT / f"{exp_id}.json").exists():
        n += 1
        exp_id = f"{base_id}_{n}"
    out_base = out_base or str(Path.home() / ".worklog")
    run_dir = str(Path(out_base) / exp_id)
    spec_path = _write_spec(exp_id, cfg)
    spec = {
        "exp_id": exp_id,
        "out_base": out_base,
        "run_dir": run_dir,
        "config_path": str(spec_path),
        "session_id": session or "",
        "agent_tool": agent_tool or "expf",
    }
    if delay_s > 0:
        from datetime import datetime, timedelta, timezone
        spec["not_before"] = (datetime.now(timezone.utc)
                              + timedelta(seconds=delay_s)
                              ).isoformat(timespec="seconds")
    platform = ctx["platform"]      # 平台身份唯一来源；validate_config 已保证存在且已注册
    r = exp_lock_enqueue(platform, serial, spec)
    delay_txt = ""
    if delay_s > 0:
        local = time.strftime("%H:%M:%S", time.localtime(time.time() + delay_s))
        delay_txt = f" delay={delay_s}s(not_before {local})"
    print(f"{r} exp_id={exp_id} platform={platform} device={serial}"
          f" run_dir={run_dir}{delay_txt}")
    if not r.startswith("queued:") and r != "running":
        return 1, exp_id, run_dir
    from exp_framework.experiment.hooks import HookRunner
    hook = HookRunner(cfg["config"].get("hooks") or {}, exp_id=exp_id,
                      run_dir=run_dir, serial=serial, record_events=False)
    for err in hook.fire("queue.enqueue.after",
                         {"state": "queued" if r.startswith("queued:") else r,
                          "out_base": out_base}):
        print(f"hook {err['hook']} 失败: {err.get('error')} "
              f"({err.get('command')})", file=sys.stderr)
    if ensure:
        _ensure()
    return 0, exp_id, run_dir


def cmd_enqueue(args) -> int:
    rc, _, _ = enqueue_config(_load_config(args.config), args.serial,
                              exp_name=args.exp_name, delay=args.delay,
                              out_base=args.out_base, session=args.session,
                              agent_tool=args.agent_tool,
                              ensure=not args.no_ensure)
    return rc


def cmd_configs_path(args) -> int:
    """打印默认配置目录（不创建；写文件的一方自己 mkdir）。"""
    from exp_framework.utils import xdg
    print(xdg.configs_dir())
    return 0


def cmd_configs_list(args) -> int:
    """列出配置集群里的配置；重名时后者被遮蔽（先找到的生效）。"""
    from exp_framework.utils import xdg
    roots = xdg.configs_dirs()
    rows = []
    seen = {}
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.json")):
            if not path.is_file():
                continue
            name = path.relative_to(root).as_posix()
            shadowed_by = seen.get(name)
            rows.append({"name": name, "path": str(path), "root": str(root),
                         "shadowed_by": shadowed_by})
            seen.setdefault(name, str(path))
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print(f"（配置集群为空）默认目录: {xdg.configs_dir()}")
        return 0
    width = max(len(r["name"]) for r in rows)
    for r in rows:
        suffix = f"  (被 {r['shadowed_by']} 遮蔽)" if r["shadowed_by"] else ""
        line = f"{r['name']:<{width}}  {r['path']}{suffix}"
        if args.show_origin:
            line += f"  (根: {r['root']})"
        print(line)
    return 0


def _ensure() -> None:
    from exp_framework.scheduler import ensure_scheduler
    ensure_scheduler()


def _resolve_platform(serial: str, explicit: Optional[str]) -> Optional[str]:
    """显式 --platform > 设备 product 推断 > 队列历史里唯一出现过的平台。"""
    from exp_framework.device_platform import platform_for_serial
    platform = platform_for_serial(serial, explicit)
    if not platform:
        print(f"无法从设备 {serial} 推断平台（product 未声明或设备不在线），"
              f"请加 --platform", file=sys.stderr)
    return platform


def cmd_devices(args) -> int:
    """只读：列出 `adb devices -l`，并按 product 推断平台。"""
    from exp_framework.device_platform import adb_device_infos, platform_for_product
    try:
        infos = adb_device_infos()
    except Exception as exc:
        print(f"adb devices -l 失败: {exc}", file=sys.stderr)
        return 2
    rows = []
    for info in infos:
        product = str(info.get("product") or "")
        rows.append({**info, "platform": platform_for_product(product) or "unknown"})
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0
    if not rows:
        print("(没有在线设备)")
        return 0
    headers = ["SERIAL", "STATE", "PRODUCT", "MODEL", "PLATFORM"]
    table = [[str(r.get(k) or "-") for k in
              ("serial", "state", "product", "model", "platform")] for r in rows]
    widths = [max(len(h), *(len(row[i]) for row in table))
              for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    for row in table:
        print(fmt.format(*row))
    return 0


def cmd_status(args) -> int:
    """--serial 给了 → 单设备；不给 → 全局（遍历所有队列，每行一个设备）。"""
    if args.serial:
        platform = _resolve_platform(args.serial, args.platform)
        if not platform:
            return 2
        text_lines = [exp_lock_status(platform, args.serial)]
    else:
        text_lines = exp_lock_status_all(args.platform) or ["(全部空闲/无历史)"]
    if args.json:
        print(json.dumps(text_lines if not args.serial else text_lines[0],
                         ensure_ascii=False))
    else:
        print("\n".join(text_lines))
    return 0


def _archived_rows(platform: Optional[str], device: Optional[str]) -> List[Dict[str, Any]]:
    """归档历史行（形状同 exp_lock_iter_runs 的行：补齐 platform/device）。"""
    from exp_framework.utils.exp_lock import read_history
    rows: List[Dict[str, Any]] = []
    for item in read_history().get("archived", []):
        p, _, dev = str(item.get("key", "")).partition(":")
        if platform is not None and p != platform:
            continue
        if device is not None and dev != device:
            continue
        row = {k: v for k, v in item.items() if k != "key"}
        row["platform"], row["device"] = p, dev
        rows.append(row)
    return sorted(rows, key=lambda r: r.get("submitted_at") or "")



def _get_path(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _project_rows(rows: List[Dict[str, Any]], fields: Optional[str]) -> List[Dict[str, Any]]:
    if not fields:
        return rows
    names = [f.strip() for f in fields.split(",") if f.strip()]
    return [{n: _get_path(r, n) for n in names} for r in rows]


def _with_backend(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        item = dict(r)
        cfg = None
        sources = []
        if r.get("config_path"):
            sources.append(Path(r["config_path"]))
        if r.get("run_dir"):
            sources.append(Path(r["run_dir"]) / "run_manifest.json")
        err = "config_path missing"
        for src in sources:
            try:
                data = json.load(open(src, encoding="utf-8")) or {}
                cfg = (data.get("config") if "run_manifest.json" in src.name
                       else (data.get("config") or data)) or {}
                break
            except Exception as exc:
                err = str(exc)
        if cfg is None:
            item["backend"] = {"error": err}
        else:
            be = cfg.get("backend") or {}
            item["backend"] = {"name": be.get("name"), "config": be.get("config")}
        out.append(item)
    return out


def _runner_log(item: Optional[Dict[str, Any]]) -> Optional[Path]:
    if not item or not item.get("run_dir"):
        return None
    return Path(item["run_dir"]) / "runner.log"


def _tail_lines(path: Path, n: int) -> Optional[List[str]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    return lines[-max(1, n):]


def _running_row(platform: Optional[str], serial: Optional[str]) -> Optional[Dict[str, Any]]:
    rows = exp_lock_iter_runs(platform=platform, device=serial, states=("running",))
    return rows[0] if rows else None


def _resolve_item(exp_id: str, platform: Optional[str],
                  serial: Optional[str]) -> Optional[Dict[str, Any]]:
    rows = exp_lock_iter_runs(platform=platform, device=serial, states=None)
    for r in rows:
        if r.get("exp_id") == exp_id:
            return r
    hits = [r for r in rows if str(r.get("exp_id", "")).startswith(exp_id)]
    if hits:
        return hits[0]
    for r in _archived_rows(platform, serial):
        if r.get("exp_id") == exp_id or str(r.get("exp_id", "")).startswith(exp_id):
            return r
    return None


def cmd_list(args) -> int:
    """默认：活跃项（queued/running）表格；--all 含 cursor 里的终态；--archived 只看已归档历史；--json 结构化。

    终态项超过每设备 20 个时由调度器滚动归档到 run_cursor_history.json（见 docs/queue/）。"""
    if args.archived:
        rows = _archived_rows(args.platform, args.serial)
        if args.json:
            src_rows = (_with_backend(rows)
                        if getattr(args, "with_backend", False) else rows)
            rows_out = _project_rows(src_rows, getattr(args, "fields", None))
            print(json.dumps(rows_out, ensure_ascii=False, indent=1))
        else:
            _print_run_rows(rows)
        return 0
    states = None if args.all else _ACTIVE_STATES
    rows = exp_lock_iter_runs(platform=args.platform, device=args.serial,
                              states=states)
    if args.json:
        src_rows = (_with_backend(rows)
                    if getattr(args, "with_backend", False) else rows)
        rows_out = _project_rows(src_rows, getattr(args, "fields", None))
        print(json.dumps(rows_out, ensure_ascii=False, indent=1))
    else:
        _print_run_rows(rows)
        if args.all:    # 不静默：--all 看不到被归档的，明说有多少、怎么看
            n = len(_archived_rows(args.platform, args.serial))
            if n:
                print(f"(另有 {n} 条更早的终态项已归档；用 `expf list --archived` 查看)")
    return 0


def _peek_payload(item, platform: Optional[str], device: Optional[str],
                  lines: int, no_log: bool):
    """Return (payload, log_path, log_exp, log_tail). Fall back to the
    running run when the head item itself has no log yet."""
    if item is None:
        return None, None, None, None
    payload = dict(item)
    log = _runner_log(item)
    log_exp = item.get("exp_id")
    if log is None or not log.exists():
        run = _running_row(platform, device)
        rlog = _runner_log(run)
        if rlog is not None and rlog.exists():
            log, log_exp = rlog, run.get("exp_id")
    payload["log_path"] = str(log) if log is not None else None
    payload["log_exp"] = log_exp
    tail = None
    if log is not None and log.exists() and not no_log:
        tail = _tail_lines(log, lines)
    payload["log_tail"] = tail
    return payload, log, log_exp, tail


def cmd_peek(args) -> int:
    """队首信息 + runner.log 尾部（单个 --serial 或全局每设备队首）。"""
    if args.serial:
        platform = _resolve_platform(args.serial, args.platform)
        if not platform:
            return 2
        item = exp_lock_peek(platform, args.serial)
        payload, log, log_exp, tail = _peek_payload(
            item, platform, args.serial, args.lines, args.no_log)
        if args.json:
            print(json.dumps(payload if payload is not None else item,
                             ensure_ascii=False))
            return 0
        if not item:
            print("(无排队项)")
            return 0
        _print_run_rows([{**item, "platform": platform,
                          "device": args.serial}])
        if log is not None and not args.no_log:
            print(f"\n--- runner.log ({log_exp}: {log}) 最后 {args.lines} 行 ---")
            print("(日志不存在)" if tail is None else "\n".join(tail))
        return 0
    rows = exp_lock_iter_runs(platform=args.platform, states=("queued",))
    seen = set()
    heads = []
    for r in rows:
        k = (r["platform"], r["device"])
        if k in seen:
            continue
        seen.add(k)
        heads.append(r)
    if args.json:
        payloads = []
        for r in heads:
            payload, _, _, _ = _peek_payload(
                r, r["platform"], r["device"], args.lines, args.no_log)
            payloads.append(payload)
        print(json.dumps(payloads, ensure_ascii=False, indent=1))
        return 0
    _print_run_rows(heads)
    if not args.no_log:
        for r in heads:
            _, log, log_exp, tail = _peek_payload(
                r, r["platform"], r["device"], args.lines, args.no_log)
            if log is None:
                continue
            print(f"\n--- runner.log ({log_exp}: {log}) 最后 {args.lines} 行 ---")
            print("(日志不存在)" if tail is None else "\n".join(tail))
    return 0


def cmd_log(args) -> int:
    """查看某个 run 的 runner.log（默认当前 running，其次队首 queued）。"""
    if args.exp_id:
        item = _resolve_item(args.exp_id, args.platform, args.serial)
    else:
        platform = (_resolve_platform(args.serial, args.platform)
                    if args.serial else None)
        if args.serial and not platform:
            return 2
        item = _running_row(platform, args.serial)
        if item is None and args.serial:
            item = exp_lock_peek(platform, args.serial)
    if item is None:
        print("(找不到对应的 run)" if args.exp_id else "(无运行中/排队项)",
              file=sys.stderr)
        return 1
    log = _runner_log(item)
    if args.json:
        print(json.dumps({"exp_id": item.get("exp_id"),
                          "state": item.get("state"),
                          "run_dir": item.get("run_dir"),
                          "log_path": str(log) if log else None,
                          "exists": bool(log and log.exists())},
                         ensure_ascii=False))
        return 0
    if log is None or not log.exists():
        print(f"(runner.log 不存在: {log})", file=sys.stderr)
        return 1
    tail = _tail_lines(log, args.lines) or []
    if not args.follow:
        print("\n".join(tail))
        return 0
    print("\n".join(tail))
    try:
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            f.seek(0, 2)
            while True:
                chunk = f.read()
                if chunk:
                    print(chunk, end="", flush=True)
                time.sleep(1.0)
    except KeyboardInterrupt:
        return 0


def cmd_wait_free(args) -> int:
    platform = _resolve_platform(args.serial, args.platform)
    if not platform:
        return 2
    ok = exp_lock_poll_until_free(platform, args.serial,
                                  poll_s=args.poll_s,
                                  max_wait_s=args.timeout)
    print(json.dumps({"free": ok}, ensure_ascii=False))
    return 0 if ok else 1


def _find_run_row(exp_id: str, platform: Optional[str],
                  serial: Optional[str]) -> Optional[Dict[str, Any]]:
    """按完整 exp_id 找行：先 cursor（含终态），再归档历史。"""
    for r in exp_lock_iter_runs(platform=platform, device=serial, states=None):
        if r.get("exp_id") == exp_id:
            return r
    for r in _archived_rows(platform, serial):
        if r.get("exp_id") == exp_id:
            return r
    return None


def _read_run_manifest(run_dir) -> Dict[str, Any]:
    if not run_dir:
        return {}
    path = Path(run_dir) / "run_manifest.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _manifest_elapsed_s(man: Dict[str, Any]):
    start, end = man.get("start_host_ts"), man.get("end_host_ts")
    if not start or not end:
        return None
    return max(0, int(end) - int(start))


def _fmt_elapsed(seconds) -> str:
    if seconds is None:
        return ""
    s = int(seconds)
    if s >= 3600:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    if s >= 60:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s}s"


def _runner_log_tail(row: Dict[str, Any], lines: int):
    run_dir = row.get("run_dir")
    if not lines or not run_dir:
        return []
    path = Path(run_dir) / "runner.log"
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    return text.splitlines()[-lines:]


def _print_wait_block(exp_id: str, row: Dict[str, Any], args) -> None:
    """一条实验结束时的摘要：状态 + 轮次/样本 + 失败原因与日志尾巴。"""
    outcome = row.get("outcome") or {}
    man = _read_run_manifest(row.get("run_dir"))
    elapsed = _fmt_elapsed(_manifest_elapsed_s(man))
    head = (f"[wait] {exp_id} {row.get('state')} "
            f"{outcome.get('reason_code', '-')}")
    if elapsed:
        head += f" ({elapsed})"
    print(head, flush=True)
    if not man:
        print(f"  run_dir: {row.get('run_dir', '-')}", flush=True)
        return
    bits = []
    if man.get("rounds_done") is not None:
        bits.append(f"rounds {man.get('rounds_done', 0)}"
                    f"/{man.get('rounds_total', man.get('rounds_done', 0))}"
                    f" (valid {man.get('rounds_valid', 0)}, "
                    f"invalid {man.get('rounds_invalid', 0)})")
    if man.get("backend_rounds_planned"):
        bits.append(f"backend {man.get('backend_rounds_valid', 0)}"
                    f"/{man.get('backend_rounds_planned')} valid")
    if man.get("samples") is not None:
        bits.append(f"samples {man.get('samples', 0)}"
                    f" (errors {man.get('sample_errors', 0)})")
    if bits:
        print("  " + " | ".join(bits), flush=True)
    rounds = man.get("backend_rounds") or []
    if rounds and any(not r.get("valid") for r in rounds):
        print("  " + "; ".join(
            f"round {r.get('round')}/{r.get('of')} "
            f"{'ok' if r.get('valid') else 'FAIL'} {r.get('wall', '?')}"
            for r in rounds), flush=True)
    if outcome.get("reason_code") not in (None, "ok"):
        detail = outcome.get("reason_detail") or "-"
        print(f"  reason: {detail}", flush=True)
        for line in _runner_log_tail(row, 0 if args.no_log else args.lines):
            print(f"  log| {line}", flush=True)
    print(f"  run_dir: {row.get('run_dir', '-')}", flush=True)


def cmd_wait(args) -> int:
    """阻塞到指定实验全部进入终态；逐个打印 state/outcome，超时返回 1。

    和 wait-free 的区别：wait-free 等的是"设备空闲"（不知道你要等哪几条），
    wait 等的是"这些 exp_id 都结束"，并且能给出每条的结果和 run_dir。
    """
    ids: List[str] = []
    for arg in args.exp_ids:
        row = _resolve_item(arg, args.platform, args.serial)
        if row is None:
            print(f"(找不到对应的 run: {arg})", file=sys.stderr)
            return 2
        ids.append(str(row.get("exp_id")))
    ids = list(dict.fromkeys(ids))

    pending = set(ids)
    finished: Dict[str, Dict[str, Any]] = {}
    deadline = (time.monotonic() + args.timeout
                if args.timeout and args.timeout > 0 else None)

    while pending:
        for exp_id in list(pending):
            row = _find_run_row(exp_id, args.platform, args.serial)
            if row is None or row.get("state") in _ACTIVE_STATES:
                continue
            finished[exp_id] = row
            pending.discard(exp_id)
            if not args.json:
                _print_wait_block(exp_id, row, args)
        if not pending:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(args.poll_s)

    if args.json:
        runs = []
        for exp_id in ids:
            row = finished.get(exp_id) or _find_run_row(
                exp_id, args.platform, args.serial) or {}
            outcome = row.get("outcome") or {}
            man = _read_run_manifest(row.get("run_dir"))
            runs.append({"exp_id": exp_id, "state": row.get("state"),
                         "reason_code": outcome.get("reason_code"),
                         "reason_detail": outcome.get("reason_detail"),
                         "duration_s": _manifest_elapsed_s(man),
                         "rounds_done": man.get("rounds_done"),
                         "rounds_valid": man.get("rounds_valid"),
                         "rounds_invalid": man.get("rounds_invalid"),
                         "samples": man.get("samples"),
                         "sample_errors": man.get("sample_errors"),
                         "backend_rounds_planned":
                             man.get("backend_rounds_planned"),
                         "backend_rounds_done": man.get("backend_rounds_done"),
                         "backend_rounds_valid": man.get("backend_rounds_valid"),
                         "run_dir": row.get("run_dir")})
        print(json.dumps({"all_terminal": not pending, "runs": runs},
                         ensure_ascii=False))
    if pending:
        print(f"(超时，仍在跑: {', '.join(sorted(pending))})", file=sys.stderr)
        return 1
    failed = [exp_id for exp_id in ids
              if ((finished.get(exp_id) or {}).get("outcome") or {}
                  ).get("reason_code") not in (None, "ok")]
    if failed:
        print(f"(这些实验没有成功: {', '.join(failed)})", file=sys.stderr)
        return 3
    return 0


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


def cmd_move(args) -> int:
    """调整 queued 实验在队列里的位置（默认移到队头）。

    典型用法：队首是几小时后的延时任务，新任务要插到它前面先跑。
    """
    from exp_framework.queue_control import move
    if getattr(args, "before", None):
        position, anchor = "before", args.before
    elif getattr(args, "after", None):
        position, anchor = "after", args.after
    elif getattr(args, "index", None) is not None:
        position, anchor = "index", None
    elif getattr(args, "tail", False):
        position, anchor = "tail", None
    else:
        position, anchor = "head", None
    rc = 0
    for exp_id in args.exp_ids:
        action = move(exp_id, position=position, anchor=anchor,
                      index=getattr(args, "index", None))
        print(f"{exp_id}: {action}")
        if action.startswith("error") or action.startswith("rejected"):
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
        src_rows = (_with_backend(rows)
                    if getattr(args, "with_backend", False) else rows)
        rows_out = _project_rows(src_rows, getattr(args, "fields", None))
        print(json.dumps(rows_out, ensure_ascii=False, indent=1))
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


def _split_ui_argv(argv: List[str]) -> Optional[Tuple[List[str], List[str]]]:
    """`expf ui [...]` → (ui 之前的全局参数, ui 之后的原样参数)。

    argparse 的 `nargs=REMAINDER` 在“子命令后直接跟选项”时兜不住
    （`expf ui --screenshot x.png` 会被主 parser 当成未知选项）。UI 自己的 parser
    认识这些选项，所以在 `ui` 处切开，两边各自解析。只跳过全局 `-c KEY=VALUE` 的取值。
    """
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "-c":                            # 全局选项：跳过它的取值
            i += 2
            continue
        if tok.startswith("-c") and tok != "-c":    # -cKEY=VALUE
            i += 1
            continue
        if tok.startswith("-"):                     # --version / -h 等，没有取值
            i += 1
            continue
        if tok == "ui":                             # 第一个位置参数就是子命令
            return argv[:i], argv[i + 1:]
        return None                                 # 其他子命令：不走 UI 切分
    return None


def build_parser() -> argparse.ArgumentParser:
    from exp_framework import __version__
    p = argparse.ArgumentParser(prog="expf",
                                description="实验队列 CLI（见 "
                                            "docs/cli.md）")
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {__version__}")
    p.add_argument("-c", dest="overrides", action="append", metavar="KEY=VALUE", default=[],
                   help="只对本次命令生效的偏好覆盖（可重复，优先级最高；键见 `expf config list`）")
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

    dv = sub.add_parser("devices", help="列出 adb devices -l 并按 product 推断平台（只读）")
    dv.add_argument("--json", action="store_true", help="输出结构化 JSON")
    dv.set_defaults(func=cmd_devices)

    ls = sub.add_parser("list", help="队列全表（默认表格，仅活跃项）")
    ls.add_argument("--serial", default=None, help="仅看该设备")
    ls.add_argument("--platform", default=None, help="仅看该 platform")
    ls.add_argument("--all", action="store_true",
                    help="含 cursor 里的终态项（默认仅 queued/running）")
    ls.add_argument("--archived", action="store_true",
                    help="只看已滚动归档到 history 的更早终态项")
    ls.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ls.add_argument("--fields", default=None,
                    help="--json 时只保留这些字段（逗号分隔，支持 a.b）")
    ls.add_argument("--with-backend", action="store_true",
                    help="--json 时附带 config_path 里的 backend 配置")
    ls.set_defaults(func=cmd_list)

    pk = sub.add_parser("peek", help="队首 queued 项（不给 --serial=全部队列）")
    pk.add_argument("--serial", default=None,
                    help="设备 serial；不给则看所有队列的队首")
    pk.add_argument("--platform", default=None, help="限定 platform")
    pk.add_argument("--json", action="store_true", help="输出结构化 JSON")
    pk.add_argument("-n", "--lines", type=int, default=20,
                    help="附带 runner.log 的最后 N 行（默认 20）")
    pk.add_argument("--no-log", action="store_true", help="不打印 runner.log")
    pk.set_defaults(func=cmd_peek)

    lg = sub.add_parser("log", help="查看 run 的 runner.log（默认当前 running/队首）")
    lg.add_argument("exp_id", nargs="?", default=None, help="exp_id 或前缀")
    lg.add_argument("--serial", default=None)
    lg.add_argument("--platform", default=None)
    lg.add_argument("-n", "--lines", type=int, default=40)
    lg.add_argument("-f", "--follow", action="store_true", help="持续跟随")
    lg.add_argument("--json", action="store_true")
    lg.set_defaults(func=cmd_log)

    wf = sub.add_parser("wait-free", help="等待设备空闲（--timeout 秒）")
    wf.add_argument("--serial", required=True,
                    help="设备 serial（等待语义必须精确到单设备）")
    wf.add_argument("--platform", default=None)
    wf.add_argument("--poll-s", type=float, default=5.0)
    wf.add_argument("--timeout", type=float, default=3600.0)
    wf.set_defaults(func=cmd_wait_free)

    wt = sub.add_parser("wait", help="等待指定实验进入终态（可多条，超时返回 1）")
    wt.add_argument("exp_ids", nargs="+", metavar="EXP_ID")
    wt.add_argument("--serial", default=None)
    wt.add_argument("--platform", default=None)
    wt.add_argument("--poll-s", type=float, default=10.0)
    wt.add_argument("--timeout", type=float, default=0.0, help="秒；0=一直等")
    wt.add_argument("--json", action="store_true",
                    help="结束时输出结构化 JSON")
    wt.add_argument("-n", "--lines", type=int, default=5,
                    help="实验未成功时附 runner.log 的最后 N 行（默认 5）")
    wt.add_argument("--no-log", action="store_true", help="不附日志")
    wt.set_defaults(func=cmd_wait)

    ca = sub.add_parser("cancel", help="停止指定实验（queued 撤销 / running 发 SIGTERM）")
    ca.add_argument("exp_ids", nargs="+", metavar="EXP_ID")
    ca.set_defaults(func=cmd_cancel)

    mv = sub.add_parser(
        "move", help="调整 queued 实验的队列位置（默认移到队头，可 before/after/index/tail）")
    mv.add_argument("exp_ids", nargs="+", metavar="EXP_ID")
    mg = mv.add_mutually_exclusive_group()
    mg.add_argument("--head", action="store_true", help="移到队头（默认）")
    mg.add_argument("--tail", action="store_true", help="移到队尾")
    mg.add_argument("--before", metavar="EXP_ID", help="插到指定 exp 之前")
    mg.add_argument("--after", metavar="EXP_ID", help="插到指定 exp 之后")
    mg.add_argument("--index", type=int, metavar="N",
                    help="插到 queued 队列的 0-based 第 N 位")
    mv.set_defaults(func=cmd_move)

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

    rn = sub.add_parser("run", help="入队并前台跟随一个完整实验：设备忙就排队，日志实时转到前台"
                                    "（同时一直保存在 run_dir/runner.log）；Ctrl-C 阶梯见 docs/cli.md")
    rn.add_argument("config")
    rn.add_argument("--serial", default=None, help="缺省取配置 exp_ctx.serial")
    rn.add_argument("--out-base", default=None)
    rn.add_argument("--exp-name", default=None)
    rn.add_argument("--delay", default=None, help="启动延时，覆盖配置顶层 delay（秒或 90s/40m/1.5h）")
    rn.set_defaults(func=lambda a: __import__("exp_framework.modes", fromlist=["x"]).run_run(
        a.config, a.serial, a.out_base, a.exp_name, a.delay))

    va = sub.add_parser("validate", help="离线校验配置并打印它实际会做什么（不连设备、不入队）")
    va.add_argument("config")
    va.set_defaults(func=lambda a: __import__("exp_framework.modes", fromlist=["x"]).run_validate(a.config))

    ed = sub.add_parser("edit", help="改配置里的键（--set / --unset / --append），校验通过才写出；默认只预览；"
                                     "用 -o 另存一份（以一个 base 为基准出新配置）或 -i 原地改")
    __import__("exp_framework.edit", fromlist=["x"]).add_edit_args(ed)
    ed.set_defaults(func=lambda a: __import__("exp_framework.edit", fromlist=["x"]).run_from_args(a))

    mx = sub.add_parser("matrix", help="以基础模板为起点乘上若干轴，批量生成实验配置（逐格校验，整批合格才写出 / 入队）；"
                                        "默认只预览，--out 写文件，--enqueue 整批入队")
    __import__("exp_framework.matrix", fromlist=["x"]).add_matrix_args(mx)
    mx.set_defaults(func=lambda a: __import__("exp_framework.matrix", fromlist=["x"]).run_matrix(a))

    df = sub.add_parser("diff", help="比较两份配置，只列出差异（标量数组只给增减，不展开几百项）；"
                                     "退出码 0 相同 / 1 有差异 / 2 读不了")
    df.add_argument("a")
    df.add_argument("b")
    df.add_argument("--json", action="store_true", help="输出结构化 JSON")
    df.set_defaults(func=lambda a: __import__("exp_framework.edit", fromlist=["x"]).run_diff(a.a, a.b, a.json))

    ex = sub.add_parser("explain", help="查配置键 / 采样器 / 后端 / 平台 / 传输的含义、参数、默认值、注意事项（只读）；"
                                         "不给名字列目录；到字段用 zram.disksize 这种路径")
    ex.add_argument("name", nargs="?", default=None,
                    help="名字，如 sysctl_nodes / vmstat / linux / ssh；同名跨类时加前缀 sampler:vmstat")
    ex.add_argument("--json", action="store_true", help="输出结构化 JSON（给脚本 / AI）")
    ex.set_defaults(func=lambda a: __import__("exp_framework.explain", fromlist=["x"]).run(a.name, a.json))

    ck = sub.add_parser("check", help="设备只读检查：读回 sysctl_nodes/boot_params 当前值并比较，"
                                      "检查采样器前置条件（永不写、不刷机）")
    ck.add_argument("config")
    ck.add_argument("--serial", default=None, help="缺省取配置 exp_ctx.serial")
    ck.set_defaults(func=lambda a: __import__("exp_framework.modes", fromlist=["x"]).run_check(
        a.config, a.serial))

    ap = sub.add_parser("apply", help="写 vendor_hooks / zram / sysctl 节点并回读，然后什么都不跑；不入队；"
                                      "设备上有 running 实验就拒绝")
    ap.add_argument("config")
    ap.add_argument("--serial", default=None, help="缺省取配置 exp_ctx.serial")
    ap.add_argument("--boot-params", "--bootarg", dest="boot_params", action="store_true",
                    help="同时执行配置里的 boot_params 处理逻辑（由平台决定；pixel 会刷机重启）")
    ap.set_defaults(func=lambda a: __import__("exp_framework.modes", fromlist=["x"]).run_apply(
        a.config, a.serial, a.boot_params))

    sm = sub.add_parser("sample", help="只启动采样器：走队列 + idle 后端，前台跟随，Ctrl-C 停止并落盘")
    sm.add_argument("config")
    sm.add_argument("--serial", default=None, help="缺省取配置 exp_ctx.serial")
    sm.add_argument("--duration", type=float, default=None, help="采样秒数；不给则直到 Ctrl-C")
    sm.set_defaults(func=lambda a: __import__("exp_framework.modes", fromlist=["x"]).run_sample(
        a.config, a.serial, a.duration))

    smp = sub.add_parser("sampling", help="查看 / 切换配置的采样模式：full（全部）/ light（轻量：vmstat + 声明 light 的采样器）/ "
                                          "off（不采样）；on = full。离线改配置，不连设备、不入队")
    smp.add_argument("config")
    smp.add_argument("mode", nargs="?", default=None, choices=("full", "light", "off", "on"),
                     help="不给则只显示当前模式；给了就原地改写 sample_config.mode（校验通过才写出）")
    smp.add_argument("--dry-run", action="store_true", help="只显示会改什么，不写文件")
    smp.set_defaults(func=lambda a: __import__("exp_framework.modes", fromlist=["x"]).run_sampling(
        a.config, a.mode, a.dry_run))

    mc = sub.add_parser("manifest", help="插件检查：采样器/后端清单型包 + 平台/后端/采样器的 Python 插件文件")
    msub = mc.add_subparsers(dest="mcmd", required=True)
    mcc = msub.add_parser("check", help="校验插件；路径可以是包目录、含包的目录、或 .py 文件；不给路径则检查全部标准目录")
    mcc.add_argument("paths", nargs="*")
    mcc.add_argument("--kind", choices=("sampler", "backend", "platform", "transport"), default=None)
    mcc.set_defaults(func=lambda a: __import__("exp_framework.modes", fromlist=["x"]).run_manifest_check(
        a.paths, a.kind))

    cf = sub.add_parser("config", help="共享偏好（~/.config/expf/preferences.json，expf CLI 与 UI 共用）")
    csub = cf.add_subparsers(dest="ccmd", required=True)
    _modes = lambda: __import__("exp_framework.modes", fromlist=["x"])        # noqa: E731
    cl = csub.add_parser("list", help="列出全部偏好与实际生效的编辑器命令")
    cl.add_argument("--show-origin", action="store_true", help="每个值标出来自哪一层（默认/用户文件/环境变量/命令行）")
    cl.add_argument("--json", action="store_true")
    cl.set_defaults(func=lambda a: _modes().run_config_list(a.show_origin, a.json))
    cg = csub.add_parser("get", help="取一个偏好的值（脚本友好：只打印值）")
    cg.add_argument("key")
    cg.add_argument("--show-origin", action="store_true")
    cg.set_defaults(func=lambda a: _modes().run_config_get(a.key, a.show_origin))
    cs = csub.add_parser("set", help="写入用户文件（先按 schema 校验）")
    cs.add_argument("key")
    cs.add_argument("value")
    cs.set_defaults(func=lambda a: _modes().run_config_set(a.key, a.value))
    cu = csub.add_parser("unset", help="从用户文件删除一个偏好（回到更低一层的值）")
    cu.add_argument("key")
    cu.set_defaults(func=lambda a: _modes().run_config_unset(a.key))
    ct = csub.add_parser("test-open", help="测试打开：用与 expf UI 相同的方式打开一个文件（可带 :行号）或目录")
    ct.add_argument("target", nargs="?", default=None, help="缺省：自动建一个测试文件")
    ct.add_argument("--dir", dest="directory", action="store_true", help="测试打开目录")
    ct.add_argument("--dry-run", action="store_true", help="只显示将运行的命令，不启动")
    ct.set_defaults(func=lambda a: _modes().run_config_test_open(a.target, a.directory, a.dry_run))

    cg = sub.add_parser("configs", help="用户配置集群（默认 $XDG_CONFIG_HOME/expf/configs）："
                                        "path 打印目录，list 列出配置")
    cgs = cg.add_subparsers(dest="cfgcmd", required=True)
    cgp = cgs.add_parser("path", help="打印默认配置目录（不创建）")
    cgp.set_defaults(func=cmd_configs_path)
    cgl = cgs.add_parser("list", help="列出 $EXPF_CONFIG_DIRS 与默认目录里的配置；重名标出被遮蔽的")
    cgl.add_argument("--show-origin", action="store_true",
                     help="每项标出完整路径（默认也打完整路径；保留此开关给脚本习惯）")
    cgl.add_argument("--json", action="store_true")
    cgl.set_defaults(func=cmd_configs_list)

    ui = sub.add_parser("ui", help="本地 Qt GUI（需 pip install \"exp-framework[gui]\"）")
    ui.add_argument("ui_args", nargs=argparse.REMAINDER,
                    help="原样透传给 GUI（如 --screenshot x.png）")
    ui.set_defaults(func=cmd_ui)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    p = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    split = _split_ui_argv(raw)
    if split is None:
        args = p.parse_args(raw)
    else:                                   # ui 之后全部归 GUI 自己的 parser
        head, ui_args = split
        args = p.parse_args(head + ["ui"])
        args.ui_args = ui_args
    from exp_framework.utils import preferences
    try:
        preferences.set_cli_overrides(args.overrides)           # 命令行层：只对本次进程生效
    except preferences.PreferencesError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except BrokenPipeError:
        # 下游（head/less）提前关闭管道：安静退出，不打 traceback
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
