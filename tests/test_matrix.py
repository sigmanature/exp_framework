"""expf matrix：参数解析、展开顺序、命名、逐格校验、整批原子、--skip、输出规则、manifest 与 --from 复现、入队、命令行。

验收基准来自 scripts/gen_madvise_matrix.py（madvise 的一次性矩阵脚本）：同样的矩阵，用“3 个 mode 基础模板 × 算法轴”表达，
展开结果必须与脚本逐份一致。MODES 映射从脚本导入，避免测试和生成器各描一份。
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from exp_framework import edit as edit_mod  # noqa: E402
from exp_framework import matrix as mx  # noqa: E402
from exp_framework.experiment import confpath  # noqa: E402

# mode 表与 scripts/gen_madvise_matrix.py 共用（避免测试和生成器各描一份）
_SPEC = importlib.util.spec_from_file_location(
    "gen_madvise_matrix", ROOT / "scripts" / "gen_madvise_matrix.py")
_GEN = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_GEN)
MODES = _GEN.MODES

THP16K = "/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled"


def madvise_cfg(mode: str, algorithm: str = "lzo-rle", pattern: str = "period2k", serial: str = "SER"):
    """与 gen_madvise_matrix.py::build_config 同形的一份配置（mode 决定 THP16K 与 zram bypass 两个受控变量）。"""
    m = MODES[mode]
    return {"config_version": 2, "config": {
        "exp_ctx": {"serial": serial, "platform": "pixel", "exp_name": f"madvise_{mode}"},
        "sysctl_nodes": [{"param": "kfragd_enabled", "path": "/proc/sys/vm/kfragd_enabled", "expected": "0"},
                         {"param": "mthp_16k", "path": THP16K, "expected": f"[{m['thp16k']}]"}],
        "backend": {"name": "madvise_pagout", "config": {"mode": mode, "group": mode, "bench_rounds": 10, "pattern": pattern,
                                                           "size_mb": 100}},
        "platform": {"cooldown": False, "lock_freq": False},
        "zram": {"device": "zram0", "disksize": 8589934592, "comp_algorithm": algorithm,
                 "multi_pages_bypass": int(m["bypass"]), "swap_priority": 100, "reset": "always"}},
        "sample_config": {"enabled": False}}


class Base(unittest.TestCase):
    def setUp(self):
        # 输出目录不许放 /tmp，所以测试用 $HOME 下的缓存目录；结束删除
        self.home = Path(tempfile.mkdtemp(prefix="expf_mx_", dir=str(Path.home() / ".cache")))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.tmp = Path(tempfile.mkdtemp(prefix="expf_mxin_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def base_file(self, name, cfg):
        p = self.tmp / f"{name}.json"
        p.write_text(edit_mod.dump(cfg), encoding="utf-8")
        return str(p)

    def run_cli(self, *argv, enqueue=None):
        """没显式给 enqueue 桩的测试一律拿到“被调用即失败”的桩，绝不会走到真实的入队函数。

        回归背景：test_enqueue_needs_a_serial_... 这类“负例”测试原先不打桩；一次变异去掉了 --serial 检查后，
        它真的往 ~/.worklog/run_cursor.json 写了一条 device=None 的 queued 项，真实调度器开始为它轮询，
        `expf list` / `expf cancel` 全部因排序时比较 None 而崩溃。负例测试恰恰是代码出错时才会走到危险路径的那类，
        所以默认必须是拦截。"""
        from exp_framework import cli

        def forbidden(*a, **kw):
            raise AssertionError(f"这个测试没有打算入队，却调用了 enqueue_config{a[1:2]}")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with mock.patch("exp_framework.cli.enqueue_config", enqueue if enqueue is not None else forbidden):
                rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class ParseTest(unittest.TestCase):
    def test_axis_values(self):
        self.assertEqual(mx.parse_axis("zram.comp_algorithm=lzo-rle,lz4"), ("zram.comp_algorithm", ["lzo-rle", "lz4"]))
        self.assertEqual(mx.parse_axis("rounds=1,2,3"), ("rounds", [1, 2, 3]))
        self.assertEqual(mx.parse_axis("x=true,false"), ("x", [True, False]))

    def test_selectors_and_bracketed_values_survive(self):
        self.assertEqual(mx.parse_axis("sysctl_nodes[param=mthp_16k].expected=[always],[never]"),
                         ("sysctl_nodes[param=mthp_16k].expected", ["[always]", "[never]"]))

    def test_a_json_array_lets_a_value_contain_commas(self):
        self.assertEqual(mx.parse_axis('p=[["a","b"],["c"]]'), ("p", [["a", "b"], ["c"]]))

    def test_quotes_protect_commas(self):
        self.assertEqual(mx.parse_axis('p="a,b",c'), ("p", ["a,b", "c"]))

    def test_bad_axes(self):
        for bad in ("noequals", "=1,2", "p=", "p=a,,b", "p=[]"):
            with self.subTest(axis=bad), self.assertRaises(mx.MatrixError):
                mx.parse_axis(bad)

    def test_skip(self):
        self.assertEqual(mx.parse_skip("mode=4k,pattern=random"), {"mode": "4k", "pattern": "random"})
        with self.assertRaises(mx.MatrixError):
            mx.parse_skip("nonsense")

    def test_axis_label_is_the_last_key(self):
        self.assertEqual(mx.axis_label("config.zram.comp_algorithm"), "comp_algorithm")
        self.assertEqual(mx.axis_label("sysctl_nodes[param=a].expected"), "expected")


class ExpandTest(Base):
    def bases(self, *modes):
        return [(m, madvise_cfg(m)) for m in modes]

    def test_the_order_is_base_outermost_then_axes_with_the_last_axis_fastest(self):
        cells = mx.expand(self.bases("4k", "16k_bypass"), [("zram.comp_algorithm", ["lzo-rle", "lz4"]),
                                                          ("backend.config.pattern", ["period2k", "counter4k"])])
        self.assertEqual([(c["base"], c["coords"]["comp_algorithm"], c["coords"]["pattern"]) for c in cells],
                         [("4k", "lzo-rle", "period2k"), ("4k", "lzo-rle", "counter4k"), ("4k", "lz4", "period2k"),
                          ("4k", "lz4", "counter4k"), ("16k_bypass", "lzo-rle", "period2k"), ("16k_bypass", "lzo-rle", "counter4k"),
                          ("16k_bypass", "lz4", "period2k"), ("16k_bypass", "lz4", "counter4k")])
        self.assertEqual([c["index"] for c in cells], list(range(1, 9)))

    def test_each_cell_differs_from_its_base_only_in_the_axes_and_the_name(self):
        base = madvise_cfg("16k_bypass")
        cells = mx.expand([("b", base)], [("zram.comp_algorithm", ["zstd"]), ("backend.config.pattern", ["counter4k"])])
        paths = {r["path"] for r in cells[0]["diff"]}
        self.assertEqual(paths, {"config.zram.comp_algorithm", "config.backend.config.pattern", "config.exp_ctx.exp_name"})

    def test_a_selector_axis_changes_exactly_that_element(self):
        cells = mx.expand([("b", madvise_cfg("4k"))], [("sysctl_nodes[param=mthp_16k].expected", ["[always]", "[never]"])])
        self.assertEqual([c["config"]["config"]["sysctl_nodes"][1]["expected"] for c in cells], ["[always]", "[never]"])
        self.assertEqual([c["config"]["config"]["sysctl_nodes"][0]["expected"] for c in cells], ["0", "0"])

    def test_the_inputs_are_never_modified(self):
        base = madvise_cfg("4k")
        before = copy.deepcopy(base)
        mx.expand([("b", base)], [("zram.comp_algorithm", ["lz4"])])
        self.assertEqual(base, before)

    def test_cells_do_not_share_state(self):
        cells = mx.expand([("b", madvise_cfg("4k"))], [("zram.comp_algorithm", ["lz4", "zstd"])])
        cells[0]["config"]["config"]["zram"]["disksize"] = 1
        self.assertNotEqual(cells[1]["config"]["config"]["zram"]["disksize"], 1)

    def test_common_sets_apply_to_every_cell(self):
        cells = mx.expand([("b", madvise_cfg("4k"))], [("zram.comp_algorithm", ["lz4", "zstd"])], sets=["rounds=3"])
        self.assertEqual([c["config"]["config"]["rounds"] for c in cells], [3, 3])

    def test_skip_removes_a_combination_and_numbering_stays_contiguous(self):
        cells = mx.expand(self.bases("4k"), [("zram.comp_algorithm", ["lzo-rle", "lz4", "zstd"])],
                          skips=[{"comp_algorithm": "lz4"}])
        self.assertEqual([c["coords"]["comp_algorithm"] for c in cells], ["lzo-rle", "zstd"])
        self.assertEqual([c["index"] for c in cells], [1, 2])

    def test_skip_with_two_conditions_needs_both(self):
        cells = mx.expand([("b", madvise_cfg("4k"))], [("zram.comp_algorithm", ["lzo-rle", "lz4"]),
                                                       ("backend.config.pattern", ["a", "b"])],
                          skips=[{"comp_algorithm": "lz4", "pattern": "b"}])
        self.assertEqual(len(cells), 3)

    def test_skipping_everything_is_an_error(self):
        with self.assertRaises(mx.MatrixError) as c:
            mx.expand(self.bases("4k"), [("zram.comp_algorithm", ["lz4"])], skips=[{"comp_algorithm": "lz4"}])
        self.assertIn("没有生成任何格子", str(c.exception))

    def test_a_bad_path_names_the_cell(self):
        with self.assertRaises(mx.MatrixError) as c:
            mx.expand(self.bases("4k"), [("zraam.comp_algorithm", ["lz4"])])
        self.assertIn("第 1 格", str(c.exception))
        self.assertIn("是不是 'zram'", str(c.exception))

    def test_two_axes_with_the_same_last_key_are_refused(self):
        with self.assertRaises(mx.MatrixError) as c:
            mx.expand(self.bases("4k"), [("a.mode", ["1"]), ("b.mode", ["2"])])
        self.assertIn("最后一段键名相同", str(c.exception))

    def test_naming(self):
        cells = mx.expand(self.bases("4k"), [("zram.comp_algorithm", ["lzo-rle"]), ("backend.config.pattern", ["period2k"])],
                          name_pattern="{base}_{comp_algorithm}_{pattern}", exp_name_pattern="mx_{n}_{comp_algorithm}")
        self.assertEqual(cells[0]["name"], "01_4k_lzo-rle_period2k")
        self.assertEqual(cells[0]["exp_name"], "mx_01_lzo-rle")
        self.assertEqual(cells[0]["config"]["config"]["exp_ctx"]["exp_name"], "mx_01_lzo-rle")

    def test_an_unknown_placeholder_lists_the_available_ones(self):
        with self.assertRaises(mx.MatrixError) as c:
            mx.expand(self.bases("4k"), [("zram.comp_algorithm", ["lz4"])], name_pattern="{nope}")
        self.assertIn("{nope}", str(c.exception))
        self.assertIn("comp_algorithm", str(c.exception))

    def test_file_names_always_carry_the_cell_number_so_they_can_never_collide(self):
        """命名模板即使写成固定的 `same`，文件名前面也有 `NN_`，不同格子不可能重名——所以这里不需要（也没有）重名保护。"""
        cells = mx.expand(self.bases("4k"), [("zram.comp_algorithm", ["lz4", "zstd"])], name_pattern="same")
        self.assertEqual([c["name"] for c in cells], ["01_same", "02_same"])

    def test_values_in_names_are_made_filesystem_safe(self):
        cells = mx.expand(self.bases("4k"), [("backend.config.pattern", ["a/b c;d"])])
        self.assertRegex(cells[0]["name"], r"^[A-Za-z0-9._-]+$")


class MadvisePagoutAcceptanceTest(Base):
    """验收：3 个 mode 基础模板 × 算法轴，与 madvise 脚本对同一矩阵的产出同形（以后端 MODES 为准）。"""
    ALGS = ["lzo-rle", "lzo", "lz4", "zstd"]

    def test_twelve_cells_each_match_a_directly_built_config(self):
        bases = [(m, madvise_cfg(m)) for m in ("4k", "16k_bypass", "16k_no_bypass")]
        cells = mx.expand(bases, [("zram.comp_algorithm", self.ALGS)])
        self.assertEqual(len(cells), 12)
        for c in cells:
            want = madvise_cfg(c["base"], algorithm=c["coords"]["comp_algorithm"])
            got = copy.deepcopy(c["config"])
            for cfg in (want, got):
                cfg["config"]["exp_ctx"].pop("exp_name")
            self.assertEqual(got, want, c["name"])

    def test_the_mode_variants_really_carry_the_coupled_values(self):
        for m, spec in MODES.items():
            cfg = madvise_cfg(m)
            self.assertEqual(cfg["config"]["zram"]["multi_pages_bypass"], int(spec["bypass"]), m)
            self.assertEqual(cfg["config"]["sysctl_nodes"][1]["expected"], f"[{spec['thp16k']}]", m)
        self.assertEqual({m: (s["thp16k"], s["bypass"]) for m, s in MODES.items()},
                         {"4k": ("never", 1), "16k_bypass": ("always", 1), "16k_no_bypass": ("always", 0)})

    def test_a_corpus_style_matrix_can_skip_the_pattern_axis_where_it_is_meaningless(self):
        """gen_madvise_matrix.py 里 bench_file 非空时 pattern 只取第一个：用 --skip 表达同一件事。"""
        base = madvise_cfg("4k")
        base["config"]["backend"]["config"]["bench_file"] = "/data/local/tmp/anon_wps.pages"
        cells = mx.expand([("c", base)], [("zram.comp_algorithm", ["lz4"]), ("backend.config.pattern", ["period2k", "counter4k"])],
                          skips=[{"pattern": "counter4k"}])
        self.assertEqual([c["coords"]["pattern"] for c in cells], ["period2k"])


class WholeBatchIsAtomicTest(Base):
    def test_one_invalid_cell_means_nothing_is_written_and_nothing_is_enqueued(self):
        out = self.home / "out"
        calls = []
        rc, _, err = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")),
                                  "--axis", "zram.reset=always,sometimes", "--out", str(out), "--serial", "SER", "--enqueue",
                                  enqueue=lambda *a, **k: calls.append(a) or (0, "x", "y"))
        self.assertEqual(rc, 2)
        self.assertIn("1 / 2 格不合格，一份都没写、没入队", err)
        self.assertIn("第 2 格", err)
        self.assertFalse(out.exists())
        self.assertEqual(calls, [])

    def test_the_problem_report_names_the_failing_cell_and_the_reason(self):
        rc, _, err = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.reset=sometimes")
        self.assertEqual(rc, 2)
        self.assertIn("always/auto/never", err)


class OutputRulesTest(Base):
    def test_preview_writes_nothing(self):
        rc, out, _ = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.comp_algorithm=lz4,zstd")
        self.assertEqual(rc, 0)
        self.assertIn("2 格", out)
        self.assertIn("未写出（预览）", out)

    def test_tmp_is_refused_because_configs_and_data_must_survive_a_reboot(self):
        # 用本次测试独有的目录名（而不是固定名字）：以前固定名字时，一次“允许写 /tmp”的变异在那里留下了文件，
        # 之后这个测试永远红，还错怪代码。独有的名字加上结束时的清理，既不会撞残留，也不会自己制造残留。
        target = Path(tempfile.gettempdir()) / f"expf_mx_must_not_be_created_{os.getpid()}_{id(self) & 0xffff:x}"
        self.addCleanup(shutil.rmtree, target, True)
        self.assertFalse(target.exists())
        rc, _, err = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.comp_algorithm=lz4",
                                  "--out", str(target))
        self.assertEqual(rc, 2)
        self.assertIn("不能放 /tmp", err)
        self.assertFalse(target.exists(), "被拒绝的输出目录不该被创建")

    def test_files_are_written_in_the_repo_format_with_a_manifest(self):
        out = self.home / "out"
        rc, _, _ = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.comp_algorithm=lz4,zstd",
                                "--out", str(out))
        self.assertEqual(rc, 0)
        files = sorted(p.name for p in (out / "configs").iterdir())
        self.assertEqual(files, ["01_b_lz4.json", "02_b_zstd.json"])
        text = (out / "configs" / files[0]).read_text()
        self.assertEqual(text, edit_mod.dump(json.loads(text)))
        m = json.loads((out / "matrix_manifest.json").read_text())
        self.assertEqual([c["config"] for c in m["cells"]], ["configs/01_b_lz4.json", "configs/02_b_zstd.json"])
        self.assertEqual(m["cells"][0]["coords"], {"comp_algorithm": "lz4"})
        self.assertTrue(any("~ config.zram.comp_algorithm" in ln for ln in m["cells"][0]["diff_from_base"]), m["cells"][0]["diff_from_base"])
        self.assertEqual(len(m["bases"][0]["sha256"]), 64)

    def test_enqueue_needs_a_serial_and_an_output_directory(self):
        b = self.base_file("b", madvise_cfg("4k"))
        rc, _, err = self.run_cli("matrix", "--base", b, "--axis", "zram.comp_algorithm=lz4", "--out", str(self.home / "o"), "--enqueue")
        self.assertEqual(rc, 2)
        self.assertIn("--serial", err)
        rc, _, err = self.run_cli("matrix", "--base", b, "--axis", "zram.comp_algorithm=lz4", "--serial", "S", "--enqueue")
        self.assertEqual(rc, 2)
        self.assertIn("--out", err)

    def test_serial_is_written_into_every_config(self):
        out = self.home / "out"
        self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k", serial="OLD")), "--axis", "zram.comp_algorithm=lz4",
                     "--serial", "NEWSER", "--out", str(out))
        cfg = json.loads(next((out / "configs").iterdir()).read_text())
        self.assertEqual(cfg["config"]["exp_ctx"]["serial"], "NEWSER")


class EnqueueTest(Base):
    def test_enqueue_passes_the_batch_as_session_and_each_config_in_order(self):
        out = self.home / "out"
        got = []

        def fake(cfg, serial, **kw):
            got.append((cfg["config"]["zram"]["comp_algorithm"], serial, kw.get("session"), kw.get("agent_tool")))
            return 0, f"id{len(got)}", f"/runs/{len(got)}"
        rc, text, _ = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.comp_algorithm=lz4,zstd,lzo",
                                   "--out", str(out), "--serial", "SER", "--batch", "zram_sweep", "--enqueue", enqueue=fake)
        self.assertEqual(rc, 0)
        self.assertEqual(got, [("lz4", "SER", "zram_sweep", "expf-matrix"), ("zstd", "SER", "zram_sweep", "expf-matrix"),
                               ("lzo", "SER", "zram_sweep", "expf-matrix")])
        self.assertIn("已入队 3 / 3，批次 zram_sweep", text)

    def test_a_rejected_cell_stops_the_rest_and_the_exit_code_says_so(self):
        out = self.home / "out"
        got = []

        def fake(cfg, serial, **kw):
            got.append(1)
            return (1, None, None) if len(got) == 2 else (0, "id", "rd")
        rc, text, err = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.comp_algorithm=lz4,zstd,lzo",
                                     "--out", str(out), "--serial", "SER", "--enqueue", enqueue=fake)
        self.assertEqual((rc, len(got)), (1, 2))
        self.assertIn("第 2 格入队被拒", err)
        self.assertIn("已入队 1 / 3", text)

    def test_without_the_flag_nothing_is_enqueued(self):
        calls = []
        self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.comp_algorithm=lz4",
                     "--out", str(self.home / "o"), "--serial", "SER", enqueue=lambda *a, **k: calls.append(1) or (0, "x", "y"))
        self.assertEqual(calls, [])


class ReproduceTest(Base):
    def test_from_manifest_regenerates_exactly_the_same_configs(self):
        a, b = self.home / "a", self.home / "b"
        self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), self.base_file("c", madvise_cfg("16k_bypass")),
                     "--axis", "zram.comp_algorithm=lz4,zstd", "--set", "rounds=2", "--skip", "comp_algorithm=zstd",
                     "--out", str(a), "--serial", "SER")
        rc, _, _ = self.run_cli("matrix", "--from", str(a / "matrix_manifest.json"), "--out", str(b))
        self.assertEqual(rc, 0)
        fa = {p.name: p.read_text() for p in (a / "configs").iterdir()}
        fb = {p.name: p.read_text() for p in (b / "configs").iterdir()}
        self.assertEqual(fa, fb)
        self.assertEqual(len(fa), 2)

    def test_a_manifest_that_is_not_ours_is_reported(self):
        p = self.tmp / "x.json"
        p.write_text("{}")
        rc, _, err = self.run_cli("matrix", "--from", str(p))
        self.assertEqual(rc, 2)
        self.assertIn("matrix_manifest.json", err)


class CommandErrorsTest(Base):
    def test_missing_pieces(self):
        for argv, word in ((["matrix"], "--base"), (["matrix", "--base", "x.json"], "--axis")):
            with self.subTest(argv=argv):
                rc, _, err = self.run_cli(*argv)
                self.assertEqual(rc, 2)
                self.assertIn(word, err)

    def test_unreadable_base(self):
        rc, _, err = self.run_cli("matrix", "--base", str(self.tmp / "nope.json"), "--axis", "rounds=1,2")
        self.assertEqual(rc, 2)
        self.assertIn("找不到配置", err)

    def test_json_output(self):
        rc, out, _ = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zram.comp_algorithm=lz4,zstd", "--json")
        d = json.loads(out)
        self.assertEqual((rc, d["ok"], d["written"], len(d["cells"])), (0, True, False, 2))

    def test_json_error_is_json(self):
        rc, out, _ = self.run_cli("matrix", "--base", self.base_file("b", madvise_cfg("4k")), "--axis", "zraam.x=1", "--json")
        d = json.loads(out)
        self.assertEqual((rc, d["ok"]), (2, False))
        self.assertIn("是不是 'zram'", d["error"])


class ShippedTemplatesTest(unittest.TestCase):
    def test_every_shipped_madvise_template_works_as_a_base(self):
        import glob
        n = 0
        for f in sorted(glob.glob(str(ROOT / "tests" / "fixtures" / "configs" / "madvise_*.json"))):
            cells = mx.expand([(Path(f).stem, json.loads(Path(f).read_text(encoding="utf-8")))], [("rounds", [1, 2])])
            self.assertEqual(mx.validate_all(cells), [], f)
            n += 1
        self.assertGreaterEqual(n, 5)


if __name__ == "__main__":
    unittest.main()
