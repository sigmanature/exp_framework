"""AdbTransport：用假 adb 可执行文件锁住构造出的命令行（搬家前后逐字相同）和特权探测的流程。

这些 argv 就是 Pixel 真机上一直在跑的命令；任何改动都应该是有意的，会让这里红。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_bins import calls, make_fake_bin_dir, with_path  # noqa: E402
from exp_framework import transport  # noqa: E402
from exp_framework.transport import TransportError  # noqa: E402
from exp_framework.transport.adb import AdbTransport  # noqa: E402


class AdbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_tadb_"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.fake = make_fake_bin_dir(self.tmp)
        self.log = self.tmp / "calls.jsonl"
        self.state = self.tmp / "adbd_root"
        self.env = with_path(self.fake, {"FAKE_LOG": str(self.log), "FAKE_ADB_STATE": str(self.state)})
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.t = AdbTransport()

    def adb_calls(self):
        return calls(self.log, "adb")


class GoldenArgvTest(AdbCase):
    def test_plain_shell_is_adb_dash_s_serial_shell_cmd(self):
        self.t.run("SER", "echo hi")
        self.assertEqual(self.adb_calls(), [["-s", "SER", "shell", "echo hi"]])

    def test_tty_shell_uses_double_dash_t(self):
        self.t.run("SER", "echo hi", tty=True)
        self.assertEqual(self.adb_calls(), [["-s", "SER", "shell", "-t", "-t", "echo hi"]])

    def test_push_and_pull(self):
        src = self.tmp / "a.txt"
        src.write_text("x")
        self.t.push("SER", str(src), str(self.tmp / "b.txt"))
        self.t.pull("SER", str(self.tmp / "b.txt"), str(self.tmp / "c.txt"))
        self.assertEqual(self.adb_calls(), [["-s", "SER", "push", str(src), str(self.tmp / "b.txt")],
                                            ["-s", "SER", "pull", str(self.tmp / "b.txt"), str(self.tmp / "c.txt")]])
        self.assertEqual((self.tmp / "c.txt").read_text(), "x")

    def test_root_direct_mode_runs_a_plain_shell_and_ignores_tty(self):
        os.environ["FAKE_ADB_UID"] = "root"
        self.t.ensure_privilege("SER")
        self.log.unlink()
        self.assertEqual(self.t.shell_root("SER", "echo hi", tty=True).strip(), "hi")
        self.assertEqual(self.adb_calls(), [["-s", "SER", "shell", "echo hi"]])

    def test_root_su_mode_quotes_the_whole_command_as_one_argument(self):
        os.environ["FAKE_ADB_SU"] = "1"
        self.t.ensure_privilege("SER")
        self.log.unlink()
        self.assertEqual(self.t.shell_root("SER", "echo 'a b' && echo c").strip(), "a b\nc")
        self.assertEqual(self.adb_calls(), [["-s", "SER", "shell", "su", "-c", "'echo '\"'\"'a b'\"'\"' && echo c'"]])

    def test_root_su_mode_with_tty(self):
        os.environ["FAKE_ADB_SU"] = "1"
        self.t.ensure_privilege("SER")
        self.log.unlink()
        self.t.shell_root("SER", "echo hi", tty=True)
        self.assertEqual(self.adb_calls(), [["-s", "SER", "shell", "-t", "-t", "su -c 'echo hi'"]])

    def test_custom_adb_bin_param_is_what_gets_executed(self):
        alt = self.fake / "my-adb"
        alt.write_text((self.fake / "adb").read_text())
        alt.chmod(0o755)
        AdbTransport({"adb_bin": str(alt)}).run("SER", "echo hi")
        self.assertEqual(self.adb_calls(), [["-s", "SER", "shell", "echo hi"]])

    def test_devices_lists_only_devices_in_device_state(self):
        self.assertEqual(self.t.devices(), ["SER"])
        self.assertTrue(self.t.is_online("SER"))
        self.assertFalse(self.t.is_online("OFF"))
        self.assertFalse(self.t.is_online("NOPE"))

    def test_device_info_parses_adb_devices_l_with_product_and_model(self):
        infos = self.t.device_info()
        self.assertEqual([i["serial"] for i in infos], ["SER", "XIA"])
        self.assertEqual((infos[0]["product"], infos[0]["model"], infos[0]["usb"]),
                         ("oriole", "Pixel_6", "1-1"))
        self.assertEqual((infos[1]["product"], infos[1]["model"]),
                         ("unknown_board", "PRIVATE_MODEL"))

    def test_ensure_available_runs_adb_version_and_reports_a_missing_binary(self):
        self.t.ensure_available()
        self.assertEqual(self.adb_calls(), [["version"]])
        with self.assertRaisesRegex(RuntimeError, "adb not found or not working in PATH"):
            AdbTransport({"adb_bin": "/nonexistent/adb"}).ensure_available()


class PrivilegeProbeTest(AdbCase):
    def test_already_root_adbd_needs_only_one_id(self):
        os.environ["FAKE_ADB_UID"] = "root"
        self.t.ensure_privilege("SER")
        self.assertEqual(self.adb_calls(), [["-s", "SER", "shell", "id"]])

    def test_adb_root_success_waits_for_the_device_then_rechecks(self):
        os.environ["FAKE_ADB_ROOT"] = "ok"
        with mock.patch("time.sleep"):
            self.t.ensure_privilege("SER")
        self.assertEqual(self.adb_calls(), [
            ["-s", "SER", "shell", "id"], ["-s", "SER", "root"],
            ["-s", "SER", "wait-for-device"],            # 以前这一步传了无效参数、从没真正执行过
            ["-s", "SER", "shell", "id"]])
        self.assertEqual(self.t.shell_root("SER", "echo hi").strip(), "hi")

    def test_user_build_refuses_adb_root_and_falls_back_to_su(self):
        os.environ["FAKE_ADB_SU"] = "1"
        self.t.ensure_privilege("SER")
        self.assertEqual(self.adb_calls(), [
            ["-s", "SER", "shell", "id"], ["-s", "SER", "root"],           # 拒绝 → 不等设备
            ["-s", "SER", "shell", "su", "-c", "id"]])

    def test_su_probe_falls_back_to_a_tty_when_the_plain_one_fails(self):
        os.environ["FAKE_ADB_SU"] = "1"
        real = self.t._run_su
        seen = []

        def flaky(serial, cmd, *, tty=False, **kw):
            seen.append(tty)
            if not tty:
                return subprocess.CompletedProcess([], 1, "", "no")
            return real(serial, cmd, tty=tty, **kw)
        with mock.patch.object(self.t, "_run_su", side_effect=flaky):
            self.t.ensure_privilege("SER")
        self.assertEqual(seen, [False, True])

    def test_no_way_to_get_root_is_an_error_that_says_why(self):
        with self.assertRaisesRegex(RuntimeError, r"no privilege mode available on SER: adb root refused \(adbd cannot run"):
            self.t.ensure_privilege("SER")

    def test_root_command_before_the_probe_is_a_loud_error_not_a_silent_fallback(self):
        with self.assertRaisesRegex(TransportError, "privilege mode not initialized on SER"):
            self.t.shell_root("SER", "echo hi")

    def test_privilege_mode_is_per_device(self):
        os.environ["FAKE_ADB_UID"] = "root"
        self.t.ensure_privilege("A")
        with self.assertRaises(TransportError):
            self.t.shell_root("B", "echo hi")


class ComposedBehaviourTest(AdbCase):
    def test_shell_raises_runtime_error_with_stderr_and_check_false_does_not(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            self.t.shell("SER", "echo boom >&2; exit 3")
        self.assertEqual(self.t.shell("SER", "echo out; exit 3", check=False).strip(), "out")

    def test_shell_error_message_names_the_transport_when_there_is_no_output(self):
        with self.assertRaisesRegex(RuntimeError, "adb shell failed"):
            self.t.shell("SER", "exit 3")

    def test_timeout_raises_for_run_and_becomes_124_for_shell_cp(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.t.run("SER", "sleep 2", timeout_s=0.3)
        cp = self.t.shell_cp("SER", "sleep 2", timeout_s=0.3)
        self.assertEqual(cp.returncode, 124)
        self.assertIn("timeout", cp.stderr)

    def test_stop_event_interrupts_a_long_command(self):
        ev = threading.Event()
        threading.Timer(0.3, ev.set).start()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.t.run("SER", "sleep 20", timeout_s=30, stop_event=ev)

    def test_shell_retry_retries_then_succeeds_and_then_gives_up(self):
        marker = self.tmp / "tries"
        cmd = f"echo x >> {marker}; [ $(wc -l < {marker}) -ge 2 ] && echo done || exit 1"
        with mock.patch("time.sleep"):
            self.assertEqual(self.t.shell_retry("SER", cmd, timeout_s=5, retries=2, retry_sleep_s=0).strip(), "done")
            with self.assertRaises(RuntimeError):
                self.t.shell_retry("SER", "exit 1", timeout_s=5, retries=1, retry_sleep_s=0)


class LogcatNeedsAdbTest(unittest.TestCase):
    def test_logcat_stream_refuses_a_non_adb_binding(self):
        from exp_framework.transport.adb import start_logcat_stream
        transport.bind("L", transport.create_transport("local"))
        with self.assertRaisesRegex(TransportError, "logcat 流目前只支持 adb 传输.*'local'"):
            start_logcat_stream("L", Path(tempfile.mkdtemp()), clear_logcat=False)


class LogcatFilterArgvTest(AdbCase):
    def test_filters_are_appended_to_logcat_argv(self):
        from exp_framework.transport.adb import start_logcat_stream
        transport.bind("SER", self.t)
        handle = start_logcat_stream(
            "SER", self.tmp / "logs", clear_logcat=False, filename="x.txt",
            filters=["lowmemorykiller:V", "lmkd:V", "am_kill:I", "*:S"])
        deadline = time.time() + 2
        while time.time() < deadline and not self.adb_calls():
            time.sleep(0.02)
        handle.stop()
        self.assertEqual(self.adb_calls(), [[
            "-s", "SER", "logcat", "-v", "threadtime", "-b", "all",
            "lowmemorykiller:V", "lmkd:V", "am_kill:I", "*:S"]])


if __name__ == "__main__":
    unittest.main()
