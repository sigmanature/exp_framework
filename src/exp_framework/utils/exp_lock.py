"""实验 platform×设备串行队列（v2：单一权威数据结构，无历史兼容垫片）。

设计（用户确认的最终形态）：
- 键 = (platform, device)；同键互斥（≤1 running）、异键并行。
- 单数据结构 run_cursor.json：每个 (platform, device) 下是一个 run 项列表
  （runs[]，按 submitted_at 升序 = 入队序），每项自带状态机：
     queued → running → done|failed|stopped|cleanup_failed
  - queued 为“运行意图”（config_path/out_base/run_dir 自足），调度器
    spawn runner，runner 启动后 claim_by_exp_id（仅队首，严格 FIFO）。
  - 运行期：pid / heartbeat_ts（存活）/ progress_ts+progress_detail（进展）
    launch_pid/launch_ts（调度器防重复 spawn，claim 时清除）。
  - 终态：finished_at / outcome（结构化病历）。exit_reason 不再单列，
    原因一律进 outcome.reason_code/reason_detail。
- 本模块纯状态：不 spawn 进程、不读业务产物。大配置块外挂
  run_specs/<exp_id>.json，cursor 只存 config_path（心跳重写不拖大文件）。
- 终态项不删：archive 滚动到 run_cursor_history.json（每设备保留 keep 个）。
- 原子性：读-判-写由 flock(LOCK_EX) 串行化；写 = 临时文件 + os.replace。
  任何进程不得绕过 exp_lock_* 直接改写 run_cursor.json。
- 只读查询契约（外部消费者协议）：exp_lock_get / exp_lock_peek /
  exp_lock_list / exp_lock_poll_until_free / exp_lock_status 是外部消费者
  （GUI、CLI、agent 脚本）检查状态的唯一只读通道，语义被显式承诺：
    * 纯读、无副作用：不写任何文件、不持写锁、不修改状态；
    * 形状稳定：返回的 entry / run item 字段只增不删不改名；内部字段
      一律 `_` 前缀，外部不得依赖；
    * 状态值稳定：state ∈ queued|running|done|failed|stopped|cleanup_failed；
      outcome 结构见 docs/queue/protocol.md；迁移见 docs/queue/state-machine.md。
  已用 @readonly_contract 标注（代码可检测：fn.__readonly_contract__）。
- 环境变量 EXP_CURSOR_FILE / EXP_SPEC_ROOT / EXP_HISTORY_FILE 可重定向
  文件位置（单测/迁移干跑用；默认 ~/.worklog 系）。
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_DEF_CURSOR = Path.home() / ".worklog" / "run_cursor.json"
CURSOR_FILE = Path(os.environ.get("EXP_CURSOR_FILE", str(_DEF_CURSOR)))
LOCK_FILE = Path(str(CURSOR_FILE) + ".lock")
SPEC_ROOT = Path(os.environ.get("EXP_SPEC_ROOT",
                                str(Path.home() / ".worklog" / "run_specs")))
HISTORY_FILE = Path(os.environ.get("EXP_HISTORY_FILE",
                                   str(Path.home() / ".worklog"
                                       / "run_cursor_history.json")))
CURSOR_VERSION = 2

STATES = ("queued", "running", "done", "failed", "stopped", "cleanup_failed")
REASON_CODES = ("ok", "user_stop", "launch_gate", "progress_timeout",
                "device_lost", "crash", "signal", "cleanup_failed",
                "sched_failed")

_local = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def busy_message(platform: str, device: str, exp_id: str) -> str:
    """设备被占用时可复用的提示文案（文案含可执行命令）。"""
    return (
        f"设备 ({platform},{device}) 已被占用，实验 {exp_id} 不能启动。\n"
        f"等待设备空闲的命令（轮询，空闲即返回 True）：\n"
        f"  python3 -c \"import sys; sys.path.insert(0, 'src'); "
        f"from exp_framework.utils.exp_lock import exp_lock_poll_until_free; "
        f"print(exp_lock_poll_until_free('{platform}', '{device}', "
        f"poll_s=10, max_wait_s=3600))\"\n"
        f"查询占用者：\n"
        f"  python3 -c \"import sys; sys.path.insert(0, 'src'); "
        f"from exp_framework.utils.exp_lock import exp_lock_status; "
        f"print(exp_lock_status('{platform}', '{device}'))\"\n"
        f"设备空闲后再重跑本命令。")


def _read_cursor() -> Dict[str, Any]:
    if not CURSOR_FILE.exists():
        return {"version": CURSOR_VERSION, "entries": {}}
    try:
        d = json.loads(CURSOR_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": CURSOR_VERSION, "entries": {}}
    return _normalize(d)


def _normalize(d: Dict[str, Any]) -> Dict[str, Any]:
    """读取时处理两种旧形态，输出恒为 v2（runs[]）。

    不信任 version 标记：在途旧 runner 进程会在 v2 文件上继续写 v1 顶层
    字段（state/exp_id/pid/heartbeat_ts/...，无 runs[]）。因此每次读取：
    1) entry 无 runs[]（纯 v1 文件）→ 包成 runs[0]（queue[] 转 queued 项）；
    2) entry 有 runs[] 但顶层还有 v1 字段（旧进程混写）→ 把顶层状态合并进
       对应的 runs 项（顶层是旧进程的“当前真相”）。
    3) entry 带旧字段名 "domain"（改名前写入）→ 迁移为 "platform"
       （domain/platform 曾是两个语义重复的字段，合并为 platform 一个）。
    旧进程全部停用后，本函数退化为恒等返回，可删。
    """
    if d.get("version") != CURSOR_VERSION:
        d["version"] = CURSOR_VERSION
    for key, e in (d.get("entries") or {}).items():
        if "domain" in e:
            e.setdefault("platform", e.pop("domain"))
        has_runs = isinstance(e.get("runs"), list)
        has_legacy = e.get("exp_id") is not None or e.get("state") is not None
        if not has_runs:
            if not has_legacy:
                continue
            # 纯 v1 单条目 → runs[0]
            now = _now()
            item = {
                "exp_id": e.get("exp_id", ""),
                "state": e.get("state", "queued"),
                "out_base": e.get("out_base", ""),
                "run_dir": e.get("run_dir", ""),
                "config_path": None,
                "session_id": e.get("session_id", ""),
                "agent_tool": e.get("agent_tool", ""),
                "tmux_session": e.get("tmux_session", ""),
                "pid": e.get("pid"),
                "claimed_at": e.get("claimed_at"),
                "heartbeat_ts": e.get("heartbeat_ts"),
                "progress_ts": None,
                "progress_detail": "",
                "launch_pid": None,
                "launch_ts": None,
                "submitted_at": e.get("submitted_at")
                or e.get("enqueued_at") or e.get("claimed_at") or now,
                "finished_at": e.get("finished_at"),
                "outcome": e.get("outcome"),
            }
            runs = [item]
            for q in (e.get("queue") or []):
                if not q.get("exp_id"):
                    continue
                runs.append({
                    "exp_id": q.get("exp_id", ""), "state": "queued",
                    "out_base": q.get("out_base", ""),
                    "run_dir": q.get("run_dir", ""), "config_path": None,
                    "session_id": q.get("session_id", ""),
                    "agent_tool": q.get("agent_tool", ""),
                    "tmux_session": q.get("tmux_session", ""), "pid": None,
                    "claimed_at": None, "heartbeat_ts": None,
                    "progress_ts": None, "progress_detail": "",
                    "launch_pid": None, "launch_ts": None,
                    "submitted_at": q.get("enqueued_at") or now,
                    "finished_at": None, "outcome": None,
                })
            e["runs"] = runs
            e.pop("queue", None)
            continue
        # has_runs：顶层带 v1 残留 → 合并进对应 runs 项（旧进程的顶层即真相）
        if has_legacy:
            for r in e["runs"]:
                if r.get("exp_id") == e.get("exp_id"):
                    for f in ("state", "pid", "heartbeat_ts", "claimed_at",
                              "finished_at", "exit_reason", "outcome"):
                        if e.get(f) is not None:
                            r[f] = e[f]
                    break
            # 合并后清顶层 v1 残留，防止下次重复合并（不删 platform/device）
            for f in ("exp_id", "state", "pid", "heartbeat_ts",
                      "claimed_at", "finished_at", "exit_reason", "outcome",
                      "session_id", "agent_tool", "tmux_session", "run_dir"):
                e.pop(f, None)
    return d


def migrate_v1_to_v2() -> Dict[str, Any]:
    """把磁盘旧结构落成 v2 文件（读取时归一化 + 重写）。返回结构供核对。"""
    d = _read_cursor()
    _write_cursor(d)
    return d


def _write_cursor(d: Dict[str, Any]) -> None:
    """原子替换：写临时文件 + os.replace（读者永不看到半写 JSON）。"""
    CURSOR_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(CURSOR_FILE.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CURSOR_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_history(items: List[Dict[str, Any]]) -> None:
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not HISTORY_FILE.exists():
        HISTORY_FILE.write_text(json.dumps({"archived": []},
                                           ensure_ascii=False, indent=1)
                                + "\n", encoding="utf-8")
    try:
        hist = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        hist = {"archived": []}
    hist.setdefault("archived", []).extend(items)
    fd, tmp = tempfile.mkstemp(dir=str(HISTORY_FILE.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=1)
        os.replace(tmp, HISTORY_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _with_lock(fn):
    """flock 临界区包装：所有写操作 API 统一走它。"""
    def wrapper(*args, **kwargs):
        with _local:  # 同进程多线程互斥
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                return fn(*args, **kwargs)
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
    return wrapper


def readonly_contract(fn):
    """只读契约标注：标记"纯读、无副作用、形状稳定"的查询函数。
    不改变行为，仅提供代码可检测标记 fn.__readonly_contract__ = True。"""
    fn.__readonly_contract__ = True
    return fn


def _new_item(exp_id: str, spec: Dict[str, Any], now: str) -> Dict[str, Any]:
    return {
        "exp_id": exp_id,
        "state": "queued",
        "out_base": str(spec.get("out_base", "")),
        "run_dir": str(spec.get("run_dir", "")),
        "config_path": str(spec.get("config_path", "")),
        "session_id": str(spec.get("session_id", "")),
        "agent_tool": str(spec.get("agent_tool", "")),
        "tmux_session": str(spec.get("tmux_session", "")),
        "pid": None,
        "claimed_at": None,
        "heartbeat_ts": None,
        "progress_ts": None,
        "progress_detail": "",
        "launch_pid": None,
        "launch_ts": None,
        "submitted_at": str(spec.get("submitted_at", now)),
        "not_before": spec.get("not_before") or None,
        "finished_at": None,
        "outcome": None,
    }


def is_delayed(item: Optional[Dict[str, Any]],
               now: Optional[float] = None) -> bool:
    """queued 项是否仍在延时期内（not_before 在未来）。

    延时项照常占据自己的队列位置（严格 FIFO 不变）：它在队首时，调度器
    不拉起它，也不越过它拉起后面的项。docs/queue/state-machine.md。"""
    if not item or item.get("state") != "queued":
        return False
    nb = item.get("not_before")
    if not nb:
        return False
    try:
        t = datetime.fromisoformat(str(nb).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return t > (time.time() if now is None else now)


def _find_item(d: Dict[str, Any], key: str,
               exp_id: str) -> Optional[Dict[str, Any]]:
    for item in d["entries"].get(key, {}).get("runs", []):
        if item.get("exp_id") == exp_id:
            return item
    return None


def _head_queued(entry: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not entry:
        return None
    for item in entry.get("runs", []):
        if item.get("state") == "queued":
            return item
    return None


def _entry(d: Dict[str, Any], key: str, platform: str,
           device: str) -> Dict[str, Any]:
    return d["entries"].setdefault(
        key, {"platform": platform, "device": device, "runs": []})


# ---------------- 入队 / claim / 运行期 / 终态 ----------------

@_with_lock
def exp_lock_enqueue(platform: str, device: str, spec: Dict[str, Any]) -> str:
    """入队：落一个 queued 项。spec 至少含 exp_id/out_base/run_dir/
    config_path；session_id/agent_tool/tmux_session 可选。config_path 应
    指向已写好的 run_specs 文件。返回 'queued:N'。"""
    exp_id = str(spec.get("exp_id") or "")
    if not exp_id:
        return "rejected:missing-exp-id"
    key = f"{platform}:{device}"
    d = _read_cursor()
    if _find_item(d, key, exp_id) is not None:
        return "rejected:duplicate-exp-id"
    entry = _entry(d, key, platform, device)
    entry["runs"].append(_new_item(exp_id, spec, _now()))
    _write_cursor(d)
    pos = len([r for r in entry["runs"] if r.get("state") == "queued"])
    return f"queued:{pos}"


@_with_lock
def exp_lock_claim_head_stamped(platform: str, device: str,
                                stamp: int = 0) -> Tuple[str, Optional[Dict]]:
    """runner 启动时按印记认领队首：仅"队首 queued 且 launch_pid==stamp"
    的项可转 running。返回值 (status, item|None)——成功时 item 为完整项
    （runner 从项里取 exp_id/config_path/out_base/run_dir）。

    印记 = 调度器 spawn 出的子进程 pid：把"调度器选中哪个项"和"runner 认领
    哪个项"绑死，同时不暴露/依赖 exp_id（FIFO 由"仅队首可认领"检查保证，
    认领身份由印记保证）。项被撤/错位时认领失败，runner 快速退出。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    head = _head_queued(d["entries"].get(key))
    if head is None:
        return "rejected:no-queued", None
    if head.get("state") != "queued":
        return "rejected:state", None
    if head.get("launch_pid") != int(stamp):
        return ("rejected:stamp-mismatch", None)
    now = _now()
    pid = os.getpid()
    head.update({
        "state": "running",
        "pid": pid,
        "claimed_at": now,
        "heartbeat_ts": now,
        "launch_pid": None,
        "launch_ts": None,
    })
    _write_cursor(d)
    return "running", dict(head)


