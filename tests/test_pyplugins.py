"""单文件 / 包目录 Python 插件：丢进 platforms/ backends/ samplers/ 就多一个平台/后端/采样器。

契约：params 类属性与清单同一套词汇；加载失败不静默且不拖累别的文件；重名报错且不覆盖；manifest check 覆盖。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework import modes  # noqa: E402
from exp_framework.experiment import pyplugins  # noqa: E402
from exp_framework.experiment.config import resolve_sample_config, sampler_config_keys  # noqa: E402
from exp_framework.experiment.experiment import REGISTRY, create_experiment  # noqa: E402
from exp_framework.experiment.platform import PLATFORM_REGISTRY, create_platform  # noqa: E402
from exp_framework.experiment.sampler import SAMPLER_REGISTRY  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

PLATFORM_PY = textwrap.dedent('''
    from exp_framework.experiment.platform import Platform, register_platform

    @register_platform("myboard")
    class MyBoard(Platform):
        description = "示例板子"
        params = {
            "serial_port": {"type": "string", "required": True, "description": "串口设备"},
            "boot_timeout_s": 120,
            "power_cycle": False,
        }

        def prepare_device(self):
            return {"port": self.cfg["serial_port"], "timeout": self.cfg["boot_timeout_s"]}
''')
BACKEND_PY = textwrap.dedent('''
    from exp_framework.experiment.experiment import Experiment, register

    @register("mytest")
    class MyTest(Experiment):
        params = {"duration_s": 30, "mode": {"type": "string", "enum": ["a", "b"], "default": "a"}}

        def prepare(self):
            return {}

        def run(self):
            return {"mode": self.backend_config["mode"]}
''')
SAMPLER_PY = textwrap.dedent('''
    from exp_framework.experiment.sampler import Sampler, register_sampler

    @register_sampler
    class MySamp(Sampler):
        name = config_key = "mysamp"
        params = {"interval_s": 5, "mode": {"type": "string", "enum": ["fast", "full"], "default": "fast"}}

        def start(self): pass
        def stop(self): pass
''')


def _cfg(platform="pixel", plat_block=None, backend=None, sample=None):
    conf = {"exp_ctx": {"exp_name": "t", "platform": platform},
            "backend": backend or {"name": "prepare_only", "config": {}}}
    if plat_block is not None:
        conf["platform"] = plat_block
    return {"config_version": 2, "config": conf, "sample_config": sample or {}}


def _errors(cfg) -> str:
    try:
        validate_config(cfg)
    except ConfigError as exc:
        return str(exc)
    return ""


class PluginDirCase(unittest.TestCase):
    """每个用例一个临时插件根（经 EXPF_PLUGIN_DIRS 走真实发现路径），结束后还原注册表。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for sub in ("platforms", "backends", "samplers"):
            (self.root / sub).mkdir()
        self._old_env = os.environ.get("EXPF_PLUGIN_DIRS")
        os.environ["EXPF_PLUGIN_DIRS"] = str(self.root)
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old_env is None:
            os.environ.pop("EXPF_PLUGIN_DIRS", None)
        else:
            os.environ["EXPF_PLUGIN_DIRS"] = self._old_env
        for kind in pyplugins.KINDS:
            pyplugins.load(kind, warn=False)          # 撤销本用例的插件，回到标准目录的状态
        self._tmp.cleanup()

    def put(self, sub, name, text):
        p = self.root / sub / name
        p.write_text(text, encoding="utf-8")
        return p

    def load_all(self, warn=False):
        for kind in pyplugins.KINDS:
            pyplugins.load(kind, warn=warn)


class PlatformPluginTest(PluginDirCase):
    def test_dropping_a_file_registers_a_platform_that_validates_and_runs(self):
        self.put("platforms", "myboard.py", PLATFORM_PY)
        self.load_all()
        self.assertIn("myboard", PLATFORM_REGISTRY)
        self.assertEqual(_errors(_cfg("myboard", {"serial_port": "/dev/ttyUSB0"})), "")
        p = create_platform("myboard", {"serial_port": "/dev/ttyUSB0"}, {}, "S", Path("/tmp/x"), threading.Event())
        self.assertEqual(p.prepare_device(), {"port": "/dev/ttyUSB0", "timeout": 120},
                         "未写的 boot_timeout_s 由声明的默认值补上")

    def test_plugin_settings_are_validated_like_builtin_ones(self):
        self.put("platforms", "myboard.py", PLATFORM_PY)
        self.load_all()
        err = _errors(_cfg("myboard", {"serial_prot": "x", "power_cycle": "yes"}))
        self.assertIn("是不是 'serial_port'", err)
        self.assertIn("power_cycle: 应为 boolean", err)
        self.assertIn("缺少必填参数 ['serial_port']", err)

    def test_unknown_platform_without_plugin_is_still_unknown(self):
        self.assertIn("未注册", _errors(_cfg("myboard", {})))


