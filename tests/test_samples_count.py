"""run_manifest 里的 `samples`：周期采样的时间点数。

回归背景：以前 CycleSampler.stop() 只认 `counters` 这一个探针的行数（最初周期采样只有它），所以只开 vmstat / buddyinfo / thermal 等
其它周期源时 run_manifest 永远是 `samples: 0`，而磁盘上的 CSV 有几十行——UI 审计面板的“样本数”和 `expf run` 结尾的摘要都因此误导。
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework.experiment.samplers import cycle  # noqa: E402


def stopped_with(probes, result):
    """用给定的探针定义和 stop_cycle_probes 返回值走一遍 CycleSampler.stop()，返回 sess.sampling_result。"""
    sess = SimpleNamespace(serial="S", out_dir=Path("/nonexistent"), local_stop=threading.Event(), errors=[], sampling_result=None,
                           combined_stop=threading.Event(), samplers=[], cfg={})
    s = cycle.CycleSampler.__new__(cycle.CycleSampler)
    s.sess = sess
    s.threads = []
    s.cycle_cfg = {"probes": probes}
    with mock.patch.object(cycle, "stop_cycle_probes", return_value=result):
        s.stop()
    return sess.sampling_result


P = lambda name, kind: {"name": name, "kind": kind}          # noqa: E731


class SamplesCountTest(unittest.TestCase):
    def test_vmstat_alone_is_counted_which_used_to_be_zero(self):
        self.assertEqual(stopped_with([P("vmstat", "file")], {"vmstat": 6}), {"samples": 6, "errors": 0})

    def test_counters_alone_is_unchanged(self):
        self.assertEqual(stopped_with([P("counters", "files")], {"counters": 12}), {"samples": 12, "errors": 0})

    def test_several_periodic_sources_use_the_largest_so_a_late_one_does_not_undercount(self):
        r = stopped_with([P("vmstat", "file"), P("buddyinfo", "file"), P("thermal", "files")],
                         {"vmstat": 6, "buddyinfo": 5, "thermal": 6})
        self.assertEqual(r["samples"], 6)

    def test_command_and_stream_probes_are_not_time_points(self):
        """cmd / stream 型探针返回的是命令输出行数，不是时间点数，不能参与。"""
        r = stopped_with([P("vmstat", "file"), P("patch_hits_0", "cmd"), P("migref_1", "stream")],
                         {"vmstat": 6, "patch_hits_0": 400, "migref_1": 9000})
        self.assertEqual(r["samples"], 6)

    def test_only_non_periodic_probes_leaves_the_default_untouched(self):
        self.assertIsNone(stopped_with([P("patch_hits_0", "cmd")], {"patch_hits_0": 3}))

    def test_no_result_leaves_the_default_untouched(self):
        self.assertIsNone(stopped_with([P("vmstat", "file")], {}))

    def test_a_non_integer_result_is_ignored(self):
        self.assertIsNone(stopped_with([P("vmstat", "file")], {"vmstat": "n/a"}))


class EndToEndTest(unittest.TestCase):
    """真正的运行：只开 vmstat + buddyinfo 的无特权本机实验，manifest 里的 samples 要和 CSV 的行数一致。"""

    def test_manifest_samples_matches_the_rows_actually_on_disk(self):
        import json
        import os
        import shutil
        import tempfile
        import io
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import exp_framework.utils.exp_lock as lockmod
        from exp_framework.experiment import runner
        from fake_bins import make_fake_bin_dir, with_path
        tmp = Path(tempfile.mkdtemp(prefix="expf_samples_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        patcher = mock.patch.dict(os.environ, with_path(make_fake_bin_dir(tmp), {"FAKE_SUDO_NOPASSWD": "1"}))
        patcher.start()
        self.addCleanup(patcher.stop)
        lockmod.CURSOR_FILE = tmp / "c.json"
        lockmod.LOCK_FILE = tmp / "c.json.lock"
        lockmod.HISTORY_FILE = tmp / "h.json"
        cfg = {"config_version": 2, "config": {
            "exp_ctx": {"exp_name": "t", "platform": "linux", "serial": "here"}, "transport": {"name": "local"},
            "platform": {"cpu_governor": "", "no_turbo": ""}, "backend": {"name": "idle", "config": {"duration_s": 3}}},
            "sample_config": {"cycle_sample": {"interval_s": 1}, "vmstat": {"keys": ["nr_free_pages"]}, "buddyinfo": {}}}
        spec = tmp / "s.json"
        spec.write_text(json.dumps(cfg))
        lockmod.exp_lock_enqueue("linux", "here", {"exp_id": "e", "out_base": str(tmp / "runs"), "run_dir": str(tmp / "runs" / "e"),
                                                   "config_path": str(spec)})
        lockmod.exp_lock_stamp_head("linux", "here", os.getpid())
        with mock.patch.object(runner.signal, "signal"), mock.patch("sys.stderr", io.StringIO()):
            rc = runner.main(["--serial", "here", "--claim-key", "linux:here"])
        self.assertEqual(rc, 0)
        run = tmp / "runs" / "e"
        m = json.loads((run / "run_manifest.json").read_text())
        rows = sum(1 for _ in open(run / "vmstat_samples.csv")) - 1
        self.assertGreaterEqual(rows, 2)
        self.assertEqual(m["samples"], rows, "manifest 的样本数必须等于磁盘上周期采样 CSV 的行数")


if __name__ == "__main__":
    unittest.main()
