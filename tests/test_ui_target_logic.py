"""“测试目标”选择的纯逻辑（不需要 Qt，covenv 里也跑）：卡片、平台过滤、设备形态、config.transport 的写入规则、
由声明生成的连接选项、只读的连接自检。"""
from __future__ import annotations

import contextlib
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exp_framework.platform  # noqa: E402,F401
from fake_bins import calls, make_fake_bin_dir, with_path  # noqa: E402
from exp_framework.experiment import pyplugins  # noqa: E402
from exp_framework.experiment.platform import PLATFORM_REGISTRY  # noqa: E402
from exp_framework.transport import TRANSPORT_REGISTRY  # noqa: E402
from exp_framework.ui import target_logic as tl  # noqa: E402


@contextlib.contextmanager
def without_platform(name):
    """临时摘掉一个已注册的平台（模拟“没有任何平台支持这种传输”），出来时原样放回。"""
    saved = PLATFORM_REGISTRY.pop(name)
    try:
        yield
    finally:
        PLATFORM_REGISTRY[name] = saved


class CardsTest(unittest.TestCase):
    def test_builtin_cards_in_a_fixed_order_with_the_transports_own_caption(self):
        cs = tl.cards()
        self.assertEqual([c.name for c in cs[:3]], ["adb", "ssh", "local"])
        self.assertEqual([c.title for c in cs[:3]], ["ADB", "SSH", "本机"])
        for c in cs[:3]:
            self.assertEqual(c.caption, TRANSPORT_REGISTRY[c.name].description)
            self.assertTrue(c.caption)

    def test_a_transport_nobody_supports_is_flagged_but_not_hidden(self):
        with without_platform("linux"):
            by = {c.name: c for c in tl.cards()}
            self.assertEqual(by["adb"].note, "")
            self.assertEqual(by["ssh"].note, tl.NO_PLATFORM_NOTE)
            self.assertEqual(by["local"].note, tl.NO_PLATFORM_NOTE)
        by = {c.name: c for c in tl.cards()}
        self.assertEqual((by["ssh"].note, by["local"].note), ("", ""))

    def test_platform_filter_and_defaults(self):
        self.assertEqual(tl.platforms_supporting("adb"), ["pixel"])
        self.assertEqual(tl.platforms_supporting("ssh"), ["linux"])
        self.assertEqual(tl.platforms_supporting("local"), ["linux"])
        self.assertEqual(tl.platforms_supporting("nope"), [])
        self.assertEqual(tl.default_transport("pixel"), "adb")
        self.assertEqual(tl.default_transport("linux"), "ssh")
        self.assertIsNone(tl.default_transport("not-a-platform"))


class DeviceHintTest(unittest.TestCase):
    def test_each_transport_shapes_the_device_input(self):
        adb, ssh, local = tl.device_hint("adb"), tl.device_hint("ssh"), tl.device_hint("local")
        self.assertTrue(adb.show_refresh and "ip:端口" in adb.placeholder)
        self.assertFalse(ssh.show_refresh)
        self.assertEqual(ssh.placeholder, "user@host")
        self.assertEqual((local.fixed, local.show_refresh), ("local", False))
        plugin = tl.device_hint("boxed")
        self.assertFalse(plugin.show_refresh)
        self.assertIsNone(plugin.fixed)


class TransportBlockTest(unittest.TestCase):
    def test_the_platform_default_with_no_settings_writes_nothing(self):
        self.assertIsNone(tl.transport_block("adb", {}, "pixel"))
        self.assertIsNone(tl.transport_block("ssh", {}, "linux"))

    def test_a_non_default_choice_or_any_setting_is_written_as_name_plus_params(self):
        self.assertEqual(tl.transport_block("local", {}, "linux"), {"name": "local"})
        self.assertEqual(tl.transport_block("ssh", {"port": 2200, "password_file": "~/pw"}, "linux"),
                         {"name": "ssh", "port": 2200, "password_file": "~/pw"})
        self.assertEqual(tl.transport_block("adb", {"adb_bin": "/opt/adb"}, "pixel"), {"name": "adb", "adb_bin": "/opt/adb"})

    def test_empty_values_are_dropped(self):
        self.assertIsNone(tl.transport_block("adb", {"adb_bin": ""}, "pixel"))
        self.assertEqual(tl.transport_block("ssh", {"password_file": "", "port": 22}, "linux"), {"name": "ssh", "port": 22})

    def test_unknown_platform_never_counts_as_default(self):
        self.assertEqual(tl.transport_block("adb", {}, "mystery"), {"name": "adb"})

    def test_the_written_block_passes_the_real_validation(self):
        from exp_framework.experiment.validation import validate_config
        block = tl.transport_block("ssh", {"port": 2200, "password_file": "~/pw"}, "linux")
        validate_config({"config_version": 2, "config": {
            "exp_ctx": {"exp_name": "t", "platform": "linux"}, "backend": {"name": "prepare_only", "config": {}},
            "transport": block}, "sample_config": {}})


