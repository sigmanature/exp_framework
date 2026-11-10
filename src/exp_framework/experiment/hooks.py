"""实验生命周期 hook：坐标 `<scope>.<action>.<phase>`，订阅支持通配。

设计参照 opencode 的插件钩子（`tool.execute.before` 这类）：名字由
"对象 + 动作 + 阶段"组合而成，新增生命周期点不需要发明新词。

约定：

  - 事件名：queue.enqueue.after / run.execute.before / round.execute.after /
    backend_round.execute.after …（完整清单见 HOOK_EVENTS）
  - 订阅键可以写通配：`*.after`、`run.*`、`backend_round.*`
  - hook 进程在 host 上跑（expf 所在机器），cwd = run_dir
  - 上下文同时给两份：环境变量（EXPF_HOOK / EXPF_EXP_ID / …）和 stdin 上的 JSON
  - 默认非阻塞：超时或非 0 退出只记进 manifest.hook_errors，不影响实验
  - 每次触发都会往 <run_dir>/events.jsonl 追加一行（未来 expf watch 的事件源）
"""
from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

HOOK_EVENTS = (
    "queue.enqueue.before",
    "queue.enqueue.after",
    "run.prepare.before",
    "run.prepare.after",
    "run.reboot.before",
    "run.reboot.after",
    "run.apply.before",
    "run.apply.after",
    "run.sample.before",
    "run.sample.after",
    "run.execute.before",
    "run.execute.after",
    "round.execute.before",
    "round.execute.after",
    "backend_round.execute.after",
    "run.finish.before",
    "run.finish.after",
    "run.cleanup.before",
    "run.cleanup.after",
)

DEFAULT_TIMEOUT_S = 30.0

# v1 实现的点；其余名字先保留在词汇里，触发时静默跳过。
IMPLEMENTED_EVENTS = frozenset({
    "queue.enqueue.after",
    "run.execute.before",
    "run.execute.after",
    "round.execute.before",
    "round.execute.after",
    "backend_round.execute.after",
    "run.finish.after",
})


def _matches(pattern: str, event: str) -> bool:
    return pattern == event or fnmatch.fnmatchcase(event, pattern)


def subscriptions(cfg: Dict[str, Any], event: str) -> List[Dict[str, Any]]:
    """按配置顺序取出匹配这个事件的所有订阅项（精确和通配混排）。"""
    out: List[Dict[str, Any]] = []
    for pattern, entries in (cfg or {}).items():
        if not _matches(str(pattern), event):
            continue
        for entry in entries or []:
            if isinstance(entry, dict) and entry.get("command"):
                out.append({"pattern": str(pattern), **entry})
    return out


def _when_ok(when: Optional[Dict[str, Any]], payload: Dict[str, Any]) -> bool:
    if not when:
        return True
    if not isinstance(when, dict):
        return False
    for key, want in when.items():
        if key not in payload:
            return False
        if str(payload[key]) != str(want):
            return False
    return True


class HookRunner:
    """一份运行的 hook 执行器；错误累积在 self.errors，收尾时并入 manifest。"""

    def __init__(self, cfg: Optional[Dict[str, Any]], *,
                 exp_id: str = "", run_dir: Optional[Path] = None,
                 serial: str = "", record_events: bool = True):
        self.cfg = cfg or {}
        self.exp_id = exp_id
        self.run_dir = Path(run_dir) if run_dir else None
        self.serial = serial
        self.errors: List[Dict[str, Any]] = []
        self.events_path = ((self.run_dir / "events.jsonl")
                            if (self.run_dir and record_events) else None)

    # ---------------------------------------------------------------- 事件
    def _append_event(self, event: str, payload: Dict[str, Any]) -> None:
        if self.events_path is None:
            return
        try:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": int(time.time()), **payload},
                                    ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _log(self, text: str) -> None:
        if self.run_dir is None:
            return
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            with (self.run_dir / "hooks.log").open("a", encoding="utf-8") as fh:
                fh.write(text.rstrip() + "\n")
        except OSError:
            pass

    # ---------------------------------------------------------------- 执行
    def fire(self, event: str, payload: Optional[Dict[str, Any]] = None
             ) -> List[Dict[str, Any]]:
        data: Dict[str, Any] = {
            "hook": event,
            "exp_id": self.exp_id,
            "serial": self.serial,
            "run_dir": str(self.run_dir) if self.run_dir else "",
            **(payload or {}),
        }
        self._append_event(event, data)
        errs: List[Dict[str, Any]] = []
        for entry in subscriptions(self.cfg, event):
            if not _when_ok(entry.get("when"), data):
                continue
            err = self._run(event, entry, data)
            if err:
                errs.append(err)
        self.errors.extend(errs)
        return errs

    def _run(self, event: str, entry: Dict[str, Any],
             payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        command = str(entry["command"])
        timeout_s = float(entry.get("timeout_s") or DEFAULT_TIMEOUT_S)
        env = dict(os.environ)
        env.update({
            "EXPF_HOOK": event,
            "EXPF_HOOK_PATTERN": entry.get("pattern", event),
            "EXPF_EXP_ID": self.exp_id,
            "EXPF_SERIAL": self.serial,
            "EXPF_RUN_DIR": str(self.run_dir) if self.run_dir else "",
            "EXPF_PAYLOAD": json.dumps(payload, ensure_ascii=False),
        })
        cwd = str(self.run_dir) if self.run_dir and self.run_dir.is_dir() else None
        body = json.dumps(payload, ensure_ascii=False)
        self._log(f"== {event} [{entry.get('pattern', event)}] {command}")
        try:
            cp = subprocess.run(command, shell=True, cwd=cwd, env=env,
                                input=body, text=True, capture_output=True,
                                timeout=timeout_s)
        except subprocess.TimeoutExpired:
            self._log(f"   timeout after {timeout_s}s")
            return {"hook": event, "command": command, "error": "timeout"}
        except Exception as exc:                       # noqa: BLE001
            self._log(f"   spawn failed: {exc}")
            return {"hook": event, "command": command, "error": str(exc)}
        if cp.stdout.strip():
            self._log("   stdout: " + cp.stdout.strip().replace("\n", "\n   "))
        if cp.stderr.strip():
            self._log("   stderr: " + cp.stderr.strip().replace("\n", "\n   "))
        if cp.returncode != 0:
            return {"hook": event, "command": command,
                    "error": f"exit {cp.returncode}",
                    "stderr": cp.stderr[-2000:]}
        return None
