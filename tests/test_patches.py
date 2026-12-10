"""补丁对应（experiment/patches.py）：引用收集、路径解析、快照与哈希、找不到不让实验失败、validate 提前提示、
runner 端到端（快照进运行目录、manifest.patches、artifacts.json 归类）。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from fake_bins import make_fake_bin_dir, with_path  # noqa: E402
from exp_framework.experiment import patches  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

OFF = {"cpu_governor": "", "no_turbo": ""}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_patch_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()

    def patch_file(self, name="a.patch", text="--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n"):
        p = self.tmp / name
        p.write_text(text)
        return p


class ReferencesTest(Base):
    def test_collects_from_every_place_a_patch_can_be_named_in_order(self):
        cfg = {"sysctl_nodes": [{"param": "kfragd_enabled", "patch": "p/k.patch"}, {"param": "plain"}],
               "boot_params": [{"param": "thp_anon", "patch": "p/t.patch"}],
               "vendor_hooks": {"vendor_hook_b": {"patch": "p/m.patch"}, "mem_hooks": {}}}
        self.assertEqual(patches.references(cfg), [("p/k.patch", "sysctl_nodes.kfragd_enabled"),
                                                   ("p/t.patch", "boot_params.thp_anon"),
                                                   ("p/m.patch", "vendor_hooks.vendor_hook_b")])

    def test_empty_blank_and_non_string_are_not_references(self):
        cfg = {"sysctl_nodes": [{"param": "a", "patch": ""}, {"param": "b", "patch": "  "}, {"param": "c", "patch": 5}]}
        self.assertEqual(patches.references(cfg), [])
        self.assertEqual(patches.references({}), [])
        self.assertEqual(patches.references({"vendor_hooks": [1]}), [])


class ResolveTest(Base):
    def test_absolute_paths(self):
        p = self.patch_file()
        self.assertEqual(patches.resolve(str(p)), p.resolve())
        self.assertIsNone(patches.resolve(str(self.tmp / "nope.patch")))

    def test_a_directory_is_not_a_patch(self):
        self.assertIsNone(patches.resolve(str(self.tmp)))

    def test_a_relative_path_is_found_in_the_repo_root_even_when_the_cwd_is_elsewhere(self):
        """入队后配置被快照成 run_specs/*.json，原配置位置丢了；runner 的当前目录也不一定是仓库根。"""
        old = os.getcwd()
        os.chdir(self.tmp)                                   # cwd 里没有 README.md
        self.addCleanup(os.chdir, old)
        self.assertFalse((self.tmp / "README.md").exists())
        self.assertEqual(patches.resolve("README.md"), (ROOT / "README.md").resolve())

    def test_relative_paths_are_tried_against_the_repo_root_then_the_cwd(self):
        self.assertIsNotNone(patches.resolve("README.md"), "仓库根下的相对路径")
        (self.tmp / "only_in_cwd.patch").write_text("x")
        old = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, old)
        self.assertEqual(patches.resolve("only_in_cwd.patch"), (self.tmp / "only_in_cwd.patch").resolve())

    def test_extra_roots(self):
        sub = self.tmp / "sub"
        sub.mkdir()
        (sub / "x.patch").write_text("x")
        self.assertIsNone(patches.resolve("x.patch"))
        self.assertEqual(patches.resolve("x.patch", [sub]), (sub / "x.patch").resolve())

    def test_tilde_is_expanded(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            (self.tmp / "h.patch").write_text("x")
            self.assertEqual(patches.resolve("~/h.patch"), (self.tmp / "h.patch").resolve())


class SnapshotTest(Base):
    def cfg(self, *refs):
        return {"sysctl_nodes": [{"param": f"n{i}", "patch": str(p)} for i, p in enumerate(refs)]}

    def test_the_file_is_copied_with_its_hash_and_who_uses_it(self):
        p = self.patch_file()
        (entry,) = patches.snapshot(self.cfg(p), self.run_dir)
        self.assertEqual(entry["sha256"], hashlib.sha256(p.read_bytes()).hexdigest())
        self.assertEqual(entry["bytes"], p.stat().st_size)
        self.assertEqual(entry["used_by"], ["sysctl_nodes.n0"])
        self.assertEqual(entry["snapshot"], "patches/01_a.patch")
        self.assertEqual((self.run_dir / entry["snapshot"]).read_bytes(), p.read_bytes())

    def test_the_snapshot_survives_the_original_changing_or_disappearing(self):
        p = self.patch_file(text="v1\n")
        (entry,) = patches.snapshot(self.cfg(p), self.run_dir)
        p.write_text("v2\n")
        self.assertEqual((self.run_dir / entry["snapshot"]).read_text(), "v1\n")
        self.assertNotEqual(hashlib.sha256(p.read_bytes()).hexdigest(), entry["sha256"], "哈希记的是当时的内容")

    def test_one_patch_used_by_several_switches_is_stored_once_and_lists_them_all(self):
        p = self.patch_file()
        cfg = {"sysctl_nodes": [{"param": "a", "patch": str(p)}, {"param": "b", "patch": str(p)}],
               "vendor_hooks": {"vendor_hook_b": {"patch": str(p)}}}
        (entry,) = patches.snapshot(cfg, self.run_dir)
        self.assertEqual(entry["used_by"], ["sysctl_nodes.a", "sysctl_nodes.b", "vendor_hooks.vendor_hook_b"])
        self.assertEqual(len(list((self.run_dir / "patches").iterdir())), 1)

    def test_two_different_paths_with_identical_content_share_one_snapshot_file(self):
        a, b = self.patch_file("a.patch", "same\n"), self.patch_file("b.patch", "same\n")
        entries = patches.snapshot(self.cfg(a, b), self.run_dir)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["snapshot"], entries[1]["snapshot"])
        self.assertEqual(entries[0]["sha256"], entries[1]["sha256"])
        self.assertEqual(len(list((self.run_dir / "patches").iterdir())), 1)

    def test_different_content_gets_separate_numbered_files(self):
        a, b = self.patch_file("a.patch", "one\n"), self.patch_file("b.patch", "two\n")
        entries = patches.snapshot(self.cfg(a, b), self.run_dir)
        self.assertEqual([e["snapshot"] for e in entries], ["patches/01_a.patch", "patches/02_b.patch"])

    def test_a_missing_file_is_recorded_not_raised(self):
        (entry,) = patches.snapshot(self.cfg(self.tmp / "gone.patch"), self.run_dir)
        self.assertTrue(entry["missing"])
        self.assertEqual(entry["used_by"], ["sysctl_nodes.n0"])
        self.assertNotIn("sha256", entry)
        self.assertFalse((self.run_dir / "patches").exists(), "没东西可存就不建目录")

    def test_one_missing_does_not_stop_the_others(self):
        ok = self.patch_file()
        entries = patches.snapshot(self.cfg(self.tmp / "gone.patch", ok), self.run_dir)
        self.assertEqual([bool(e.get("missing")) for e in entries], [True, False])

    def test_an_oversized_file_is_skipped_with_a_reason(self):
        big = self.tmp / "big.bin"
        big.write_bytes(b"x" * 1024)
        with mock.patch.object(patches, "MAX_BYTES", 100):
            (entry,) = patches.snapshot(self.cfg(big), self.run_dir)
        self.assertIn("超过", entry["skipped"])
        self.assertNotIn("snapshot", entry)

    def test_unsafe_file_names_are_sanitised(self):
        p = self.patch_file("we ird;name$(x).patch")
        (entry,) = patches.snapshot(self.cfg(p), self.run_dir)
        self.assertRegex(entry["snapshot"], r"^patches/01_[A-Za-z0-9._-]+$")
        self.assertTrue((self.run_dir / entry["snapshot"]).is_file())

    def test_no_references_means_nothing_is_created(self):
        self.assertEqual(patches.snapshot({"sysctl_nodes": [{"param": "a"}]}, self.run_dir), [])
        self.assertFalse((self.run_dir / "patches").exists())

    def test_summary_lines_say_what_happened_for_each_kind(self):
        p = self.patch_file()
        lines = patches.summary_lines(patches.snapshot(self.cfg(p, self.tmp / "gone.patch"), self.run_dir))
        self.assertIn("sha256=", lines[0])
        self.assertIn("patches/01_a.patch", lines[0])
        self.assertIn("找不到", lines[1])
        self.assertIn("没有快照", lines[1])


class ValidateAcceptsTheFieldsTest(Base):
    def test_description_and_patch_are_accepted_on_sysctl_nodes_and_vendor_hooks(self):
        cfg = {"config_version": 2, "config": {
            "exp_ctx": {"exp_name": "t", "platform": "linux"}, "backend": {"name": "idle", "config": {}},
            "sysctl_nodes": [{"param": "a", "path": "/p", "expected": "1", "description": "说明", "patch": "patches/a.patch"}],
            "vendor_hooks": {"vendor_hook_b": {"description": "绑核", "patch": "patches/m.patch"}}}, "sample_config": {}}
        validate_config(cfg)

    def test_a_non_string_patch_is_rejected(self):
        cfg = {"config_version": 2, "config": {
            "exp_ctx": {"exp_name": "t", "platform": "linux"}, "backend": {"name": "idle", "config": {}},
            "sysctl_nodes": [{"param": "a", "path": "/p", "expected": "1", "patch": ["x"]}]}, "sample_config": {}}
        with self.assertRaises(ConfigError) as c:
            validate_config(cfg)
        self.assertIn("patch", str(c.exception))


class ValidatePrintsThemTest(Base):
    def lines(self, cfg):
        from exp_framework import modes
        return "\n".join(modes.describe(cfg))

    def cfg(self, *paths):
        return {"config_version": 2, "config": {"exp_ctx": {"exp_name": "t", "platform": "linux"},
                                                "backend": {"name": "idle", "config": {}}, "platform": OFF,
                                                "sysctl_nodes": [{"param": f"n{i}", "path": "/p", "expected": "1", "patch": str(p)}
                                                                 for i, p in enumerate(paths)]},
                "sample_config": {"enabled": False}}

    def test_tells_you_before_running_whether_each_patch_can_be_found(self):
        out = self.lines(self.cfg(self.patch_file(), self.tmp / "gone.patch"))
        self.assertIn("补丁: 2 个", out)
        self.assertIn("找到", out)
        self.assertIn("⚠ 现在找不到", out)
        self.assertIn("← sysctl_nodes.n1", out)

    def test_no_patch_line_when_there_are_none(self):
        self.assertNotIn("补丁:", self.lines(self.cfg()))


class ArtifactsTest(Base):
    def test_patch_snapshots_are_classified_as_config_not_left_unclaimed(self):
        from exp_framework.experiment import artifacts
        self.assertEqual(artifacts.FRAMEWORK_OUTPUTS["patches/*"], "config")
        p = self.patch_file()
        patches.snapshot({"sysctl_nodes": [{"param": "a", "patch": str(p)}]}, self.run_dir)
        (self.run_dir / "run_manifest.json").write_text("{}")
        idx = artifacts.build_index(self.run_dir)
        roles = {f["path"]: f["role"] for f in idx["files"]}
        self.assertEqual(roles["patches/01_a.patch"], "config")
        self.assertEqual(idx["counts"]["unclassified"], 0, "没有无人认领的文件")


class EndToEndTest(Base):
    """完整 runner：配置里的 patch 在运行后留在运行目录里，manifest.patches 有哈希，artifacts.json 归类正确。"""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, with_path(make_fake_bin_dir(self.tmp), {
            "FAKE_SUDO_NOPASSWD": "1", "FAKE_LOG": str(self.tmp / "calls.jsonl"), "XDG_CACHE_HOME": str(self.tmp / "cache")}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_one(self, cfg):
        import exp_framework.utils.exp_lock as lockmod
        from exp_framework.experiment import runner
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "hist.json"
        spec = self.tmp / "s.json"
        spec.write_text(json.dumps(cfg))
        lockmod.exp_lock_enqueue("linux", "here", {"exp_id": "e", "out_base": str(self.tmp / "runs"),
                                                   "run_dir": str(self.tmp / "runs" / "e"), "config_path": str(spec)})
        lockmod.exp_lock_stamp_head("linux", "here", os.getpid())
        err = io.StringIO()
        with mock.patch.object(runner.signal, "signal"), mock.patch("sys.stderr", err):
            rc = runner.main(["--serial", "here", "--claim-key", "linux:here"])
        item = next(r for r in lockmod.exp_lock_get("linux", "here")["runs"] if r["exp_id"] == "e")
        return rc, item, self.tmp / "runs" / "e", err.getvalue()

    def cfg(self, *paths):
        node = self.tmp / "node"
        node.write_text("old\n")
        c = {"config_version": 2, "config": {
            "exp_ctx": {"exp_name": "t", "platform": "linux", "serial": "here"}, "transport": {"name": "local"},
            "backend": {"name": "idle", "config": {"duration_s": 1}}, "platform": OFF,
            "sysctl_nodes": [{"param": f"n{i}", "path": str(node), "expected": "new", "description": f"开关 {i}", "patch": str(p)}
                             for i, p in enumerate(paths)] or [{"param": "n", "path": str(node), "expected": "new"}]},
             "sample_config": {"enabled": False}}
        return c

    def test_a_real_run_keeps_the_patch_and_records_its_hash(self):
        p = self.patch_file(text="the patch\n")
        rc, item, run_dir, err = self.run_one(self.cfg(p))
        self.assertEqual((rc, item["state"]), (0, "done"), item.get("outcome"))
        m = json.loads((run_dir / "run_manifest.json").read_text())
        (entry,) = m["patches"]
        self.assertEqual(entry["sha256"], hashlib.sha256(b"the patch\n").hexdigest())
        self.assertEqual(entry["used_by"], ["sysctl_nodes.n0"])
        self.assertEqual((run_dir / entry["snapshot"]).read_text(), "the patch\n")
        self.assertIn("补丁快照 1 个", err)
        idx = json.loads((run_dir / "artifacts.json").read_text())
        role = {f["path"]: f["role"] for f in idx["files"]}
        self.assertEqual(role[entry["snapshot"]], "config", "补丁快照是输入的一部分，不该是 other / 无人认领")

    def test_the_config_copy_in_the_manifest_still_carries_description_and_patch(self):
        p = self.patch_file()
        _, _, run_dir, _ = self.run_one(self.cfg(p))
        node = json.loads((run_dir / "run_manifest.json").read_text())["config"]["sysctl_nodes"][0]
        self.assertEqual((node["description"], node["patch"]), ("开关 0", str(p)))

    def test_a_missing_patch_does_not_fail_the_run_but_is_said_out_loud(self):
        rc, item, run_dir, err = self.run_one(self.cfg(self.tmp / "gone.patch"))
        self.assertEqual((rc, item["state"]), (0, "done"), item.get("outcome"))
        (entry,) = json.loads((run_dir / "run_manifest.json").read_text())["patches"]
        self.assertTrue(entry["missing"])
        self.assertIn("找不到", err)
        self.assertFalse((run_dir / "patches").exists())

    def test_a_snapshot_that_blows_up_never_fails_the_run(self):
        """追溯信息不该中止一次昂贵的实验：快照函数抛任何异常，实验照常跑完，只在日志里说一声。"""
        p = self.patch_file()
        with mock.patch.object(patches, "snapshot", side_effect=OSError("disk full")):
            rc, item, run_dir, err = self.run_one(self.cfg(p))
        self.assertEqual((rc, item["state"]), (0, "done"), item.get("outcome"))
        self.assertIn("补丁快照失败（不影响实验）", err)
        self.assertIn("disk full", err)
        self.assertNotIn("patches", json.loads((run_dir / "run_manifest.json").read_text()))

    def test_a_config_without_patches_has_no_patches_key_and_no_directory(self):
        _, _, run_dir, _ = self.run_one(self.cfg())
        self.assertNotIn("patches", json.loads((run_dir / "run_manifest.json").read_text()))
        self.assertFalse((run_dir / "patches").exists())


if __name__ == "__main__":
    unittest.main()
