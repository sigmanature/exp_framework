"""内置 linux 平台：声明、校验的每一道关口，以及经完整 runner 在 local / ssh 传输上端到端跑通。

端到端读的是这台机器真实的 /proc/vmstat（只读）；特权用测试里的假 sudo（本机直接执行，不真的提权）；
ssh 用假 ssh 可执行文件（见 fake_bins.py），所以 ssh 的命令行构造、特权、scp 都走了真路径。
"""
from __future__ import annotations

import csv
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

import exp_framework.platform  # noqa: E402,F401
import exp_framework.utils.exp_lock as lockmod  # noqa: E402
from fake_bins import make_fake_bin_dir, with_path  # noqa: E402
from exp_framework import transport  # noqa: E402
from exp_framework.experiment import runner  # noqa: E402
from exp_framework.experiment.platform import PLATFORM_REGISTRY, create_platform  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

P = "linux"


def _cfg(*, serial=None, transport_block=None, platform_block=None, backend="idle",
         backend_config=None, sample=None, **conf):
    ctx = {"exp_name": "t", "platform": P}
    if serial:
        ctx["serial"] = serial
    base = {"exp_ctx": ctx,
            "backend": {"name": backend, "config": backend_config or {}}}
    if transport_block is not None:
        base["transport"] = transport_block
    if platform_block is not None:
        base["platform"] = platform_block
    base.update(conf)
    return {"config_version": 2, "config": base, "sample_config": sample if sample is not None else {"vmstat": {}}}


def _errors(cfg):
    try:
        validate_config(cfg)
    except ConfigError as exc:
        return str(exc)
    return ""


class DeclarationTest(unittest.TestCase):
    def test_it_is_registered_with_ssh_first_then_local_on_a_linux_target(self):
        cls = PLATFORM_REGISTRY[P]
        self.assertEqual((cls.transports, cls.target_os), (("ssh", "local"), "linux"))
        self.assertTrue(cls.description)

    def test_its_settings_are_declared_so_a_typo_or_an_android_only_key_is_reported(self):
        self.assertEqual(set(PLATFORM_REGISTRY[P].declared_params()),
                         {"reboot_entry", "reboot_settle_s", "cpu_governor", "no_turbo"})
        err = _errors(_cfg(platform_block={"cooldown": True}))          # pixel 的键，Linux 上没有
        self.assertIn("未知参数 'cooldown'", err)
        err = _errors(_cfg(platform_block={"cpu_govenor": "performance"}))
        self.assertIn("是不是 'cpu_governor'", err)
        self.assertEqual(_errors(_cfg(platform_block={})), "")
        self.assertEqual(_errors(_cfg(platform_block={"cpu_governor": "", "no_turbo": ""})), "")

    def test_an_empty_declaration_gets_a_readable_error_instead_of_an_empty_list(self):
        from exp_framework.experiment import manifest as mf
        errs = mf.check_values({}, {"x": 1}, "config.platform(demo)")
        self.assertIn("它没有任何可配置的参数", errs[0])
        self.assertNotIn("已声明: []", errs[0])

    def test_with_cpu_locking_turned_off_it_does_nothing_to_the_machine_on_its_own(self):
        """默认会按 cpu_governor / no_turbo 固定 CPU 状态（别的会话加的）；两项都置空就回到“什么都不碰”。"""
        plat = create_platform(P, {"cpu_governor": "", "no_turbo": ""}, {}, "u@h", Path("/nonexistent"), mock.Mock())
        with mock.patch("exp_framework.transport.run", side_effect=AssertionError("不该碰设备")), \
                mock.patch("exp_framework.transport.shell", side_effect=AssertionError("不该碰设备")), \
                mock.patch("exp_framework.transport.shell_root", side_effect=AssertionError("不该碰设备")):
            self.assertEqual(plat.prepare_device(), {})
            plat.after_nodes_applied([{"param": "x", "path": "/proc/x", "expected": "1"}])
            plat.teardown()
            self.assertEqual(plat.device_residuals("u@h"), [])
            self.assertIsNone(plat.boot_cmdline([]))


