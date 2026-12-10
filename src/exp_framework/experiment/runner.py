"""实验前端统一入口:无锁计划 → 认领 → 持锁(bring_up → 逐轮 prepare/采样/run) → 唯一出口收尾。

生命周期契约——按"是否已申请资源"划分出错语义:
  ① 无锁阶段(_plan):peek 队首 → 读配置 → 形状校验。还没申请任何资源,
     出错就快速返回(配置类错误拒绝该队列项,原因码 config_invalid,不占设备)。
  ② 认领锁之后:认领与 try 之间只有不会抛的赋值,之后所有出错都落在同一个
     try/finally 里;finally 走 _close_session(锁的唯一出口)——先停监控与
     设备端遗留,再 _finish_with_lock 统一收尾,最后兜底保证锁一定被放掉。

调度器 spawn 时只传 --serial / --claim-key;exp_id / config / run_dir 全部取自
认领到的队列项(配置快照是唯一输入,不再有 CLI 覆盖)。

信号(SIGINT/SIGTERM):置位 stop_event + 启动设备清理线程;
backend.run() 会尽快退出,sample_end 在 finally 中必然执行。
"""
import argparse
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from exp_framework import transport
from exp_framework.utils.errors import safe_call
from exp_framework.utils.exp_lock import exp_lock_peek
from exp_framework.experiment.session import RunSession
from exp_framework.experiment.monitor import RunMonitor
from exp_framework.experiment.hooks import HookRunner
from exp_framework.experiment.validation import ConfigError, validate_config
from exp_framework.utils.sysctl_util import apply as sysctl_apply

import exp_framework.backend  # noqa: F401  (注册后端副作用)
import exp_framework.platform  # noqa: F401  (注册 platform 副作用)
from exp_framework.experiment.experiment import create_experiment
from exp_framework.experiment.platform import create_platform
from exp_framework.experiment.config import (load_config, backend_from_config,
                               platform_from_config,
                               new_run_manifest, write_run_manifest,
                               resolve_precondition_mode, resolve_rounds,
                               resolve_sample_config)
from exp_framework.experiment.sample import (sample_cleanup_remote,
                                             sample_device_residuals,
                                             sample_end, sample_start)


class StopRequested(Exception):
    """Raised at a phase boundary after stop_event is set."""


def _check_stop(stop_event: threading.Event, serial: str, phase: str) -> None:
    if stop_event.is_set():
        print(f"[{serial}] stop requested at {phase}", file=sys.stderr)
        raise StopRequested(phase)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Experiment runner(由调度器拉起,不手动运行)")
    p.add_argument("--serial", required=True, help="Target device serial")
    p.add_argument("--claim-key", required=True,
                   help="队列分片键 'platform:device'。本进程以自身 pid 为印记"
                        "认领队首项(严格 FIFO),并从项里读 config_path/"
                        "exp_id/run_dir")
    return p.parse_args(argv)


