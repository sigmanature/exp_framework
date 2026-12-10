"""测试套件级护栏：跑完不得留下新的调度器守护进程。

回归背景：MainWindow.__init__ 会在后台线程调 ensure_scheduler()。tests/test_ui_export.py 曾直接构造 MainWindow 而不打桩，
于是每跑一次测试就真的拉起一个脱离的 `python -m exp_framework.scheduler` 守护进程——继承测试的
EXP_CURSOR_FILE / EXP_SCHED_PIDFILE，一直活着（泄漏了 7.5 小时），还会随代码变更 re-exec，日志混进真实的 scheduler.log。
没有任何测试失败，所以谁也没发现。这里在套件前后各数一次调度器进程：多出来的先杀掉（只杀新增的，
绝不碰套件开始前就存在的真实调度器），再让套件失败并说清是谁。
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile

import pytest

# 整个测试会话用临时的 XDG_CONFIG_HOME：窗口 closeEvent 会把布局写进 QSettings（~/.config/expf/ui.conf），
# 以前构造 MainWindow 的测试每跑一次就覆盖用户真实的窗口布局。必须在任何 Qt 对象创建之前设置（Qt 首次构造 QSettings 时
# 解析并缓存路径），所以放在 conftest 的导入期。
_TEST_CONFIG_HOME = tempfile.mkdtemp(prefix="expf_test_cfg_")
os.environ["XDG_CONFIG_HOME"] = _TEST_CONFIG_HOME


def _sweep_stale_config_homes(max_age_s: float = 600.0) -> None:
    """Qt 在解释器退出时才把 QSettings 刷盘，会在 pytest_unconfigure 的清理之后又把目录建回来；
    所以在下一次会话开始时清掉旧的。只删名字严格匹配 `expf_test_cfg_<8位>` 且超过 10 分钟没动的目录（不会碰并发中的会话）。"""
    import re
    import time
    pat = re.compile(r"^expf_test_cfg_[A-Za-z0-9_]{8}$")
    root = tempfile.gettempdir()
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            if pat.match(name) and os.path.isdir(path) and not os.path.islink(path) \
                    and time.time() - os.stat(path).st_mtime > max_age_s:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


_sweep_stale_config_homes()


def pytest_unconfigure(config):
    shutil.rmtree(_TEST_CONFIG_HOME, ignore_errors=True)


def _scheduler_pids() -> set:
    try:
        out = subprocess.run(["pgrep", "-f", "exp_framework.scheduler"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    me = os.getpid()
    pids = set()
    for tok in out.split():
        if tok.isdigit() and int(tok) != me:
            try:
                argv = open(f"/proc/{tok}/cmdline", "rb").read().split(b"\0")
            except OSError:
                continue
            # pgrep -f 是子串匹配，会命中任何命令行里碰巧含这串字的进程（`bash -c '…'`、grep 等）。
            # 只认真正的调度器：argv 里有相邻的 `-m` `exp_framework.scheduler`，且 argv[0] 是 python。
            names = [a.decode(errors="replace") for a in argv]
            is_python = bool(names) and os.path.basename(names[0]).startswith("python")
            has_module = any(a == "-m" and b == "exp_framework.scheduler" for a, b in zip(names, names[1:]))
            if is_python and has_module:
                pids.add(int(tok))
    return pids


@pytest.fixture(scope="session", autouse=True)
def no_leaked_scheduler_daemon():
    before = _scheduler_pids()
    yield
    leaked = _scheduler_pids() - before
    for pid in leaked:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if leaked:
        pytest.fail(f"测试套件泄漏了调度器守护进程 {sorted(leaked)}（已终止）。"
                    f"某个测试触发了真实的 ensure_scheduler()/_spawn_scheduler_daemon()：请打桩，"
                    f"构造 MainWindow 用 tests/test_ui_export.py::_make_window。", pytrace=False)


@pytest.fixture(autouse=True)
def _no_transport_binding_leaks():
    """传输按设备标识绑定在进程内（transport.bind）。测试之间不能互相残留：上一个测试绑的 adb 传输会让下一个
    “忘了绑定”的测试悄悄用上，掩盖本该报的 TransportError。"""
    from exp_framework import transport
    transport.unbind()
    yield
    transport.unbind()


@pytest.fixture(autouse=True)
def _fast_wait_online(request, monkeypatch):
    """runner 启动时会先 `transport.wait_online(serial, timeout_s=300)` 等设备上线（设备掉线后等一等，是有意的产品行为）。
    测试里的设备标识是假的，永远不在线，于是每个走到 `_bring_up` 的测试都真的等 300 秒——整个套件因此要 17 分钟。

    这里把默认的等待上限压到 1 秒、轮询间隔压到 0.1 秒，行为路径不变（设备不在线 -> 返回 False -> 报 device_lost），
    只是不再真等。需要测“真等多久”的测试用 `@pytest.mark.real_wait_online` 标记，或自己传 timeout_s。"""
    if request.node.get_closest_marker("real_wait_online"):
        return
    from exp_framework import transport
    real = transport.wait_online

    def quick(serial, *, timeout_s=300, poll_s=5, **kw):
        return real(serial, timeout_s=min(timeout_s, 1.0), poll_s=min(poll_s, 0.1), **kw)

    monkeypatch.setattr(transport, "wait_online", quick)


# ---------------------------------------------------------------------------------------------
# 慢测试分档：日常用 `pytest -m "not slow"`（约 1 分钟），同步 live 前 / 合并前跑全量（不加 -m）。
#
# 为什么是这里的一张清单、而不是在每个测试上写 @pytest.mark.slow：套件是纯 unittest 风格，70 个测试文件没有一个
# import pytest；为 10 个测试给 6 个文件各加一个 pytest 依赖不值得。清单靠两道检查不腐烂：
#   1. tests/test_slow_list.py：清单里的每一项必须对应源码里真实存在的类和方法（测试改名后清单不会悄悄失效）；
#   2. 会话结束时列出“跑了 >= SLOW_SECONDS 却没标 slow”的测试，提示补进清单（只提示，不让套件变红）。
# ---------------------------------------------------------------------------------------------
SLOW_SECONDS = 3.0
SLOW_TESTS = (
    # 真起 runner 跑完整生命周期，固有开销（启动 + 采样器收尾）就要几秒，缩短配置里的 duration 也压不下去
    "test_platform_linux.py::RunnerEndToEndTest::test_whole_lifecycle_over_ssh_the_platform_default",
    "test_platform_linux.py::RunnerEndToEndTest::test_whole_lifecycle_over_the_local_transport",
    "test_platform_linux.py::RunnerEndToEndTest::test_the_sampler_session_ends_promptly_and_leaves_no_heartbeat_thread_behind",
    "test_samples_count.py::EndToEndTest::test_manifest_samples_matches_the_rows_actually_on_disk",
    "test_privilege.py::NoPrivilegeLocalTest::test_read_only_sampling_runs_to_the_end_without_privilege",
    # 真实采样 vmstat / buddyinfo 若干个周期
    "test_transport_e2e.py::SshSampler::test_builtin_vmstat_and_buddyinfo_samplers_collect_real_data",
    "test_transport_e2e.py::LocalSampler::test_builtin_vmstat_and_buddyinfo_samplers_collect_real_data",
    # 验证“真实经过的时间”：信号升级的宽限期、按墙钟而不是按检查次数计的宽限。缩短等待就等于不测它了
    "test_exec_proc.py::DeviceCommandTest::test_device_stop_signal_sequence",
    "test_exec_proc.py::WrapperCleanupTest::test_grace_is_measured_in_wall_clock_not_in_number_of_checks",
    # 起真实子进程跑 expf validate / manifest check 做插件发现
    "test_pyplugins.py::RealDiscoveryInASubprocessTest::test_validate_and_check_see_the_plugins",
    # 把示例 08 真的跑一遍（已缩到 2 秒负载）
    "test_examples.py::RunTheOfflineExamplesTest::test_08_the_sampler_runs_for_real_and_leaves_what_the_readme_says",
)


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: 真起进程 / 真等时间的端到端测试（日常用 -m \"not slow\" 跳过，见 tests/conftest.py）")


def pytest_collection_modifyitems(config, items):
    """给清单里的测试加 slow 标记。清单项是否都对得上真实测试，由 tests/test_slow_list.py 单独检查
    （不在这里检查：指定了某个文件或 -k 时，清单里别处的项本来就收集不到）。"""
    for item in items:
        if item.nodeid.removeprefix("tests/") in SLOW_TESTS:
            item.add_marker(pytest.mark.slow)


def pytest_terminal_summary(terminalreporter):
    """列出“跑了 >= SLOW_SECONDS 却没标 slow”的测试，提醒补进 SLOW_TESTS。只提示，不改变结果。"""
    unmarked = []
    for rep in terminalreporter.getreports("passed"):
        if rep.when == "call" and rep.duration >= SLOW_SECONDS and "slow" not in rep.keywords:
            unmarked.append((rep.duration, rep.nodeid))
    if unmarked:
        terminalreporter.section("跑得慢但没标 slow 的测试（补进 tests/conftest.py 的 SLOW_TESTS）")
        for dur, nodeid in sorted(unmarked, reverse=True):
            terminalreporter.line(f"{dur:5.1f}s  {nodeid}")
