"""特权按需（experiment/privilege.py + local/ssh 的“无特权”模式 + runner/modes 的入口）。

无特权环境用 fake_bins 的假 sudo 造：没设 FAKE_SUDO_NOPASSWD 时 `sudo -n` 失败（需要密码），本机用户又不是 root。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from fake_bins import make_fake_bin_dir, with_path  # noqa: E402
from exp_framework import transport  # noqa: E402
from exp_framework.experiment import privilege  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

OFF = {"cpu_governor": "", "no_turbo": ""}
NODE = {"param": "swappiness", "path": "/proc/sys/vm/swappiness", "expected": "60"}


def cfg(platform="linux", backend="idle", plat=None, sample=None, **conf):
    c = {"exp_ctx": {"exp_name": "t", "platform": platform}, "backend": {"name": backend, "config": {}}, **conf}
    if plat is not None:
        c["platform"] = plat
    return {"config_version": 2, "config": c, "sample_config": {"enabled": False} if sample is None else sample}


class NeedsRootTest(unittest.TestCase):
    def test_read_only_sampling_with_cpu_locking_turned_off_needs_nothing(self):
        for sample in ({"vmstat": {}}, {"vmstat": {}, "buddyinfo": {}}, {"counters": {}}, {"cpufreq": {}}, {"thermal": {}}):
            with self.subTest(sample=sorted(sample)):
                self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample=sample)), [])

    def test_the_linux_platform_defaults_do_need_it_because_they_lock_the_cpu(self):
        r = privilege.needs_root(cfg(sample={"vmstat": {}}))
        self.assertEqual(len(r), 1)
        self.assertIn("平台 linux", r[0])
        self.assertIn("置为空串", r[0], "要告诉用户怎么关掉")

    def test_each_state_changing_block_needs_it_and_says_which(self):
        for key, val, word in (("sysctl_nodes", [NODE], "sysctl_nodes"), ("zram", {"disksize": 1}, "zram"),
                               ("vendor_hooks", {"m": {}}, "vendor_hooks")):
            with self.subTest(block=key):
                r = privilege.needs_root(cfg(plat=OFF, sample={"vmstat": {}}, **{key: val}))
                self.assertEqual(len(r), 1)
                self.assertIn(word, r[0])

    def test_restart_needs_it(self):
        r = privilege.needs_root(cfg(plat=OFF, sample={"vmstat": {}}, precondition={"mode": "once", "restart": True}))
        self.assertEqual(r, ["precondition.restart（重启设备）"])
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"vmstat": {}}, precondition={"mode": "once"})), [])

    def test_a_sampler_that_is_not_known_to_be_readable_by_everyone_needs_it(self):
        """pagetypeinfo 在有的内核上只有 root 能读（本机实测），所以保持默认“需要”。"""
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"pagetypeinfo": {}})), ["采样器 pagetypeinfo"])

    def test_only_enabled_samplers_count(self):
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"pagetypeinfo": {"enabled": False}, "vmstat": {}})), [])
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"enabled": False, "pagetypeinfo": {}})), [])

    def test_a_backend_with_the_conservative_default_needs_it(self):
        r = privilege.needs_root(cfg(plat=OFF, backend="readahead", sample={"vmstat": {}}))
        self.assertIn("后端 readahead", r)

    def test_idle_and_prepare_only_backends_need_nothing(self):
        for b in ("idle", "prepare_only"):
            self.assertEqual(privilege.needs_root(cfg(plat=OFF, backend=b, sample={})), [], b)

    def test_android_platforms_say_so(self):
        r = privilege.needs_root(cfg(platform="pixel", backend="prepare_only", sample={}))
        self.assertTrue(any("平台 pixel" in x for x in r), r)

    def test_all_reasons_are_listed_not_just_the_first(self):
        r = privilege.needs_root(cfg(sample={"pagetypeinfo": {}}, sysctl_nodes=[NODE]))
        self.assertEqual(len(r), 3, r)

    def test_explain_line(self):
        self.assertIn("需要 root: 否", privilege.explain_line([]))
        self.assertEqual(privilege.explain_line(["a", "b"]), "需要 root: 是 —— a；b")

    def test_refusal_names_the_reasons_and_the_way_out(self):
        text = privilege.refusal(["sysctl_nodes（写内核节点）：1 项"], "local", "sudo: a password is required")
        for part in ("需要 root", "local", "sudo: a password is required", "sysctl_nodes", "NOPASSWD", "password_file", "只读采样器"):
            self.assertIn(part, text)


class SharedKeyAndDefaultsTest(unittest.TestCase):
    """同一个配置键可以由多个采样器类共用（vmstat：起止快照 + 周期采样）。只要有一个需要 root，这个键就需要；
    没声明 requires_root 的一律按“需要”。临时注册的假采样器在测试结束时从全局注册表里按名字撤掉。"""

    def fake(self, name, key, **attrs):
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY, Sampler, register_sampler
        cls = type(f"Fake_{name}", (Sampler,), {"name": name, "config_key": key,
                                                "start": lambda self: None, "stop": lambda self: None, **attrs})
        register_sampler(cls)
        self.addCleanup(SAMPLER_REGISTRY.pop, name, None)
        return cls

    def test_a_python_sampler_that_never_declared_it_is_treated_as_needing_root(self):
        self.fake("fakes", "fakes")
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"fakes": {}})), ["采样器 fakes"])

    def test_declaring_false_makes_it_not_needed(self):
        self.fake("fakes", "fakes", requires_root=False)
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"fakes": {}})), [])

    def test_one_needing_class_among_several_sharing_a_key_makes_the_key_need_root_in_either_order(self):
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY
        a = self.fake("fa", "shared", requires_root=False)
        b = self.fake("fb", "shared", requires_root=True)
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"shared": {}})), ["采样器 shared"])
        # 顺序反过来也一样：不能只看第一个或最后一个类
        SAMPLER_REGISTRY.pop("fa"), SAMPLER_REGISTRY.pop("fb")
        from exp_framework.experiment.sampler import register_sampler
        register_sampler(b)
        register_sampler(a)
        self.assertEqual(privilege.needs_root(cfg(plat=OFF, sample={"shared": {}})), ["采样器 shared"])
        self.assertEqual(sorted(c.__name__ for c in SAMPLER_REGISTRY.values() if c.config_key == "shared"), ["Fake_fa", "Fake_fb"])


class AdbIsUntouchedTest(unittest.TestCase):
    """adb 的特权探测一行都不能变：拿不到 root 仍然直接抛错，绝不降级。"""

    def test_adb_is_not_privilege_optional_while_local_and_ssh_are(self):
        self.assertFalse(transport.create_transport("adb").privilege_optional)
        self.assertTrue(transport.create_transport("local").privilege_optional)
        self.assertTrue(transport.create_transport("ssh").privilege_optional)

    def test_a_failed_adb_probe_raises_even_for_a_config_that_needs_nothing(self):
        adb = transport.create_transport("adb")
        transport.bind("SER", adb)
        with mock.patch.object(type(adb), "ensure_privilege", side_effect=RuntimeError("no privilege mode available")):
            with self.assertRaises(RuntimeError):
                transport.ensure_privilege_if_possible("SER")
        self.assertFalse(hasattr(adb, "_mode") and adb._mode.get("SER") == "none")

    def test_adb_success_returns_none_and_is_not_marked_none(self):
        adb = transport.create_transport("adb")
        transport.bind("SER", adb)
        with mock.patch.object(type(adb), "ensure_privilege"):
            self.assertIsNone(transport.ensure_privilege_if_possible("SER"))


class DeclarationsTest(unittest.TestCase):
    def test_only_the_verified_readable_samplers_and_two_idle_backends_say_false(self):
        from exp_framework.experiment.experiment import REGISTRY
        from exp_framework.experiment.validation import sampler_config_keys
        samplers = {k: all(not getattr(c, "requires_root", True) for c in cs) for k, cs in sampler_config_keys().items()}
        self.assertEqual({k for k, v in samplers.items() if v}, {"vmstat", "buddyinfo", "counters", "cpufreq", "thermal", "meminfo", "zram_mp"})
        self.assertEqual({n for n, c in REGISTRY.items() if not getattr(c, "requires_root", True)}, {"idle", "prepare_only"})

    def test_the_manifest_vocabulary_accepts_it_and_rejects_a_non_boolean(self):
        from exp_framework.experiment import manifest as mf
        d = Path(tempfile.mkdtemp(prefix="expf_rr_"))
        self.addCleanup(shutil.rmtree, d, True)
        (d / "p").mkdir()
        (d / "p" / "run.sh").write_text("#!/bin/sh\n")
        (d / "p" / "backend.json").write_text('{"requires_root": false}')
        self.assertFalse(mf.load_manifest(d / "p", "backend").requires_root)
        (d / "p" / "backend.json").write_text("{}")
        self.assertTrue(mf.load_manifest(d / "p", "backend").requires_root, "没写 = 需要")
        (d / "p" / "backend.json").write_text('{"requires_root": "no"}')
        with self.assertRaises(mf.ManifestError) as c:
            mf.load_manifest(d / "p", "backend")
        self.assertIn("requires_root 必须是布尔", str(c.exception))

    def test_packaged_classes_expose_it_as_a_class_attribute(self):
        from exp_framework.experiment.validation import sampler_config_keys
        packaged = [c for c in sampler_config_keys()["vmstat"] if getattr(c, "manifest", None) is not None]
        self.assertTrue(packaged)
        self.assertFalse(packaged[0].requires_root)


@unittest.skipIf(os.geteuid() == 0, "root 下总有特权，无法造出无特权场景")
class NoPrivilegeLocalTest(unittest.TestCase):
    """本机传输：不是 root 且 sudo -n 失败。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_priv_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(os.environ, with_path(make_fake_bin_dir(self.tmp), {"FAKE_LOG": str(self.tmp / "calls.jsonl")}))
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("FAKE_SUDO_NOPASSWD", None)
        self.t = transport.create_transport("local")
        transport.bind("here", self.t)

    def test_the_strict_probe_still_raises_exactly_as_before(self):
        with self.assertRaises(RuntimeError) as c:
            transport.ensure_privilege("here")
        self.assertIn("no privilege mode available", str(c.exception))

    def test_the_tolerant_probe_returns_the_reason_and_remembers_none_mode(self):
        why = transport.ensure_privilege_if_possible("here")
        self.assertIn("sudo", why)
        self.assertFalse(transport.has_privilege("here"))
        self.assertEqual(self.t._mode["here"], "none")

    def test_in_none_mode_a_root_command_runs_as_the_current_user_without_sudo(self):
        transport.ensure_privilege_if_possible("here")
        out = transport.shell_root("here", "id -u", timeout_s=10)
        self.assertEqual(out.strip(), str(os.geteuid()))
        log = (self.tmp / "calls.jsonl")
        sudo_calls = [json.loads(ln) for ln in log.read_text().splitlines() if '"sudo"' in ln] if log.exists() else []
        # 只有探测那一次 sudo -n true；之后 shell_root 没有再调 sudo
        self.assertEqual(len(sudo_calls), 1, sudo_calls)

    def test_a_working_sudo_still_gives_privilege(self):
        os.environ["FAKE_SUDO_NOPASSWD"] = "1"
        self.assertIsNone(transport.ensure_privilege_if_possible("here"))
        self.assertTrue(transport.has_privilege("here"))
        self.assertEqual(self.t._mode["here"], "sudo")

    def test_read_only_sampling_runs_to_the_end_without_privilege(self):
        """端到端：完整 runner，linux 平台 + local 传输 + idle + vmstat，没有任何特权。"""
        import exp_framework.utils.exp_lock as lockmod
        from exp_framework.experiment import runner
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "hist.json"
        c = cfg(plat=OFF, backend="idle", sample={"cycle_sample": {"interval_s": 1}, "vmstat": {"keys": ["nr_free_pages"]}})
        c["config"]["backend"] = {"name": "idle", "config": {"duration_s": 3}}
        c["config"]["exp_ctx"]["serial"] = "here"
        c["config"]["transport"] = {"name": "local"}
        spec = self.tmp / "s.json"
        spec.write_text(json.dumps(c))
        lockmod.exp_lock_enqueue("linux", "here", {"exp_id": "e", "out_base": str(self.tmp / "runs"),
                                                   "run_dir": str(self.tmp / "runs" / "e"), "config_path": str(spec)})
        lockmod.exp_lock_stamp_head("linux", "here", os.getpid())
        err = io.StringIO()
        with mock.patch.object(runner.signal, "signal"), mock.patch("sys.stderr", err):
            rc = runner.main(["--serial", "here", "--claim-key", "linux:here"])
        item = next(r for r in lockmod.exp_lock_get("linux", "here")["runs"] if r["exp_id"] == "e")
        self.assertEqual((rc, item["state"], item["outcome"]["reason_code"]), (0, "done", "ok"), item.get("outcome"))
        self.assertIn("没有 root / 免密 sudo，以普通用户运行", err.getvalue())
        rows = (self.tmp / "runs" / "e" / "vmstat_samples.csv").read_text().splitlines()
        self.assertGreaterEqual(len(rows), 3)
        self.assertEqual(rows[0], "host_ts,nr_free_pages")

    def test_a_config_that_needs_root_stops_before_touching_anything(self):
        import exp_framework.utils.exp_lock as lockmod
        from exp_framework.experiment import runner
        lockmod.CURSOR_FILE = self.tmp / "run_cursor.json"
        lockmod.LOCK_FILE = self.tmp / "run_cursor.json.lock"
        lockmod.HISTORY_FILE = self.tmp / "hist.json"
        node = self.tmp / "node"
        node.write_text("old\n")
        c = cfg(plat=OFF, sample={"vmstat": {}}, sysctl_nodes=[{"param": "n", "path": str(node), "expected": "new"}])
        c["config"]["exp_ctx"]["serial"] = "here"
        c["config"]["transport"] = {"name": "local"}
        spec = self.tmp / "s.json"
        spec.write_text(json.dumps(c))
        lockmod.exp_lock_enqueue("linux", "here", {"exp_id": "x", "out_base": str(self.tmp / "runs"),
                                                   "run_dir": str(self.tmp / "runs" / "x"), "config_path": str(spec)})
        lockmod.exp_lock_stamp_head("linux", "here", os.getpid())
        # 直接调 run_with_config 并给一个 4 秒后自动置位的 stop_event：万一回归成“不拦截”，runner 会往下跑很久，
        # 这样 4 秒后它会被停掉，测试以一个清晰的断言失败结束，而不是挂到整个测试被外层超时杀掉、什么信息都没有。
        stop = threading.Event()
        timer = threading.Timer(4.0, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(RuntimeError) as ctx:
            runner.run_with_config("here", "linux:here", stop)
        msg = str(ctx.exception)
        self.assertIn("这份配置需要 root", msg)
        self.assertIn("sysctl_nodes", msg)
        self.assertIn("NOPASSWD", msg)
        self.assertEqual(node.read_text(), "old\n", "在改任何东西之前就停了")

    def test_check_and_apply_use_the_same_decision(self):
        from exp_framework import modes
        read_only = cfg(plat=OFF, sample={"vmstat": {}})
        self.assertIsNone(modes._privilege({**read_only, "config": {**read_only["config"], "exp_ctx": {"exp_name": "t", "platform": "linux", "serial": "here"},
                                                                    "transport": {"name": "local"}}}, "here"))
        write = cfg(plat=OFF, sample={"vmstat": {}}, sysctl_nodes=[NODE])
        write["config"]["transport"] = {"name": "local"}
        why = modes._privilege(write, "here")
        self.assertIn("这份配置需要 root", why)
        self.assertIn("sysctl_nodes", why)


class ValidatePrintsItTest(unittest.TestCase):
    def lines(self, c):
        from exp_framework import modes
        return "\n".join(modes.describe(c))

    def test_validate_says_whether_root_is_needed_and_why(self):
        self.assertIn("需要 root: 否", self.lines(cfg(plat=OFF, sample={"vmstat": {}})))
        out = self.lines(cfg(plat=OFF, sample={"vmstat": {}}, sysctl_nodes=[NODE]))
        self.assertIn("需要 root: 是", out)
        self.assertIn("sysctl_nodes", out)


if __name__ == "__main__":
    unittest.main()