class PackagePluginTest(PluginDirCase):
    def test_package_directory_registers_and_relative_imports_work(self):
        """多文件插件：目录 + __init__.py，内部用相对 import。"""
        pkg = self.root / "platforms" / "myteam"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("from .board import Board\n", encoding="utf-8")
        (pkg / "board.py").write_text(textwrap.dedent('''
            from exp_framework.experiment.platform import Platform, register_platform

            @register_platform
            class Board(Platform):
                description = "多文件插件"
                params = {"port": {"type": "string", "default": "/dev/null"}}
        '''), encoding="utf-8")
        self.assertIn(pkg, pyplugins.files_in(self.root / "platforms"))
        self.load_all()
        self.assertEqual(pyplugins.LOAD_ERRORS["platform"], {})
        self.assertIn("board", PLATFORM_REGISTRY)
        self.assertEqual(_errors(_cfg("board", {})), "")


class BackendPluginTest(PluginDirCase):
    def test_backend_params_are_validated_and_defaults_merged(self):
        self.put("backends", "mytest.py", BACKEND_PY)
        self.load_all()
        ok = _cfg(backend={"name": "mytest", "config": {"duration_s": 10}})
        self.assertEqual(_errors(ok), "")
        exp = create_experiment("mytest", {"duration_s": 10}, {}, "S", self.root / "out", threading.Event())
        self.assertEqual(exp.backend_config, {"duration_s": 10, "mode": "a"})
        self.assertEqual(exp.run(), {"mode": "a"})
        err = _errors(_cfg(backend={"name": "mytest", "config": {"duraton_s": 1, "mode": "z"}}))
        self.assertIn("是不是 'duration_s'", err)
        self.assertIn("mode", err)

    def test_undeclared_backend_params_are_not_checked(self):
        self.put("backends", "free.py", textwrap.dedent('''
            from exp_framework.experiment.experiment import Experiment, register
            @register("free")
            class Free(Experiment):
                def prepare(self): return {}
                def run(self): return {}
        '''))
        self.load_all()
        self.assertEqual(_errors(_cfg(backend={"name": "free", "config": {"anything": 1}})), "")

    def test_builtin_backend_params_are_declared_and_checked(self):
        self.assertIsNotNone(REGISTRY["memstress"].declared_params())
        self.assertEqual(_errors(_cfg(backend={"name": "memstress", "config": {"packages": ["a.b"]}})), "")
        self.assertIn("未知参数", _errors(_cfg(backend={"name": "memstress", "config": {"clear_logcat": True}})))


class SamplerPluginTest(PluginDirCase):
    def test_sampler_is_available_validated_and_gets_declared_defaults(self):
        self.put("samplers", "mysamp.py", SAMPLER_PY)
        self.load_all()
        self.assertIn("mysamp", sampler_config_keys())
        merged = resolve_sample_config({"mysamp": {}})["mysamp"]
        self.assertEqual((merged["interval_s"], merged["mode"], merged["enabled"]), (5, "fast", True))
        self.assertEqual(_errors(_cfg(sample={"mysamp": {"mode": "full"}})), "")
        err = _errors(_cfg(sample={"mysamp": {"mode": "slow", "interval": 3}}))
        self.assertIn("mode", err)
        self.assertIn("是不是 'interval_s'", err)

    def test_key_absent_means_disabled_as_for_every_sampler(self):
        self.put("samplers", "mysamp.py", SAMPLER_PY)
        self.load_all()
        self.assertFalse(resolve_sample_config({})["mysamp"]["enabled"])


