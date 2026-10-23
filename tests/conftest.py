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