@_with_lock
def exp_lock_release(platform: str, device: str, exp_id: str, state: str,
                     outcome: Optional[Dict[str, Any]] = None) -> str:
    """终态放行（state ∈ done|failed|stopped|cleanup_failed）。
    防误释放：条目 exp_id 必须与调用者一致。outcome 为结构化病历。"""
    if state not in STATES:
        return f"rejected:state({state})"
    key = f"{platform}:{device}"
    d = _read_cursor()
    item = _find_item(d, key, exp_id)
    if not item:
        return "warn:no-entry"
    if item.get("state") not in ("running", "queued"):
        return f"rejected:state({item.get('state')})"
    item["state"] = state
    item["finished_at"] = _now()
    if outcome is not None:
        item["outcome"] = outcome
    item["pid"] = None
    _write_cursor(d)
    return f"ok:{state}"


@_with_lock
def exp_lock_mark_cleanup_failed(platform: str, device: str, exp_id: str,
                                 reason: str) -> str:
    """清理失败：state → cleanup_failed（队列保留该占用，需人工放行）。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    item = _find_item(d, key, exp_id)
    if not item:
        return "warn:no-entry"
    item["state"] = "cleanup_failed"
    item["finished_at"] = _now()
    if item.get("outcome") is None:
        item["outcome"] = {"reason_code": "cleanup_failed",
                           "reason_detail": str(reason)}
    _write_cursor(d)
    return "ok:cleanup_failed"


@_with_lock
def exp_lock_clean(platform: str, device: str, exp_id: str,
                   reason: str) -> str:
    """人工确认清理干净后的放行（→ failed + manual_clean 标记）。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    item = _find_item(d, key, exp_id)
    if not item:
        return "warn:no-entry"
    item["state"] = "failed"
    item["finished_at"] = _now()
    item["outcome"] = {"reason_code": "cleanup_failed",
                       "reason_detail": f"manual_clean: {reason}"}
    _write_cursor(d)
    return "ok:released"