class FailureIsolationTest(PluginDirCase):
    def test_every_failure_shape_is_recorded_with_a_reason_and_good_files_still_load(self):
        self.put("platforms", "good.py", PLATFORM_PY)
        self.put("platforms", "syntax.py", "def (:\n")
        self.put("platforms", "raises.py", "raise RuntimeError('boom')\n")
        self.put("platforms", "exits.py", "import sys\nsys.exit(3)\n")
        self.put("platforms", "empty.py", "x = 1\n")
        self.put("platforms", "wrongdir.py", BACKEND_PY)
        self.put("platforms", "baddecl.py", textwrap.dedent('''
            from exp_framework.experiment.platform import Platform, register_platform
            @register_platform("baddecl")
            class B(Platform):
                params = {"x": {"type": "float"}}
        '''))
        self.load_all()
        errs = {Path(p).name: m for p, m in pyplugins.LOAD_ERRORS["platform"].items()}
        self.assertEqual(sorted(errs), ["baddecl.py", "empty.py", "exits.py", "raises.py", "syntax.py", "wrongdir.py"])
        self.assertIn("RuntimeError: boom（raises.py:1）", errs["raises.py"])
        self.assertIn("SystemExit", errs["exits.py"])
        self.assertIn("没有注册任何平台", errs["empty.py"])
        self.assertIn("请移到 backends/", errs["wrongdir.py"])
        self.assertIn("type 必须是", errs["baddecl.py"])
        self.assertIn("SyntaxError", errs["syntax.py"])
        self.assertIn("myboard", PLATFORM_REGISTRY, "好文件不受坏文件影响")
        self.assertNotIn("baddecl", PLATFORM_REGISTRY)

    def test_a_file_that_fails_halfway_leaves_nothing_registered(self):
        self.put("backends", "half.py", textwrap.dedent('''
            from exp_framework.experiment.experiment import Experiment, register
            @register("half_a")
            class A(Experiment):
                def prepare(self): return {}
                def run(self): return {}
            raise RuntimeError("第二步炸了")
        '''))
        self.load_all()
        self.assertNotIn("half_a", REGISTRY)
        self.assertIn("第二步炸了", next(iter(pyplugins.LOAD_ERRORS["backend"].values())))

    def test_load_failure_is_printed_to_stderr(self):
        self.put("platforms", "raises.py", "raise RuntimeError('boom')\n")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            pyplugins.load("platform", warn=True)
        self.assertIn("Python 插件加载失败", buf.getvalue())
        self.assertIn("raises.py", buf.getvalue())
        self.assertIn("boom", buf.getvalue())

    def test_using_a_broken_plugin_name_reports_why_it_failed(self):
        self.put("backends", "mytest.py", BACKEND_PY.replace('"duration_s": 30', '"duration_s": {"type": "float"}'))
        self.load_all()
        err = _errors(_cfg(backend={"name": "mytest", "config": {}}))
        self.assertIn("后端 'mytest' 未注册", err)
        self.assertIn("加载失败", err)
        self.assertIn("mytest.py", err)

    def test_underscore_and_non_py_files_are_ignored(self):
        self.put("platforms", "_helper.py", "raise RuntimeError('不该被加载')\n")
        self.put("platforms", "notes.txt", "raise")
        self.load_all()
        self.assertEqual(pyplugins.LOAD_ERRORS["platform"], {})
        self.assertEqual(pyplugins.LOADED["platform"], {})


class DuplicateNamesTest(PluginDirCase):
    def test_duplicate_of_a_builtin_is_rejected_and_the_builtin_is_untouched(self):
        builtin = REGISTRY["memstress"]
        self.put("backends", "dup.py", textwrap.dedent('''
            from exp_framework.experiment.experiment import Experiment, register
            @register("memstress")
            class Dup(Experiment):
                def prepare(self): return {}
                def run(self): return {}
        '''))
        self.load_all()
        self.assertIs(REGISTRY["memstress"], builtin)
        self.assertIn("重名，不覆盖已有的: 后端 'memstress'", next(iter(pyplugins.LOAD_ERRORS["backend"].values())))

    def test_duplicate_between_two_plugin_files_keeps_the_first(self):
        self.put("platforms", "a_first.py", PLATFORM_PY)
        self.put("platforms", "b_second.py", PLATFORM_PY.replace("示例板子", "冒名者"))
        self.load_all()
        self.assertEqual(PLATFORM_REGISTRY["myboard"].description, "示例板子")
        errs = pyplugins.LOAD_ERRORS["platform"]
        self.assertEqual([Path(p).name for p in errs], ["b_second.py"])
        self.assertIn("重名", next(iter(errs.values())))

    def test_duplicate_of_a_manifest_package_is_rejected_too(self):
        pkg = self.root / "samplers" / "vmstat_clone"
        pkg.mkdir()
        # 与内置清单包 vmstat 同名的 Python 插件
        self.put("samplers", "vmstat_py.py", textwrap.dedent('''
            from exp_framework.experiment.sampler import Sampler, register_sampler
            @register_sampler
            class V(Sampler):
                name = config_key = "vmstat"
                def start(self): pass
                def stop(self): pass
        '''))
        before = SAMPLER_REGISTRY["vmstat"]
        self.load_all()
        self.assertIs(SAMPLER_REGISTRY["vmstat"], before)
        self.assertIn("重名", next(iter(pyplugins.LOAD_ERRORS["sampler"].values())))

    def test_reloading_is_idempotent_and_a_file_never_clashes_with_itself(self):
        self.put("platforms", "myboard.py", PLATFORM_PY)
        self.load_all()
        self.load_all()
        self.assertEqual(pyplugins.LOAD_ERRORS["platform"], {})
        self.assertIn("myboard", PLATFORM_REGISTRY)


