"""examples/ 对账：例子不能悄悄过期。

  1. 每份示例配置都能通过 `expf validate`（08 需要把它自己的插件目录交给框架）；
  2. 08 的采样器包能通过 `expf manifest check`；
  3. 每份 README 里出现的 `expf <子命令>` 都真实存在于命令行；
  4. 每份 README 里的相对链接都指向存在的文件；索引里列的目录都在、都有 README；
  5. 能在本机离线跑的例子（01 02 03 04 08）真的跑一遍，README 里"你会看到"的关键输出必须出现。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "examples"
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exp_framework.backend  # noqa: E402,F401
import exp_framework.platform  # noqa: E402,F401
from fake_bins import make_fake_bin_dir, with_path  # noqa: E402
from exp_framework.experiment.validation import ConfigError, validate_config  # noqa: E402

EX8 = EX / "08_sampler_from_a_program"


class WithExample8Plugins:
    """把 08 的插件目录交给框架并发现它；结束时把全局注册表恢复原样（否则 swapwatch 会留在 SAMPLER_REGISTRY 里，
    污染后面遍历注册表的测试：explain 的目录、privilege 的 requires_root 清单……）。"""

    def use_example8(self):
        from exp_framework.experiment.samplers import packaged
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY
        before = (set(SAMPLER_REGISTRY), dict(packaged.MANIFESTS), dict(packaged.DISCOVERY_ERRORS))
        patcher = mock.patch.dict(os.environ, {"EXPF_PLUGIN_DIRS": str(EX8)})
        patcher.start()
        packaged.load_packages()

        def restore():
            patcher.stop()
            for name in set(SAMPLER_REGISTRY) - before[0]:
                SAMPLER_REGISTRY.pop(name, None)
            packaged.MANIFESTS.clear(), packaged.MANIFESTS.update(before[1])
            packaged.DISCOVERY_ERRORS.clear(), packaged.DISCOVERY_ERRORS.update(before[2])
        self.addCleanup(restore)


def example_configs():
    return sorted(p for p in EX.glob("*/*.json") if p.name != "manifest.schema.json")


class StructureTest(unittest.TestCase):
    def test_the_index_lists_every_directory_and_every_directory_has_a_readme(self):
        dirs = sorted(p.name for p in EX.iterdir() if p.is_dir())
        self.assertGreaterEqual(len(dirs), 8)
        index = (EX / "README.md").read_text(encoding="utf-8")
        for d in dirs:
            with self.subTest(example=d):
                self.assertTrue((EX / d / "README.md").is_file(), f"{d} 缺 README.md")
                self.assertIn(f"({d}/)", index, f"examples/README.md 的索引里没有 {d}")

    def test_numbering_is_contiguous_so_the_learning_order_is_unambiguous(self):
        nums = [int(p.name[:2]) for p in EX.iterdir() if p.is_dir()]
        self.assertEqual(sorted(nums), list(range(1, len(nums) + 1)))

    def test_each_readme_is_about_its_own_directory(self):
        """标题的编号必须是所在目录的编号：这能直接抓住“README 的内容被换成了别的文件”这类错位。"""
        for d in sorted(p for p in EX.iterdir() if p.is_dir()):
            first = (d / "README.md").read_text(encoding="utf-8").splitlines()[0]
            with self.subTest(example=d.name):
                self.assertTrue(first.startswith(f"# {d.name[:2]} "), f"{d.name}/README.md 的标题是: {first!r}")

    def test_every_json_is_the_kind_of_file_its_place_says(self):
        for f in example_configs():
            d = json.loads(f.read_text(encoding="utf-8"))
            with self.subTest(config=str(f.relative_to(EX))):
                self.assertEqual(d.get("config_version"), 2)
                self.assertIn("config", d)

    def test_every_relative_link_in_every_readme_resolves(self):
        bad = []
        docs = [ROOT / "README.md", ROOT / "docs" / "README.md", *sorted((ROOT / "docs" / "cases").glob("*.md"))]
        for md in [*sorted(EX.rglob("README.md")), *docs]:
            for target in re.findall(r"\]\(([^)#\s]+)\)", md.read_text(encoding="utf-8")):
                if re.match(r"^[a-z]+:", target):
                    continue
                if not (md.parent / target).exists():
                    bad.append(f"{md.relative_to(ROOT)} -> {target}")
        self.assertEqual(bad, [])


class ConfigsValidateTest(WithExample8Plugins, unittest.TestCase):
    def setUp(self):
        self.use_example8()

    def test_there_are_example_configs_and_all_of_them_validate(self):
        files = example_configs()
        self.assertGreaterEqual(len(files), 10)
        for f in files:
            with self.subTest(config=str(f.relative_to(EX))):
                validate_config(json.loads(f.read_text(encoding="utf-8")))

    def test_every_example_config_carries_a_name_that_says_what_it_is(self):
        for f in example_configs():
            with self.subTest(config=str(f.relative_to(EX))):
                self.assertTrue(json.loads(f.read_text(encoding="utf-8")).get("name", "").strip())

    def test_the_kernel_switches_example_demonstrates_description_and_patch_on_every_kind(self):
        cfg = json.loads((EX / "05_kernel_switches" / "switches.json").read_text(encoding="utf-8"))["config"]
        for n in cfg["sysctl_nodes"]:
            self.assertTrue(n.get("description"), n["param"])
        self.assertTrue(any(n.get("patch") for n in cfg["sysctl_nodes"]))
        for mod, item in cfg["vendor_hooks"].items():
            self.assertTrue(item.get("description") and item.get("patch"), mod)

    def test_no_example_contains_a_real_secret(self):
        """示例里只能出现 password_file 的路径，绝不能有密码本身。"""
        for f in example_configs():
            text = f.read_text(encoding="utf-8")
            self.assertNotRegex(text, r'"(password|passwd|secret|token)"\s*:', str(f))


class SamplerPackageTest(WithExample8Plugins, unittest.TestCase):
    def test_the_registry_is_left_clean_after_these_tests(self):
        """防污染的自检：用完之后 swapwatch 不能还在全局注册表里。"""
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY
        self.assertNotIn("swapwatch", SAMPLER_REGISTRY)
        self.use_example8()
        self.assertIn("swapwatch", SAMPLER_REGISTRY)

    def test_the_package_passes_manifest_check(self):
        from exp_framework import modes
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = modes.run_manifest_check([str(EX8 / "samplers" / "swapwatch")], "sampler")
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("swapwatch", out.getvalue())
        self.assertNotIn("WARN", out.getvalue(), "示例自己都不该有'参数缺说明'的警告")

    def test_the_entry_is_executable_and_declares_what_the_readme_says(self):
        prog = EX8 / "samplers" / "swapwatch" / "swapwatch"
        self.assertTrue(os.access(prog, os.X_OK))
        m = json.loads((EX8 / "samplers" / "swapwatch" / "sampler.json").read_text(encoding="utf-8"))
        self.assertEqual((m["runs_on"], m["requires_root"]), ("host", False))
        self.assertTrue(all(v.get("description") for v in m["params"].values()))


class ReadmeCommandsExistTest(unittest.TestCase):
    def subcommands(self):
        import argparse
        from exp_framework import cli
        for a in cli.build_parser()._actions:
            if isinstance(a, argparse._SubParsersAction):
                return set(a.choices)
        self.fail("build_parser() 里没有子命令")

    def test_every_expf_subcommand_a_readme_mentions_really_exists(self):
        subs = self.subcommands()
        self.assertIn("matrix", subs)
        missing = []
        for md in [*sorted(EX.rglob("README.md")), ROOT / "README.md"]:
            for line in md.read_text(encoding="utf-8").splitlines():
                m = re.search(r"(?:^|[\s`$(])expf\s+(?:-c\s+\S+\s+)?([a-z][a-z\-]+)", line)
                if m and m.group(1) in {"ui"}:
                    continue
                if m and not line.lstrip().startswith(("#", "//")) and m.group(1) not in subs and m.group(1) not in {"or", "and", "is", "the", "can"}:
                    # 只认“命令位置”：行首 expf / 反引号后的 expf / `$ expf`
                    if re.match(r"^\s*(\$\s*)?expf\s", line) or re.search(r"`expf\s+" + m.group(1), line):
                        missing.append(f"{md.relative_to(ROOT)}: {line.strip()[:80]}")
        self.assertEqual(missing, [])

    def test_every_command_word_in_the_root_readme_exists_including_slash_lists(self):
        """`expf status / list / log` 这种写法，后面几个词上面那个按行首匹配的检查看不到。"""
        subs = self.subcommands()
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        words = {}
        for m in re.finditer(r"expf\s+([a-z][a-z\-]*)((?:\s*/\s*[a-z][a-z\-]*)*)", text):
            for w in [m.group(1), *re.findall(r"[a-z][a-z\-]*", m.group(2) or "")]:
                words.setdefault(w, m.group(0)[:40])
        self.assertGreaterEqual(len(words), 10, "扫描器没扫到东西，多半是正则坏了")
        self.assertEqual({w: c for w, c in words.items() if w not in subs}, {})

    def test_the_scan_really_detects_a_nonexistent_command(self):
        """扫描器自检：否则“零命中”可能只是扫描器坏了。"""
        subs = self.subcommands()
        self.assertNotIn("frobnicate", subs)
        self.assertTrue(re.search(r"`expf\s+frobnicate", "运行 `expf frobnicate` 试试"))


class RunTheOfflineExamplesTest(WithExample8Plugins, unittest.TestCase):
    """README 里写的命令真的能跑，"你会看到"的关键输出真的出现。"""

    def run_cli(self, *argv, env=None):
        from exp_framework import cli
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, env or {}):
            try:
                rc = cli.main(list(argv))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return rc, out.getvalue(), err.getvalue()

    def test_01_validate_says_no_root_is_needed(self):
        rc, out, _ = self.run_cli("validate", str(EX / "01_hello_local" / "hello.json"))
        self.assertEqual(rc, 0)
        self.assertIn("需要 root: 否", out)
        self.assertIn("buddyinfo", out)

    def test_01_readme_claims_match_the_config(self):
        readme = (EX / "01_hello_local" / "README.md").read_text(encoding="utf-8")
        cfg = json.loads((EX / "01_hello_local" / "hello.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cfg["sample_config"]["vmstat"]["keys"]), 4, "README 说“你声明的 4 个键”")
        self.assertIn("4 个键", readme)
        self.assertEqual(cfg["config"]["backend"]["config"]["duration_s"], 10, "README 说“10 秒”")
        self.assertEqual(cfg["sample_config"]["cycle_sample"]["interval_s"], 2, "README 说“每 2 秒”")

    def test_02_sample_strips_what_the_readme_says_and_changes_nothing(self):
        from exp_framework import modes
        cfg = json.loads((EX / "02_sample_only" / "sample_only.json").read_text(encoding="utf-8"))
        new = modes.sample_config_for(cfg, "local", 6)
        self.assertNotIn("sysctl_nodes", new["config"])
        self.assertEqual(new["config"]["backend"]["name"], "idle")
        self.assertEqual(new["config"]["platform"], {"cpu_governor": "", "no_turbo": ""})
        from exp_framework.experiment.privilege import needs_root
        self.assertEqual(needs_root(new), [], "README 说“没有 root 的机器上也能跑”")
        validate_config(new)

    def test_03_the_exact_edit_in_the_readme_prints_the_exact_lines(self):
        """从 README 里把第 1 条命令原样抠出来执行（用 shlex 解析，和 shell 一致），不是测试里另抄一份。"""
        import shlex
        readme = (EX / "03_edit_and_diff" / "README.md").read_text(encoding="utf-8")
        cmds = [ln for ln in readme.splitlines() if ln.startswith("expf edit base.json") and " -o " not in ln]
        self.assertEqual(len(cmds), 1, "README 里应该恰好有一条预览用的 edit 命令")
        argv = shlex.split(cmds[0])[1:]                 # 去掉开头的 expf
        argv[1] = str(EX / "03_edit_and_diff" / "base.json")
        rc, out, _ = self.run_cli(*argv)
        self.assertEqual(rc, 0, out)
        for line in ('~ config.backend.config.duration_s: 30 → 60',
                     '~ config.sysctl_nodes[param=swappiness].expected: "60" → "100"',
                     '+ sample_config.vmstat.extra_keys = ["thp_fault_alloc"]',
                     '声明是字符串，已把 100 当作 "100"',
                     '已追加一项',
                     "校验通过。未写出（预览）"):
            self.assertIn(line, out)
        for line in out.strip().splitlines():
            self.assertIn(line, readme, f"README 的“你会看到”里缺这一行: {line}")
        self.assertNotIn("--set", cmds[0], "README 的第一条命令展示的是最短写法")

    def test_03_o_then_diff_round_trips(self):
        tmp = Path(tempfile.mkdtemp(prefix="expf_ex3_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out_file = tmp / "longer.json"
        base = str(EX / "03_edit_and_diff" / "base.json")
        self.assertEqual(self.run_cli("edit", base, "--set", "backend.config.duration_s=60", "-o", str(out_file))[0], 0)
        rc, out, _ = self.run_cli("diff", base, str(out_file))
        self.assertEqual(rc, 1)
        self.assertIn("共 1 处差异", out)

    def test_04_the_matrix_command_in_the_readme_produces_nine_cells_and_reproduces(self):
        home = Path(tempfile.mkdtemp(prefix="expf_ex4_", dir=str(Path.home() / ".cache")))
        self.addCleanup(shutil.rmtree, home, True)
        d = EX / "04_matrix"
        argv = ["matrix", "--base", str(d / "mode_4k.json"), str(d / "mode_16k_bypass.json"), str(d / "mode_16k_no_bypass.json"),
                "--axis", "zram.comp_algorithm=lzo-rle,lz4,zstd", "--serial", "SER", "--exp-name", "madvise_{base}_{comp_algorithm}"]
        rc, out, _ = self.run_cli(*argv)
        self.assertEqual(rc, 0, out)
        self.assertIn("9 格（基础 × comp_algorithm(3)），已逐格校验通过", out)
        self.assertIn("未写出（预览）", out)
        rc, _, _ = self.run_cli(*argv, "--out", str(home / "a"), "--batch", "zram_sweep")
        self.assertEqual(rc, 0)
        self.assertEqual(len(list((home / "a" / "configs").iterdir())), 9)
        self.assertTrue((home / "a" / "configs" / "01_mode_4k_lzo-rle.json").is_file(), "README 里列的第一个文件名")
        rc, _, _ = self.run_cli("matrix", "--from", str(home / "a" / "matrix_manifest.json"), "--out", str(home / "b"))
        self.assertEqual(rc, 0)
        a = {p.name: p.read_text() for p in (home / "a" / "configs").iterdir()}
        b = {p.name: p.read_text() for p in (home / "b" / "configs").iterdir()}
        self.assertEqual(a, b, "README 说“原样复现”")

    def test_04_the_three_bases_really_differ_by_the_coupled_values_the_readme_describes(self):
        from exp_framework.experiment import confpath
        d = EX / "04_matrix"
        load = lambda n: json.loads((d / f"mode_{n}.json").read_text(encoding="utf-8"))          # noqa: E731
        diff = {r["path"] for r in confpath.diff(load("4k"), load("16k_no_bypass"))}
        self.assertIn("config.zram.multi_pages_bypass", diff)
        self.assertIn("config.sysctl_nodes[param=mthp_16k].expected", diff)

    def test_08_the_sampler_runs_for_real_and_leaves_what_the_readme_says(self):
        import exp_framework.utils.exp_lock as lockmod
        from exp_framework.experiment import runner
        tmp = Path(tempfile.mkdtemp(prefix="expf_ex8_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.use_example8()
        env = with_path(make_fake_bin_dir(tmp), {"FAKE_SUDO_NOPASSWD": "1"})
        with mock.patch.dict(os.environ, env):
            lockmod.CURSOR_FILE = tmp / "c.json"
            lockmod.LOCK_FILE = tmp / "c.json.lock"
            lockmod.HISTORY_FILE = tmp / "h.json"
            # 示例本身是 6 秒负载、每 2 秒采一次（给读者看的数字）。测试只要证明“采样器被启动、写出文件、被 SIGINT 干净停止”，
            # 缩成 2 秒、每 1 秒一次（至少 2 行），省下 4 秒；示例文件本身不动。
            cfg = json.loads((EX8 / "config.json").read_text(encoding="utf-8"))
            cfg["config"]["backend"]["config"]["duration_s"] = 2
            cfg["sample_config"]["swapwatch"]["interval_s"] = 1
            short = tmp / "short_config.json"
            short.write_text(json.dumps(cfg), encoding="utf-8")
            lockmod.exp_lock_enqueue("linux", "local", {"exp_id": "e", "out_base": str(tmp / "runs"), "run_dir": str(tmp / "runs" / "e"),
                                                        "config_path": str(short)})
            lockmod.exp_lock_stamp_head("linux", "local", os.getpid())
            err = io.StringIO()
            with mock.patch.object(runner.signal, "signal"), mock.patch("sys.stderr", err):
                rc = runner.main(["--serial", "local", "--claim-key", "linux:local"])
        self.assertEqual(rc, 0, err.getvalue()[-600:])
        self.assertIn("swapwatch: 启动 host:swapwatch --interval_s 1", err.getvalue())
        self.assertIn("signal=INT exited=True exit_code=0", err.getvalue())
        rows = (tmp / "runs" / "e" / "swapwatch" / "swap.txt").read_text().splitlines()
        self.assertGreaterEqual(len(rows), 2)
        self.assertRegex(rows[0], r"^\d+ pswpin \d+ pswpout \d+")


if __name__ == "__main__":
    unittest.main()
