"""simpleperf sampler：目标进程晚启动时的 wait_s 轮询脚本。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from exp_framework.utils import simpleperf_utils


def test_wait_s_polls_for_late_process():
    script = simpleperf_utils._build_script({
        "target": "apbench", "event": "cpu-clock:k", "callgraph": "fp",
        "duration_s": 0, "wait_s": 5, "out": "simpleperf.data"})
    assert 'while [ "$i" -lt 25 ]' in script
    assert "pgrep -x apbench" in script
    assert "not running after 5s" in script


def test_pid_file_target_polls_file_and_attaches_pid():
    script = simpleperf_utils._build_script({
        "target_pid_file": "/data/local/tmp/apbench.pid",
        "event": "cpu-clock:k", "callgraph": "fp",
        "duration_s": 0, "wait_s": 10, "out": "simpleperf.data"})
    assert "cat /data/local/tmp/apbench.pid" in script
    assert 'while [ "$i" -lt 50 ]' in script
    assert "-p \"$PID\"" in script


def test_numeric_target_does_not_poll():
    script = simpleperf_utils._build_script({
        "target": "1234", "event": "cpu-clock:k", "callgraph": "fp",
        "duration_s": 0, "wait_s": 5, "out": "simpleperf.data"})
    assert "PID=1234" in script
    assert "pgrep" not in script
