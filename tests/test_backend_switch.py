"""expf edit --backend（换后端 = 连 backend.config 一起换）与 matrix 的 backend.name 轴限制。"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework import edit as edit_mod  # noqa: E402
from exp_framework import matrix as mx  # noqa: E402
from exp_framework.experiment.validation import validate_config  # noqa: E402

COLD_BASE = ROOT / "tests" / "fixtures" / "configs" / "douyin_16k_fadv1.json"


class BackendSwitchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_backend_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _copy(self, src: Path) -> Path:
        dst = self.tmp / src.name
        shutil.copy(src, dst)
        return dst

    def run_edit(self, cfg: Path, ops=(), **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = edit_mod.run_edit(str(cfg), list(ops), **kw)
        return rc, out.getvalue(), err.getvalue()

    def test_switch_to_memstress_resets_config_to_its_defaults(self):
        cfg = self._copy(COLD_BASE)
        rc, out, _ = self.run_edit(cfg, backend="memstress")
        self.assertEqual(rc, 0, out)
        self.assertIn("丢弃旧参数", out)
        new = edit_mod.switch_backend(json.loads(cfg.read_text()), "memstress")[0]
        validate_config(new)          # 换完是合法配置
        b = new["config"]["backend"]
        self.assertEqual(b["name"], "memstress")
        self.assertIn("packages", b["config"])
        self.assertNotIn("app_pkg", b["config"])
        self.assertNotIn("settle_s", b["config"])

    def test_keep_only_works_for_params_declared_by_the_new_backend(self):
        cfg = self._copy(COLD_BASE)
        with self.assertRaises(edit_mod.confpath.PathError):
            edit_mod.switch_backend(json.loads(cfg.read_text()), "memstress", keep=["app_pkg"])

        # douyin_swipe -> idle 都声明了 duration_s：保留生效
        old = {
            "config_version": 2,
            "config": {
                "exp_ctx": {"exp_name": "t", "platform": "pixel"},
                "backend": {"name": "douyin_swipe", "config": {"duration_s": 120}},
            },
            "sample_config": {},
        }
        new, dropped = edit_mod.switch_backend(old, "idle", keep=["duration_s"])
        self.assertEqual(new["config"]["backend"]["config"], {"duration_s": 120})
        self.assertEqual(dropped, [])

    def test_switch_to_backend_without_params_declaration_is_refused(self):
        cfg = self._copy(COLD_BASE)
        base = json.loads(cfg.read_text())
        with self.assertRaises(edit_mod.confpath.PathError) as ctx:
            edit_mod.switch_backend(base, "frag_ab")
        self.assertIn("没有声明参数", str(ctx.exception))

    def test_real_config_files_still_validate_after_removing_required_params_case(self):
        # 换后端后 --set 补救必填参数：这里用 prepare_only 换到 memstress 再显式给 packages
        cfg = self._copy(COLD_BASE)
        rc, out, _ = self.run_edit(
            cfg, backend="memstress",
            ops=[("set", "backend.config.packages=[\"com.tencent.mm\"]")])
        self.assertEqual(rc, 0, out)


class MatrixRefusesBackendNameAxisTest(unittest.TestCase):
    def test_axis_backend_name_is_rejected(self):
        args = mx.parse_axis("backend.name=memstress,idle")
        with self.assertRaises(mx.MatrixError) as ctx:
            mx.expand([("base", {"config_version": 2, "config": {}})], [args])
        self.assertIn("backend.name", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
