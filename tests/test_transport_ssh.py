"""SshTransport 的专有行为：命令行构造、连接复用、密码经 SSH_ASKPASS（永不出现在命令行/环境值/日志）、sudo 密码走 stdin、
password_file 权限检查、scp 传文件。用假 ssh/scp/sudo（见 fake_bins.py）。"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_bins import calls, make_fake_bin_dir, read_log, with_path  # noqa: E402
from exp_framework.transport import create_transport  # noqa: E402

HOST = "tester@10.0.0.9"
PASSWORD = "S3cr3t-pw!"


class SshCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_tssh_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = make_fake_bin_dir(self.tmp)
        self.log = self.tmp / "calls.jsonl"
        self.cache = self.tmp / "cache"
        env = with_path(self.fake, {"FAKE_LOG": str(self.log), "XDG_CACHE_HOME": str(self.cache)})
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def password_file(self, mode=0o600, text=PASSWORD + "\n"):
        pf = self.tmp / "pw"
        pf.write_text(text)
        pf.chmod(mode)
        return pf

    def ssh_calls(self):
        return calls(self.log, "ssh")

    def remote_cmd(self, argv):
        """假 ssh 收到的最后一个参数 = 远端命令串。"""
        return argv[-1]


class KeyOnlyCommandLineTest(SshCase):
    def test_options_connection_reuse_hostkey_policy_and_batchmode(self):
        t = create_transport("ssh")
        t.run(HOST, "echo hi")
        argv = self.ssh_calls()[0]
        opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
        self.assertIn("BatchMode=yes", opts)                                    # 绝不弹密码提示，失败立刻报错
        self.assertIn("StrictHostKeyChecking=accept-new", opts)                 # 记住第一次见到的主机，指纹变了就拒绝
        self.assertNotIn("StrictHostKeyChecking=no", opts)
        self.assertIn("ControlMaster=auto", opts)                               # 连接复用：采样每秒执行命令
        self.assertIn("ControlPersist=300", opts)
        self.assertIn("ConnectTimeout=10", opts)
        self.assertIn("LogLevel=ERROR", opts)
        control = [o for o in opts if o.startswith("ControlPath=")][0]
        self.assertTrue(control.startswith(f"ControlPath={self.cache}/expf/ssh/"), control)
        self.assertLess(len(control.split("=", 1)[1]) + 40, 104, "unix socket 路径不能超过 104 字节")
        self.assertEqual(argv[argv.index("-p") + 1], "22")
        self.assertEqual(argv[-2], HOST)

    def test_remote_command_is_handed_to_posix_sh_as_one_quoted_argument(self):
        create_transport("ssh").run(HOST, "echo 'a b'; echo $HOME")
        self.assertEqual(self.remote_cmd(self.ssh_calls()[0]), "sh -c " + shlex.quote("echo 'a b'; echo $HOME"))

    def test_port_identity_and_timeouts_are_applied(self):
        key = self.tmp / "id_x"
        key.write_text("k")
        create_transport("ssh", {"port": 2222, "identity_file": str(key), "connect_timeout_s": 3,
                                 "control_persist_s": 60}).run(HOST, "true")
        argv = self.ssh_calls()[0]
        self.assertEqual(argv[argv.index("-p") + 1], "2222")
        self.assertEqual(argv[argv.index("-i") + 1], str(key))
        opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
        self.assertIn("IdentitiesOnly=yes", opts)
        self.assertIn("ConnectTimeout=3", opts)
        self.assertIn("ControlPersist=60", opts)

    def test_no_password_environment_in_key_only_mode(self):
        create_transport("ssh").run(HOST, "true")
        self.assertEqual(read_log(self.log)[0]["env"], {})

    def test_cache_dir_is_private(self):
        create_transport("ssh").run(HOST, "true")
        mode = stat.S_IMODE(os.stat(self.cache / "expf" / "ssh").st_mode)
        self.assertEqual(mode, 0o700)

    def test_bad_params_are_rejected_by_the_declaration(self):
        from exp_framework.experiment import manifest as mf
        specs = type(create_transport("ssh")).declared_params()
        errs = mf.check_values(specs, {"prot": 22, "port": "x"}, "t")
        self.assertTrue(any("是不是 'port'" in e for e in errs), errs)
        self.assertTrue(any("port: 应为 integer" in e for e in errs), errs)


class PasswordAuthTest(SshCase):
    def setUp(self):
        super().setUp()
        os.environ["FAKE_SSH_PASSWORD"] = PASSWORD

    def make(self, **kw):
        return create_transport("ssh", {"password_file": str(self.password_file()), **kw})

    def test_logs_in_with_the_password_through_ssh_askpass(self):
        t = self.make()
        t.ensure_available()
        cp = t.run(HOST, "echo hi")
        self.assertEqual((cp.returncode, cp.stdout.strip()), (0, "hi"))
        rec = read_log(self.log)[0]
        opts = rec["options"]
        self.assertNotIn("BatchMode=yes", opts)
        self.assertEqual(rec["env"]["SSH_ASKPASS_REQUIRE"], "force")
        self.assertEqual(rec["env"]["EXPF_SSH_PASSWORD_FILE"], str(self.tmp / "pw"))
        askpass = Path(rec["env"]["SSH_ASKPASS"])
        self.assertEqual(stat.S_IMODE(askpass.stat().st_mode), 0o700)
        self.assertIn('cat -- "$EXPF_SSH_PASSWORD_FILE"', askpass.read_text())
        self.assertNotIn(PASSWORD, askpass.read_text(), "askpass 脚本里不含密码本身，只读文件")

    def test_the_password_never_appears_in_argv_environment_values_or_logs(self):
        t = self.make()
        t.run(HOST, "echo hi")
        t.push(HOST, str(self.password_file(text="x")), str(self.tmp / "o"))
        blob = json.dumps(read_log(self.log))
        self.assertNotIn(PASSWORD, blob)

    def test_wrong_password_is_a_clear_failure_not_a_hang(self):
        pf = self.password_file(text="wrong\n")
        cp = create_transport("ssh", {"password_file": str(pf)}).run(HOST, "echo hi")
        self.assertEqual(cp.returncode, 255)
        self.assertIn("Permission denied", cp.stderr)

    def test_scp_uses_the_same_password_mechanism(self):
        src = self.tmp / "f.txt"
        src.write_text("data")
        t = self.make()
        self.assertEqual(t.push(HOST, str(src), str(self.tmp / "copied.txt")).returncode, 0)
        self.assertEqual((self.tmp / "copied.txt").read_text(), "data")
        scp = calls(self.log, "scp")[0]
        self.assertIn("-q", scp)
        self.assertEqual(scp[scp.index("-P") + 1], "22")
        self.assertEqual(scp[-2:], [str(src), f"{HOST}:{self.tmp / 'copied.txt'}"])
        rec = [r for r in read_log(self.log) if r["bin"] == "scp"][0]
        self.assertEqual(rec["env"]["SSH_ASKPASS_REQUIRE"], "force")

    def test_scp_recursive_flag_only_for_directories(self):
        d = self.tmp / "dir"
        d.mkdir()
        (d / "a").write_text("1")
        f = self.tmp / "file"
        f.write_text("2")
        t = self.make()
        t.push(HOST, str(d), str(self.tmp / "out1"))
        t.push(HOST, str(f), str(self.tmp / "out2"))
        first, second = calls(self.log, "scp")
        self.assertIn("-r", first)
        self.assertNotIn("-r", second)


class PasswordFileChecksTest(SshCase):
    def test_world_readable_password_file_is_refused_with_the_fix(self):
        pf = self.password_file(mode=0o644)
        with self.assertRaisesRegex(RuntimeError, rf"权限过宽.*chmod 600 {pf}"):
            create_transport("ssh", {"password_file": str(pf)}).ensure_available()

    def test_group_readable_is_refused_too(self):
        with self.assertRaisesRegex(RuntimeError, "权限过宽"):
            create_transport("ssh", {"password_file": str(self.password_file(mode=0o640))}).ensure_available()

    def test_missing_file_and_directory(self):
        with self.assertRaisesRegex(RuntimeError, "password_file 读不了"):
            create_transport("ssh", {"password_file": str(self.tmp / "nope")}).ensure_available()
        with self.assertRaisesRegex(RuntimeError, "不是普通文件"):
            create_transport("ssh", {"password_file": str(self.tmp)}).ensure_available()

    def test_tilde_in_the_path_is_expanded(self):
        home = self.tmp / "home"
        home.mkdir()
        (home / "pw").write_text("p")
        (home / "pw").chmod(0o600)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            create_transport("ssh", {"password_file": "~/pw"}).ensure_available()


class PrivilegeTest(SshCase):
    """ssh 的特权：uid 0 → 直接；`sudo -n` → sudo；有 password_file → `sudo -S`（密码经 ssh 的标准输入）。"""

    def non_root_only(self):
        # 假 ssh 在本机执行命令，`id -u` 是测试进程的 uid；以 root 跑测试时这些分支走不到
        if os.geteuid() == 0:
            self.skipTest("以 root 运行：ssh 的 `id -u` 直接是 0")

    def test_passwordless_sudo_is_used_as_sudo_dash_n(self):
        self.non_root_only()
        os.environ["FAKE_SUDO_NOPASSWD"] = "1"
        t = create_transport("ssh")
        t.ensure_privilege(HOST)
        self.log.unlink()
        self.assertEqual(t.shell_root(HOST, "echo hi").strip(), "hi")
        self.assertEqual(self.remote_cmd(self.ssh_calls()[0]), "sudo -n sh -c 'echo hi'")

    def test_sudo_password_travels_on_stdin_never_on_the_command_line(self):
        self.non_root_only()
        os.environ.update({"FAKE_SSH_PASSWORD": PASSWORD, "FAKE_SUDO_PASSWORD": PASSWORD})
        t = create_transport("ssh", {"password_file": str(self.password_file())})
        t.ensure_privilege(HOST)
        self.log.unlink()
        self.assertEqual(t.shell_root(HOST, "echo hi").strip(), "hi")
        ssh = read_log(self.log)[0]
        self.assertEqual(ssh["stdin"], PASSWORD + "\n")                       # 经 ssh 标准输入
        self.assertEqual(self.remote_cmd(ssh["argv"]), "sudo -S -p '' sh -c 'echo hi'")
        self.assertNotIn(PASSWORD, json.dumps(ssh["argv"]))                   # 命令行里没有（远端 ps 看不到）
        sudo = [r for r in read_log(self.log) if r["bin"] == "sudo"][0]
        self.assertEqual(sudo["stdin"], PASSWORD + "\n")

    def test_wrong_sudo_password_fails_the_probe_with_guidance(self):
        self.non_root_only()
        os.environ.update({"FAKE_SSH_PASSWORD": PASSWORD, "FAKE_SUDO_PASSWORD": "different"})
        t = create_transport("ssh", {"password_file": str(self.password_file())})
        with self.assertRaisesRegex(RuntimeError, r"no privilege mode available on .*`sudo -S` 也失败"):
            t.ensure_privilege(HOST)

    def test_no_sudo_and_no_password_file_says_how_to_fix_it(self):
        self.non_root_only()
        with self.assertRaisesRegex(RuntimeError, r"`sudo -n` 失败.*password_file.*免密 sudo"):
            create_transport("ssh").ensure_privilege(HOST)

    def test_unreachable_host_is_reported_as_a_connection_problem_not_a_privilege_problem(self):
        os.environ["FAKE_SSH_PASSWORD"] = PASSWORD                # 只接受密码，而我们只配密钥
        with self.assertRaisesRegex(RuntimeError, r"ssh 连不上 .*Permission denied.*password_file"):
            create_transport("ssh").ensure_privilege(HOST)

    def test_running_as_uid_zero_uses_no_sudo_at_all(self):
        if os.geteuid() != 0:
            self.skipTest("需要 root")
        t = create_transport("ssh")
        t.ensure_privilege(HOST)
        self.assertEqual(t._mode[HOST], "direct")


if __name__ == "__main__":
    unittest.main()
