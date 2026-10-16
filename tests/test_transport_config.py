"""传输的绑定、配置（config.transport 名字加参数）、校验、目标系统匹配、插件传输、平台钩子、设备侧暂存目录。"""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework import modes, transport  # noqa: E402
from exp_framework.experiment import pyplugins  # noqa: E402
from exp_framework.experiment.platform import PLATFORM_REGISTRY, Platform, register_platform  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402
from exp_framework.transport import TRANSPORT_REGISTRY, TransportError  # noqa: E402


class LinuxHost(Platform):
    """测试用的 Linux 主机平台：支持 ssh / local，目标系统 linux。只在本模块的测试期间注册（见 setUpModule），
    不能留在全局注册表里——别的测试会遍历所有已注册平台。"""
    description = "test linux host"
    transports = ("ssh", "local")
    target_os = "linux"


def setUpModule():
    register_platform("tmp_linux_host")(LinuxHost)


def tearDownModule():
    PLATFORM_REGISTRY.pop("tmp_linux_host", None)


def _cfg(platform="pixel", transport_block=None, backend="prepare_only", sample=None, **conf):
    config = {"exp_ctx": {"exp_name": "t", "platform": platform}, "backend": {"name": backend, "config": {}}, **conf}
    if transport_block is not None:
        config["transport"] = transport_block
    return {"config_version": 2, "config": config, "sample_config": sample or {}}


def _errors(cfg) -> str:
    try:
        validate_config(cfg)
    except ConfigError as exc:
        return str(exc)
    return ""


class BindingTest(unittest.TestCase):
    def test_unbound_device_is_a_loud_error_that_says_what_to_do(self):
        with self.assertRaisesRegex(TransportError, r"设备 'X' 还没有绑定传输.*transport\.setup"):
            transport.shell("X", "echo hi")
        for fn in (transport.shell_root, transport.shell_cp, transport.is_online, transport.scratch_dir):
            with self.subTest(fn=fn.__name__), self.assertRaises(TransportError):
                fn("X", "echo hi") if fn not in (transport.is_online, transport.scratch_dir) else fn("X")

    def test_each_device_has_its_own_transport(self):
        transport.bind("a", transport.create_transport("adb"))
        transport.bind("b", transport.create_transport("local"))
        self.assertEqual((transport.scratch_dir("a"), transport.scratch_dir("b")), ("/data/local/tmp", "/tmp"))
        transport.unbind("a")
        with self.assertRaises(TransportError):
            transport.scratch_dir("a")
        self.assertEqual(transport.scratch_dir("b"), "/tmp")

    def test_top_level_functions_dispatch_to_the_bound_transport(self):
        transport.use("here", "local")
        self.assertEqual(transport.shell("here", "echo hi").strip(), "hi")
        self.assertEqual(transport.run("here", "echo hi").returncode, 0)
        self.assertTrue(transport.is_online("here"))

    def test_check_true_raises_called_process_error_like_subprocess(self):
        transport.use("here", "local")
        with self.assertRaises(subprocess.CalledProcessError):
            transport.run("here", "exit 4", check=True)
        with self.assertRaises(subprocess.CalledProcessError):
            transport.pull("here", "/nonexistent/zzz", "/tmp/zzz_out", check=True)
        self.assertEqual(transport.run("here", "exit 4").returncode, 4)

    def test_use_can_probe_privilege_in_one_step(self):
        fake = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, fake, True)
        from fake_bins import make_fake_bin_dir, with_path
        d = make_fake_bin_dir(Path(fake))
        with mock.patch.dict(os.environ, with_path(d, {"FAKE_SUDO_NOPASSWD": "1"})):
            transport.use("here", "local", privilege=True)
            self.assertEqual(transport.shell_root("here", "echo hi").strip(), "hi")

    def test_unknown_transport_name_lists_what_exists(self):
        with self.assertRaisesRegex(TransportError, r"未知传输 'carrier-pigeon'.*adb.*local.*ssh"):
            transport.create_transport("carrier-pigeon")

    def test_builtin_transports_are_registered_with_captions(self):
        self.assertEqual({"adb", "local", "ssh"} <= set(TRANSPORT_REGISTRY), True)
        for name in ("adb", "local", "ssh"):
            self.assertTrue(TRANSPORT_REGISTRY[name].description, name)


