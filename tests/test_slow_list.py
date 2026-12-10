"""tests/conftest.py 里的 SLOW_TESTS 清单：每一项都必须对应源码里真实存在的测试，并且不能有重复。

清单靠名字匹配。测试改名后，清单里的旧名字什么也匹配不到，那个测试就悄悄回到"快速档"里，
日常 `pytest -m "not slow"` 又变慢，却没有人知道为什么。所以这里直接解析源码核对，不依赖 pytest 的收集。
"""
from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import conftest  # noqa: E402


def methods_of(file: Path) -> dict:
    """{类名: {测试方法名}}，只看 test_ 开头的方法。

    会沿着**同一个文件内**的基类合并：pytest 的节点 ID 用的是具体的测试类（如 LocalSampler），
    而方法可能定义在它继承的 mixin 里（SamplerMixin）。基类在别的文件时认不出来，会被报告为“找不到”，那时再扩展。"""
    tree = ast.parse(file.read_text(encoding="utf-8"))
    own, bases = {}, {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            own[node.name] = {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                              and n.name.startswith("test_")}
            bases[node.name] = [b.id for b in node.bases if isinstance(b, ast.Name)]

    def all_of(name, seen=()):
        if name in seen or name not in own:
            return set()
        out = set(own[name])
        for b in bases[name]:
            out |= all_of(b, seen + (name,))
        return out
    return {name: all_of(name) for name in own}


class SlowListTest(unittest.TestCase):
    def test_the_list_is_not_empty_and_has_no_duplicates(self):
        self.assertGreaterEqual(len(conftest.SLOW_TESTS), 5)
        self.assertEqual(len(conftest.SLOW_TESTS), len(set(conftest.SLOW_TESTS)))

    def test_every_entry_names_a_test_that_really_exists(self):
        problems = []
        for entry in conftest.SLOW_TESTS:
            parts = entry.split("::")
            if len(parts) != 3 or not re.fullmatch(r"test_\w+\.py", parts[0]):
                problems.append(f"{entry}: 格式应为 test_xxx.py::类名::方法名")
                continue
            fname, cls, meth = parts
            path = HERE / fname
            if not path.is_file():
                problems.append(f"{entry}: 没有文件 {fname}")
                continue
            found = methods_of(path)
            if cls not in found:
                problems.append(f"{entry}: {fname} 里没有类 {cls}")
            elif meth not in found[cls]:
                problems.append(f"{entry}: {cls} 里没有测试方法 {meth}")
        self.assertEqual(problems, [], "SLOW_TESTS 里有对不上的项（测试改名了？）")

    def test_the_checker_itself_catches_a_renamed_test(self):
        """自检：否则“零问题”可能只是检查器坏了。"""
        found = methods_of(HERE / "test_slow_list.py")
        self.assertIn("test_every_entry_names_a_test_that_really_exists", found["SlowListTest"])
        self.assertNotIn("test_a_name_that_does_not_exist", found["SlowListTest"])

    def test_methods_are_found_through_a_mixin_but_not_through_an_unrelated_one(self):
        """LocalSampler 继承 SamplerMixin：能看到它的测试方法；LocalSysctl 继承的是 SysctlMixin：不能看到 SamplerMixin 的。"""
        found = methods_of(HERE / "test_transport_e2e.py")
        name = "test_builtin_vmstat_and_buddyinfo_samplers_collect_real_data"
        self.assertIn(name, found["LocalSampler"])
        self.assertIn(name, found["SamplerMixin"])
        self.assertNotIn(name, found["LocalSysctl"], "继承链之外的类不能被认成有这个方法")
        self.assertNotIn(name, found["SysctlMixin"])

    def test_the_threshold_and_the_marker_are_consistent(self):
        self.assertGreater(conftest.SLOW_SECONDS, 1.0, "门槛太低会把大半个套件都标成 slow，快速档就没意义了")
        self.assertTrue(callable(conftest.pytest_collection_modifyitems))


if __name__ == "__main__":
    unittest.main()