@_with_lock
def exp_lock_heartbeat(platform: str, device: str, exp_id: str) -> str:
    """存活续期（RunMonitor 调用）。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    item = _find_item(d, key, exp_id)
    if item and item.get("state") == "running":
        item["heartbeat_ts"] = _now()
        _write_cursor(d)
        return "ok"
    return "released"


@_with_lock
def exp_lock_progress(platform: str, device: str, exp_id: str,
                      detail: str = "") -> str:
    """进展续期（RunMonitor 在 backend.progress() 推进时调用）。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    item = _find_item(d, key, exp_id)
    if item and item.get("state") == "running":
        item["progress_ts"] = _now()
        item["progress_detail"] = str(detail)
        _write_cursor(d)
        return "ok"
    return "released"


@_with_lock
def exp_lock_stamp_head(platform: str, device: str, stamp: int) -> str:
    """调度器 spawn 前给队首 queued 项盖印记（launch_pid=stamp）。
    印记即将要 spawn 的 runner 子进程 pid——runner 认领时只认自己的印。
    仅队首可盖（FIFO 位置语义）；runner claim 转 running 时清除。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    head = _head_queued(d["entries"].get(key))
    if head is None:
        return "rejected:no-queued"
    if head.get("state") != "queued":
        return "rejected:not-queued"
    head["launch_pid"] = int(stamp)
    head["launch_ts"] = _now()
    _write_cursor(d)
    return "ok"


@_with_lock
def exp_lock_cancel(platform: str, device: str, exp_id: str) -> str:
    """取消 queued 项（用户主动撤队）。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    item = _find_item(d, key, exp_id)
    if not item:
        return "warn:no-entry"
    if item.get("state") == "running":
        return "rejected:running-cancel-via-stop"
    if item.get("state") != "queued":
        return "rejected:state"
    item["state"] = "stopped"
    item["finished_at"] = _now()
    item["outcome"] = {"reason_code": "user_stop",
                       "reason_detail": "cancelled"}
    _write_cursor(d)
    return "ok:cancelled"


