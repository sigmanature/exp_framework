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


def _read_cursor() -> Dict[str, Any]:
    if not CURSOR_FILE.exists():
        return {"version": CURSOR_VERSION, "entries": {}}
    try:
        d = json.loads(CURSOR_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        # 不能当成“空队列”继续：下一次任何写入都会把整个队列历史覆盖成空（静默丢数据）。
        # 写入是原子替换，正常运行不会读到半写文件，走到这里说明文件真的坏了/不可读。
        raise CursorFormatError(
            f"{CURSOR_FILE}: 无法读取或不是合法 JSON（{exc}）。队列状态不可信，已拒绝继续；"
            f"请检查/修复该文件（必要时先备份再删除）") from exc
    return _normalize(d)


class CursorFormatError(RuntimeError):
    """cursor 文件是旧形态（v1 顶层字段 / queue[] / 旧字段名 domain）。不做静默转换。"""


def _normalize(d: Dict[str, Any]) -> Dict[str, Any]:
    """校验 cursor 形状。**不兼容旧形态**：遇到 v1 / domain 直接报错并说明怎么处理，
    而不是静默转换（转换会掩盖“还有旧进程在写旧格式”这类需要人知道的问题）。"""
    if d.get("version") != CURSOR_VERSION:
        raise CursorFormatError(
            f"{CURSOR_FILE}: version={d.get('version')!r}，只支持 {CURSOR_VERSION}。"
            f"这是旧格式文件：确认没有任何实验在跑后，备份并删除它（队列历史会丢）再重试")
    legacy = ("exp_id", "state", "pid", "heartbeat_ts", "claimed_at", "finished_at",
              "exit_reason", "outcome", "session_id", "agent_tool", "tmux_session", "run_dir")
    for key, e in (d.get("entries") or {}).items():
        if not isinstance(e, dict):
            raise CursorFormatError(f"{CURSOR_FILE}: entries[{key!r}] 不是对象")
        old = sorted([f for f in legacy if f in e] + [f for f in ("domain",) if f in e])
        if old or not isinstance(e.get("runs"), list):
            raise CursorFormatError(
                f"{CURSOR_FILE}: entries[{key!r}] 是旧形态（旧字段 {old or '无 runs[]'}）。"
                f"有旧进程仍在写旧格式，或文件来自旧版本。确认设备上没有 running 的实验，"
                f"停掉旧进程后备份并修复/删除该条目")
        if "queue" in e:
            raise CursorFormatError(
                f"{CURSOR_FILE}: entries[{key!r}] 含旧字段 queue[]（v1 形态）。删除该键后重试")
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


def read_history() -> Dict[str, Any]:
    """读归档历史（run_cursor_history.json）。不存在 = 还没归档过 = 空；损坏/不可读抛 CursorFormatError。

    此前写历史时 `except … hist = {"archived": []}` 会把损坏的历史静默覆盖成只剩本次归档的条目。"""
    if not HISTORY_FILE.exists():
        return {"archived": []}
    try:
        hist = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CursorFormatError(
            f"{HISTORY_FILE}: 无法读取或不是合法 JSON（{exc}）。归档已拒绝继续以免覆盖历史；"
            f"请检查/修复该文件（必要时先备份再删除）") from exc
    if not isinstance(hist, dict) or not isinstance(hist.get("archived", []), list):
        raise CursorFormatError(f"{HISTORY_FILE}: 形状不对，应为 {{\"archived\": [...]}}")
    return hist


def _write_history(items: List[Dict[str, Any]]) -> None:
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    hist = read_history()      # 损坏/不可读会抛 CursorFormatError，而不是静默覆盖整个历史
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
def exp_lock_move(platform: str, device: str, exp_id: str, *,
                  position: str = "head", anchor: Optional[str] = None,
                  index: Optional[int] = None) -> str:
    """把一个 queued 项移动到队列的任意位置（原子读改写）。

    position:
      head   移到所有 queued 项最前（默认）
      tail   移到所有 queued 项最后
      before 插到 anchor 指定的 exp_id 之前
      after  插到 anchor 指定的 exp_id 之后
      index  插到 queued 序列的 0-based 第 index 位

    只允许移动 queued 项：running 项不能调位置，终态项不能复活。
    移动后按新顺序重排这些 queued 项的 submitted_at（只影响展示的排队时间，
    调度用的是 runs[] 顺序），保证 `expf list` 的顺序与实际执行顺序一致。
    """
    key = f"{platform}:{device}"
    d = _read_cursor()
    entry = d["entries"].get(key)
    if not entry:
        return "warn:no-entry"
    runs: List[Dict[str, Any]] = entry.get("runs", [])
    item = _find_item(d, key, exp_id)
    if not item:
        return "warn:no-entry"
    if item.get("state") != "queued":
        return f"rejected:state({item.get('state')})"

    queued = [r for r in runs if r.get("state") == "queued"]
    others = [r for r in queued if r is not item]

    if position in ("head", "tail") and anchor is not None:
        return "rejected:position-anchor-mismatch"
    if position == "head":
        tgt = 0
    elif position == "tail":
        tgt = len(others)
    elif position in ("before", "after"):
        if not anchor:
            return "rejected:missing-anchor"
        if anchor == exp_id:
            return "rejected:anchor-is-self"
        aidx = next((i for i, r in enumerate(others)
                     if r.get("exp_id") == anchor), None)
        if aidx is None:
            return "rejected:anchor-not-queued"
        tgt = aidx if position == "before" else aidx + 1
    elif position == "index":
        if index is None:
            return "rejected:missing-index"
        if index < 0 or index > len(others):
            return f"rejected:index-out-of-range(0..{len(others)})"
        tgt = index
    else:
        return f"rejected:position({position})"

    # 先摘出来，再按“目标位置前面的那个 queued 项”决定插到 runs[] 哪里
    runs.remove(item)
    queued_others = [r for r in runs if r.get("state") == "queued"]
    if tgt >= len(queued_others):
        if queued_others:
            at = runs.index(queued_others[-1]) + 1
        else:
            # 没有别的 queued 项：放在 running 之后、终态之前
            at = len(runs)
            for i, r in enumerate(runs):
                if r.get("state") == "running":
                    at = i + 1
    else:
        at = runs.index(queued_others[tgt])
    runs.insert(at, item)

    # 重排 queued 项的 submitted_at，保持展示顺序 == 队列顺序
    q_in_order = [r for r in runs if r.get("state") == "queued"]
    stamps = sorted(r.get("submitted_at") or "" for r in q_in_order)
    base = min((s for s in stamps if s), default=_now())
    try:
        base_epoch = datetime.fromisoformat(
            str(base).replace("Z", "+00:00")).timestamp()
    except ValueError:
        base_epoch = time.time()
    for i, r in enumerate(q_in_order):
        r["submitted_at"] = datetime.fromtimestamp(
            base_epoch + i, tz=timezone.utc).isoformat(timespec="seconds")

    _write_cursor(d)
    return f"ok:moved-to-{position}(index={tgt})"


@_with_lock
def exp_lock_requeue(platform: str, device: str, exp_id: str,
                     max_retries: int = 3) -> str:
    """卡死重试：running -> queued 并放到队头，retry_count+1。

    超过 max_retries 时拒绝（rejected:retry-limit(n)），调用方按正常失败处理。
    """
    key = f"{platform}:{device}"
    d = _read_cursor()
    entry = d["entries"].get(key)
    if not entry:
        return "warn:no-entry"
    item = _find_item(d, key, exp_id)
    if not item:
        return "warn:no-entry"
    if item.get("state") != "running":
        return f"rejected:state({item.get('state')})"
    n = int(item.get("retry_count") or 0) + 1
    if n > max_retries:
        item["retry_count"] = n - 1
        return f"rejected:retry-limit({n - 1}/{max_retries})"
    item["retry_count"] = n
    item["state"] = "queued"
    item["pid"] = None
    item["claimed_at"] = None
    item["heartbeat_ts"] = None
    item["progress_ts"] = None
    item["progress_detail"] = ""
    item["launch_pid"] = None
    item["launch_ts"] = None
    item["finished_at"] = None
    item["outcome"] = None
    runs = entry.get("runs", [])
    runs.remove(item)
    idx = next((i for i, r in enumerate(runs) if r.get("state") == "queued"),
               len(runs))
    runs.insert(idx, item)
    _write_cursor(d)
    return f"ok:requeued(retry={n}/{max_retries})"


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
    rows.sort(key=lambda r: (r.get("platform") or "",
                             r.get("device") or "",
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