class ConfigResolutionTest(unittest.TestCase):
    def test_no_transport_block_means_the_platform_default(self):
        self.assertEqual(transport.transport_from_config(_cfg("pixel")), ("adb", {}))
        self.assertEqual(transport.transport_from_config(_cfg("cvd")), ("adb", {}))
        self.assertEqual(transport.transport_from_config(_cfg("tmp_linux_host")), ("ssh", {}))      # transports 的第一个

    def test_explicit_block_gives_name_and_params(self):
        cfg = _cfg("tmp_linux_host", {"name": "local"})
        self.assertEqual(transport.transport_from_config(cfg), ("local", {}))
        cfg = _cfg("tmp_linux_host", {"name": "ssh", "port": 2200, "password_file": "~/pw"})
        self.assertEqual(transport.transport_from_config(cfg), ("ssh", {"port": 2200, "password_file": "~/pw"}))

    def test_platform_that_declares_nothing_defaults_to_adb_as_before(self):
        @register_platform("tmp_old_plugin")
        class Old(Platform):
            pass
        self.addCleanup(PLATFORM_REGISTRY.pop, "tmp_old_plugin", None)
        self.assertEqual(Old.transports, ("adb",))
        self.assertEqual(transport.transport_from_config(_cfg("tmp_old_plugin")), ("adb", {}))

    def test_setup_binds_and_checks_availability(self):
        with mock.patch("exp_framework.transport.adb.AdbTransport.ensure_available") as avail:
            t = transport.setup(_cfg("pixel"), "S1")
        avail.assert_called_once()
        self.assertIs(transport.for_serial("S1"), t)

    def test_setup_fails_fast_when_the_tool_is_missing(self):
        cfg = _cfg("tmp_linux_host", {"name": "ssh", "ssh_bin": "/nonexistent/ssh"})
        with self.assertRaisesRegex(RuntimeError, "找不到"):
            transport.setup(cfg, "S2")
        with self.assertRaises(TransportError):
            transport.for_serial("S2")                      # 没绑成功