@_with_lock
def exp_lock_start_now(platform: str, device: str, exp_id: str) -> str:
    """取消 queued 项的延时（not_before 清空），让它按队列位置立即可被调度。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    item = _find_item(d, key, exp_id)
    if not item:
        return "warn:no-entry"
    if item.get("state") != "queued":
        return f"rejected:state({item.get('state')})"
    if not item.get("not_before"):
        return "ok:not-delayed"
    item["not_before"] = None
    _write_cursor(d)
    return "ok:started"


@_with_lock
def exp_lock_archive(platform: str, device: str, keep: int = 20) -> str:
    """滚动归档：该设备第 keep 个之后的终态项移入 history。"""
    key = f"{platform}:{device}"
    d = _read_cursor()
    entry = d["entries"].get(key)
    if not entry:
        return "ok:empty"
    terminal = [r for r in entry.get("runs", [])
                if r.get("state") in ("done", "failed", "stopped",
                                      "cleanup_failed")]
    moved: List[Dict[str, Any]] = []
    if len(terminal) > keep:
        for r in sorted(terminal, key=lambda x: x.get("submitted_at", ""))[:-keep]:
            moved.append({"key": key, **r})
            entry["runs"].remove(r)
    if moved:
        _write_history(moved)
        _write_cursor(d)
    return f"ok:moved={len(moved)}"


# ---------------- 只读查询（对外契约，@readonly_contract） ----------------

@readonly_contract
def exp_lock_get(platform: str, device: str) -> Optional[Dict]:
    d = _read_cursor()
    return d["entries"].get(f"{platform}:{device}")


@readonly_contract
def exp_lock_peek(platform: str, device: str) -> Optional[Dict]:
    return _head_queued(exp_lock_get(platform, device))


@readonly_contract
def exp_lock_list() -> Dict[str, Any]:
    return _read_cursor()


@readonly_contract
def exp_lock_iter_runs(platform: Optional[str] = None,
                       device: Optional[str] = None,
                       states: Optional[Tuple[str, ...]] = None
                       ) -> List[Dict[str, Any]]:
    """展开成扁平行：每行 = 一个 run 项 + 其所属 (platform, device)。

    供 CLI/GUI 的"全局视图"消费（不带 platform/device 时遍历全部队列，
    这是专业 CLI 工具的标准默认行为——先给全局概览，再靠筛选收窄，
    而不是反过来强制用户先精确定位才能看任何东西）。
    - platform/device 传 None：不筛选该维度。
    - states 传 None：不筛选状态（含终态）；调用方要"仅活跃"自己传
      states=("queued","running")。
    返回按 (platform:device, submitted_at) 排序的行，每行额外带
    "platform"/"device" 顶层键（从 entry 补齐，run 项本身不含）。
    """
    d = _read_cursor()
    rows: List[Dict[str, Any]] = []
    for key, entry in (d.get("entries") or {}).items():
        e_platform = entry.get("platform", key.split(":", 1)[0])
        e_device = entry.get("device", key.split(":", 1)[1]
                             if ":" in key else "")
        if platform is not None and e_platform != platform:
            continue
        if device is not None and e_device != device:
            continue
        for r in entry.get("runs", []):
            if states is not None and r.get("state") not in states:
                continue
            row = dict(r)
            row["platform"] = e_platform
            row["device"] = e_device
            rows.append(row)
    rows.sort(key=lambda r: (r["platform"], r["device"],
                             r.get("submitted_at") or ""))
    return rows


@readonly_contract
def exp_lock_poll_until_free(platform: str, device: str,
                             poll_s: float = 10.0,
                             max_wait_s: float = 43200) -> bool:
    """host 端轮询（纯本地文件读，设备零负载）：空闲 True，超时 False。"""
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        e = exp_lock_get(platform, device)
        if e is None or not any(r.get("state") == "running"
                                for r in e.get("runs", [])):
            return True
        time.sleep(poll_s)
    return False


@readonly_contract
def exp_lock_status(platform: str, device: str) -> str:
    """人类可读状态行（看板/排查用）。"""
    e = exp_lock_get(platform, device)
    if not e:
        return f"({platform},{device}) 空闲"
    runs = e.get("runs", [])
    running = next((r for r in runs if r.get("state") == "running"), None)
    queued = [r for r in runs if r.get("state") == "queued"]
    if running:
        return (f"({platform},{device}) running exp={running.get('exp_id')} "
                f"session={running.get('session_id') or 'manual'} "
                f"heartbeat={running.get('heartbeat_ts')} "
                f"queued={len(queued)}")
    if queued:
        return (f"({platform},{device}) queued={len(queued)} "
                f"head={queued[0].get('exp_id')}")
    return f"({platform},{device}) idle(terminal={len(runs)})"


@readonly_contract
def exp_lock_status_all(platform: Optional[str] = None) -> List[str]:
    """全局状态行列表（不带 platform：遍历所有队列；带 platform：仅该
    platform 下所有 device）。每行文案与 exp_lock_status 一致，供 CLI
    "不给设备就看全局" 的默认视图使用。只统计非空队列（无 running/queued/
    终态项的设备不出现——避免历史上从未跑过的组合刷屏）。"""
    d = _read_cursor()
    lines: List[str] = []
    for key, entry in sorted((d.get("entries") or {}).items()):
        e_platform = entry.get("platform", key.split(":", 1)[0])
        e_device = entry.get("device", key.split(":", 1)[1]
                             if ":" in key else "")
        if platform is not None and e_platform != platform:
            continue
        if not entry.get("runs"):
            continue
        lines.append(exp_lock_status(e_platform, e_device))
    return lines