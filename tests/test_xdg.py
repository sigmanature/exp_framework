"""配置集群：XDG 根、名字解析、`expf configs path/list`。"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from exp_framework import cli, modes  # noqa: E402
from exp_framework.utils import xdg  # noqa: E402
from exp_framework.utils.xdg import ConfigNotFound, resolve_config  # noqa: E402


class XdgHomeTest(unittest.TestCase):
    def test_xdg_config_home_is_used(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"XDG_CONFIG_HOME": d}, clear=False):
            os.environ.pop("EXPF_CONFIG_HOME", None)
            self.assertEqual(xdg.config_home(), Path(d) / "expf")
            self.assertEqual(xdg.configs_dir(), Path(d) / "expf" / "configs")

    def test_relative_xdg_is_ignored_per_spec(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative/path"}, clear=False):
            os.environ.pop("EXPF_CONFIG_HOME", None)
            self.assertEqual(xdg.config_home(), Path.home() / ".config" / "expf")

    def test_tool_override_wins(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"XDG_CONFIG_HOME": "/tmp/ignored", "EXPF_CONFIG_HOME": d}):
            self.assertEqual(xdg.config_home(), Path(d))

    def test_extra_dirs_come_before_the_default_root(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b, \
                tempfile.TemporaryDirectory() as home, mock.patch.dict(
                os.environ, {"XDG_CONFIG_HOME": home,
                             "EXPF_CONFIG_DIRS": os.pathsep.join([a, b])}):
            os.environ.pop("EXPF_CONFIG_HOME", None)
            self.assertEqual(xdg.configs_dirs(),
                             [Path(a), Path(b), Path(home) / "expf" / "configs"])


class ResolveConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_xdg_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.env = mock.patch.dict(os.environ, {"EXPF_CONFIG_DIRS": str(self.tmp)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def write(self, rel, text="{}"):
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_bare_name_and_json_suffix(self):
        p = self.write("baseline_4k.json")
        self.assertEqual(resolve_config("baseline_4k"), p)
        self.assertEqual(resolve_config("baseline_4k.json"), p)

    def test_nested_name(self):
        p = self.write("pixel/baseline_4k.json")
        self.assertEqual(resolve_config("pixel/baseline_4k"), p)

    def test_explicit_path_still_wins(self):
        p = self.write("elsewhere.json")
        self.assertEqual(resolve_config(str(p)), p)

    def test_missing_lists_every_tried_path(self):
        with self.assertRaises(ConfigNotFound) as ctx:
            resolve_config("nope")
        msg = str(ctx.exception)
        self.assertIn("找不到配置", msg)
        self.assertIn("nope.json", msg)
        self.assertIn("expf configs path", msg)

    def test_cli_path_prints_the_default_dir(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"XDG_CONFIG_HOME": d}):
            os.environ.pop("EXPF_CONFIG_HOME", None)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.cmd_configs_path(None)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(), str(Path(d) / "expf" / "configs"))

    def test_validate_resolves_a_bare_name_from_the_cluster(self):
        (self.tmp / "baseline_4k.json").write_text(
            (ROOT / "tests" / "fixtures" / "configs" / "baseline_4k_nokcompressd.json").read_text(),
            encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = modes.run_validate("baseline_4k")
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("OK", out.getvalue())


if __name__ == "__main__":
    unittest.main()