class ValidationTest(unittest.TestCase):
    def test_ssh_is_the_default_and_both_ssh_and_local_validate(self):
        self.assertEqual(_errors(_cfg()), "")
        self.assertEqual(_errors(_cfg(transport_block={"name": "ssh", "port": 2200})), "")
        self.assertEqual(_errors(_cfg(transport_block={"name": "local"})), "")

    def test_adb_is_refused_with_the_reason(self):
        err = _errors(_cfg(transport_block={"name": "adb"}))
        self.assertIn("不支持传输 'adb'", err)

    def test_android_only_samplers_and_backends_are_refused_before_anything_runs(self):
        for key in ("simpleperf", "power", "tasktime"):     # logcat 不是用户可配的键：由后端解析出的包自动触发，Linux 上不会出现
            with self.subTest(sampler=key):
                err = _errors(_cfg(sample={key: {}}))
                self.assertIn("目标系统不匹配", err)
                self.assertIn(f"采样器 {key!r}", err)
                self.assertIn("'linux'", err)
        for backend, bcfg in (("memstress", {}), ("douyin_swipe", {}),
                              ("frag_ab", {}), ("madvise_pagout", {"mode": "4k"})):
            with self.subTest(backend=backend):
                err = _errors(_cfg(backend=backend, backend_config=bcfg))
                self.assertIn(f"后端 {backend!r} 需要目标系统", err)

    def test_generic_samplers_and_backends_are_accepted(self):
        for key in ("vmstat", "buddyinfo", "counters", "thermal", "pagetypeinfo", "cpufreq", "drop_caches"):
            with self.subTest(sampler=key):
                self.assertNotIn("目标系统不匹配", _errors(_cfg(sample={key: {}})))
        for backend in ("idle", "prepare_only"):
            with self.subTest(backend=backend):
                self.assertEqual(_errors(_cfg(backend=backend, sample={})), "")

    def test_restart_precondition_is_accepted_because_the_linux_platform_declares_it_can_reboot(self):
        self.assertTrue(PLATFORM_REGISTRY[P].supports_restart)
        self.assertEqual(_errors(_cfg(precondition={"mode": "once", "restart": True})), "")
        self.assertEqual(_errors(_cfg()), "")

    def test_a_non_android_platform_that_cannot_reboot_is_refused_with_the_reason(self):
        """restart 的规则是平台自己声明：非安卓且没声明 supports_restart 的平台，写了会在校验阶段报错。"""
        from exp_framework.experiment.platform import Platform, register_platform

        @register_platform("tmp_norestart")
        class NoRestart(Platform):
            transports = ("ssh",)
            target_os = "linux"
        try:
            cfg = _cfg(precondition={"mode": "once", "restart": True})
            cfg["config"]["exp_ctx"]["platform"] = "tmp_norestart"
            err = _errors(cfg)
            self.assertIn("config.precondition.restart 需要平台支持重启", err)
            self.assertIn("未声明 supports_restart", err)
        finally:
            PLATFORM_REGISTRY.pop("tmp_norestart", None)

    def test_restart_precondition_is_still_fine_on_android(self):
        cfg = _cfg(backend="prepare_only", precondition={"mode": "once", "restart": True}, sample={})
        cfg["config"]["exp_ctx"]["platform"] = "pixel"
        self.assertEqual(_errors(cfg), "")

    def test_sysctl_nodes_and_boot_params_are_accepted(self):
        cfg = _cfg(sysctl_nodes=[{"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"}],
                   boot_params=[{"param": "thp", "path": "/sys/kernel/mm/transparent_hugepage/enabled", "expected": "[madvise]"}])
        self.assertEqual(_errors(cfg), "")

    def test_the_shipped_starter_template_validates_and_runs_on_ssh_by_default(self):
        cfg = json.loads((ROOT / "config" / "linux_host_sample.json").read_text(encoding="utf-8"))
        self.assertEqual(_errors(cfg), "")
        self.assertEqual(cfg["config"]["exp_ctx"]["platform"], P)
        self.assertNotIn("transport", cfg["config"], "默认传输不写进模板")
        self.assertEqual(transport.transport_from_config(cfg), ("ssh", {}))


