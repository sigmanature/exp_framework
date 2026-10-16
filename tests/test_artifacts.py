"""产物索引 artifacts.json：谁写文件谁声明 outputs，运行结束框架对一遍目录写出索引。

其中 GoldenRealRunTest 的“文件名 → 角色/产出者”表取自对 102 个真实历史运行目录（6466 个文件）的盘点：
当时只有 19 个文件（全是事后跑分析脚本写的 kswapd_analysis.json）没有声明者。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework.experiment import artifacts as A  # noqa: E402
from exp_framework.experiment import pyplugins  # noqa: E402
from exp_framework.experiment.experiment import Experiment, register  # noqa: E402
from exp_framework.experiment.manifest import ManifestError  # noqa: E402
from exp_framework.experiment.platform import Platform, register_platform  # noqa: E402
from exp_framework.experiment.sampler import Sampler, register_sampler  # noqa: E402


class NormalizeTest(unittest.TestCase):
    def test_valid_declaration(self):
        self.assertEqual(A.normalize_outputs({"a.csv": "sample", "x/*": "log"}, "w"), {"a.csv": "sample", "x/*": "log"})

    def test_bad_declarations_are_rejected_with_the_reason(self):
        for raw, needle in (
            ({"a": "sampel"}, "角色 'sampel' 不合法"),
            ({"a": "other"}, "other 表示“没有声明者”，不能声明"),
            ({"/abs": "log"}, "相对路径模式"),
            ({"../up": "log"}, "不能含 .."),
            ({"": "log"}, "非空"),
            (["a"], "必须是对象"),
        ):
            with self.subTest(raw=raw), self.assertRaises(ManifestError) as cm:
                A.normalize_outputs(raw, "where")
            self.assertIn(needle, str(cm.exception))

    def test_a_bad_declaration_fails_at_registration_for_all_three_kinds(self):
        with self.assertRaises(ManifestError):
            @register("tmp_bad_out")
            class B(Experiment):
                outputs = {"x": "nope"}
        with self.assertRaises(ManifestError):
            @register_platform("tmp_bad_out")
            class P(Platform):
                outputs = {"x": "nope"}
        with self.assertRaises(ManifestError):
            @register_sampler
            class S(Sampler):
                name = "tmp_bad_out"
                outputs = {"x": "nope"}
        from exp_framework.experiment.experiment import REGISTRY
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY
        for reg in (REGISTRY, PLATFORM_REGISTRY, SAMPLER_REGISTRY):
            self.assertNotIn("tmp_bad_out", reg)


class ClassifyTest(unittest.TestCase):
    D = [A.Decl("memstress/*", "result", "backend:memstress"),
         A.Decl("memstress/*.log", "log", "backend:memstress"),
         A.Decl("memstress/hang_snapshot.log", "evidence", "backend:memstress"),
         A.Decl("state/*", "evidence", "framework"),
         A.Decl("state/restart_ledger.tsv", "evidence", "platform:cvd")]

    def test_most_specific_pattern_wins(self):
        self.assertEqual(A.classify("memstress/hang_snapshot.log", self.D).role, "evidence")
        self.assertEqual(A.classify("memstress/runner_self.log", self.D).role, "log")
        self.assertEqual(A.classify("memstress/other.tsv", self.D).role, "result")
        self.assertEqual(A.classify("state/restart_ledger.tsv", self.D).producer, "platform:cvd")
        self.assertEqual(A.classify("state/exit_code", self.D).producer, "framework")

    def test_no_match_is_none(self):
        self.assertIsNone(A.classify("whatever.bin", self.D))

    def test_round_prefix_is_stripped_and_recorded(self):
        self.assertEqual(A.split_round("round_3/memstress/a.tsv"), (3, "memstress/a.tsv"))
        self.assertEqual(A.split_round("memstress/a.tsv"), (None, "memstress/a.tsv"))
        self.assertEqual(A.split_round("round_x/a"), (None, "round_x/a"))

    def test_kind_by_suffix(self):
        for path, kind in (("a.csv", "csv"), ("b.tsv", "tsv"), ("c.json", "json"), ("d.jsonl", "jsonl"),
                           ("e.md", "markdown"), ("f.txt", "text"), ("g.log", "text"), ("h.sh", "shell"),
                           ("i.data", "binary"), ("state/exit_code", "text"), ("j.xyz", "unknown")):
            self.assertEqual(A.kind_of(path), kind, path)


class BuildIndexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_art_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def put(self, rel, text="x"):
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_every_file_is_listed_with_role_producer_round_and_size(self):
        self.put("run_manifest.json", "{}")
        self.put("round_2/vmstat_samples.csv", "abcd")
        self.put("state/exit_code", "0\n")
        idx = A.build_index(self.tmp)
        by = {f["path"]: f for f in idx["files"]}
        self.assertEqual(by["round_2/vmstat_samples.csv"],
                         {"path": "round_2/vmstat_samples.csv", "size": 4, "kind": "csv", "role": "sample",
                          "producer": "sampler:vmstat", "round": 2})
        self.assertEqual((by["run_manifest.json"]["role"], by["run_manifest.json"]["producer"]), ("config", "framework"))
        self.assertEqual(by["state/exit_code"]["role"], "evidence")
        self.assertEqual(idx["version"], A.VERSION)
        self.assertEqual(idx["counts"], {"files": 3, "by_role": {"config": 1, "evidence": 1, "sample": 1}, "unclassified": 0})
        self.assertEqual([f["path"] for f in idx["files"]], sorted(by))

    def test_unclaimed_files_are_listed_as_other_never_dropped(self):
        self.put("mystery.dat")
        self.put("round_1/also_mystery.xyz")
        idx = A.build_index(self.tmp)
        self.assertEqual(idx["counts"]["unclassified"], 2)
        for f in idx["files"]:
            self.assertEqual((f["role"], f["producer"]), ("other", None))
        line = A.summary_line(idx)
        self.assertIn("2 个没有声明者", line)
        self.assertIn("mystery.dat", line)
        self.assertIn("docs/spec/artifacts.md", line)

    def test_summary_line_truncates_a_long_unclaimed_list(self):
        for i in range(8):
            self.put(f"junk{i}.dat")
        line = A.summary_line(A.build_index(self.tmp), limit=3)
        self.assertIn("等8个", line)
        self.assertNotIn("junk7", line)

    def test_index_does_not_list_itself_and_write_is_atomic(self):
        self.put("runner.log")
        A.write_index(self.tmp)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["artifacts.json", "runner.log"], "不留 .tmp")
        again = A.write_index(self.tmp)                    # 第二次生成不把上一次的索引当成产物
        self.assertEqual([f["path"] for f in again["files"]], ["runner.log"])
        on_disk = json.loads((self.tmp / "artifacts.json").read_text("utf-8"))
        self.assertEqual(on_disk["files"], again["files"])

    def test_symlinks_are_not_followed(self):
        outside = Path(tempfile.mkdtemp(prefix="expf_art_out_"))
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "secret.txt").write_text("s")
        os.symlink(outside, self.tmp / "link_dir")
        idx = A.build_index(self.tmp)
        self.assertNotIn("secret.txt", json.dumps(idx))


class GoldenRealRunTest(unittest.TestCase):
    """文件名 → (角色, 产出者)，取自真实历史运行目录。内置声明改坏了或有人悄悄改了文件名，这里会红。"""
    GOLDEN = {
        "run_manifest.json": ("config", "framework"), "runner.log": ("log", "framework"),
        "state/exit_code": ("evidence", "framework"), "state/outcome.json": ("evidence", "framework"),
        "state/stop_reason.json": ("evidence", "framework"),
        "device_prepare_log.txt": ("log", "platform:pixel"),
        "round_1/run_manifest.json": ("config", "framework"),
        "round_1/vmstat_samples.csv": ("sample", "sampler:vmstat"),
        "round_1/buddyinfo_samples.csv": ("sample", "sampler:buddyinfo"),
        "round_1/raw_samples.csv": ("sample", "sampler:counters"),
        "round_1/vmstat_start.json": ("sample", "sampler:vmstat_snapshot"),
        "round_1/vmstat_end.json": ("sample", "sampler:vmstat_snapshot"),
        "round_1/vmstat_derived.csv": ("result", "sampler:vmstat_snapshot"),
        "round_1/derived.csv": ("result", "sampler:vmstat_snapshot"),
        "round_1/summary.md": ("result", "sampler:vmstat_snapshot"),
        "round_1/derive_stdout.txt": ("log", "sampler:vmstat_snapshot"),
        "round_1/derive_stderr.txt": ("log", "sampler:vmstat_snapshot"),
        "round_1/odpm_start.txt": ("sample", "sampler:power"), "round_1/odpm_end_uptime.txt": ("sample", "sampler:power"),
        "round_1/odpm_delta.json": ("result", "sampler:power"),
        "round_1/tasktime_report.txt": ("result", "sampler:tasktime"),
        "round_1/logcat_20260930_171028.txt": ("sample", "sampler:logcat"),
        "round_1/crash_signature.json": ("evidence", "sampler:logcat"),
        "round_1/trace_main.txt": ("sample", "sampler:trace"), "round_1/trace_alloc.txt": ("sample", "sampler:trace"),
        "round_1/simpleperf.data": ("sample", "sampler:simpleperf"), "round_1/simpleperf.log": ("log", "sampler:simpleperf"),
        "round_1/cycle_probe_sampler.sh": ("script", "sampler:cycle_sample"),
        "round_1/lock_stat_delta.txt": ("result", "sampler:lock_stat"),
        "round_1/memstress/cycle_timing.json": ("result", "backend:memstress"),
        "round_1/memstress/cycle_timing.md": ("result", "backend:memstress"),
        "round_1/memstress/cycle_log.jsonl": ("sample", "backend:memstress"),
        "round_1/memstress/device_cycles.tsv": ("sample", "backend:memstress"),
        "round_1/memstress/device_events.tsv": ("sample", "backend:memstress"),
        "round_1/memstress/launch_metrics.tsv": ("sample", "backend:memstress"),
        "round_1/memstress/launch_types.tsv": ("sample", "backend:memstress"),
        "round_1/memstress/dumpsys_meminfo_start.txt": ("sample", "backend:memstress"),
        "round_1/memstress/workload_end.txt": ("sample", "backend:memstress"),
        "round_1/memstress/device_done.txt": ("evidence", "backend:memstress"),
        "round_1/memstress/hang_snapshot.log": ("evidence", "backend:memstress"),
        "round_1/memstress/launch_failures.txt": ("evidence", "backend:memstress"),
        "round_1/memstress/runner_self.log": ("log", "backend:memstress"),
        "round_1/memstress/device_cycle_runner.sh": ("script", "backend:memstress"),
        "round_1/memstress/resolved_activities.json": ("config", "backend:memstress"),
        "cvd.log": ("log", "platform:cvd"), "pre_snapshot.txt": ("evidence", "platform:cvd"),
        "state/restart_ledger.tsv": ("evidence", "platform:cvd"),
        "douyin_swipe/douyin_swipe_meta.json": ("result", "backend:douyin_swipe"),
        "frag_ab/fragab_meta.json": ("result", "backend:frag_ab"),
    }

    def test_golden_table(self):
        decls = A.declarations()
        for path, (role, producer) in self.GOLDEN.items():
            _, inner = A.split_round(path)
            d = A.classify(inner, decls)
            with self.subTest(path=path):
                self.assertIsNotNone(d, f"{path} 没有声明者")
                self.assertEqual((d.role, d.producer), (role, producer))

    def test_no_two_producers_declare_the_same_literal_pattern(self):
        seen = {}
        for d in A.declarations():
            if any(c in d.pattern for c in "*?["):
                continue
            if d.pattern in seen and seen[d.pattern] != d.producer:
                self.fail(f"{d.pattern!r} 同时被 {seen[d.pattern]} 和 {d.producer} 声明（该文件归谁就不确定了）")
            seen[d.pattern] = d.producer

    def test_every_packaged_source_sampler_declares_its_output_file(self):
        from exp_framework.experiment.samplers import packaged
        self.assertGreater(len(packaged.MANIFESTS), 5)
        decls = A.declarations()
        for name, m in packaged.MANIFESTS.items():
            for s in m.sources:
                d = A.classify(s["output"], decls)
                with self.subTest(sampler=name, output=s["output"]):
                    self.assertEqual((d.role, d.producer), ("sample", f"sampler:{name}"))


class BackendDefaultTest(unittest.TestCase):
    def test_backend_work_dir_defaults_to_result_and_specific_declarations_win(self):
        from exp_framework.experiment.experiment import REGISTRY
        try:
            @register("tmp_art_b")
            class B(Experiment):
                outputs = {"tmp_art_b/trace.log": "log"}
            decls = A.declarations()
            self.assertEqual(A.classify("tmp_art_b/anything.bin", decls).role, "result")
            self.assertEqual(A.classify("tmp_art_b/trace.log", decls).role, "log")
        finally:
            REGISTRY.pop("tmp_art_b", None)


class PythonPluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_art_plug_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "samplers").mkdir()
        self._old = os.environ.get("EXPF_PLUGIN_DIRS")
        os.environ["EXPF_PLUGIN_DIRS"] = str(self.tmp)
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop("EXPF_PLUGIN_DIRS", None)
        else:
            os.environ["EXPF_PLUGIN_DIRS"] = self._old
        pyplugins.load("sampler", warn=False)

    def test_plugin_declared_outputs_are_indexed_and_undeclared_ones_show_as_other(self):
        (self.tmp / "samplers" / "mysamp.py").write_text(textwrap.dedent('''
            from exp_framework.experiment.sampler import Sampler, register_sampler

            @register_sampler
            class MySamp(Sampler):
                name = config_key = "mysamp"
                outputs = {"mysamp_*.csv": "sample"}
                def start(self): pass
                def stop(self): pass
        '''), encoding="utf-8")
        pyplugins.load("sampler", warn=False)
        run = self.tmp / "run"
        (run / "round_1").mkdir(parents=True)
        (run / "round_1" / "mysamp_a.csv").write_text("x")
        (run / "round_1" / "mysamp_undeclared.dat").write_text("x")
        by = {f["path"]: f for f in A.build_index(run)["files"]}
        self.assertEqual((by["round_1/mysamp_a.csv"]["role"], by["round_1/mysamp_a.csv"]["producer"]),
                         ("sample", "sampler:mysamp"))
        self.assertEqual(by["round_1/mysamp_undeclared.dat"]["role"], "other")


class CliListingTest(unittest.TestCase):
    def test_module_main_lists_every_declaration(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(A.main(), 0)
        out = buf.getvalue()
        self.assertIn("vmstat_samples.csv", out)
        self.assertIn("memstress/hang_snapshot.log", out)
        for role in A.ROLES:
            self.assertIn(role, out)


if __name__ == "__main__":
    unittest.main()
