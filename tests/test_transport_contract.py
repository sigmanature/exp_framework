"""传输契约：adb / local / ssh 三种传输对同一套期望行为做同一批测试。

框架的通用代码（sysctl 节点读写、采样引擎、exec_proc、后端）只依赖这份契约，所以只要三种传输都满足它，
“换传输 = 所有通用逻辑照常工作”才成立。设备侧用假 adb/ssh/scp/sudo 可执行文件在本机真的执行（见 fake_bins.py）。
自定义传输（插件）也应该能通过这批用例：见 test_transport_config.py 里的插件用例。
"""
from __future__ import annotations

import os
import shutil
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

from fake_bins import make_fake_bin_dir, with_path  # noqa: E402
from exp_framework.transport import TransportError, create_transport  # noqa: E402

SERIALS = {"adb": "SER", "local": "this-machine", "ssh": "tester@fakehost"}


class ContractMixin:
    """子类设置 KIND；每个用例拿到一个已经 ensure_privilege 好的传输 self.t 和设备标识 self.serial。"""
    KIND = ""
    SETTINGS: dict = {}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix=f"expf_contract_{self.KIND}_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = make_fake_bin_dir(self.tmp)
        env = with_path(self.fake, {
            "FAKE_LOG": str(self.tmp / "calls.jsonl"), "FAKE_ADB_STATE": str(self.tmp / "adbd_root"),
            "FAKE_ADB_UID": "root", "FAKE_SUDO_NOPASSWD": "1", "XDG_CACHE_HOME": str(self.tmp / "cache")})
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.serial = SERIALS[self.KIND]
        self.t = create_transport(self.KIND, self.SETTINGS)
        self.t.scratch_dir = str(self.tmp / "scratch") if self.KIND != "adb" else self.t.scratch_dir
        self.t.ensure_available()
        self.t.ensure_privilege(self.serial)

    # ---------------- 执行 ----------------

    def test_run_returns_stdout_and_exit_code_without_raising_on_nonzero(self):
        cp = self.t.run(self.serial, "echo out; echo err >&2; exit 3")
        self.assertEqual((cp.returncode, cp.stdout.strip()), (3, "out"))
        self.assertIn("err", (cp.stderr or "") + (cp.stdout or ""))

    def test_cmd_is_one_posix_sh_command_string(self):
        self.assertEqual(self.t.shell(self.serial, "a='x y'; echo \"$a\" | tr a-z A-Z && echo $((2+3))").split("\n")[:2],
                         ["X Y", "5"])

    def test_shell_raises_with_the_error_text_unless_check_is_false(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            self.t.shell(self.serial, "echo boom >&2; exit 2")
        self.assertEqual(self.t.shell(self.serial, "echo ok; exit 2", check=False).strip(), "ok")

    def test_root_shell_runs_after_the_privilege_probe(self):
        self.assertEqual(self.t.shell_root(self.serial, "echo hi").strip(), "hi")

    def test_timeout_raises_timeout_expired_and_shell_cp_turns_it_into_124(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.t.run(self.serial, "sleep 3", timeout_s=0.4)
        self.assertEqual(self.t.shell_cp(self.serial, "sleep 3", timeout_s=0.4).returncode, 124)

    def test_stop_event_interrupts_promptly_even_when_the_command_forked_children(self):
        """`sh -c 'sleep 30'` 会 fork 出 sleep；只杀 sh 的话 sleep 攥着输出管道，调用者要等它自己结束（曾经就是 30 秒）。"""
        ev = threading.Event()
        threading.Timer(0.4, ev.set).start()
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.t.run(self.serial, "sleep 30; echo unreachable", timeout_s=60, stop_event=ev)
        self.assertLess(time.monotonic() - t0, 8)

    def test_commands_do_not_consume_the_callers_stdin(self):
        r, w = os.pipe()
        os.write(w, b"precious")
        os.close(w)
        saved = os.dup(0)
        try:
            os.dup2(r, 0)
            self.t.run(self.serial, "cat >/dev/null; true", timeout_s=10)       # 若误读调用者 stdin，这里就把它吃掉了
            self.assertEqual(os.read(0, 100), b"precious")
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            os.close(r)

    # ---------------- 传文件（语义同 adb push/pull） ----------------

    def test_push_then_pull_a_file_round_trips(self):
        src = self.tmp / "src.txt"
        src.write_text("payload\n")
        remote = str(self.tmp / "remote.txt")
        self.assertEqual(self.t.push(self.serial, str(src), remote).returncode, 0)
        self.assertEqual(self.t.shell(self.serial, f"cat {remote}"), "payload\n")
        dst = self.tmp / "back.txt"
        self.assertEqual(self.t.pull(self.serial, remote, str(dst)).returncode, 0)
        self.assertEqual(dst.read_text(), "payload\n")

    def test_pull_a_directory_into_an_existing_directory_lands_under_its_name(self):
        remote_dir = self.tmp / "workdir"
        (remote_dir / "sub").mkdir(parents=True)
        (remote_dir / "sub" / "f.txt").write_text("deep")
        out = self.tmp / "collected"
        out.mkdir()
        self.assertEqual(self.t.pull(self.serial, str(remote_dir), str(out)).returncode, 0)
        self.assertEqual((out / "workdir" / "sub" / "f.txt").read_text(), "deep")      # exec_proc.collect 依赖这条语义

    def test_push_a_directory(self):
        src = self.tmp / "tree"
        (src / "d").mkdir(parents=True)
        (src / "d" / "x").write_text("1")
        dst = self.tmp / "pushed"
        dst.mkdir()
        self.assertEqual(self.t.push(self.serial, str(src), str(dst)).returncode, 0)
        self.assertEqual((dst / "tree" / "d" / "x").read_text(), "1")

    def test_failed_transfers_report_a_nonzero_code_and_a_reason_instead_of_raising(self):
        cp = self.t.pull(self.serial, str(self.tmp / "nope"), str(self.tmp / "x"))
        self.assertNotEqual(cp.returncode, 0)
        self.assertTrue((cp.stderr or cp.stdout or "").strip())
        cp = self.t.push(self.serial, str(self.tmp / "nope"), str(self.tmp / "y"))
        self.assertNotEqual(cp.returncode, 0)

    # ---------------- 其它 ----------------

    def test_scratch_dir_is_an_absolute_path(self):
        self.assertTrue(self.t.scratch_dir.startswith("/"))

    def test_description_is_a_nonempty_caption_for_the_ui_card(self):
        self.assertTrue(type(self.t).description)


class AdbContract(ContractMixin, unittest.TestCase):
    KIND = "adb"


class LocalContract(ContractMixin, unittest.TestCase):
    KIND = "local"

    def test_always_online_and_has_no_device_list(self):
        self.assertTrue(self.t.is_online(self.serial))
        self.assertEqual(self.t.devices(), [])

    def test_root_commands_use_sudo_when_not_root(self):
        if os.geteuid() == 0:
            self.skipTest("以 root 运行：直接模式")
        self.assertEqual(self.t._mode[self.serial], "sudo")

    def test_params_are_closed_any_setting_is_rejected(self):
        self.assertEqual(type(self.t).declared_params(), {})


class SshContract(ContractMixin, unittest.TestCase):
    KIND = "ssh"

    def test_online_when_a_command_runs(self):
        self.assertTrue(self.t.is_online(self.serial))

    def test_unreachable_when_authentication_fails(self):
        os.environ["FAKE_SSH_PASSWORD"] = "secret"             # 服务器只接受密码，而我们只配了密钥（BatchMode）
        self.assertFalse(create_transport("ssh", {}).is_online(self.serial))


class TransportMissingTest(unittest.TestCase):
    def test_a_missing_binary_is_reported_before_anything_runs(self):
        with self.assertRaisesRegex(RuntimeError, "adb not found"):
            create_transport("adb", {"adb_bin": "/nonexistent/adb"}).ensure_available()
        with self.assertRaisesRegex(RuntimeError, "找不到 '/nonexistent/ssh'"):
            create_transport("ssh", {"ssh_bin": "/nonexistent/ssh"}).ensure_available()
        create_transport("local").ensure_available()

    def test_privileged_command_before_the_probe_is_an_error_for_every_transport(self):
        for kind in ("adb", "local", "ssh"):
            with self.subTest(kind=kind), self.assertRaises(TransportError):
                create_transport(kind).shell_root(SERIALS[kind], "echo hi")


if __name__ == "__main__":
    unittest.main()
