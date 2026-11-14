"""exec_proc 单测：argv 构造、host 真进程启停回收、device 端命令序列（adb 全 mock）。"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from transport_helpers import bind_adb  # noqa: E402
from exp_framework.utils import exec_proc  # noqa: E402
from exp_framework.utils.exec_proc import (  # noqa: E402
    ProcHandle,
    build_argv,
    cleanup,
    collect,
    is_alive,
    read_exit_code,
    read_pid,
    residuals,
    start,
    stop,
)

# 下面两个 fixture 都“跑到被信号杀掉为止”。循环以工作目录存在为前提（用例崩了把 workdir 删掉之后
# 它们自己就退出），再加一个约 5min 的转数上限（pytest 被 SIGKILL 时没人收尾，只能靠它兜底），
# 不会像 `while true` 那样一路转到重启。
SCRIPT_GRACEFUL = """#!/bin/sh
trap 'echo got_int > "$EXPF_OUT/result.txt"; exit 0' INT
echo started > "$EXPF_OUT/started.txt"
i=0; while [ -d "$EXPF_OUT" ] && [ $i -lt 3000 ]; do i=$((i+1)); sleep 0.1; done
"""

SCRIPT_STUBBORN = """#!/bin/sh
trap '' INT TERM
echo started > "$EXPF_OUT/started.txt"
i=0; while [ -d "$EXPF_OUT" ] && [ $i -lt 3000 ]; do i=$((i+1)); sleep 0.1; done
"""

SCRIPT_QUICK = """#!/bin/sh
echo "$@" > "$EXPF_OUT/args.txt"
exit 3
"""


# --- 宿主 sh 跑 device_wrapper 的收尾装置 -----------------------------------
# 这些用例的 fixture 脚本都“跑到被信号杀掉为止”。用例一旦中途失败（断言失败、超时、被打断），
# 测试体里的 os.killpg 就跑不到：wrapper 和脚本一直活到重启；而 addCleanup 先把临时目录删了，
# 等 @D/entry_gone 的循环就再也等不到（一次被打断的 pytest 这样漏了 41 个壳跑了 11 天）。
# 三条防线：每个用例都登记“按 stop() 的升级序列清整个进程组”；fixture 循环以工作目录存在为前提；
# 每个循环还有转数上限（见 WrapperCase.PRELUDE），连 pytest 被 SIGKILL 也不会无限期留着。

def _pid_dead(pid: int) -> bool:
    """进程已死或已成僵尸。"""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat[stat.rfind(")") + 1:].split()[0] == "Z"


def _wait_until(cond, t=8.0, interval=0.05) -> bool:
    end = time.monotonic() + t
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(interval)
    return bool(cond())


def _group_alive(pgid: int) -> bool:
    """进程组里还有非僵尸成员吗。"""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        fields = stat[stat.rfind(")") + 1:].split()
        if len(fields) >= 3 and fields[0] != "Z" and fields[2] == str(pgid):
            return True
    return False


def _sweep_workdir(d: Path) -> None:
    """清掉工作目录里 pidfile 指向的整个进程组：INT → TERM → KILL，与 exec_proc.stop 同序。

    动手前校验 /proc/<pid>/cmdline 含本工作目录（同设备端 _device_is_ours）：pidfile 里的号码
    可能已被无关进程复用，test_a_non_leader_wrapper_neither_waits_nor_sweeps 更是故意让 pid
    落在调用方的组里，照原样 killpg 就会杀掉 pytest 自己。
    """
    try:
        pid = int((d / "pid").read_text().strip())
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace")
    except (OSError, ValueError):
        return
    if str(d) not in cmdline:
        return
    for sig, wait_s in ((signal.SIGINT, 2.0), (signal.SIGTERM, 2.0), (signal.SIGKILL, 5.0)):
        if not _group_alive(pid):
            return
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        _wait_until(lambda: not _group_alive(pid), t=wait_s)


def _reap_wrapper(d: Path, proc: subprocess.Popen) -> None:
    """收尾：先清组，再回收外层 setsid——顺序反了 wait 会卡在跑不完的脚本上。"""
    _sweep_workdir(d)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


class WrapperCase(unittest.TestCase):
    """在宿主 sh 里真跑 device_wrapper 的用例的公共装置：建目录、起 wrapper、登记收尾。"""

    TMP_PREFIX = "expf_wrap_"

    # 每个 fixture 脚本的公共开头。fixture 的循环都用 running 作条件：
    # 工作目录还在、且没跑过上限（约 3000 × sleep 0.1 ≈ 5min）。pytest 被 SIGKILL 时没有任何
    # 收尾会执行，目录也还在，只有这个上限能保证 fixture 不会一路跑到重启。
    PRELUDE = ("n=0\n"
               "running() { n=$((n+1)); [ \"$n\" -le 3000 ] && [ -d @D ]; }\n")

    def _mk(self, body: str) -> Path:
        d = Path(tempfile.mkdtemp(prefix=self.TMP_PREFIX))
        self.addCleanup(shutil.rmtree, d, True)
        self.addCleanup(_sweep_workdir, d)          # LIFO：先杀进程组，再删目录
        text = (self.PRELUDE + body).replace("@D", str(d))
        (d / "e.sh").write_text("#!/bin/sh\n" + text)
        (d / "e.sh").chmod(0o755)
        return d

    @staticmethod
    def _inner(d: Path, grace_s: int, args_str: str = "") -> str:
        return exec_proc.device_wrapper(str(d / "pid"), str(d / "log"),
                                        str(d / "exit_code"), "e.sh", args_str,
                                        grace_s=grace_s)

    def _start(self, d: Path, grace_s: int = 0) -> subprocess.Popen:
        """独立会话（组长）起 wrapper。收尾在 _reap_wrapper 里，用例没走到 os.killpg 也不会漏。"""
        proc = subprocess.Popen(["setsid", "sh", "-c", self._inner(d, grace_s)], cwd=d,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(_reap_wrapper, d, proc)
        return proc

    def _run_once(self, d: Path, grace_s: int = 0, args_str: str = "",
                  inner: str = "") -> None:
        """同步跑一遍（脚本自己会退出）；超时也先清组再抛出。"""
        try:
            subprocess.run(["setsid", "-w", "sh", "-c", inner or self._inner(d, grace_s, args_str)],
                           cwd=d, timeout=30, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            _sweep_workdir(d)
            raise


class WrapperFixtureHygieneTest(WrapperCase):
    """fixture 脚本自己也要能收尾。

    真事：一次被打断的 pytest 留下 41 个 `while true; do sleep 0.1; done` 的壳；cleanup 把临时目录
    删掉后它们永远不会退出，在主机上跑了 11 天（而且不是实验，是测试用例）。所以 fixture 的循环
    一律以工作目录存在为前提：目录一消失，等信号的、等哨兵的都自己退。
    """

    TMP_PREFIX = "expf_hyg_"

    def test_fixture_loop_ends_when_its_workdir_disappears(self):
        d = self._mk("touch @D/ready\nwhile running; do sleep 0.1; done\n")
        proc = self._start(d)
        self.assertTrue(_wait_until(lambda: (d / "ready").exists()))
        pid = int((d / "pid").read_text())
        self.assertTrue(_group_alive(pid), "脚本应当还在循环里")
        shutil.rmtree(d)
        self.assertTrue(_wait_until(lambda: not _group_alive(pid)),
                        "目录消失后 fixture 必须自己退出，不能像 while true 那样转到重启")
        proc.wait(timeout=10)

    def test_sentinel_wait_loop_also_gives_up_when_the_workdir_is_gone(self):
        """等 @D/entry_gone 的子孙：目录被删就永远等不到哨兵，所以循环必须同时看目录还在不在。"""
        d = self._mk("( while [ ! -e @D/entry_gone ] && [ -d @D ]; do sleep 0.05; done ) &\n"
                     "touch @D/ready\n"
                     "while running; do sleep 0.1; done\n")
        proc = self._start(d)
        self.assertTrue(_wait_until(lambda: (d / "ready").exists()))
        pid = int((d / "pid").read_text())
        shutil.rmtree(d)
        self.assertTrue(_wait_until(lambda: not _group_alive(pid)), "等哨兵文件的子孙也必须能退出")
        proc.wait(timeout=10)


class BuildArgvTest(unittest.TestCase):
    def test_plain_scalar(self):
        self.assertEqual(build_argv({"interval_s": 2}), ["--interval_s", "2"])

    def test_flag_override(self):
        schema = {"procs": {"flag": "-p"}}
        self.assertEqual(build_argv({"procs": ["a", "b"]}, schema), ["-p", "a,b"])

    def test_bool_true_only_flag(self):
        self.assertEqual(build_argv({"quiet": True}), ["--quiet"])

    def test_bool_false_omitted(self):
        self.assertEqual(build_argv({"quiet": False}), [])

    def test_none_and_enabled_skipped(self):
        self.assertEqual(build_argv({"a": None, "enabled": True, "b": 1}),
                         ["--b", "1"])

    def test_empty_list_omitted(self):
        self.assertEqual(build_argv({"procs": []}), [])

    def test_order_follows_params_order(self):
        self.assertEqual(build_argv({"b": 1, "a": 2}),
                         ["--b", "1", "--a", "2"])

    def test_values_not_split_or_shell_quoted(self):
        self.assertEqual(build_argv({"name": "a b"}), ["--name", "a b"])


class HostProcTest(unittest.TestCase):
    NAME = "expfjob"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_test_"))
        self.script_dir = self.tmp / "scripts"
        self.script_dir.mkdir()
        self.scripts = {}
        for filename, content in (("graceful.sh", SCRIPT_GRACEFUL),
                                  ("stubborn.sh", SCRIPT_STUBBORN),
                                  ("quick.sh", SCRIPT_QUICK)):
            path = self.script_dir / filename
            path.write_text(content, encoding="utf-8")
            path.chmod(0o755)
            self.scripts[filename] = path
        self.handles = []

    def tearDown(self):
        for handle in self.handles:
            cleanup("host", "", handle.name)
            shutil.rmtree(os.path.dirname(handle.workdir), ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start(self, script_name, argv=()):
        handle = start("host", "", self.NAME, self.scripts[script_name],
                       list(argv))
        self.handles.append(handle)
        return handle

    @staticmethod
    def _wait_for(cond, timeout=5.0, interval=0.02):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cond():
                return True
            time.sleep(interval)
        return bool(cond())

    def test_start_runs_in_workdir_with_env_and_records_exit_code(self):
        handle = self._start("quick.sh", ["--a", "1"])
        self.assertTrue(self._wait_for(
            lambda: not is_alive(handle) and read_exit_code(handle) is not None))
        self.assertEqual(read_exit_code(handle), 3)
        local_dir = self.tmp / "collected"
        files = collect(handle, local_dir)
        self.assertIn("args.txt", files)
        text = (local_dir / handle.name / "args.txt").read_text(
            encoding="utf-8").strip()
        self.assertEqual(text, "--a 1")
        self.assertEqual(os.path.basename(handle.workdir), handle.name)

    def test_stop_sends_int_and_collects_result(self):
        handle = self._start("graceful.sh")
        started = Path(handle.workdir) / "started.txt"
        self.assertTrue(self._wait_for(started.exists))
        result = stop(handle)
        self.assertIs(result["exited"], True)
        self.assertEqual(result["signal"], "INT")
        self.assertEqual(result["exit_code"], 0)
        files = collect(handle, self.tmp / "collected")
        for expected in ("result.txt", "stdout.log", "pid", "started.txt"):
            self.assertIn(expected, files)

    def test_stop_escalates_to_kill(self):
        handle = self._start("stubborn.sh")
        started = Path(handle.workdir) / "started.txt"
        self.assertTrue(self._wait_for(started.exists))
        result = stop(handle, timeout_s=0.5, term_wait_s=0.5)
        self.assertEqual(result["signal"], "KILL")
        self.assertIs(result["exited"], True)

    def test_stop_already_exited_is_noop(self):
        handle = self._start("quick.sh")
        self.assertTrue(self._wait_for(lambda: read_exit_code(handle) == 3))
        result = stop(handle)
        self.assertEqual(result, {"signal": None, "exited": True, "exit_code": 3})

    def test_cleanup_kills_but_keeps_workdir(self):
        handle = self._start("stubborn.sh")
        started = Path(handle.workdir) / "started.txt"
        self.assertTrue(self._wait_for(started.exists))
        cleanup("host", "", handle.name)
        self.assertTrue(self._wait_for(lambda: not is_alive(handle)))
        self.assertTrue(os.path.isdir(handle.workdir))

    def test_residuals_reports_running_process(self):
        handle = self._start("graceful.sh")
        state = {"pid": None}

        def ready():
            state["pid"] = read_pid(handle)
            return (Path(handle.workdir) / "started.txt").exists() \
                and state["pid"] is not None
        self.assertTrue(self._wait_for(ready))
        self.assertIn(f"{handle.name} 残留 (pid {state['pid']})",
                      residuals("host", "", handle.name))
        stop(handle)
        self.assertEqual(residuals("host", "", handle.name), [])

    def test_invalid_runs_on_raises(self):
        entry = self.scripts["quick.sh"]
        with self.assertRaises(ValueError):
            start("cloud", "", "x", entry, [])
        with self.assertRaises(ValueError):
            cleanup("cloud", "", "x")
        with self.assertRaises(ValueError):
            residuals("cloud", "", "x")

    def test_missing_entry_raises(self):
        with self.assertRaises(FileNotFoundError):
            start("host", "", "x", Path("/nonexistent/x"), [])

    def test_collect_returns_sorted_relative_paths(self):
        handle = self._start("quick.sh")
        self.assertTrue(self._wait_for(
            lambda: not is_alive(handle) and read_exit_code(handle) is not None))
        files = collect(handle, self.tmp / "collected")
        self.assertTrue(files)
        self.assertEqual(files, sorted(files))
        for name in files:
            self.assertFalse(name.startswith("/"))


class DeviceCommandTest(unittest.TestCase):
    NAME = "tool"

    def setUp(self):
        bind_adb("SER")
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_device_test_"))
        self.entry = self.tmp / "entry.sh"
        self.entry.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.entry.chmod(0o755)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _patch(self, side_effect=None):
        """设备侧三个动作都经传输层：shell_root / push / pull（argv 级别的断言在 test_transport_adb.py）。"""
        patches = {name: mock.patch(f"exp_framework.utils.exec_proc.transport.{name}")
                   for name in ("shell_root", "push", "pull")}
        m = {name: p.start() for name, p in patches.items()}
        for p in patches.values():
            self.addCleanup(p.stop)
        m["shell_root"].return_value = ""               # 真实的 shell_root 永远返回 str
        if side_effect is not None:
            m["shell_root"].side_effect = side_effect
        ok = subprocess.CompletedProcess([], 0, "", "")
        m["push"].return_value = ok
        m["pull"].return_value = ok
        return m["shell_root"], m["push"], m["pull"]

    @staticmethod
    def _handle():
        return ProcHandle("tool", "device", "SER", "/data/local/tmp/expf/tool",
                          "/data/local/tmp/expf/tool/pid",
                          "/data/local/tmp/expf/tool/stdout.log",
                          "/data/local/tmp/expf/tool/exit_code")

    def test_start_device_command_sequence(self):
        m_root, m_push, _m_pull = self._patch()
        start("device", "SER", self.NAME, self.entry, ["--name", "a b"],
              env={"K": "v w"})
        cmds = [call.args[1] for call in m_root.call_args_list]
        self.assertEqual(len(cmds), 4)
        self.assertIn("OURS", cmds[0])                 # 启动前先检查上次遗留（身份校验）
        self.assertNotIn("rm -rf", cmds[0])            # 检查本身不删任何东西
        self.assertIn("rm -rf", cmds[1])
        self.assertIn("mkdir -p", cmds[1])
        self.assertIn("chmod 755", cmds[2])
        startup = cmds[3]
        for token in ("cd /data/local/tmp/expf/tool",
                      "EXPF_OUT=/data/local/tmp/expf/tool",
                      "EXPF_SERIAL=SER",
                      "K='v w'",
                      "setsid sh -c",
                      "'a b'",
                      "/data/local/tmp/expf/tool/pid",
                      "/data/local/tmp/expf/tool/exit_code",
                      "/data/local/tmp/expf/tool/stdout.log"):
            self.assertIn(token, startup)
        m_push.assert_called_once_with("SER", self.entry, "/data/local/tmp/expf/tool/" + self.entry.name,
                                       timeout_s=120)

    def test_device_push_failure_raises(self):
        _m_root, m_push, _m_pull = self._patch()
        m_push.return_value = subprocess.CompletedProcess([], 1, "", "no device")
        with self.assertRaises(RuntimeError) as ctx:
            start("device", "SER", self.NAME, self.entry, [])
        self.assertIn("push 失败", str(ctx.exception))

    def test_device_stop_signal_sequence(self):
        cmds = []

        def fake_root(serial, cmd, timeout_s=30, check=False, **kwargs):
            cmds.append(cmd)
            if "kill -0" in cmd:
                return "alive"
            if "cat" in cmd and "/pid" in cmd:
                return "1234"
            return ""
        self._patch(side_effect=fake_root)
        result = stop(self._handle(), timeout_s=0.1, term_wait_s=0.1,
                      poll_s=0.01)
        signals = []
        for cmd in cmds:
            for name in ("kill -s INT", "kill -s TERM", "kill -s KILL"):
                if name in cmd:
                    signals.append(name)
                    break
        self.assertEqual(signals[:3], ["kill -s INT", "kill -s TERM", "kill -s KILL"])
        self.assertEqual(result["signal"], "KILL")

    def test_device_stop_exits_after_int(self):
        state = {"int_sent": False}
        cmds = []

        def fake_root(serial, cmd, timeout_s=30, check=False, **kwargs):
            cmds.append(cmd)
            if "kill -s INT" in cmd:
                state["int_sent"] = True
                return ""
            if "kill -0" in cmd:
                return "" if state["int_sent"] else "alive"
            if "cat" in cmd and "/pid" in cmd:
                return "1234"
            return ""
        self._patch(side_effect=fake_root)
        result = stop(self._handle(), timeout_s=0.5, term_wait_s=0.5,
                      poll_s=0.01)
        self.assertIs(result["exited"], True)
        self.assertEqual(result["signal"], "INT")
        self.assertFalse(any("kill -s TERM" in cmd for cmd in cmds))

    def test_device_collect_uses_adb_pull(self):
        _m_root, _m_push, m_pull = self._patch()
        local_dir = self.tmp / "pull_out"
        collect(self._handle(), local_dir)
        m_pull.assert_called_once_with("SER", "/data/local/tmp/expf/tool", local_dir, timeout_s=300)

    def test_device_pull_failure_raises(self):
        _m_root, _m_push, m_pull = self._patch()
        m_pull.return_value = subprocess.CompletedProcess([], 1, "", "pull err")
        with self.assertRaises(RuntimeError) as ctx:
            collect(self._handle(), self.tmp / "pull_out")
        self.assertIn("pull 失败", str(ctx.exception))

    def test_device_cleanup_only_kills_no_rm(self):
        m_root, _m_push, _m_pull = self._patch()
        cleanup("device", "SER", "tool")
        self.assertEqual(len(m_root.call_args_list), 1)
        cmd = m_root.call_args_list[0].args[1]
        self.assertIn("kill -s KILL", cmd)
        self.assertIn('"$OURS" = 1', cmd, "杀之前必须先校验 pid 确实是本包的 wrapper")
        self.assertNotIn("rm ", cmd)


class DeviceWrapperTest(WrapperCase):
    """设备端包装命令的行为。真机 1A 上发现的缺陷：整组信号把外层 shell 一起杀掉，
    exit_code 丢失。这里用本机 sh 实际执行同一段包装，守住三条性质。"""

    def test_exit_code_survives_a_group_signal_and_script_trap_still_works(self):
        d = self._mk("trap 'echo got_int > @D/result.txt; exit 7' INT\n"
                     "touch @D/ready\n"
                     "while running; do sleep 0.1; done\n")
        proc = self._start(d)
        self.assertTrue(_wait_until(lambda: (d / "ready").exists()), "脚本没有起来")
        os.killpg(int((d / "pid").read_text()), signal.SIGINT)
        proc.wait(timeout=10)
        self.assertEqual((d / "result.txt").read_text().strip(), "got_int", "脚本自己的 trap INT 必须仍然生效")
        self.assertEqual((d / "exit_code").read_text().strip(), "7", "信号终止后退出码必须被记录")

    def test_children_die_with_the_group(self):
        """整组信号覆盖派生的子孙进程。

        注意 shell 差异：POSIX 规定非交互 shell 里 `cmd &` 启动的命令**忽略 SIGINT**（dash 如此，
        Android 的 mksh 实测不会）。所以这里发 TERM——这正是 exec_proc.stop 在 INT 之后的升级一级，
        保证无论 shell 怎么处置 INT，序列走完后不残留。"""
        d = self._mk("sleep 300 &\necho $! > @D/child.pid\ntouch @D/ready\n"
                     "while running; do sleep 0.1; done\n")
        self._start(d)
        self.assertTrue(_wait_until(lambda: (d / "ready").exists()))
        child = int((d / "child.pid").read_text())
        os.killpg(int((d / "pid").read_text()), signal.SIGTERM)
        self.assertTrue(_wait_until(lambda: _pid_dead(child), t=3),
                        "派生的子进程必须随进程组被杀")

    def test_natural_exit_code_recorded(self):
        d = self._mk("exit 3\n")
        self._run_once(d)
        self.assertEqual((d / "exit_code").read_text().strip(), "3")

    def test_arguments_are_passed_and_shell_special_chars_survive(self):
        d = self._mk('printf "%s|" "$@" > out.txt\n')
        args = " ".join(exec_proc.q(a) for a in ["--x", "a b", "$HOME", "it's"])
        self._run_once(d, args_str=args)
        self.assertEqual((d / "out.txt").read_text(), "--x|a b|$HOME|it's|")


class DeviceIdentityGuardTest(unittest.TestCase):
    """pidfile 可能陈旧（上次的进程早已死光，号码被无关进程复用）。

    cleanup/residuals/start 的清扫都读 pidfile 里的号码；不校验身份就 `kill -s KILL -- -$P` 会误杀无关进程，
    或把无关进程报成“残留”。这里在本机用真实的 sh、真实的 pidfile、真实的进程执行
    exec_proc 生成的同一段设备端片段。"""

    def setUp(self):
        bind_adb("SER")
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_ident_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.procs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for pr in self.procs:
            try:
                os.killpg(pr.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                pr.wait(timeout=5)
            except Exception:
                pass

    def _run(self, workdir, tail):
        """在本机 sh 里执行 _device_is_ours(workdir) + tail，返回 stdout。"""
        script = exec_proc._device_is_ours(str(workdir)) + tail
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=10).stdout

    def _spawn(self, argv_tail):
        pr = subprocess.Popen(["sleep", "300"] if argv_tail is None else ["sh", "-c", argv_tail, "x"],
                              start_new_session=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(pr)
        return pr

    def test_our_wrapper_is_recognised_and_group_is_killed(self):
        wd = self.tmp / "tool"
        wd.mkdir()
        # 与真实 wrapper 一样：命令行里带 workdir 路径，pidfile 在 workdir 下
        mine = self._spawn(f"sleep 300 # {wd}/pid")
        (wd / "pid").write_text(f"{mine.pid}\n")
        out = self._run(wd, 'if [ "$OURS" = 1 ]; then echo "ALIVE $P"; kill -s KILL -- -$P; fi')
        self.assertIn(f"ALIVE {mine.pid}", out)
        self.assertEqual(mine.wait(timeout=5), -signal.SIGKILL)

    def test_unrelated_process_with_reused_pid_is_left_alone(self):
        wd = self.tmp / "tool"
        wd.mkdir()
        stranger = self._spawn(None)                      # 命令行是 `sleep 300`，不含 workdir
        (wd / "pid").write_text(f"{stranger.pid}\n")     # 陈旧 pidfile：号码恰好被它占用
        out = self._run(wd, 'if [ "$OURS" = 1 ]; then echo "ALIVE $P"; kill -s KILL -- -$P; fi')
        self.assertNotIn("ALIVE", out)
        self.assertIsNone(stranger.poll(), "无关进程绝不能被误杀")

    def test_stale_pidfile_pointing_at_dead_pid_is_not_ours(self):
        wd = self.tmp / "tool"
        wd.mkdir()
        dead = subprocess.Popen(["true"])
        dead.wait()
        (wd / "pid").write_text(f"{dead.pid}\n")
        self.assertNotIn("ALIVE", self._run(wd, 'if [ "$OURS" = 1 ]; then echo "ALIVE $P"; fi'))

    def test_missing_or_garbage_pidfile_is_not_ours(self):
        wd = self.tmp / "tool"
        wd.mkdir()
        self.assertNotIn("ALIVE", self._run(wd, 'if [ "$OURS" = 1 ]; then echo "ALIVE $P"; fi'))
        (wd / "pid").write_text("not-a-pid\n")
        self.assertNotIn("ALIVE", self._run(wd, 'if [ "$OURS" = 1 ]; then echo "ALIVE $P"; fi'))

    def test_residuals_parse_alive_marker_from_the_device_output(self):
        for out, expected in (("ALIVE 77\n", ["tool 残留 (pid 77)"]), ("", []), ("junk", [])):
            with self.subTest(out=out), mock.patch(
                    "exp_framework.utils.exec_proc.transport.shell_root", return_value=out):
                self.assertEqual(residuals("device", "SER", "tool"), expected)

    def test_start_sweeps_a_leftover_before_wiping_the_workdir(self):
        """上次崩溃遗留的同名进程：必须在 rm -rf（删掉 pidfile）之前被清扫，之后就永远收不回了。"""
        order = []

        def fake_root(serial, cmd, timeout_s=30, check=False, **kw):
            if "OURS" in cmd and "ALIVE" in cmd:
                order.append("residual-check")
                return "ALIVE 4321\n"
            if "OURS" in cmd and "kill -s KILL" in cmd:
                order.append("sweep")
            elif "rm -rf" in cmd:
                order.append("rm")
            return ""
        entry = self.tmp / "e.sh"
        entry.write_text("#!/bin/sh\nexit 0\n")
        entry.chmod(0o755)
        with mock.patch("exp_framework.utils.exec_proc.transport.shell_root", side_effect=fake_root), \
                mock.patch("exp_framework.utils.exec_proc.transport.push",
                           return_value=subprocess.CompletedProcess([], 0, "", "")):
            start("device", "SER", "tool", entry, [])
        self.assertEqual(order[:3], ["residual-check", "sweep", "rm"])


class WrapperCleanupTest(WrapperCase):
    """入口退出后的宽限 + 清场（真机 1A 验证过的行为，这里用本机 sh 守住）。"""

    TMP_PREFIX = "expf_wc_"

    def test_orphan_that_ignores_int_is_swept_after_the_entry_exits(self):
        """入口因 INT 退出，留下忽略 INT 的后台子进程：以前变成孤儿，stop()/residuals 只看组长，发现不了。"""
        d = self._mk("( trap '' INT; exec sleep 300 ) &\necho $! > @D/child.pid\n"
                     "trap 'exit 0' INT\ntouch @D/ready\n"
                     "while running; do sleep 0.1; done\n")
        proc = self._start(d, grace_s=1)
        self.assertTrue(_wait_until(lambda: (d / "ready").exists()))
        child = int((d / "child.pid").read_text())
        os.killpg(int((d / "pid").read_text()), signal.SIGINT)
        self.assertTrue(_wait_until(lambda: (d / "exit_code").exists()))
        self.assertEqual((d / "exit_code").read_text().strip(), "0")
        self.assertFalse(_pid_dead(child), "宽限期内孤儿还活着——给子孙收尾的时间")
        proc.wait(timeout=10)
        self.assertTrue(_wait_until(lambda: _pid_dead(child)), "宽限结束后孤儿必须被清掉")

    def test_children_get_the_grace_period_to_finish_flushing(self):
        """入口先退时，子孙还需要时间落盘：不能入口一退就 KILL。

        不用 INT 触发子进程收尾：POSIX 规定非交互 shell 里 `cmd &` 忽略 SIGINT（本机 dash 如此，
        Android mksh 实测不会），测试会随 shell 而变。改成子进程轮询哨兵文件（入口退出时创建），
        看到后再花 0.4s “落盘”——验证的是宽限期的长度语义，与 shell 的信号处置无关。"""
        d = self._mk("( while [ ! -e @D/entry_gone ] && running; do sleep 0.05; done; "
                     "sleep 0.4; echo flushed > @D/flush.txt ) &\n"
                     "trap 'touch @D/entry_gone; exit 0' INT\ntouch @D/ready\n"
                     "while running; do sleep 0.1; done\n")
        proc = self._start(d, grace_s=3)
        self.assertTrue(_wait_until(lambda: (d / "ready").exists()))
        os.killpg(int((d / "pid").read_text()), signal.SIGINT)
        proc.wait(timeout=10)
        self.assertEqual((d / "flush.txt").read_text().strip(), "flushed",
                         "入口先退时，子孙的收尾落盘不能被立刻 KILL 截断")

    def test_zero_grace_does_cut_off_slow_children(self):
        """对照：宽限为 0 时同样的场景会截断子孙——证明上一个测试确实是宽限期在起作用，而不是巧合。"""
        d = self._mk("( while [ ! -e @D/entry_gone ] && running; do sleep 0.05; done; "
                     "sleep 0.4; echo flushed > @D/flush.txt ) &\n"
                     "trap 'touch @D/entry_gone; exit 0' INT\ntouch @D/ready\n"
                     "while running; do sleep 0.1; done\n")
        proc = self._start(d, grace_s=0)
        self.assertTrue(_wait_until(lambda: (d / "ready").exists()))
        os.killpg(int((d / "pid").read_text()), signal.SIGINT)
        proc.wait(timeout=10)
        time.sleep(0.8)
        self.assertFalse((d / "flush.txt").exists(), "grace=0 应当截断慢收尾的子孙")

    def test_not_a_group_leader_never_kills_the_callers_group(self):
        """回归：没有 setsid 时 `kill -KILL 0` 会杀掉调用方整个进程组（曾把 pytest 自己杀了）。
        守卫确保非组长只记录退出码、不清场。用一个“哨兵”进程和调用方同组，验证它活着。"""
        d = self._mk("exit 3\n")
        sentinel = subprocess.Popen(["sleep", "30"])          # 与本测试进程同组
        self.addCleanup(sentinel.kill)
        self.assertEqual(os.getpgid(sentinel.pid), os.getpgid(0))
        subprocess.run(["sh", "-c", self._inner(d, 0)], cwd=d, timeout=10)    # 没有 setsid
        self.assertEqual((d / "exit_code").read_text().strip(), "3")
        time.sleep(0.2)
        self.assertIsNone(sentinel.poll(), "非组长执行 wrapper 不能清场（否则就是杀了自己人）")

    def test_group_leader_sweeps_the_whole_group(self):
        d = self._mk("sleep 300 &\necho $! > @D/child.pid\nexit 5\n")
        self._run_once(d)
        child = int((d / "child.pid").read_text())
        self.assertEqual((d / "exit_code").read_text().strip(), "5")
        self.assertTrue(_wait_until(lambda: _pid_dead(child)))

    def test_grace_is_measured_in_wall_clock_not_in_number_of_checks(self):
        """每次检查要花扫描时间（进程多的机器上约 0.1s）。按“检查几次”算宽限的话，实际等待会比声明的长一截
        （曾经：声明 3s，实测 3.5s+）。这里把扫描人为拖慢到 0.5s/次且永远有成员，宽限 2s：
        墙钟计时 ≈ 2~3.3s；按次数（2s×5=10 次）算会 ≈ 7s。"""
        d = self._mk("exit 0\n")
        inner = self._inner(d, 2).replace(exec_proc._COUNT_OTHERS, "others() { sleep 0.5; OTHERS=1; }; ")
        inner = inner.replace("kill -s KILL 0", "true")
        t0 = time.monotonic()
        self._run_once(d, inner=inner)
        took = time.monotonic() - t0
        self.assertGreaterEqual(took, 1.9)
        self.assertLess(took, 4.5, f"宽限 2s 却等了 {took:.1f}s——像是按检查次数算的")

    def test_zero_grace_has_no_polling_loop_only_the_guarded_sweep(self):
        """grace=0：组长守卫之后直接清场，命令里不应有等待循环（扫描要几十到几百毫秒，“立即”就不立即了）。"""
        zero = exec_proc.device_wrapper("/p", "/l", "/e", "x", "", grace_s=0)
        three = exec_proc.device_wrapper("/p", "/l", "/e", "x", "", grace_s=3)
        self.assertIn("kill -s KILL 0", zero)
        self.assertNotIn("while :", zero)
        self.assertNotIn("tnow;", zero.split('"$$" ]; then')[-1])
        self.assertIn("while :", three)

    def test_default_grace_is_shorter_than_stop_int_wait(self):
        """GRACE_S 必须小于 stop() 里 INT 的默认等待，否则清场期间会被误升级到 TERM/KILL。"""
        import inspect
        default_timeout = inspect.signature(exec_proc.stop).parameters["timeout_s"].default
        self.assertLess(exec_proc.GRACE_S, default_timeout)



class HostWorkdirLeakTest(unittest.TestCase):
    """host 模式每次运行用 mkdtemp(prefix="expf_") 建工作目录；collect 之后源目录不再有用，
    不删就是每次运行泄漏一个 /tmp/expf_xxxx（一轮测试攒了 184 个）。"""

    def _run_to_end(self, body="exit 0", wait_s=8):
        d = Path(tempfile.mkdtemp(prefix="expf_hl_"))
        self.addCleanup(shutil.rmtree, d, True)
        entry = d / "e.sh"
        entry.write_text(f"#!/bin/sh\necho out > \"$EXPF_OUT/result.txt\"\n{body}\n")
        entry.chmod(0o755)
        h = exec_proc.start("host", "SER", "leakcheck", entry, [])
        end = time.monotonic() + wait_s
        while exec_proc.is_alive(h) and time.monotonic() < end:
            time.sleep(0.05)
        while exec_proc.read_exit_code(h) is None and time.monotonic() < end:
            time.sleep(0.05)
        return h, d

    def test_collect_removes_the_temp_dir_once_the_process_is_dead(self):
        h, d = self._run_to_end()
        src_parent = Path(h.workdir).parent
        self.assertTrue(src_parent.exists())
        files = exec_proc.collect(h, d / "out")
        self.assertIn("result.txt", files)                              # 产物已回收到结果目录
        self.assertEqual((d / "out" / "leakcheck" / "result.txt").read_text().strip(), "out")
        self.assertFalse(src_parent.exists(), "进程已死，mkdtemp 出来的源目录必须被删除")
        self.assertNotIn(h.workdir, exec_proc._HOST_PROCS)

    def test_collect_keeps_the_dir_while_the_process_is_still_running(self):
        # 这个用例要的就是“进程还活着”：等到进程结束是等不到的（sleep 30），以前每次都白等满 8 秒上限。
        # 给 1 秒让它启动并写出 result.txt 就够；进程已退出的用例仍用默认的 8 秒上限。
        h, d = self._run_to_end("sleep 30", wait_s=1)
        try:
            self.assertTrue(exec_proc.is_alive(h))
            exec_proc.collect(h, d / "out")                             # 中途 collect
            self.assertTrue(Path(h.workdir).exists(), "进程还在往里写，不能删")
        finally:
            exec_proc.cleanup("host", "SER", "leakcheck")
            shutil.rmtree(Path(h.workdir).parent, ignore_errors=True)


class HostExitCodeRaceTest(unittest.TestCase):
    """回归：host 进程“已死”必须与“退出码可读”同时成立。

    以前 is_alive 在进程变僵尸的瞬间返回 False，而 exit_code 由回收线程稍后才写。窗口里
    read_exit_code 读到 None，packaged 后端把成功退出(0)的脚本判成“退出码 None = 失败”
    （test_nonzero_exit... 在全量里偶发失败，12 次里约 1 次）。"""

    def test_exit_code_is_readable_the_moment_is_alive_turns_false(self):
        d = Path(tempfile.mkdtemp(prefix="expf_race_"))
        self.addCleanup(shutil.rmtree, d, True)
        entry = d / "e.sh"
        entry.write_text("#!/bin/sh\nexit 7\n")
        entry.chmod(0o755)
        misses = 0
        for _ in range(60):                       # 竞态窗口很小，多跑几次才稳定暴露旧实现
            h = exec_proc.start("host", "SER", "racecheck", entry, [])
            try:
                end = time.monotonic() + 5
                while exec_proc.is_alive(h) and time.monotonic() < end:
                    pass                           # 故意忙等：卡着窗口读
                if exec_proc.read_exit_code(h) != 7:
                    misses += 1
            finally:
                shutil.rmtree(Path(h.workdir).parent, ignore_errors=True)
                exec_proc._HOST_PROCS.pop(h.workdir, None)
                exec_proc._HOST_DONE.pop(h.workdir, None)
        self.assertEqual(misses, 0, f"60 次里有 {misses} 次 is_alive=False 时读不到退出码")

    def test_alive_is_true_while_running_and_false_after_stop(self):
        d = Path(tempfile.mkdtemp(prefix="expf_race_"))
        self.addCleanup(shutil.rmtree, d, True)
        entry = d / "e.sh"
        entry.write_text('#!/bin/sh\ntrap \'exit 0\' INT\nwhile [ -d "$EXPF_OUT" ]; do sleep 0.1; done\n')
        entry.chmod(0o755)
        h = exec_proc.start("host", "SER", "racecheck2", entry, [])
        try:
            time.sleep(0.3)
            self.assertTrue(exec_proc.is_alive(h))
            res = exec_proc.stop(h, "INT", timeout_s=5)
            self.assertTrue(res["exited"])
            self.assertEqual(res["exit_code"], 0, "stop() 返回时退出码必须已可读")
            self.assertFalse(exec_proc.is_alive(h))
        finally:
            shutil.rmtree(Path(h.workdir).parent, ignore_errors=True)
            exec_proc._HOST_PROCS.pop(h.workdir, None)
            exec_proc._HOST_DONE.pop(h.workdir, None)

    def test_pidfile_only_handle_falls_back_to_proc_probe(self):
        """runner 重启后只剩 pidfile（不在 _HOST_DONE 里）：退回 /proc 探测，行为同旧实现。"""
        d = Path(tempfile.mkdtemp(prefix="expf_race_"))
        self.addCleanup(shutil.rmtree, d, True)
        dead = subprocess.Popen(["true"])
        dead.wait()
        (d / "pid").write_text(f"{dead.pid}\n")
        h = exec_proc.ProcHandle("x", "host", "S", str(d), str(d / "pid"), str(d / "l"), str(d / "e"))
        self.assertFalse(exec_proc.is_alive(h))


class WrapperGraceTimingTest(WrapperCase):
    """入口退出后的等待时间：组里没有别的成员就立即结束，不再无条件 sleep 3。
    （这次改动的价值全在时间上，既有测试只看“最终结果”，看不出来。）"""

    TMP_PREFIX = "expf_gt_"

    def _run(self, body, grace_s):
        d = self._mk(body)
        t0 = time.monotonic()
        self._run_once(d, grace_s)
        return d, time.monotonic() - t0

    def test_natural_exit_with_no_leftovers_does_not_wait_the_grace(self):
        # 宽限设成 8s：断言“远小于宽限”，机器再忙（扫描变慢）也不会和“无条件等满”混淆
        d, took = self._run("exit 0\n", grace_s=8)
        self.assertEqual((d / "exit_code").read_text().strip(), "0")
        self.assertLess(took, 4.0, f"没有遗留成员却花了 {took:.2f}s（grace=8；以前无条件 sleep）")

    def test_returns_as_soon_as_the_leftovers_finish_on_their_own(self):
        d, took = self._run("( sleep 0.6; echo done > @D/kid.txt ) &\nexit 0\n", grace_s=8)
        self.assertEqual((d / "kid.txt").read_text().strip(), "done", "子孙在宽限内自然完成，不能被截断")
        self.assertGreaterEqual(took, 0.5, "还有成员时必须等")
        self.assertLess(took, 4.0, f"子孙 0.6s 就结束了，却花了 {took:.2f}s（grace=8）")

    def test_leftovers_that_never_finish_are_swept_after_the_full_grace(self):
        d, took = self._run("sleep 300 &\necho $! > @D/child.pid\nexit 0\n", grace_s=1)
        self.assertGreaterEqual(took, 0.9, "遗留成员在时要等满宽限")
        self.assertLess(took, 3.0)
        self.assertTrue(_wait_until(lambda: _pid_dead(int((d / "child.pid").read_text()))),
                        "到期后整组清场")

    def test_zero_grace_sweeps_immediately(self):
        d, took = self._run("sleep 300 &\necho $! > @D/child.pid\nexit 0\n", grace_s=0)
        self.assertLess(took, 1.0)
        self.assertTrue(_wait_until(lambda: _pid_dead(int((d / "child.pid").read_text()))))

    def test_a_non_leader_wrapper_neither_waits_nor_sweeps(self):
        """没有 setsid（不是组长）：不等待也不清场——否则既慢又会误杀调用方。"""
        d = self._mk("sleep 300 &\necho $! > @D/child.pid\nexit 0\n")
        t0 = time.monotonic()
        subprocess.run(["sh", "-c", self._inner(d, 3)], cwd=d, timeout=30)   # 故意不 setsid
        took = time.monotonic() - t0
        child = int((d / "child.pid").read_text())
        # 非组长不清场，孤儿只能由用例自己收；pid 落在调用方组里，绝不能 killpg
        self.addCleanup(lambda: os.kill(child, signal.SIGKILL) if not _pid_dead(child) else None)
        self.assertLess(took, 1.0, "非组长不应等待")
        self.assertFalse(_pid_dead(child), "非组长不应清场")

    def test_count_function_ignores_itself_and_zombies(self):
        """_COUNT_OTHERS 在本机 sh 里的行为：2 个后台成员数出 2，杀掉后数出 0（不会把自己算进去）。"""
        script = exec_proc._COUNT_OTHERS + (
            'sleep 30 >/dev/null 2>&1 & P1=$!; sleep 30 >/dev/null 2>&1 & P2=$!; sleep 0.3; others; echo "A=$OTHERS"; '
            'kill $P1 $P2; sleep 0.3; others; echo "B=$OTHERS"; others; echo "C=$OTHERS"')
        # 后台 sleep 必须把 stdout 重定向走：否则它们继承捕获管道，run() 会一直等到管道关闭（超时）
        out = subprocess.run(["setsid", "-w", "sh", "-c", script], capture_output=True, text=True, timeout=20).stdout
        self.assertIn("A=2", out)
        self.assertIn("B=0", out)
        self.assertIn("C=0", out)


class LogTailTest(unittest.TestCase):
    """前台实时回显的底层：按完整行增量读 stdout.log。"""

    def _handle(self, runs_on="host", logfile=None):
        return exec_proc.ProcHandle("t", runs_on, "SER", "/w", "/w/pid", logfile or "/w/stdout.log", "/w/exit_code")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_lt_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "stdout.log"

    def test_host_incremental_complete_lines_only(self):
        tail = exec_proc.LogTail(self._handle(logfile=str(self.log)))
        self.assertEqual(tail.read(), [], "文件还没出现：返回空，不抛")
        self.log.write_bytes(b"a\nb\npart")
        self.assertEqual(tail.read(), ["a", "b"], "不完整的末行先留着")
        with open(self.log, "ab") as f:
            f.write(b"ial\nc\n")
        self.assertEqual(tail.read(), ["partial", "c"])
        self.assertEqual(tail.read(), [], "没有新内容就没有新行")

    def test_host_final_flushes_the_incomplete_last_line(self):
        tail = exec_proc.LogTail(self._handle(logfile=str(self.log)))
        self.log.write_bytes(b"x\nno newline at end")
        self.assertEqual(tail.read(), ["x"])
        self.assertEqual(tail.read(final=True), ["no newline at end"])
        self.assertEqual(tail.read(final=True), [])

    def test_host_multibyte_char_split_across_reads_is_not_corrupted(self):
        tail = exec_proc.LogTail(self._handle(logfile=str(self.log)))
        data = "中文日志\n".encode("utf-8")
        self.log.write_bytes(data[:4])                     # 在第二个汉字中间截断
        self.assertEqual(tail.read(), [])
        with open(self.log, "ab") as f:
            f.write(data[4:])
        self.assertEqual(tail.read(), ["中文日志"], "按完整行切，字符不会被从中间劈开")

    def test_host_crlf_is_stripped(self):
        tail = exec_proc.LogTail(self._handle(logfile=str(self.log)))
        self.log.write_bytes(b"win\r\nline\r\n")
        self.assertEqual(tail.read(), ["win", "line"])

    def test_device_reads_by_line_number_and_advances(self):
        calls = []
        outputs = iter(["l1\nl2\npar", "l3\npartial\n", "", "tail-no-newline"])

        def fake(serial, cmd, **kw):
            calls.append(cmd)
            return next(outputs)
        tail = exec_proc.LogTail(self._handle("device", "/data/local/tmp/expf/t/stdout.log"))
        with mock.patch.object(exec_proc.transport, "shell_root", side_effect=fake):
            self.assertEqual(tail.read(), ["l1", "l2"])
            self.assertEqual(tail.read(), ["l3", "partial"])
            self.assertEqual(tail.read(), [])
            self.assertEqual(tail.read(final=True), ["tail-no-newline"])
        self.assertIn("tail -n +1 ", calls[0])
        self.assertIn("tail -n +3 ", calls[1], "第二次从第 3 行开始（前两行已给出，不完整的“par”不算）")
        self.assertIn("tail -n +5 ", calls[2])

    def test_device_adb_failure_returns_empty_and_does_not_lose_position(self):
        tail = exec_proc.LogTail(self._handle("device"))
        with mock.patch.object(exec_proc.transport, "shell_root", side_effect=RuntimeError("adb offline")):
            self.assertEqual(tail.read(), [])
        with mock.patch.object(exec_proc.transport, "shell_root", return_value="a\n"):
            self.assertEqual(tail.read(), ["a"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