class SplitTemplateTest(unittest.TestCase):
    def test_transport_is_taken_out_of_the_data_for_the_target_area_to_own(self):
        data = {"config": {"exp_ctx": {"platform": "linux"}, "transport": {"name": "ssh", "port": 2200}}, "x": 1}
        stripped, name, settings = tl.split_template_transport(data)
        self.assertEqual((name, settings), ("ssh", {"port": 2200}))
        self.assertNotIn("transport", stripped["config"])
        self.assertIn("transport", data["config"], "不改原数据")
        self.assertEqual(stripped["x"], 1)

    def test_templates_without_a_block_are_untouched(self):
        data = {"config": {"exp_ctx": {"platform": "pixel"}}}
        self.assertEqual(tl.split_template_transport(data), (data, None, {}))
        for bad in ({"config": {"transport": "ssh"}}, {"config": {"transport": {}}}, {"config": None}, {}):
            self.assertEqual(tl.split_template_transport(bad)[1:], (None, {}))


class OptionFieldsTest(unittest.TestCase):
    def test_fields_come_from_the_transports_own_declaration(self):
        ssh = {f.key: f for f in tl.option_fields("ssh")}
        self.assertEqual(set(ssh), {"port", "identity_file", "password_file", "connect_timeout_s", "control_persist_s",
                                    "ssh_bin", "scp_bin", "scratch_dir"})
        self.assertEqual((ssh["port"].type, ssh["port"].default), ("integer", 22))
        self.assertTrue(ssh["password_file"].secret_path)
        self.assertFalse(ssh["identity_file"].secret_path)
        self.assertTrue(ssh["password_file"].description)
        self.assertIn("adb_bin", [f.key for f in tl.option_fields("adb")])
        self.assertEqual(tl.option_fields("local"), [])

    def test_validation_is_the_same_one_as_expf_validate(self):
        self.assertEqual(tl.validate_options("ssh", {"port": 2200}), [])
        errs = tl.validate_options("ssh", {"prot": 1, "port": "x"})
        self.assertTrue(any("是不是 'port'" in e for e in errs), errs)
        self.assertTrue(any("应为 integer" in e for e in errs), errs)


class PluginTransportFieldsTest(unittest.TestCase):
    PLUGIN = textwrap.dedent('''
        import subprocess
        from exp_framework.transport import Transport, register_transport
        @register_transport("boxed")
        class Boxed(Transport):
            description = "插件传输"
            params = {"prefix": "BOXED", "loud": False, "retries": 3}
            def run(self, serial, cmd, *, root=False, tty=False, timeout_s=30, stop_event=None):
                return subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=timeout_s)
            def push(self, *a, **k): return subprocess.CompletedProcess([], 0, "", "")
            def pull(self, *a, **k): return subprocess.CompletedProcess([], 0, "", "")
            def is_online(self, serial): return True
            def ensure_privilege(self, serial): pass
    ''')

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="expf_uit_"))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "transports").mkdir()
        (self.root / "transports" / "boxed.py").write_text(self.PLUGIN)
        old = os.environ.get("EXPF_PLUGIN_DIRS")
        os.environ["EXPF_PLUGIN_DIRS"] = str(self.root)
        self.addCleanup(self._restore, old)
        pyplugins.load("transport", warn=False)

    def _restore(self, old):
        os.environ.pop("EXPF_PLUGIN_DIRS", None) if old is None else os.environ.__setitem__("EXPF_PLUGIN_DIRS", old)
        pyplugins.load("transport", warn=False)

    def test_a_plugin_transport_gets_a_card_and_its_own_option_fields(self):
        names = [c.name for c in tl.cards()]
        self.assertEqual(names, ["adb", "ssh", "local", "boxed"])
        self.assertEqual([c for c in tl.cards() if c.name == "boxed"][0].caption, "插件传输")
        fields = {f.key: (f.type, f.default) for f in tl.option_fields("boxed")}
        self.assertEqual(fields, {"prefix": ("string", "BOXED"), "loud": ("boolean", False), "retries": ("integer", 3)})
        ok, text = tl.connection_test("boxed", {}, "dev")
        self.assertTrue(ok, text)


class ConnectionTestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_uict_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = make_fake_bin_dir(self.tmp)
        self.log = self.tmp / "calls.jsonl"
        patcher = mock.patch.dict(os.environ, with_path(self.fake, {
            "FAKE_LOG": str(self.log), "XDG_CACHE_HOME": str(self.tmp / "cache"), "FAKE_SUDO_NOPASSWD": "1"}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_empty_device_is_explained_without_trying_anything(self):
        ok, text = tl.connection_test("ssh", {}, "")
        self.assertFalse(ok)
        self.assertIn("设备标识为空", text)
        self.assertEqual(calls(self.log, "ssh"), [])

    def test_invalid_options_are_reported_before_connecting(self):
        ok, text = tl.connection_test("ssh", {"prot": 22}, "u@h")
        self.assertFalse(ok)
        self.assertIn("是不是 'port'", text)
        self.assertEqual(calls(self.log, "ssh"), [])

    def test_adb_test_never_runs_adb_root(self):
        """`adb root` 会重启设备上的 adbd；“测试连接”必须是只读的。"""
        ok, text = tl.connection_test("adb", {}, "SER")
        self.assertTrue(ok, text)
        self.assertIn("设备在线", text)
        self.assertIn("未探测 root", text)
        used = [a[2] if len(a) > 2 and a[0] == "-s" else a[0] for a in calls(self.log, "adb")]
        self.assertNotIn("root", used)
        self.assertEqual(used, ["version", "devices"])
        ok, text = tl.connection_test("adb", {}, "OFF")
        self.assertFalse(ok)
        self.assertIn("连不上或不在线", text)

    def test_local_reports_the_machine_and_privilege(self):
        ok, text = tl.connection_test("local", {}, "local")
        self.assertTrue(ok, text)
        self.assertIn("本机", text)
        self.assertRegex(text, r"特权: (direct|sudo)")

    def test_ssh_reports_who_kernel_privilege_and_time(self):
        ok, text = tl.connection_test("ssh", {}, "tester@fakehost")
        self.assertTrue(ok, text)
        self.assertIn("已登录", text)
        self.assertIn("Linux", text)
        self.assertRegex(text, r"特权: (direct|sudo)")
        self.assertRegex(text, r"（\d+\.\ds）$")

    def test_ssh_failure_says_why_and_gives_the_hint(self):
        os.environ["FAKE_SSH_PASSWORD"] = "secret"                 # 服务器只收密码，没配 password_file
        ok, text = tl.connection_test("ssh", {}, "tester@fakehost")
        self.assertFalse(ok)
        self.assertIn("Permission denied", text)
        self.assertIn("password_file", text)

    def test_ssh_with_a_password_file_and_a_privilege_problem_is_still_a_success_with_a_warning(self):
        if os.geteuid() == 0:
            self.skipTest("root 下特权总是可用")
        os.environ.pop("FAKE_SUDO_NOPASSWD")
        pf = self.tmp / "pw"
        pf.write_text("secret\n")
        pf.chmod(0o600)
        os.environ["FAKE_SSH_PASSWORD"] = "secret"
        os.environ["FAKE_SUDO_PASSWORD"] = "different"
        ok, text = tl.connection_test("ssh", {"password_file": str(pf)}, "tester@fakehost")
        self.assertTrue(ok, text)                                  # 连得上
        self.assertIn("⚠ 特权不可用", text)                          # 但明说特权不行

    def test_exceptions_are_reported_not_swallowed(self):
        with mock.patch("exp_framework.transport.create_transport", side_effect=KeyError("boom")):
            ok, text = tl.connection_test("ssh", {}, "u@h")
        self.assertFalse(ok)
        self.assertIn("KeyError", text)


if __name__ == "__main__":
    unittest.main()
