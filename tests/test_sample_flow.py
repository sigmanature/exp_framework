"""sample_start / sample_end 特征测试：锁住采样层的调用顺序、开关与失败语义。

写在重构之前、对"搬代码"保持稳定：被测函数引用的底层函数（resolve_tasktime_targets、
deploy_trace_probe……）按名字在 exp_framework.experiment 下已加载的模块里查找并替换，
代码搬到哪个模块都不用改测试。只有"有意改变的行为"才会改断言（见 INTENTIONAL 标注）。
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.experiment import sample as sample_mod  # noqa: E402
from exp_framework.experiment.config import resolve_sample_config  # noqa: E402
from transport_helpers import bind_adb  # noqa: E402
from exp_framework import transport  # noqa: E402
from exp_framework.utils import simpleperf_utils  # noqa: E402

SERIAL = "SER"

# 被 sample_start/sample_end 调用、需要替换成录制桩的底层函数（按名字全局查找替换）
SEAM_NAMES = [
    "resolve_tasktime_targets", "_push_tasktime", "_start_tasktime",
    "_finish_tasktime",
    "deploy_trace_probe", "start_trace_probe", "stop_trace_probe",
    "validate_events",
    "read_lock_stat", "capture_lock_stat", "lock_stat_delta",
    "read_vmstat", "capture_odpm", "odpm_delta",
    "start_cycle_probes", "stop_cycle_probes",
    "start_logcat_stream", "run_derive_metrics", "derive_vmstat_csv",
]


def _experiment_modules():
    return [m for n, m in list(sys.modules.items())
            if n.startswith("exp_framework.experiment") and m is not None]


class Harness:
    """录制桩 + 调用日志。calls 里按发生顺序记录逻辑名。"""

    def __init__(self):
        self.calls = []
        self.kwargs = {}
        self.stack = contextlib.ExitStack()
        self.returns = {
            "resolve_tasktime_targets": None,   # 由用例设置
            "_finish_tasktime": "TASKTIME REPORT",
            "read_lock_stat": "lock_stat: some content",
            "capture_lock_stat": "LOCK_STAT_TEXT",
            "lock_stat_delta": "LOCK_STAT_DELTA",
            "read_vmstat": {"pgscan_direct": 1},
            "capture_odpm": 100.0,
            "odpm_delta": {"total_avg_mw": 5.0},
            "start_cycle_probes": [],
            "stop_cycle_probes": self._fake_stop_cycle,
            "start_logcat_stream": None,
            "validate_events": [],
        }
        self.raises = {}      # name -> Exception

    def _fake_stop_cycle(self, serial, out_dir, cycle_cfg, warnings=None):
        """真实的 stop_cycle_probes：counters probe 在场就落 raw_samples.csv（derive_metrics 的输入）。"""
        names = [p["name"] for p in (cycle_cfg or {}).get("probes", [])]
        if "counters" in names:
            (Path(out_dir) / "raw_samples.csv").write_text("host_ts\n1\n2\n", encoding="utf-8")
        return {"counters": 7}

    def _make(self, name):
        def fake(*a, **k):
            self.calls.append(name)
            self.kwargs.setdefault(name, []).append((a, k))
            if name in self.raises:
                raise self.raises[name]
            ret = self.returns.get(name)
            return ret(*a, **k) if callable(ret) else ret
        return fake

    def install(self):
        for name in SEAM_NAMES:
            fake = self._make(name)
            for mod in _experiment_modules():
                if hasattr(mod, name):
                    self.stack.enter_context(mock.patch.object(mod, name, fake))
        # simpleperf_utils 与 transport 是模块属性调用，直接在定义模块上替换
        for name in ("start", "stop"):
            self.stack.enter_context(mock.patch.object(
                simpleperf_utils, name, self._make(f"simpleperf.{name}")))
        self.shell_cmds = []

        def shell(serial, cmd, **kw):
            self.shell_cmds.append(cmd)
            self.calls.append("shell:" + cmd[:40])
            return ""
        self.stack.enter_context(mock.patch.object(
            transport, "shell_root", shell, create=True))
        return self

    def close(self):
        self.stack.close()

    def idx(self, name):
        return self.calls.index(name)

    def count(self, name):
        return self.calls.count(name)


def _find(name):
    for mod in _experiment_modules():
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(name)


def _target(name, pid):
    return _find("TasktimeTarget")(name, pid)


def _targets(*names):
    return [_target(n, 100 + i) for i, n in enumerate(names)]


# 键存在即启用：这里列出的采样器才会启动（vmstat=快照+周期，counters=周期源，power=ODPM）
FULL_CFG = {
    "tasktime": {"procs": ["kswapd0"]},
    "trace": {"captures": [{"name": "main", "events": ["vmscan:x"]}]},
    "simpleperf": {"target": "kswapd0"},
    "lock_stat": {},
    "power": {},
    "vmstat": {},
    "counters": {},
}


class SampleFlowTest(unittest.TestCase):
    def setUp(self):
        bind_adb(SERIAL)
        self.h = Harness()
        self.h.returns["resolve_tasktime_targets"] = lambda *a, **k: _targets("kswapd0")
        self.h.install()
        self.addCleanup(self.h.close)
        self.out = Path(tempfile.mkdtemp(prefix="expf_sample_"))
        self.addCleanup(shutil.rmtree, self.out, True)
        self.stop = threading.Event()

    def start(self, overrides, pkgs=None):
        cfg = resolve_sample_config(overrides)
        self.cfg = cfg
        return sample_mod.sample_start(SERIAL, self.out, cfg, {}, self.stop,
                                       resolved_pkgs=pkgs)

    def end(self, sess):
        return sample_mod.sample_end(sess)

    def lines(self):
        return self.h.calls

    # ------------------------------------------------------------------ 启动

    def test_start_order_tools_then_baseline_then_cycle(self):
        sess = self.start(FULL_CFG)
        c = self.h
        # tasktime 内部：先解析 pid，再推二进制，再启动
        self.assertLess(c.idx("resolve_tasktime_targets"), c.idx("_push_tasktime"))
        self.assertLess(c.idx("_push_tasktime"), c.idx("_start_tasktime"))
        # trace：先部署再启动
        self.assertLess(c.idx("deploy_trace_probe"), c.idx("start_trace_probe"))
        # 所有"工具"都在基线快照之前启动
        baseline_first = min(c.idx("read_vmstat"), c.idx("capture_odpm"))
        for tool in ("_start_tasktime", "start_trace_probe", "simpleperf.start"):
            self.assertLess(c.idx(tool), baseline_first, tool)
        lock_enable = next(i for i, s in enumerate(c.calls)
                           if s.startswith("shell:echo 1 > /proc/sys/kernel/lock_stat"))
        self.assertLess(lock_enable, baseline_first)
        # 基线快照在周期采样启动之前
        self.assertLess(c.idx("read_vmstat"), c.idx("start_cycle_probes"))
        self.assertLess(c.idx("capture_odpm"), c.idx("start_cycle_probes"))
        self.assertLess(c.idx("capture_lock_stat"), c.idx("start_cycle_probes"))
        self.assertTrue(isinstance(sess.sampling_result, dict))

    def test_start_writes_baseline_artifacts(self):
        self.start(FULL_CFG)
        self.assertTrue((self.out / "vmstat_start.json").exists())
        data = json.loads((self.out / "vmstat_start.json").read_text("utf-8"))
        self.assertEqual(data, {"pgscan_direct": 1})

    def test_vmstat_snapshot_keys_follow_the_vmstat_probe(self):
        self.start({"vmstat": {}})
        keys = self.h.kwargs["read_vmstat"][0][1].get("keys")
        self.assertGreater(len(keys), 100)
        self.assertIn("allocstall_normal", keys)

    def test_empty_config_starts_nothing(self):
        """INTENTIONAL(默认关闭)：没列出的采样器一律不启动——不再有"靠默认被悄悄开着"的
        vmstat 基线/ODPM/周期采样。"""
        sess = self.start({})
        c = self.h
        for name in ("resolve_tasktime_targets", "_start_tasktime",
                     "deploy_trace_probe", "start_trace_probe",
                     "simpleperf.start", "capture_lock_stat", "read_vmstat",
                     "capture_odpm", "start_cycle_probes"):
            self.assertEqual(c.count(name), 0, name)
        self.assertEqual(sess.samplers, [])

    def test_only_listed_samplers_start(self):
        self.start({"vmstat": {}})
        c = self.h
        self.assertEqual(c.count("read_vmstat"), 1)
        self.assertEqual(c.count("capture_odpm"), 0)       # power 没列出 → 不开
        self.assertEqual(c.count("start_cycle_probes"), 1)  # vmstat 是周期源

    def test_listed_but_empty_tasktime_and_trace_do_not_start_anything(self):
        """列出但没有目标（procs/captures 为空）：不启动，并打印原因，不静默。"""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            sess = self.start({"tasktime": {}, "trace": {}})
        self.assertEqual(sess.samplers, [])
        self.assertIn("tasktime: 已启用但 procs 为空", err.getvalue())
        self.assertIn("trace: 已启用但 captures 为空", err.getvalue())

    def test_enabled_list_is_printed_at_start(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.start({"vmstat": {}, "power": {}})
        self.assertRegex(err.getvalue(), r"启用的采样器\(\d+\): .*vmstat_snapshot.*power")

    def test_cycle_probes_follow_the_order_keys_appear_in_config(self):
        """cmd 型源的相对顺序有语义（先读基线再起负载）：跟随实验 config 里的书写顺序。"""
        def names(cfg):
            self.h.kwargs.pop("start_cycle_probes", None)
            self.start(cfg)
            cycle_cfg = self.h.kwargs["start_cycle_probes"][0][0][2]
            return [p["name"] for p in cycle_cfg["probes"]]
        a = names({"patch_hits": {}, "fragmem": {}})
        b = names({"fragmem": {}, "patch_hits": {}})
        self.assertEqual(a, ["patch_hits_0", "patch_hits_1", "fragmem_0", "fragmem_1"])
        self.assertEqual(b, ["fragmem_0", "fragmem_1", "patch_hits_0", "patch_hits_1"])

    def test_engine_gets_global_interval_and_resolved_probe_fields(self):
        self.start({"buddyinfo": {}, "cycle_sample": {"interval_s": 7}})
        cycle_cfg = self.h.kwargs["start_cycle_probes"][0][0][2]
        self.assertEqual(cycle_cfg["interval_s"], 7)
        p, = cycle_cfg["probes"]
        self.assertEqual((p["name"], p["kind"], p["parse"], p["path"], p["out"],
                          p["label_keys"], p["interval_s"]),
                         ("buddyinfo", "file", "rows", "/proc/buddyinfo",
                          "buddyinfo_samples.csv", ["zone"], 7))

    def test_domain_enabled_false_switches_each_domain_off(self):
        self.start({"tasktime": {"enabled": False, "procs": ["kswapd0"]},
                    "trace": {"enabled": False,
                              "captures": [{"name": "m", "events": ["a:b"]}]},
                    "power": {"enabled": False, "odpm": True}})
        for name in ("resolve_tasktime_targets", "deploy_trace_probe",
                     "capture_odpm"):
            self.assertEqual(self.h.count(name), 0, name)

    def test_tasktime_absent_process_is_skipped_but_present_started(self):
        self.h.returns["resolve_tasktime_targets"] = lambda *a, **k: [
            _target("kswapd0", 11),
            _target("ghost", None)]
        sess = self.start({"tasktime": {"procs": ["kswapd0", "ghost"],
                                        "strict": False}})
        self.assertEqual(self.h.count("_start_tasktime"), 1)
        args = self.h.kwargs["_start_tasktime"][0][0]
        self.assertEqual(args[1], "11")
        sampler = next(x for x in sess.samplers if x.name == "tasktime")
        self.assertEqual([t.name for t in sampler.targets],
                         ["kswapd0", "ghost"])

    def test_tasktime_no_traceable_targets_does_not_start(self):
        self.h.returns["resolve_tasktime_targets"] = lambda *a, **k: [
            _target("ghost", None)]
        self.start({"tasktime": {"procs": ["ghost"], "strict": False}})
        self.assertEqual(self.h.count("_start_tasktime"), 0)
        self.assertEqual(self.h.count("_push_tasktime"), 0)

    def test_strict_unresolvable_tasktime_aborts_start(self):
        self.h.raises["resolve_tasktime_targets"] = RuntimeError("not resolvable")
        with self.assertRaisesRegex(RuntimeError, "not resolvable"):
            self.start({"tasktime": {"procs": ["x"]}})
        self.assertEqual(self.h.count("start_cycle_probes"), 0)

    def test_simpleperf_start_failure_is_only_a_warning(self):
        self.h.raises["simpleperf.start"] = RuntimeError("target missing")
        self.start({"simpleperf": {"target": "kswapd0"}, "vmstat": {}})
        self.assertEqual(self.h.count("start_cycle_probes"), 1)   # 照常往下

    def test_lock_stat_empty_proc_file_aborts_start(self):
        self.h.returns["read_lock_stat"] = "   "
        with self.assertRaisesRegex(RuntimeError, "lock_stat"):
            self.start({"lock_stat": {"enabled": True}})
        self.assertEqual(self.h.count("start_cycle_probes"), 0)

    # ------------------------------------------------------------------ logcat / crash

    def test_logcat_only_when_packages_resolved(self):
        self.start({})
        self.assertEqual(self.h.count("start_logcat_stream"), 0)
        self.start({}, pkgs=["com.a"])
        self.assertEqual(self.h.count("start_logcat_stream"), 1)

    def test_crash_signature_sets_crash_event_and_stop_event(self):
        payload = {"sig": "x"}

        class FakeDetector:
            written = []

            def __init__(self, **kw):
                pass

            def process_line(self, line):
                return payload if "CRASH" in line else None

            def write_payload(self, path, p):
                FakeDetector.written.append((Path(path).name, p))

        with contextlib.ExitStack() as st:
            for mod in _experiment_modules():
                if hasattr(mod, "TargetCrashSignatureDetector"):
                    st.enter_context(mock.patch.object(
                        mod, "TargetCrashSignatureDetector", FakeDetector))
            sess = self.start({}, pkgs=["com.a"])
            cb = self.h.kwargs["start_logcat_stream"][0][1]["line_callback"]
            cb("normal line")
            self.assertFalse(sess.crash_event.is_set())
            self.assertFalse(self.stop.is_set())
            cb("a CRASH line")
            cb("another CRASH line")           # 只处理第一次
        self.assertTrue(sess.crash_event.is_set())
        self.assertTrue(self.stop.is_set(), "crash 要让主流程感知（stop_event）")
        self.assertEqual(FakeDetector.written, [("crash_signature.json", payload)])

    # ------------------------------------------------------------------ 结束

    def test_normal_end_does_not_set_the_global_stop_event(self):
        """正常收尾不能置位 stop_event，否则 manifest 会被记成 stopped / 退出码 130。"""
        sess = self.start(FULL_CFG)
        self.end(sess)
        self.assertFalse(self.stop.is_set())

    def test_end_runs_every_stop_and_writes_artifacts(self):
        sess = self.start(FULL_CFG)
        self.end(sess)
        c = self.h
        for name in ("stop_cycle_probes", "stop_trace_probe", "simpleperf.stop",
                     "_finish_tasktime", "run_derive_metrics"):
            self.assertEqual(c.count(name), 1, name)
        self.assertEqual((self.out / "tasktime_report.txt").read_text("utf-8"),
                         "TASKTIME REPORT\n")
        self.assertEqual(json.loads((self.out / "vmstat_end.json").read_text("utf-8")),
                         {"pgscan_direct": 1})
        self.assertEqual(json.loads((self.out / "odpm_delta.json").read_text("utf-8")),
                         {"total_avg_mw": 5.0})
        self.assertEqual((self.out / "lock_stat_delta.txt").read_text("utf-8"),
                         "LOCK_STAT_DELTA\n")

    def test_end_order_cycle_before_tools_and_derive_last(self):
        sess = self.start(FULL_CFG)
        self.h.calls.clear()
        self.end(sess)
        c = self.h
        self.assertLess(c.idx("stop_cycle_probes"), c.idx("stop_trace_probe"))
        self.assertLess(c.idx("stop_cycle_probes"), c.idx("_finish_tasktime"))
        # derive 必须在所有工具停止之后（它耗时长，不能拉长 tasktime/trace 的采样窗口）
        for name in ("stop_trace_probe", "simpleperf.stop", "_finish_tasktime",
                     "read_vmstat", "capture_odpm"):
            self.assertLess(c.idx(name), c.idx("run_derive_metrics"), name)

    def test_end_snapshots_precede_tool_stops(self):
        """INTENTIONAL：停止顺序 = 启动顺序的逆序。结束快照（vmstat/odpm/lock_stat）
        现在先于 trace/simpleperf/tasktime 停止——快照窗口紧贴 workload，不再被
        trace 拉取、simpleperf 等落盘（可达数十秒）拖后；重构前相反。"""
        sess = self.start(FULL_CFG)
        self.h.calls.clear()
        self.end(sess)
        c = self.h
        snap = max(c.idx("read_vmstat"), c.idx("capture_odpm"),
                   c.idx("capture_lock_stat"))
        tools_stopped = min(c.idx("stop_trace_probe"), c.idx("simpleperf.stop"),
                            c.idx("_finish_tasktime"))
        self.assertLess(snap, tools_stopped)

    def test_sampling_result_comes_from_the_counters_probe(self):
        sess = self.start({"counters": {}})
        self.end(sess)
        self.assertEqual(sess.sampling_result, {"samples": 7, "errors": 0})

    def test_stop_steps_are_isolated_from_each_other(self):
        """任一步停止失败不能中断后续步骤（trace 挂了，tasktime/vmstat/derive 仍要做）。"""
        sess = self.start(FULL_CFG)
        for name in ("stop_cycle_probes", "stop_trace_probe", "simpleperf.stop",
                     "_finish_tasktime"):
            self.h.raises[name] = RuntimeError(f"{name} boom")
        self.h.calls.clear()
        self.end(sess)
        c = self.h
        # 四个停止步骤都执行了（互不中断）。cycle 引擎自己失败 → 没落 raw_samples.csv，
        # derive_metrics 没有输入，按新规则明确跳过（不是漏调）。
        for name in ("stop_cycle_probes", "stop_trace_probe", "simpleperf.stop",
                     "_finish_tasktime"):
            self.assertEqual(c.count(name), 1, name)
        self.assertEqual(c.count("run_derive_metrics"), 0)
        self.assertTrue((self.out / "vmstat_end.json").exists())
        self.assertTrue((self.out / "odpm_delta.json").exists())

    # ---- vmstat finalize：两项推导互相独立；缺输入明确跳过并说明 ----

    def test_vmstat_without_counters_skips_derive_metrics_but_keeps_vmstat_derived(self):
        """真机 1A 暴露：只开 vmstat 不开 counters 时，derive_metrics 因缺 raw_samples.csv 抛错，
        并连带丢掉 vmstat_derived.csv。"""
        sess = self.start({"vmstat": {}, "counters": {"enabled": False}})
        (self.out / "vmstat_samples.csv").write_text("host_ts,a\n1,1\n2,3\n")
        self.h.calls.clear()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            self.end(sess)
        self.assertEqual(self.h.count("run_derive_metrics"), 0)
        self.assertIn("跳过 derive_metrics", buf.getvalue())
        self.assertIn("counters 采样器未启用", buf.getvalue())
        self.assertEqual(sess.errors, [], sess.errors)

    def test_derive_metrics_failure_does_not_lose_vmstat_derived(self):
        sess = self.start({"vmstat": {}, "counters": {}})
        (self.out / "vmstat_samples.csv").write_text("host_ts,a\n1,1\n2,3\n")
        self.h.raises["run_derive_metrics"] = RuntimeError("derive failed")
        self.h.calls.clear()
        self.end(sess)
        self.assertEqual(self.h.count("run_derive_metrics"), 1)
        self.assertEqual(self.h.count("derive_vmstat_csv"), 1, "前一项失败不能让后一项被跳过")
        self.assertTrue(any("derive_metrics" in e and "derive failed" in e for e in sess.errors),
                        sess.errors)

    def test_derive_failure_does_not_raise(self):
        sess = self.start({"vmstat": {}})
        self.h.raises["run_derive_metrics"] = RuntimeError("derive failed")
        self.end(sess)         # 不抛

    def test_end_without_tools_runs_only_what_was_started(self):
        sess = self.start({"vmstat": {}})
        self.h.calls.clear()
        self.end(sess)
        for name in ("stop_trace_probe", "simpleperf.stop", "_finish_tasktime",
                     "capture_lock_stat"):
            self.assertEqual(self.h.count(name), 0, name)

    # ------------------------------------------------------------------ 设备端清理 / 残留

    def test_cleanup_remote_covers_every_facility_and_isolates_failures(self):
        cmds = []

        def shell(serial, cmd, **kw):
            cmds.append(cmd)
            if "pkill" in cmd:
                raise RuntimeError("adb gone")      # 一条失败不影响其他
            return ""
        with mock.patch.object(transport, "shell_root", shell, create=True):
            sample_mod.sample_cleanup_remote(SERIAL)
        joined = "\n".join(cmds)
        for fragment in ("tracing_on", "pkill -x tasktime", "simpleperf.pid",
                         "cycle_probe/raw"):
            self.assertIn(fragment, joined, fragment)
        self.assertEqual(len(cmds), 4)

    def test_residuals_report_each_facility(self):
        def shell(serial, cmd, **kw):
            if "probe\\.sh" in cmd:
                return "root 12 probe.sh"
            if "[t]asktime" in cmd:
                return "2"
            if "simpleperf.pid" in cmd and "kill -0" not in cmd:
                return "4321"
            if "kill -0 4321" in cmd:
                return "alive"
            if "options/stacktrace" in cmd:
                return "/sys/kernel/tracing/options/stacktrace"
            return ""
        with mock.patch.object(transport, "shell_root", shell, create=True):
            problems = sample_mod.sample_device_residuals(SERIAL)
        text = " | ".join(problems)
        for keyword in ("trace probe 残留", "tasktime 残留 (2)",
                        "simpleperf 残留 (pid 4321)", "stacktrace 残留"):
            self.assertIn(keyword, text, keyword)

    def test_residuals_clean_device_reports_nothing(self):
        with mock.patch.object(transport, "shell_root",
                               lambda *a, **k: "", create=True):
            self.assertEqual(sample_mod.sample_device_residuals(SERIAL), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