class ValidationTest(unittest.TestCase):
    def test_default_and_explicit_choices_pass(self):
        self.assertEqual(_errors(_cfg("pixel")), "")
        self.assertEqual(_errors(_cfg("pixel", {"name": "adb"})), "")
        self.assertEqual(_errors(_cfg("tmp_linux_host", {"name": "ssh", "port": 2222, "password_file": "~/pw"})), "")
        self.assertEqual(_errors(_cfg("tmp_linux_host", {"name": "local"})), "")

    def test_platform_must_support_the_transport(self):
        err = _errors(_cfg("pixel", {"name": "ssh"}))
        self.assertIn("平台 'pixel' 不支持传输 'ssh'；支持: ['adb']", err)
        err = _errors(_cfg("tmp_linux_host", {"name": "adb"}))
        self.assertIn("不支持传输 'adb'；支持: ['ssh', 'local']", err)

    def test_typo_in_the_name_gets_a_suggestion(self):
        err = _errors(_cfg("tmp_linux_host", {"name": "shh"}))
        self.assertIn("未知传输 'shh'（是不是 'ssh'？）", err)

    def test_transport_params_are_validated_like_every_other_declaration(self):
        err = _errors(_cfg("tmp_linux_host", {"name": "ssh", "prot": 22, "connect_timeout_s": "ten"}))
        self.assertIn("是不是 'port'", err)
        self.assertIn("connect_timeout_s: 应为 integer", err)
        self.assertIn("config.transport(ssh)", err)

    def test_local_takes_no_parameters(self):
        self.assertIn("未知参数 'port'", _errors(_cfg("tmp_linux_host", {"name": "local", "port": 22})))

    def test_malformed_block_is_explained(self):
        for bad in ("ssh", {"port": 22}, {"name": ""}, ["ssh"]):
            with self.subTest(bad=bad):
                self.assertIn("config.transport 必须是对象且含 name", _errors(_cfg("tmp_linux_host", bad)))

    def test_transport_key_is_a_known_config_key_not_a_global_parameter(self):
        from exp_framework.experiment.config import backend_from_config
        _, _, glob = backend_from_config(_cfg("tmp_linux_host", {"name": "local"}))
        self.assertNotIn("transport", glob)

    def test_describe_says_where_the_transport_came_from_and_the_defaults(self):
        lines = modes.describe(_cfg("pixel"))
        self.assertTrue(any(l.startswith("传输: adb（平台 pixel 默认）") and "默认: {adb_bin='adb'}" in l
                            and "设备侧暂存目录: /data/local/tmp" in l for l in lines), lines)
        self.assertTrue(any(l.startswith("目标系统: android（平台 pixel 声明") for l in lines), lines)
        lines = modes.describe(_cfg("tmp_linux_host", {"name": "ssh", "port": 2200}))
        line = [l for l in lines if l.startswith("传输:")][0]
        self.assertIn("ssh（config.transport）", line)
        self.assertIn("设置: {port=2200}", line)
        self.assertIn("connect_timeout_s=10", line)
        self.assertIn("设备侧暂存目录: /tmp", line)


class TargetOsTest(unittest.TestCase):
    """采样器/后端声明需要的目标系统；不匹配在校验阶段就报错（不要跑到一半才失败）。"""

    def test_android_only_sampler_on_a_linux_target_is_rejected_with_the_reason(self):
        err = _errors(_cfg("tmp_linux_host", sample={"power": {}, "simpleperf": {}}))
        self.assertIn("目标系统不匹配", err)
        self.assertIn("采样器 'simpleperf' 需要目标系统 ['android']，平台 'tmp_linux_host' 的目标系统是 'linux'", err)
        self.assertIn("采样器 'power' 需要目标系统 ['android']", err)

    def test_android_only_backend_on_a_linux_target_is_rejected(self):
        err = _errors(_cfg("tmp_linux_host", backend="memstress"))
        self.assertIn("后端 'memstress' 需要目标系统 ['android']，平台 'tmp_linux_host' 的目标系统是 'linux'", err)

    def test_portable_samplers_and_backends_are_fine_on_linux(self):
        sample = {"vmstat": {}, "buddyinfo": {}, "counters": {}, "pagetypeinfo": {}, "thermal": {}, "cpufreq": {},
                  "drop_caches": {}, "lock_stat": {}, "trace": {"events": ["kmem:mm_page_alloc"]}}
        err = _errors(_cfg("tmp_linux_host", backend="idle", sample=sample))
        self.assertNotIn("目标系统不匹配", err)

    def test_a_disabled_sampler_or_a_master_switch_off_is_not_checked(self):
        self.assertNotIn("目标系统不匹配", _errors(_cfg("tmp_linux_host", sample={"simpleperf": {"enabled": False}})))
        self.assertNotIn("目标系统不匹配", _errors(_cfg("tmp_linux_host", sample={"enabled": False, "simpleperf": {}})))

    def test_android_platforms_accept_android_only_pieces(self):
        self.assertNotIn("目标系统不匹配", _errors(_cfg("pixel", sample={"power": {}, "simpleperf": {}})))

    def test_declarations_are_where_we_expect(self):
        from exp_framework.experiment.experiment import REGISTRY
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY
        for name in ("logcat", "simpleperf", "power", "tasktime"):
            self.assertEqual(SAMPLER_REGISTRY[name].requires_os, ("android",), name)
        for name in ("memstress", "douyin_swipe", "frag_ab", "madvise_pagout"):
            self.assertEqual(REGISTRY[name].requires_os, ("android",), name)
        for name in ("idle", "prepare_only"):
            self.assertIsNone(REGISTRY[name].requires_os, name)
        for p in ("pixel", "cvd"):
            self.assertEqual((PLATFORM_REGISTRY[p].transports, PLATFORM_REGISTRY[p].target_os), (("adb",), "android"))