class ManifestCheckTest(PluginDirCase):
    def run_check(self, targets=(), kind=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = modes.run_manifest_check(list(targets), kind)
        return rc, out.getvalue(), err.getvalue()

    def test_standard_dirs_list_every_plugin_file_ok_and_fail(self):
        self.put("platforms", "myboard.py", PLATFORM_PY)
        self.put("backends", "mytest.py", BACKEND_PY)
        self.put("samplers", "broken.py", "raise RuntimeError('boom')\n")
        self.load_all()
        rc, out, _ = self.run_check()
        self.assertEqual(rc, 1)
        self.assertIn("OK    platform myboard", out)
        self.assertIn("params: boot_timeout_s, power_cycle, serial_port", out)
        self.assertIn("OK    backend  mytest", out)
        self.assertIn("FAIL  python", out)
        self.assertIn("RuntimeError: boom", out)
        self.assertRegex(out, r"汇总: \d+ 个有效（清单型包 \d+，Python 插件 2）, 1 个失败")

    def test_explicit_file_target_and_kind_inferred_from_what_it_registers(self):
        f = self.root / "elsewhere.py"
        f.write_text(PLATFORM_PY, encoding="utf-8")
        rc, out, _ = self.run_check([str(f)])
        self.assertEqual(rc, 0)
        self.assertIn("OK    platform myboard", out)
        pyplugins.unload("platform")
        PLATFORM_REGISTRY.pop("myboard", None)

    def test_explicit_bad_file_fails_the_command(self):
        f = self.root / "bad.py"
        f.write_text("raise RuntimeError('x')\n", encoding="utf-8")
        rc, out, _ = self.run_check([str(f)])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", out)

    def test_kind_filter(self):
        self.put("platforms", "myboard.py", PLATFORM_PY)
        self.put("backends", "mytest.py", BACKEND_PY)
        self.load_all()
        _, out, _ = self.run_check(kind="platform")
        self.assertIn("myboard", out)
        self.assertNotIn("mytest", out)


class RealDiscoveryInASubprocessTest(unittest.TestCase):
    """不靠本进程的状态：真起一个 `python -m exp_framework.cli`，经 EXPF_PLUGIN_DIRS 走完整的发现路径。"""

    def run_cli(self, root, *args):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "EXPF_PLUGIN_DIRS": str(root)}
        return subprocess.run([sys.executable, "-m", "exp_framework.cli", *args], env=env,
                              capture_output=True, text=True, timeout=120, cwd=str(ROOT))

    def test_validate_and_check_see_the_plugins(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "platforms").mkdir()
            (root / "platforms" / "myboard.py").write_text(PLATFORM_PY, encoding="utf-8")
            (root / "platforms" / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
            cfg = root / "c.json"
            cfg.write_text(json.dumps(_cfg("myboard", {"serial_port": "/dev/ttyUSB0"})), encoding="utf-8")
            ok = self.run_cli(root, "validate", str(cfg))
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("平台: myboard", ok.stdout)
            self.assertIn("默认: {boot_timeout_s=120, power_cycle=False}", ok.stdout)
            self.assertIn("Python 插件加载失败", ok.stderr, "坏插件在每个进程启动时都要吭声")
            self.assertIn("broken.py", ok.stderr)

            cfg.write_text(json.dumps(_cfg("myboard", {"serial_prot": "x"})), encoding="utf-8")
            bad = self.run_cli(root, "validate", str(cfg))
            self.assertEqual(bad.returncode, 2)
            self.assertIn("是不是 'serial_port'", bad.stderr)

            chk = self.run_cli(root, "manifest", "check", "--kind", "platform")
            self.assertEqual(chk.returncode, 1)
            self.assertIn("OK    platform myboard", chk.stdout)
            self.assertIn("FAIL  python", chk.stdout)
            self.assertNotIn("加载失败 /", chk.stderr, "manifest check 自己逐个列，不让 import 时再打一遍")


if __name__ == "__main__":
    unittest.main()