class BootParamsAreCheckedNeverRepairedTest(unittest.TestCase):
    """Linux 主机上框架不会改启动参数、也不会重启：boot_params 只是只读检查，不匹配就让实验中止。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_linux_bp_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        fake = make_fake_bin_dir(self.tmp)
        patcher = mock.patch.dict(os.environ, with_path(fake, {"FAKE_SUDO_NOPASSWD": "1", "FAKE_LOG": str(self.tmp / "calls.jsonl")}))
        patcher.start()
        self.addCleanup(patcher.stop)
        transport.use("local", "local", privilege=True)

    def test_a_mismatch_is_reported_and_nothing_is_written_or_rebooted(self):
        node = self.tmp / "thp_enabled"
        node.write_text("always [madvise] never\n")
        params = [{"param": "thp", "path": str(node), "expected": "[never]"},
                  {"param": "thp2", "path": str(node), "expected": "[madvise]", "contains": True}]
        plat = create_platform(P, {}, {}, "local", self.tmp, mock.Mock())
        results = plat.apply_boot_params(params)
        self.assertEqual([(r["param"], r["ok"]) for r in results], [("thp", False), ("thp2", True)])
        self.assertEqual(node.read_text(), "always [madvise] never\n", "只读：不能因为不匹配就去改它")
        self.assertFalse(plat.boot_params_after_prepare)
        calls = [json.loads(line) for line in (self.tmp / "calls.jsonl").read_text().splitlines()]
        self.assertFalse([c for c in calls if "reboot" in json.dumps(c) or "fastboot" in json.dumps(c)])


class RunnerEndToEndTest(unittest.TestCase):
    """完整 runner 生命周期（认领 → 绑定传输 → 采样 → 收尾 → 放锁），平台 linux。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_linux_e2e_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "hist.json"
        self.fake = make_fake_bin_dir(self.tmp)
        self.log = self.tmp / "calls.jsonl"
        patcher = mock.patch.dict(os.environ, with_path(self.fake, {
            "FAKE_SUDO_NOPASSWD": "1", "FAKE_LOG": str(self.log), "XDG_CACHE_HOME": str(self.tmp / "cache")}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _enqueue(self, serial, cfg, exp_id):
        spec = self.tmp / "specs" / f"{exp_id}.json"
        spec.parent.mkdir(exist_ok=True)
        spec.write_text(json.dumps(cfg), encoding="utf-8")
        lockmod.exp_lock_enqueue(P, serial, {
            "exp_id": exp_id, "out_base": str(self.tmp / "runs"), "run_dir": str(self.tmp / "runs" / exp_id),
            "config_path": str(spec)})
        lockmod.exp_lock_stamp_head(P, serial, os.getpid())

    def _run(self, serial, cfg, exp_id="e"):
        self._enqueue(serial, cfg, exp_id)
        with mock.patch.object(runner.signal, "signal"):
            rc = runner.main(["--serial", serial, "--claim-key", f"{P}:{serial}"])
        item = next(r for r in lockmod.exp_lock_get(P, serial)["runs"] if r["exp_id"] == exp_id)
        return rc, item, self.tmp / "runs" / exp_id

    def _sample_cfg(self, serial, transport_block):
        cfg = _cfg(serial=serial, transport_block=transport_block, sample={
            "cycle_sample": {"interval_s": 1}, "vmstat": {"keys": ["nr_free_pages", "pgscan_direct"]}})
        cfg["config"]["backend"] = {"name": "idle", "config": {"duration_s": 3}}
        return cfg

    def _used_bins(self):
        return {json.loads(line).get("bin") for line in self.log.read_text().splitlines()}

    def _check_run(self, rc, item, run_dir, serial):
        self.assertEqual(rc, 0, item.get("outcome"))
        self.assertEqual((item["state"], item["outcome"]["reason_code"]), ("done", "ok"))
        manifest = json.loads((run_dir / "run_manifest.json").read_text("utf-8"))
        self.assertEqual((manifest["status"], manifest["serial"], manifest["workload_started"]),
                         ("finished", serial, False))
        self.assertEqual(manifest["config"]["exp_ctx"]["platform"], P)
        with open(run_dir / "vmstat_samples.csv", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertGreaterEqual(len(rows), 2, "idle 3 秒、每秒一次，至少几行")
        self.assertEqual(list(rows[0]), ["host_ts", "nr_free_pages", "pgscan_direct"])
        self.assertTrue(all(int(r["nr_free_pages"]) > 0 for r in rows), "读到的是这台机器真实的 /proc/vmstat")
        index = json.loads((run_dir / "artifacts.json").read_text("utf-8"))
        self.assertTrue(any(f["role"] == "sample" for f in index["files"]))

    def test_whole_lifecycle_over_the_local_transport(self):
        rc, item, run_dir = self._run("local", self._sample_cfg("local", {"name": "local"}))
        self._check_run(rc, item, run_dir, "local")
        self.assertNotIn("adb", self._used_bins(), "Linux 平台不能碰 adb")

    def test_whole_lifecycle_over_ssh_the_platform_default(self):
        rc, item, run_dir = self._run("tester@fakehost", self._sample_cfg("tester@fakehost", None))
        self._check_run(rc, item, run_dir, "tester@fakehost")
        used = self._used_bins()
        self.assertIn("ssh", used, "确实经 ssh 执行了命令，而不是悄悄回退到别的传输")
        self.assertNotIn("adb", used, "Linux 平台不能碰 adb")

    def test_unreachable_ssh_fails_the_item_with_device_lost(self):
        """连不上（这里是服务器只收密码而配置里没有 password_file）：runner 现在会先等设备上线（最多 300 秒，别的会话
        加的“掉线后等一等”），等不到才落 failed(device_lost)。测试把等待缩到 1 秒，验证落点和原因，不真的等 5 分钟。"""
        os.environ["FAKE_SSH_PASSWORD"] = "secret"
        self._enqueue("tester@fakehost", self._sample_cfg("tester@fakehost", None), "x")
        real_wait = transport.wait_online
        with mock.patch.object(runner.signal, "signal"), \
                mock.patch.object(transport, "wait_online",
                                  side_effect=lambda s, timeout_s=300, **kw: real_wait(s, timeout_s=1, poll_s=0.2, **kw)), \
                self.assertRaises(RuntimeError) as ctx:
            runner.main(["--serial", "tester@fakehost", "--claim-key", f"{P}:tester@fakehost"])
        self.assertIn("device_lost", str(ctx.exception))
        self.assertIn("transport=ssh", str(ctx.exception))
        item = next(r for r in lockmod.exp_lock_get(P, "tester@fakehost")["runs"] if r["exp_id"] == "x")
        self.assertEqual((item["state"], item["outcome"]["reason_code"]), ("failed", "device_lost"))
        self.assertFalse((self.tmp / "runs" / "x" / "run_manifest.json").exists() and
                         json.loads((self.tmp / "runs" / "x" / "run_manifest.json").read_text()).get("status") == "finished")
        self.assertNotIn("adb", self._used_bins())

    def test_the_sampler_session_ends_promptly_and_leaves_no_heartbeat_thread_behind(self):
        """以前周期采样结束要白等满 10 秒（心跳线程不响应本会话的停止），并且线程会一直活到进程退出。"""
        import threading
        import time
        t0 = time.monotonic()
        rc, item, run_dir = self._run("local", self._sample_cfg("local", {"name": "local"}))
        elapsed = time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 12, f"idle 3 秒的运行用了 {elapsed:.1f}s：采样会话收尾又在白等")
        self.assertEqual([t.name for t in threading.enumerate() if t.name.startswith("cycle_hb_")], [])


class RebootEntryCheck(unittest.TestCase):
    """grub-reboot 必须读回 next_entry：标题差一个空格时 GRUB 会静默回落。"""

    def _plat(self, entry):
        return create_platform(P, {"reboot_entry": entry, "reboot_settle_s": 0},
                               {}, "u@h", Path("/nonexistent"), mock.Mock())

    def _reboot(self, entry, next_entry):
        env = f"saved_entry=Foo\nnext_entry={next_entry}\n"

        def fake_root(serial, cmd, **kw):
            if cmd.startswith("grub-editenv"):
                return env
            return ""

        with mock.patch.object(transport, "shell_root", side_effect=fake_root), \
                mock.patch.object(transport, "is_online", side_effect=[False, True]):
            return self._plat(entry).reboot_device_and_wait("u@h")

    def test_matching_title_is_accepted(self):
        out = self._reboot("kexp: mmnew-knob (7.4,3G)",
                           "kexp: mmnew-knob (7.4,3G)")
        self.assertTrue(out["rebooted"])
        self.assertEqual(out["reboot_entry"], "kexp: mmnew-knob (7.4,3G)")

    def test_one_space_off_fails_fast(self):
        with self.assertRaisesRegex(RuntimeError, "grub-reboot 未生效"):
            self._reboot("kexp: mmnew-knob (7.4,3G)", "")

    def test_other_entry_fails_fast(self):
        with self.assertRaisesRegex(RuntimeError, "grub-reboot 未生效"):
            self._reboot("kexp: mmnew-knob (7.4,3G)",
                         "mmnew (mem 3G, no-GUI, experiment)")


if __name__ == "__main__":
    unittest.main()