class PluginTransportTest(unittest.TestCase):
    PLUGIN = textwrap.dedent('''
        import subprocess
        from exp_framework.transport import Transport, register_transport

        @register_transport("boxed")
        class Boxed(Transport):
            description = "测试插件传输：命令加前缀后在本机 sh 里跑"
            scratch_dir = "/tmp"
            params = {"prefix": "BOXED", "loud": {"type": "boolean", "default": False}}

            def run(self, serial, cmd, *, root=False, tty=False, timeout_s=30, stop_event=None):
                return subprocess.run(["sh", "-c", f"echo {self.cfg['prefix']}; {cmd}"], capture_output=True,
                                      text=True, timeout=timeout_s, stdin=subprocess.DEVNULL)
            def push(self, serial, local, remote, *, timeout_s=60, stop_event=None):
                return subprocess.CompletedProcess([], 0, "", "")
            def pull(self, serial, remote, local, *, timeout_s=60, stop_event=None):
                return subprocess.CompletedProcess([], 0, "", "")
            def is_online(self, serial):
                return True
            def ensure_privilege(self, serial):
                self._root = True
    ''')

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="expf_tplug_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "transports").mkdir()
        old = os.environ.get("EXPF_PLUGIN_DIRS")
        os.environ["EXPF_PLUGIN_DIRS"] = str(self.root)
        self.addCleanup(self._restore, old)

    def _restore(self, old):
        if old is None:
            os.environ.pop("EXPF_PLUGIN_DIRS", None)
        else:
            os.environ["EXPF_PLUGIN_DIRS"] = old
        pyplugins.load("transport", warn=False)
        PLATFORM_REGISTRY.pop("tmp_boxed_platform", None)

    def put(self, text, name="boxed.py"):
        (self.root / "transports" / name).write_text(text, encoding="utf-8")

    def test_a_dropped_in_file_becomes_a_usable_transport_selectable_from_config(self):
        self.put(self.PLUGIN)
        pyplugins.load("transport", warn=False)
        self.assertIn("boxed", TRANSPORT_REGISTRY)

        @register_platform("tmp_boxed_platform")
        class BoxedPlatform(Platform):
            transports = ("boxed",)
            target_os = "linux"
        cfg = _cfg("tmp_boxed_platform", {"name": "boxed", "prefix": "HELLO"})
        self.assertEqual(_errors(cfg), "")
        self.assertEqual(transport.transport_from_config(_cfg("tmp_boxed_platform")), ("boxed", {}))     # 平台默认
        transport.setup(cfg, "dev")
        self.assertEqual(transport.shell("dev", "echo hi").split(), ["HELLO", "hi"])

    def test_its_declared_params_are_validated(self):
        self.put(self.PLUGIN)
        pyplugins.load("transport", warn=False)

        @register_platform("tmp_boxed_platform")
        class BoxedPlatform(Platform):
            transports = ("boxed",)
        err = _errors(_cfg("tmp_boxed_platform", {"name": "boxed", "prefx": "x", "loud": "yes"}))
        self.assertIn("是不是 'prefix'", err)
        self.assertIn("loud: 应为 boolean", err)

    def test_it_runs_the_same_contract_as_the_builtin_ones(self):
        self.put(self.PLUGIN)
        pyplugins.load("transport", warn=False)
        t = transport.create_transport("boxed")
        self.assertEqual(t.shell("d", "echo hi").split(), ["BOXED", "hi"])
        self.assertEqual(t.shell_cp("d", "sleep 3", timeout_s=0.3).returncode, 124)         # 基类组合出的 shell_cp
        with self.assertRaisesRegex(RuntimeError, "boom"):
            t.shell("d", "echo boom >&2; exit 2")
        t.ensure_privilege("d")
        self.assertEqual(t.devices(), [])                                                   # 可选方法的默认值

    def test_load_failure_is_reported_when_you_use_the_name(self):
        self.put("raise RuntimeError('kaboom')\n", "broken.py")
        pyplugins.load("transport", warn=False)

        @register_platform("tmp_boxed_platform")
        class BoxedPlatform(Platform):
            transports = ("boxed",)
        err = _errors(_cfg("tmp_boxed_platform", {"name": "boxed"}))
        self.assertIn("未知传输 'boxed'", err)
        self.assertIn("1 个 Python 传输插件加载失败", err)
        self.assertIn("kaboom", err)

    def test_duplicate_of_a_builtin_is_rejected_and_the_builtin_is_untouched(self):
        builtin = TRANSPORT_REGISTRY["ssh"]
        self.put(self.PLUGIN.replace('register_transport("boxed")', 'register_transport("ssh")'), "evil.py")
        pyplugins.load("transport", warn=False)
        self.assertIs(TRANSPORT_REGISTRY["ssh"], builtin)
        self.assertIn("重名，不覆盖已有的: 传输 'ssh'", next(iter(pyplugins.LOAD_ERRORS["transport"].values())))

    def test_a_transport_file_in_the_wrong_directory_is_rejected(self):
        (self.root / "platforms").mkdir()
        (self.root / "platforms" / "boxed.py").write_text(self.PLUGIN, encoding="utf-8")
        pyplugins.load("platform", warn=False)
        err = next(iter(pyplugins.LOAD_ERRORS["platform"].values()))
        self.addCleanup(pyplugins.load, "platform", None, False)
        self.assertIn("放在 platforms/ 下却注册了传输 'boxed'，请移到 transports/", err)

    def test_manifest_check_lists_transport_plugins(self):
        self.put(self.PLUGIN)
        pyplugins.load("transport", warn=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modes.run_manifest_check([], "transport")
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("OK    transport boxed", out.getvalue())
        self.assertIn("params: loud, prefix", out.getvalue())


class PlatformHookTest(unittest.TestCase):
    NODES = [{"param": "zram_disksize", "path": "/sys/block/zram0/disksize", "expected": "1"},
             {"param": "thp", "path": "/sys/kernel/mm/transparent_hugepage/enabled", "expected": "[always]"}]

    def test_sysctl_apply_hands_the_applied_nodes_to_the_platform(self):
        from exp_framework.utils import sysctl_util
        plat = mock.Mock()
        with mock.patch("exp_framework.utils.sysctl_util.verify", return_value=[{"ok": True}]) as ver:
            res = sysctl_util.apply({"sysctl_nodes": self.NODES, "exp_ctx": {"serial": "S"}}, plat)
        self.assertEqual(res, [{"ok": True}])
        ver.assert_called_once()
        plat.after_nodes_applied.assert_called_once_with(self.NODES)

    def test_without_a_platform_apply_is_just_verify(self):
        from exp_framework.utils import sysctl_util
        with mock.patch("exp_framework.utils.sysctl_util.verify", return_value=[]) as ver:
            self.assertEqual(sysctl_util.apply({"sysctl_nodes": self.NODES}), [])
        ver.assert_called_once()

    def test_core_no_longer_imports_the_android_zram_helper(self):
        import inspect
        from exp_framework.utils import sysctl_util
        self.assertNotIn("android_device", inspect.getsource(sysctl_util))
        self.assertNotIn("ensure_zram", inspect.getsource(sysctl_util))

    def test_android_platforms_ensure_zram_only_when_a_zram_node_was_applied(self):
        import threading
        for name in ("pixel", "cvd"):
            with self.subTest(platform=name), mock.patch("exp_framework.utils.android_device.ensure_zram") as ez:
                plat = PLATFORM_REGISTRY[name]({}, {}, "S", Path("/tmp/x"), threading.Event()) if name == "pixel" else \
                    PLATFORM_REGISTRY[name]({"home": "/h", "run_dir": "/r"}, {}, "S", Path("/tmp/x"), threading.Event())
                plat.after_nodes_applied(self.NODES[1:])
                ez.assert_not_called()
                plat.after_nodes_applied(self.NODES)
                ez.assert_called_once_with("S")

    def test_a_platform_that_does_nothing_special_gets_the_noop_default(self):
        import threading
        plat = PLATFORM_REGISTRY["tmp_linux_host"]({}, {}, "S", Path("/tmp/x"), threading.Event())
        self.assertIsNone(plat.after_nodes_applied(self.NODES))

    def test_runner_passes_its_platform_to_the_sysctl_step(self):
        from exp_framework.experiment import runner
        plat = object()
        with mock.patch.object(runner, "sysctl_apply", return_value=[{"param": "x", "ok": True}]) as ap:
            runner._apply_sysctl_verify("S", {"sysctl_nodes": self.NODES}, plat)
        ap.assert_called_once_with({"sysctl_nodes": self.NODES}, plat)


class ScratchDirTest(unittest.TestCase):
    """通用引擎不再写死 /data/local/tmp：设备侧暂存目录由传输提供。"""

    def test_adb_keeps_the_android_paths_exactly(self):
        from exp_framework.utils import cycle_sample, exec_proc, trace_utils
        transport.bind("A", transport.create_transport("adb"))
        self.assertEqual(exec_proc.device_root("A"), "/data/local/tmp/expf")
        self.assertEqual(cycle_sample.probe_dir("A"), "/data/local/tmp/cycle_probe")
        self.assertEqual(trace_utils.probe_dir("A"), "/data/local/tmp/trace_capture")

    def test_ssh_and_local_use_tmp(self):
        from exp_framework.utils import cycle_sample, exec_proc, trace_utils
        for kind in ("ssh", "local"):
            with self.subTest(kind=kind):
                transport.bind(kind, transport.create_transport(kind))
                self.assertEqual(exec_proc.device_root(kind), "/tmp/expf")
                self.assertEqual(cycle_sample.probe_dir(kind), "/tmp/cycle_probe")
                self.assertEqual(trace_utils.probe_dir(kind), "/tmp/trace_capture")

    def test_the_generated_probe_script_lives_under_the_transports_scratch_dir(self):
        from exp_framework.utils import cycle_sample
        transport.bind("L", transport.create_transport("local"))
        probe = cycle_sample.norm_probe({"name": "p", "kind": "file", "path": "/proc/vmstat", "parse": "kv"})
        script = cycle_sample.build_probe_script([probe], "L")
        self.assertIn("DIR=/tmp/cycle_probe", script)
        self.assertNotIn("/data/local/tmp", script)
        transport.bind("A", transport.create_transport("adb"))
        self.assertIn("DIR=/data/local/tmp/cycle_probe", cycle_sample.build_probe_script([probe], "A"))

    def test_sampler_cleanup_commands_follow_the_scratch_dir(self):
        from exp_framework.experiment.samplers import cycle, trace
        transport.bind("L", transport.create_transport("local"))
        self.assertIn("/tmp/cycle_probe/raw/*.pid", cycle._cycle_stop_cmd("L"))
        self.assertIn("touch /tmp/trace_capture/stop", trace._trace_stop_cmd("L"))
        self.assertNotIn("/data/local/tmp", cycle._cycle_stop_cmd("L") + trace._trace_stop_cmd("L"))


if __name__ == "__main__":
    unittest.main()