def _apply_vendor_hooks(serial: str, global_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """config.vendor_hooks（未配置则 noop）：调模块状态、写模块参数、回读自检。

    不还原（框架一贯做法，靠重启复位）。任何一项不符就 fail-fast：失败的原因（卸不掉 / 没有这个参数 /
    insmod 报错…）已经在每行里打印，这里把它们汇总成一个异常，实验在采样前就终止。
    """
    hooks = global_cfg.get("vendor_hooks")
    if not hooks:
        return {}
    from exp_framework.utils import vendor_hook
    rows = vendor_hook.apply(serial, hooks)
    bad = [f"{r['param']}（{r['note'] or '期望 ' + r['expected'] + '，实际 ' + r['actual']}）" for r in rows if not r["ok"]]
    if bad:
        raise RuntimeError(f"vendor_hooks verify failed: {bad}")
    return {"vendor_hooks": vendor_hook.summarize(rows)}


def _apply_zram(serial: str, global_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """config.zram 生命周期（未配置则 noop）。"""
    zcfg = global_cfg.get("zram")
    if not zcfg:
        return {}
    from exp_framework.utils import zram as zram_util
    return {"zram": zram_util.apply(serial, zcfg)}


def _apply_sysctl_verify(serial: str, global_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """框架级内核参数设置+自检（所有后端通用；配置未要求则 noop）。

    sysctl_nodes：设置+回读自检，MISMATCH 即 fail-fast。回读结果（期望值 / 实际值）写进 run_manifest 的 sysctl_nodes。
    """
    if not (global_cfg.get("sysctl_nodes") or []):
        return {}
    sysctl_results = sysctl_apply(global_cfg)
    bad = [r["param"] for r in sysctl_results if not r["ok"]]
    if bad:
        raise RuntimeError(f"sysctl verify failed: {bad}")
    return {"sysctl_nodes": sysctl_results}


def _round_needs_precondition(precond_mode: Optional[str],
                              round_no: int) -> bool:
    """本轮是否执行 precondition（重启+打碎）：
    per_round = 每轮；once = 仅第 1 轮。"""
    if precond_mode == "per_round":
        return True
    if precond_mode == "once":
        return round_no == 1
    return False


def _verify_vmstat_keys_present(serial: str,
                                sample_cfg: Dict[str, Any]) -> List[str]:
    """vmstat keys 存在性预检（每轮采样前；vmstat probe 未启用则 noop）。

    与 sysctl 自检对齐：启动日志打印 keys 存在数与缺失键，缺失不中止
    （设备缺键只导致该列恒 0/缺失），但必须可见。
    """
    from exp_framework.utils.cycle_sample import vmstat_probe_keys
    keys = vmstat_probe_keys(sample_cfg)
    if not keys:
        return []
    try:
        out = transport.shell_root(
            serial, "cat /proc/vmstat", timeout_s=15, check=False) or ""
        dev_keys = {ln.split()[0] for ln in out.splitlines()
                    if len(ln.split()) >= 2 and ln.split()[1].lstrip("-").isdigit()}
    except Exception as exc:
        print(f"[{serial}] vmstat keys 预检失败: {exc}", file=sys.stderr,
              flush=True)
        return []
    missing = [k for k in keys if k not in dev_keys]
    print(f"  {'vmstat_keys':<28s} = {len(keys) - len(missing)}/{len(keys)} "
          f"存在 [{'OK' if not missing else 'MISMATCH(缺 ' + str(missing) + ')'}]",
          flush=True)
    return missing


def _hook_fire(hooks: Optional[HookRunner], manifest: Dict[str, Any],
               event: str, payload: Dict[str, Any]) -> None:
    """触发 hook；失败只进 manifest.hook_errors，绝不影响实验。"""
    if hooks is None:
        return
    errs = hooks.fire(event, payload)
    if errs:
        manifest.setdefault("hook_errors", []).extend(errs)


def _run_one_round(serial: str, backend: Any, platform: Any, out_dir: Path,
                   manifest: Dict[str, Any], global_cfg: Dict[str, Any],
                   stop_event: threading.Event,
                   round_no: int, total_rounds: int,
                   precond_mode: Optional[str],
                   monitor: Optional[RunMonitor] = None,
                   hooks: Optional[HookRunner] = None,
                   ) -> Tuple[Dict[str, Any], Any]:
    """执行一轮：prepare（每轮平台拉起 + 冷却/锁频/包解析）→ precondition(重启+
    打碎，按 once/per_round) → sysctl 自检 → sample_start → run → sample_end。

    prepare 是每轮动作：平台命令式拉起（冷却/锁频/设备准备）在前，case 准备
    （包解析）在后——冷却是"轮起点"的温度/状态准备，每轮开始前都要做
    （framework 循环、锁频在重启后重新生效），不是只做一次。
    precondition 在其后：restart 重启会重置设备，重启完 prepare 再冷却锁频，
    然后打碎——碎片态不被后续冷却破坏。
    返回 (round_summary, sess)。任一环节失败抛异常；sample_end 在 finally 中
    必然执行。round_summary 供聚合清单 rounds[] 使用。
    """
    final = {
        "round": round_no, "status": "finished", "samples": 0,
        "sample_errors": 0,
    }
    _check_stop(stop_event, serial, f"round {round_no} start")
    round_dir = out_dir if total_rounds == 1 else out_dir / f"round_{round_no}"
    round_dir.mkdir(parents=True, exist_ok=True)
    if total_rounds > 1:
        backend.assign_work_dir(round_dir / backend.name)
    round_manifest_path = (out_dir if total_rounds == 1
                           else round_dir) / "run_manifest.json"

    # 1) precondition：本轮需要时先重启（干净系统态，含解锁/settle），
    #    重启必须在 prepare 冷却之前——冷却在重启后的新基线上做才有意义。
    pc = global_cfg.get("precondition") or {}
    need_pc = _round_needs_precondition(precond_mode, round_no)
    if need_pc and pc.get("restart"):
        print(f"[{serial}] round {round_no} precondition: reboot for "
              f"clean system state", file=sys.stderr)
        # 合成编排：重启 → 等上线/boot → 解锁保持亮屏 → settle45s+清理
        platform.reboot_device_and_wait(serial, stop_event=stop_event)
        # 重启后启动参数变了，必须重新核对（per_round 时每轮都要核）。
        platform._boot_params_verified = False
    _check_stop(stop_event, serial, "post-reboot")

    # 2) prepare：每轮执行（platform 命令式拉起在先，case 准备在后；均幂等）
    platform_fields = platform.prepare_device() or {}
    if platform_fields:
        manifest.update(platform_fields)
    _check_stop(stop_event, serial, "post-platform-prepare")
    _apply_boot_params_after_prepare(platform, global_cfg)
    private_fields = backend.prepare() or {}
    if private_fields:
        manifest.update(private_fields)
    _check_stop(stop_event, serial, "post-backend-prepare")

    # 3) precondition 打碎 hook（重启之后、prepare 冷却之后执行）
    pre_result: Dict[str, Any] = {}
    if need_pc:
        pre_result = backend.precondition() or {}
        manifest.update(pre_result)

    # 4a) vendor_hooks：加载/卸载挂钩模块、写模块参数。必须最先——模块加载后才有它的参数节点，
    #     而后面的 zram / sysctl_nodes 可能要用到。
    vh_fields = _apply_vendor_hooks(serial, global_cfg)
    if vh_fields:
        manifest.update(vh_fields)

    # 4) zram 生命周期（swapoff/reset/disksize/bypass/mkswap/swapon）：
    #    必须在普通 sysctl 和采样之前一次完成。
    zram_fields = _apply_zram(serial, global_cfg)
    if zram_fields:
        manifest.update(zram_fields)

    # 5) sysctl 自检：打碎会临时改 kfragd 等参数，采样前必须恢复并自检。
    sysctl_fields = _apply_sysctl_verify(serial, global_cfg)
    if sysctl_fields:
        manifest.update(sysctl_fields)
    _check_stop(stop_event, serial, "post-sysctl")

    sample_cfg = resolve_sample_config(manifest.get("sample_config", {}))
    _verify_vmstat_keys_present(serial, sample_cfg)
    manifest["sample_config"] = sample_cfg
    manifest["round"] = round_no
    manifest["rounds_total"] = total_rounds
    # 框架级采样主开关：sample_config.enabled=false（合并后）→ 本轮跳过全部
    # 采样，工作负载照跑；缺省/true = 原行为（老模板不受影响）。
    sampling_enabled = bool(sample_cfg.get("enabled", True))
    if not sampling_enabled:
        manifest["sampling"] = "disabled"
    write_run_manifest(manifest, round_manifest_path)

    sess = None
    try:
        resolved_pkgs = list((manifest.get("packages_resolved") or {}).keys())
        _check_stop(stop_event, serial, "pre-sample-start")
        if sampling_enabled:
            sess = sample_start(serial, round_dir, sample_cfg,
                                manifest["config"], stop_event,
                                resolved_pkgs=resolved_pkgs)
        else:
            print(f"[{serial}] sample_config.enabled=false -> 采样关闭",
                  file=sys.stderr)
        # 实际启动的采样器与 crash 检测状态写进 manifest（事后可审计“这轮到底采了什么”）
        started = [x.name for x in sess.samplers] if sess is not None else []
        manifest["samplers"] = started
        manifest["crash_detection"] = (
            "enabled" if "logcat" in started else
            "disabled: sample_config.enabled=false" if not sampling_enabled else
            "disabled: 后端没有目标包")
        write_run_manifest(manifest, round_manifest_path)
        if monitor is not None:
            monitor.begin_workload()
        _check_stop(stop_event, serial, "pre-backend-run")
        _hook_fire(hooks, manifest, "run.execute.before",
                   {"round": round_no, "of": total_rounds})
        backend_result = backend.run() or {}
        if monitor is not None:
            monitor.end_workload()
        _check_stop(stop_event, serial, "post-backend-run")
        if backend_result:
            manifest.update(backend_result)
            final.update({"timing": backend_result.get("timing"),
                          "total_cycles": backend_result.get("total_cycles"),
                          "valid": backend_result.get("valid", True),
                          "invalid_reason": backend_result.get("invalid_reason"),
                          "launch_failures":
                              (backend_result.get("launch_failures") or [])[:20]})
            # 后端轮（日志即契约：round i/N ok|FAIL）——框架轮之外的独立一层。
            for _k in ("backend_rounds", "backend_rounds_planned",
                       "backend_rounds_done", "backend_rounds_valid",
                       "backend_rounds_missing"):
                if _k in backend_result:
                    final[_k] = backend_result[_k]
            # 后端轮全部无效时整轮也不能算有效：否则"3 轮全挂"仍会以 valid=true 收场。
            _done = final.get("backend_rounds_done") or 0
            _valid = final.get("backend_rounds_valid") or 0
            if _done and _valid == 0:
                final["valid"] = False
                final["invalid_reason"] = (final.get("invalid_reason")
                                           or "all_backend_rounds_failed")
            elif final.get("backend_rounds_missing"):
                final["valid"] = False
                final["invalid_reason"] = (final.get("invalid_reason")
                                           or "missing_round_marker")
            _hook_fire(hooks, manifest, "run.execute.after",
                       {"round": round_no, "of": total_rounds,
                        "valid": final.get("valid", True),
                        "invalid_reason": final.get("invalid_reason"),
                        "backend_exit_code":
                            backend_result.get("backend_exit_code")})
            for item in final.get("backend_rounds") or []:
                _hook_fire(hooks, manifest, "backend_round.execute.after",
                           {**item, "framework_round": round_no})
    finally:
        if sess is not None:
            sample_end(sess)     # 不抛：各采样器停止错误已作为数据收进 sess.errors
            if sess.errors:
                final["errors"] = list(sess.errors)

    sr = getattr(sess, "sampling_result", {"samples": 0, "errors": 0}) \
        if sess is not None else {"samples": 0, "errors": 0}
    final["samples"] = sr.get("samples", 0)
    final["sample_errors"] = sr.get("errors", 0)
    manifest["samples"] = final["samples"]
    manifest["sample_errors"] = final["sample_errors"]
    write_run_manifest(manifest, round_manifest_path)
    return final, sess


@dataclass
class _Live:
    """进程内"当前运行中的东西"(至多一个会话)。信号 handler 与收尾都从这里取,
    不再散落全局变量。后端/平台一创建就挂上,中途失败时也拿得到已创建的部分。"""
    session: Optional[RunSession] = None
    backend: Any = None
    platform: Any = None

    def clear(self) -> None:
        self.session = self.backend = self.platform = None


_LIVE = _Live()


@dataclass
class _Plan:
    """无锁阶段产物:纯数据,不含任何资源。"""
    exp_id: str
    input_cfg: Dict[str, Any]
    backend_name: str
    backend_cfg: Dict[str, Any]
    platform_name: str
    platform_cfg: Dict[str, Any]
    global_cfg: Dict[str, Any]
    rounds: int
    precond_mode: Optional[str]


def _plan(queue_platform: str, queue_device: str, serial: str) -> _Plan:
    """无锁阶段:peek 队首 → 读配置 → 校验。

    还没申请任何资源(没锁、没线程、没设备端进程),所以出错 = 快速返回。
    配置类错误(读不到/JSON 错/形状校验不过)会拒绝该队列项,否则调度器会按
    "launch stale"重试 RETRY_MAX×MAX_LAUNCH_AGE_S 才放弃,且原因码误导。
    """
    item = exp_lock_peek(queue_platform, queue_device)
    if item is None:
        raise RuntimeError(f"claim: {queue_platform}:{queue_device} 队首无 queued 项")
    try:
        cfg_path = item.get("config_path")
        if not cfg_path:
            raise ConfigError("队列项缺少 config_path")
        input_cfg = load_config(cfg_path)
        validate_config(input_cfg)
        # serial 以 runner 参数为准注入 exp_ctx:所有 verify 系列
        # (sysctl/vmstat/trace/pkg/tasktime/kernel_boot)都从 exp_ctx.serial 读设备号。
        input_cfg["config"].setdefault("exp_ctx", {})["serial"] = serial
        # 传输：按配置（缺省取平台默认）创建、检查本机工具、绑定到 serial。不可用（没装 adb/ssh）抛 RuntimeError，
        # 与以前 main() 里 ensure_adb_works() 的失败方式一致：还没认领，快速失败，队列项留着等调度器重试
        transport.setup(input_cfg, serial)
        backend_name, backend_cfg, global_cfg = backend_from_config(input_cfg)
        platform_name, platform_cfg = platform_from_config(input_cfg)
        return _Plan(exp_id=item["exp_id"], input_cfg=input_cfg,
                     backend_name=backend_name, backend_cfg=backend_cfg,
                     platform_name=platform_name, platform_cfg=platform_cfg,
                     global_cfg=global_cfg,
                     rounds=resolve_rounds(global_cfg),
                     precond_mode=resolve_precondition_mode(global_cfg))
    except (ValueError, OSError) as exc:   # ConfigError / JSON 解析错 ⊂ ValueError
        _reject(queue_platform, queue_device, item, exc)
        raise ConfigError(str(exc)) from exc


def _reject(queue_platform: str, queue_device: str, item: Dict[str, Any],
            exc: BaseException) -> None:
    """认领前拒绝队列项:置 failed(config_invalid)。

    只拒绝调度器给"本进程"盖了印记的那一项(与认领同一判据);手动误起的
    runner 不能替别人拒绝队首。"""
    detail = f"{type(exc).__name__}: {exc}"[:200]
    print(f"[{queue_device}] config_invalid: {detail}", file=sys.stderr)
    if item.get("launch_pid") != os.getpid():
        return
    session = RunSession.from_item(queue_platform, queue_device, item)
    session.set_outcome("config_invalid", detail)
    session.release("failed")


def _snapshot_patches(plan: _Plan, out_dir: Path, manifest: Dict[str, Any], serial: str) -> None:
    """配置里 `patch` 引用的补丁快照进运行目录并记 sha256（experiment/patches.py）。永不让实验失败：这是追溯信息。"""
    from exp_framework.experiment import patches
    try:
        entries = patches.snapshot(plan.global_cfg, out_dir)
    except Exception as exc:              # noqa: BLE001  追溯信息不该中止一次昂贵的实验，但要明说
        print(f"[{serial}] 补丁快照失败（不影响实验）: {exc!r}", file=sys.stderr, flush=True)
        return
    if entries:
        manifest["patches"] = entries
        print(f"[{serial}] 补丁快照 {len(entries)} 个:", file=sys.stderr, flush=True)
        for ln in patches.summary_lines(entries):
            print(f"[{serial}]{ln}", file=sys.stderr, flush=True)


def _bring_up_privilege(plan: _Plan, serial: str) -> None:
    """取得特权。adb 照旧：拿不到直接抛错（行为一行没变）。

    local / ssh 在拿不到 root / 免密 sudo 时：这份配置**真的需要** root（要写内核节点、读 root-only 的采样器…）
    就在改任何东西之前停下并说清原因；不需要（例如只读采样）就醒目地打一行，以普通用户继续。
    """
    from exp_framework.experiment import privilege
    why = transport.ensure_privilege_if_possible(serial)
    if why is None:
        return
    reasons = privilege.needs_root(plan.input_cfg)
    if reasons:
        raise RuntimeError(privilege.refusal(reasons, serial, why))
    print(f"[{serial}] 没有 root / 免密 sudo，以普通用户运行：{privilege.explain_line(reasons)}\n"
          f"  （原因: {why.splitlines()[0][:160]}）", file=sys.stderr, flush=True)


def _bring_up(plan: _Plan, serial: str, out_dir: Path,
              stop_event: threading.Event) -> None:
    """持锁后一次性准备:权限探测 → 创建后端/平台 → boot 参数校验。

    创建出的对象立刻挂到 _LIVE。backend.prepare()/platform.prepare_device()
    不在这一层——prepare 是每轮动作(平台拉起/冷却/锁频/包解析),由
    _run_one_round 每轮调用。
    """
    from exp_framework.experiment.platform import Cap, platform_has
    if not platform_has(plan.platform_name, Cap.SELF_BOOT):
        if not transport.wait_online(serial, timeout_s=300,
                                     stop_event=stop_event):
            raise RuntimeError(
                f"device_lost: {serial} not online within 300s "
                f"(transport={transport.for_serial(serial).name})")
        _bring_up_privilege(plan, serial)
    _LIVE.backend = create_experiment(plan.backend_name, plan.backend_cfg,
                                      plan.global_cfg, serial, out_dir,
                                      stop_event)
    _LIVE.platform = create_platform(plan.platform_name, plan.platform_cfg,
                                     plan.global_cfg, serial, out_dir,
                                     stop_event)
    # 框架级 boot 参数处理(boot_params 配置驱动;未配置则 noop)。具体怎么做由平台
    # 决定(platform.apply_boot_params):pixel 读回,不匹配则重打包 vendor_boot →
    # 刷入 → 重启 → 回读;自举平台只读 cmdline。设备要等 prepare 拉起的平台
    # (boot_params_after_prepare)推迟到每轮 prepare 之后。
    boot_params = plan.global_cfg.get("boot_params") or []
    restart_planned = bool((plan.global_cfg.get("precondition") or {}).get("restart"))
    # 有计划重启时，当前的启动参数不是实验要的那份（比如 memmap 在重启后才生效），
    # 推迟到每轮重启之后核对，避免"启动即误报"。
    if (boot_params and restart_planned is False
            and not getattr(_LIVE.platform, "boot_params_after_prepare", False)):
        _apply_boot_params(_LIVE.platform, boot_params)


def _apply_boot_params(platform: Any, boot_params: List[Dict[str, Any]]) -> None:
    """让平台处理 boot_params,逐项结果已由平台打印;有不一致就中止实验。"""
    results = platform.apply_boot_params(boot_params)
    bad = [r["param"] for r in results if not r["ok"]]
    if bad:
        raise RuntimeError(f"boot_params verify failed: {bad}")


def _apply_boot_params_after_prepare(platform: Any,
                                     global_cfg: Dict[str, Any]) -> None:
    """平台由 prepare_device 拉起、或有计划重启时：在每轮 prepare/重启之后核对 boot 参数。

    有 precondition.restart 时，启动瞬间的 cmdline 不是实验要的那份（memmap 之类
    是重启后才生效的），所以必须推迟到这里，否则第一轮就会误报。
    """
    boot_params = global_cfg.get("boot_params") or []
    if not boot_params:
        return
    restart = bool((global_cfg.get("precondition") or {}).get("restart"))
    if not (getattr(platform, "boot_params_after_prepare", False) or restart):
        return
    if getattr(platform, "_boot_params_verified", False):
        return
    _apply_boot_params(platform, boot_params)
    platform._boot_params_verified = True


def _run_rounds_loop(serial: str, backend: Any, platform: Any,
                     manifest: Dict[str, Any],
                     global_cfg: Dict[str, Any], out_dir: Path,
                     manifest_path: Path,
                     stop_event: threading.Event, rounds: int,
                     precond_mode: Optional[str],
                     monitor: Optional[RunMonitor] = None,
                     hooks: Optional[HookRunner] = None) -> Any:
    """轮次循环：每轮 precondition(per_round) → 平台拉起+case prepare →
    sysctl 自检 → 采样 → run → 采样收尾。

    就地更新 manifest（rounds[]/samples/sample_errors/rounds_done），
    返回最后一轮 SampleSession（供 stop_reason 组装）；rounds=1 即旧行为。
    """
    rounds_summary: List[Dict[str, Any]] = []
    sess = None
    for r in range(1, rounds + 1):
        if stop_event.is_set():
            print(f"[{serial}] stop requested before round {r} "
                  f"({r - 1}/{rounds} done)", file=sys.stderr)
            break
        _hook_fire(hooks, manifest, "round.execute.before",
                   {"round": r, "of": rounds})
        round_summary, sess = _run_one_round(
            serial=serial, backend=backend, platform=platform, out_dir=out_dir,
            manifest=manifest, global_cfg=global_cfg,
            stop_event=stop_event, round_no=r, total_rounds=rounds,
            precond_mode=precond_mode, monitor=monitor, hooks=hooks)
        rounds_summary.append(round_summary)
        manifest["rounds"] = rounds_summary
        manifest["samples"] = sum(s["samples"] for s in rounds_summary)
        manifest["sample_errors"] = sum(
            s["sample_errors"] for s in rounds_summary)
        manifest["rounds_valid"] = sum(
            1 for s in rounds_summary if s.get("valid", True))
        manifest["rounds_invalid"] = (
            len(rounds_summary) - manifest["rounds_valid"])
        # 后端轮：独立的第二层，不和框架轮混在一个计数里。
        _br = [{**item, "framework_round": s.get("round")}
               for s in rounds_summary
               for item in (s.get("backend_rounds") or [])]
        if _br:
            manifest["backend_rounds"] = _br
            manifest["backend_rounds_done"] = sum(
                s.get("backend_rounds_done") or 0 for s in rounds_summary)
            manifest["backend_rounds_valid"] = sum(
                s.get("backend_rounds_valid") or 0 for s in rounds_summary)
            _planned = [s.get("backend_rounds_planned")
                        for s in rounds_summary
                        if s.get("backend_rounds_planned")]
            manifest["backend_rounds_planned"] = (
                sum(_planned) if _planned else None)
        _hook_fire(hooks, manifest, "round.execute.after",
                   {"round": r, "of": rounds,
                    "valid": round_summary.get("valid", True),
                    "samples": round_summary["samples"],
                    "backend_rounds_done":
                        round_summary.get("backend_rounds_done"),
                    "backend_rounds_valid":
                        round_summary.get("backend_rounds_valid")})
        print(f"[{serial}] round {r}/{rounds} done: "
              f"samples={round_summary['samples']} "
              f"samples_errors={round_summary['sample_errors']} "
              f"valid={round_summary.get('valid', True)} "
              f"valid_rounds={manifest['rounds_valid']}",
              file=sys.stderr)
    manifest["rounds_done"] = len(rounds_summary)
    write_run_manifest(manifest, manifest_path)
    return sess


def run_with_config(serial: str, claim_key: str,
                    stop_event: threading.Event) -> Dict[str, Any]:
    """框架主流程。claim_key = "platform:device"(队列分片键)。

    ① 无锁计划(出错快速返回) → ② 认领(其后零间隔进入 try/finally) →
    ③ 持锁:bring_up → 逐轮 [precondition → 平台拉起+case prepare → sysctl 自检 →
    采样 → run → 采样收尾] → ④ _close_session 唯一出口。
    """
    queue_platform, queue_device = claim_key.split(":", 1)

    plan = _plan(queue_platform, queue_device, serial)

    # 认领与 try 之间只放不会抛的赋值——"申请到锁就立刻有保护"的契约。
    session = RunSession.claim_head_stamped(queue_platform, queue_device,
                                            os.getpid())
    out_dir = session.run_dir
    manifest_path = out_dir / "run_manifest.json"
    manifest: Dict[str, Any] = {}
    _LIVE.session = session
    sess = monitor = None
    hooks: Optional[HookRunner] = None
    run_exc: Optional[BaseException] = None
    try:
        if session.exp_id != plan.exp_id:
            raise RuntimeError(
                f"claim: 认领到 {session.exp_id},但计划阶段读到的是 "
                f"{plan.exp_id}(队首在 peek 与认领之间变了)")
        out_dir.mkdir(parents=True, exist_ok=True)
        hooks = HookRunner(plan.global_cfg.get("hooks") or {},
                           exp_id=session.exp_id, run_dir=out_dir,
                           serial=serial)
        manifest.update(new_run_manifest(serial, plan.input_cfg))
        _snapshot_patches(plan, out_dir, manifest, serial)
        manifest["exp_lock"] = {
            "platform": queue_platform, "exp_id": session.exp_id,
            "claim": "running",
            "session_id": str(os.environ.get("OPENCODE_SESSION_ID", "")),
            "agent_tool": str(os.environ.get("AGENT_TOOL", ""))}
        write_run_manifest(manifest, manifest_path)
        _bring_up(plan, serial, out_dir, stop_event)
        # 运行时监控:存活心跳(无条件)+ 进展看门狗(后端有 progress 时)
        monitor = RunMonitor(session, _LIVE.backend, stop_event)
        monitor.start()
        sess = _run_rounds_loop(
            serial, _LIVE.backend, _LIVE.platform, manifest, plan.global_cfg,
            out_dir, manifest_path, stop_event, plan.rounds,
            plan.precond_mode, monitor, hooks)
    except BaseException as exc:
        run_exc = exc
        raise
    finally:
        _close_session(serial, out_dir, sess, session, monitor, manifest,
                       manifest_path, stop_event, run_exc, hooks)
    return manifest


def _close_session(serial: str, out_dir: Path, sess: Any, session: RunSession,
                   monitor: Optional[RunMonitor], manifest: Dict[str, Any],
                   manifest_path: Path, stop_event: threading.Event,
                   run_exc: Optional[BaseException],
                   hooks: Optional[HookRunner] = None) -> None:
    """锁的唯一出口:停监控 →(异常时)先停设备端遗留 → 统一收尾 → 兜底放锁。

    runner 里唯一允许吞 BaseException 的地方:收尾函数自己崩了也必须放锁,
    否则游标卡 running,设备只能人工 clean。设备端遗留要在残留检查之前停掉,
    所以异常路径的 device_cleanup 在 _finish_with_lock 之前。
    """
    backend, platform = _LIVE.backend, _LIVE.platform

    # 后端卡死（非内核 panic 的静默超时）：先清理设备，再把同一实验放回队头重试，
    # 最多 3 次；超过则按正常失败处理（告警并取消该实验，队列其它项不受影响）。
    from exp_framework.backend.packaged import BackendHangError
    if isinstance(run_exc, BackendHangError) and getattr(run_exc, "panic", False):
        print(f"[{serial}] 后端卡死且 pstore 出现 panic/oops 迹象，判定为内核异常，"
              f"不自动重试；诊断 {run_exc.diag_dir}", file=sys.stderr, flush=True)
        try:
            session.set_outcome("crash",
                                detail=f"kernel panic suspected; diag={run_exc.diag_dir}")
        except Exception:
            pass
    elif isinstance(run_exc, BackendHangError):
        try:
            device_cleanup(serial, backend, force=True)
        except BaseException as exc:
            print(f"[{serial}] 卡死重试前的设备清理失败（继续重试）: {exc!r}",
                  file=sys.stderr)
        try:
            from exp_framework.utils.exp_lock import exp_lock_requeue
            r = exp_lock_requeue(session.platform, session.device,
                                 session.exp_id, max_retries=3)
        except BaseException as exc:
            r = f"error:{exc}"
        if r.startswith("ok"):
            if monitor is not None:
                monitor.stop()
            print(f"[{serial}] 后端卡死，已重试入队到队头：{r}；"
                  f"诊断 {run_exc.diag_dir}", file=sys.stderr, flush=True)
            session.finalized = True
            _LIVE.clear()
            return
        print(f"[{serial}] 后端卡死且重试已达上限（{r}），本次实验取消；"
              f"诊断 {run_exc.diag_dir}", file=sys.stderr, flush=True)
        try:
            session.set_outcome("crash",
                                detail=f"backend hang; {r}; diag={run_exc.diag_dir}")
        except Exception:
            pass

    try:
        if monitor is not None:
            monitor.stop()
        stop_exc = isinstance(run_exc, StopRequested)
        if run_exc is not None:
            device_cleanup(serial, backend, force=stop_exc)
        _finish_with_lock(serial, out_dir, sess, session, monitor, backend,
                          platform, manifest, manifest_path,
                          stopped=stop_event.is_set() or stop_exc,
                          run_exc=None if stop_exc else run_exc,
                          hooks=hooks)
    except BaseException as exc:
        print(f"[{serial}] 收尾函数崩溃: {exc!r}", file=sys.stderr)
        if not session.finalized:
            session.set_outcome("cleanup_failed", f"close_session crashed: {exc}")
    finally:
        if not session.finalized:
            try:
                session.release("failed")
                print(f"[{serial}] forced session release(failed)", file=sys.stderr)
            except Exception as exc2:
                print(f"[{serial}] forced release failed, 需人工 exp_lock_clean: "
                      f"{exc2}", file=sys.stderr)
        _LIVE.clear()


def _device_residual_check(serial: str, backend: Any = None,
                           platform: Any = None) -> List[str]:
    """设备端残留检查（best effort；设备离线视为无法确认→计入错误）。

    各层各查各的：
    - sample 层：trace probe / tasktime（sample_device_residuals）
    - backend 层：自己部署的东西（如 memstress 的 device runner，
      Experiment.device_residuals）
    - platform 层：平台部署的东西（如 CVD 生命周期残留，Phase 2 起）
    框架不展开具体工具名——只做合并与离线还原。
    """
    problems: List[str] = []
    checks = [("sample", lambda: sample_device_residuals(serial))]
    if backend is not None:
        checks.append(("backend", lambda: backend.device_residuals(serial)))
    if platform is not None:
        checks.append(("platform", lambda: platform.device_residuals(serial)))
    for label, check in checks:
        problems.extend(
            safe_call(f"{label} residual check", check, errors=problems) or [])
    return problems


def _device_online(serial: str) -> bool:
    """设备在线探测：由绑定的传输判断（adb：adb devices 是否列出；ssh：能连上并执行命令；best effort）。"""
    try:
        return transport.is_online(serial)
    except Exception:
        return False


# 主动停止类原因：只有这些落 stopped；看门狗（progress_timeout）等也经
# stop_event 收尾，但属于故障，落 failed。
_STOP_REASONS = ("user_stop", "signal")


def _terminal_state(run_exc: Optional[BaseException], stopped: bool,
                    outcome: Optional[Dict[str, Any]]) -> str:
    """锁终态判定（docs/queue/state-machine.md）：异常 → failed；
    stop 且原因属主动停止 → stopped；其他 stop → failed；否则 done。"""
    if run_exc is not None:
        return "failed"
    if stopped:
        code = (outcome or {}).get("reason_code")
        return "stopped" if code in _STOP_REASONS else "failed"
    return "done"


def _finish_with_lock(serial: str, out_dir: Path, sess: Any,
                      session: RunSession, monitor: Optional[RunMonitor],
                      backend: Any, platform: Any,
                      manifest: Dict[str, Any], manifest_path: Path,
                      stopped: bool,
                      run_exc: Optional[BaseException],
                      hooks: Optional[HookRunner] = None) -> None:
    """统一收尾：backend.cleanup → platform.teardown → 设备残留检查 →
    状态机更新 → manifest 终态。

    所有终态（正常/异常/用户停止/设备丢失/清理失败）的唯一出口：
    锁状态机（done/failed/cleanup_failed）与 manifest 终态
    （status/end_host_ts/stop_reason）都只在这里写，不再散落。
    sample_end 已在每轮 _run_one_round 的 finally 中执行，这里不收采样
    （避免对同一 sess 二次收尾）。sess 仅用于 stop_reason 组装。

    状态判定（干净语义）：
    - 设备离线（device_lost 异常或 cleanup 阶段探测离线）→ failed，
      outcome.reason_code=device_lost
    - 设备在线但清理失败/残留 → cleanup_failed（锁不放，需人工确认设备干净）
    - 干净 → done | failed | stopped（按 stop/异常；reason 从 session.outcome）
    """
    cleanup_errors: List[str] = []   # 影响锁终态(cleanup_failed)的收尾错误
    soft_errors: List[str] = []      # 不影响锁终态的收尾错误:只告警
    device_lost = (
        run_exc is not None and "device lost" in str(run_exc).lower())

    # 收尾各步互相隔离:一步失败不跳过后面的步骤,错误作为数据收集
    if not device_lost:
        if backend is not None:
            safe_call("backend.cleanup", backend.cleanup,
                      errors=cleanup_errors)
        if platform is not None:
            safe_call("platform.teardown", platform.teardown,
                      errors=cleanup_errors)

    # 设备在线性探测：离线 → 直接 failed（device_lost），不叠加清理错误
    if not _device_online(serial):
        device_lost = True
        cleanup_errors = []

    if not device_lost:
        cleanup_errors.extend(_device_residual_check(serial, backend,
                                                     platform))

    # state/exit_code（experiment_standard 状态机约定）
    def _write_exit_code() -> None:
        (out_dir / "state").mkdir(parents=True, exist_ok=True)
        code = 1 if run_exc is not None else 130 if stopped else 0
        (out_dir / "state" / "exit_code").write_text(f"{code}\n",
                                                     encoding="utf-8")

    exit_code_errors: List[str] = []
    safe_call("state/exit_code", _write_exit_code, errors=exit_code_errors)
    if not device_lost:
        cleanup_errors.extend(exit_code_errors)

    # 状态机更新（session 持有 outcome；游标写入失败不覆盖原异常，只告警）
    if session.outcome is None:
        session.set_outcome(
            "device_lost" if device_lost else
            "crash" if run_exc is not None else
            "user_stop" if stopped else "ok",
            detail=str(run_exc)[:200] if run_exc else
            ("device offline" if device_lost else ""))
    stop_reason = session.make_stop_reason()
    if stop_reason.get("triggered_by"):
        print(f"[{serial}] stop_reason: {stop_reason}", file=sys.stderr)

    def _update_lock() -> None:
        if device_lost:
            session.set_outcome("device_lost",
                                detail=str(run_exc or "device offline")[:200])
            print(f"[{serial}] exp_lock: release(failed, device_lost)",
                  file=sys.stderr)
            session.release("failed")
        elif cleanup_errors:
            reason = "; ".join(cleanup_errors)[:500]
            print(f"[{serial}] exp_lock: cleanup_failed -> {reason}",
                  file=sys.stderr)
            session.mark_cleanup_failed(reason)
        else:
            state = _terminal_state(run_exc, stopped, session.outcome)
            print(f"[{serial}] exp_lock: release({state})", file=sys.stderr)
            session.release(state)

    safe_call("exp_lock update(锁状态可能需人工检查)", _update_lock,
              errors=soft_errors)

    # manifest 终态（status/end_host_ts/stop_reason/cleanup_errors）：终态唯一出口
    def _write_final_manifest() -> None:
        if not manifest:
            return
        st = _terminal_state(run_exc, stopped, session.outcome)
        manifest["status"] = "finished" if st == "done" else st
        manifest["end_host_ts"] = int(time.time())
        manifest["stop_reason"] = stop_reason
        if cleanup_errors:
            manifest["cleanup_errors"] = list(cleanup_errors)
        if hooks is not None:
            hooks.fire("run.finish.after", {
                "status": manifest["status"],
                "rounds_done": manifest.get("rounds_done"),
                "rounds_valid": manifest.get("rounds_valid"),
                "backend_rounds_done": manifest.get("backend_rounds_done"),
                "backend_rounds_valid": manifest.get("backend_rounds_valid"),
                "samples": manifest.get("samples"),
                "reason": (stop_reason or {}).get("triggered_by"),
            })
            if hooks.errors:
                manifest["hook_errors"] = list(hooks.errors)
        write_run_manifest(manifest, manifest_path)

    safe_call("manifest final status", _write_final_manifest,
              errors=soft_errors)

    # stop_reason/outcome 写入实验目录（供 manifest 收尾引用/审计）
    def _write_outcome_files() -> None:
        state_dir = out_dir / "state"
        (state_dir / "stop_reason.json").write_text(
            json.dumps(stop_reason, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
        (state_dir / "outcome.json").write_text(
            json.dumps(session.outcome or {}, ensure_ascii=False, indent=1)
            + "\n", encoding="utf-8")

    safe_call("state/outcome", _write_outcome_files, errors=soft_errors)

    # 产物索引：整个运行最后写的文件（它要把 state/* 与终态 manifest 也列进去）。
    # 游标显示终态时它可能还差几十毫秒才出现；没有它（崩溃、旧运行）的消费者自行回退到扫描目录。
    def _write_artifact_index() -> None:
        from exp_framework.experiment import artifacts
        idx = artifacts.write_index(out_dir)
        print(f"[{serial}] {artifacts.summary_line(idx)}", file=sys.stderr)

    safe_call("artifacts.json", _write_artifact_index, errors=soft_errors)
    for msg in soft_errors:
        print(f"[{serial}] 收尾告警: {msg}", file=sys.stderr)

# ---------------- 信号 / 清理 ----------------

def _signal_name(sig) -> str:
    try:
        return signal.Signals(sig).name
    except Exception:
        return str(sig)


def device_cleanup(serial: str, backend: Any = None, force: bool = False) -> None:
    """框架统一设备清理:后端设备端停止 + 采样设施清理(均委托各层)。

    force=True 用于用户取消/异常收尾：先软停，再强杀设备端 runner，
    保证下一轮不会和上一轮的 device_cycle_runner 重叠。
    """
    if backend is not None:
        try:
            backend.stop_device()
        except Exception:
            pass
        if force:
            try:
                backend.force_kill_device(grace_s=3.0)
            except Exception:
                pass
    sample_cleanup_remote(serial)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    stop_event = threading.Event()

    def _handler(sig, frame):
        print("\n[stopping]")
        if _LIVE.session is not None:
            _LIVE.session.set_outcome("signal",
                                      f"{_signal_name(sig)} (sig={sig})")
        stop_event.set()
        threading.Thread(target=device_cleanup,
                         args=(args.serial, _LIVE.backend, True),
                         daemon=True).start()

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)

    try:
        manifest = run_with_config(args.serial, args.claim_key, stop_event)
    except StopRequested:
        return 130
    except ConfigError:
        return 2      # _plan 已打印原因并(对属于本进程的项)拒绝了队列项
    print(f"[{manifest['serial']}] done. samples={manifest.get('samples', 0)} "
          f"errors={manifest.get('sample_errors', 0)}")
    return 130 if stop_event.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
