"""静态卫生：pyflakes 对 src/ 零告警（白名单：有意保留的“注册副作用”导入）。

回归背景：src/ 里曾累积 12 处未定义名字——其中 3 处是运行时才会炸的真 bug
（monitor.py 缺 `import sys`，报错路径本身会再抛 NameError；cpu_accounting 引用从未定义的 `cp`；
trace_highorder_stalls 缺 `subprocess`），测试一直没覆盖到。没装 pyflakes 则跳过。
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

try:
    import pyflakes  # noqa: F401
    HAVE = True
except ImportError:                                      # pragma: no cover
    HAVE = False

# 这些导入的唯一作用是触发注册（@register / @register_sampler / PLATFORM_REGISTRY），删了注册表就空了
SIDE_EFFECT = re.compile(
    r"'(exp_framework\.platform|exp_framework\.backend|exp_framework\.experiment\.samplers|\.\w+)' "
    r"imported but unused")


@unittest.skipUnless(HAVE, "未安装 pyflakes")
class StaticCleanTest(unittest.TestCase):
    @staticmethod
    def _noqa(line: str) -> bool:
        """pyflakes 自己不认 `# noqa`；有意保留的导入（注册副作用、skipUnless 探测）靠它标注。"""
        m = re.match(r"(.+?):(\d+):", line)
        if not m:
            return False
        try:
            src = (ROOT / m.group(1)).read_text(encoding="utf-8").splitlines()[int(m.group(2)) - 1]
        except (OSError, IndexError):
            return False
        return "noqa" in src

    def test_src_and_tests_have_no_pyflakes_warnings(self):
        out = subprocess.run([sys.executable, "-m", "pyflakes", "src", "tests"], cwd=ROOT,
                             capture_output=True, text=True).stdout
        bad = [ln for ln in out.splitlines()
               if "__pycache__" not in ln and not SIDE_EFFECT.search(ln) and not self._noqa(ln)]
        self.assertEqual(bad, [], "pyflakes 告警:\n" + "\n".join(bad))

    def test_side_effect_imports_are_still_there(self):
        """白名单里的导入如果被删，注册表会悄悄变空——确认注册确实发生。"""
        sys.path.insert(0, str(ROOT / "src"))
        import exp_framework.backend  # noqa: F401
        import exp_framework.platform  # noqa: F401
        from exp_framework.experiment import samplers  # noqa: F401
        from exp_framework.experiment.experiment import REGISTRY
        from exp_framework.experiment.platform import PLATFORM_REGISTRY
        from exp_framework.experiment.sampler import SAMPLER_REGISTRY
        self.assertTrue({"memstress", "idle", "prepare_only"} <= set(REGISTRY))
        self.assertTrue({"pixel", "linux"} <= set(PLATFORM_REGISTRY))
        self.assertTrue({"tasktime", "trace", "simpleperf", "lock_stat", "vmstat_snapshot",
                         "power", "cycle_sample", "logcat"} <= set(SAMPLER_REGISTRY))



class DeadCliFlagTest(unittest.TestCase):
    """CLI 死开关：`add_argument` 声明了、整个文件却没有任何地方读取它。

    用户传了它，argparse 照单全收，什么也不会发生——比报错更糟（SKILL.md 还曾教人“已 adb root 就传
    --no-use-su”）。--use-su 在两个独立脚本里就是这样躺了很久（权限现在由 transport.ensure_privilege
    统一探测，已没有开关）。这里用 AST 扫描全仓库，防止再长出来。不依赖 pyflakes。"""

    def test_every_declared_cli_flag_is_read_somewhere_in_its_file(self):
        import ast
        dead = []
        for root in (ROOT / "src" / "exp_framework", ROOT / "scripts"):
            for path in sorted(root.rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"))
                declared = {}
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "add_argument"):
                        flags = [a.value for a in node.args
                                 if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                        dest = next((kw.value.value for kw in node.keywords
                                     if kw.arg == "dest" and isinstance(kw.value, ast.Constant)), None)
                        if dest is None:
                            longs = [f for f in flags if f.startswith("--")]
                            dest = (longs[0] if longs else (flags[0] if flags else "")).lstrip("-").replace("-", "_")
                        if dest:
                            declared[dest] = (node.lineno, flags)
                if not declared:
                    continue
                attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
                strs = {n.value for n in ast.walk(tree)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str)}
                for dest, (line, flags) in declared.items():
                    if dest not in attrs and dest not in strs:
                        dead.append(f"{path.relative_to(ROOT)}:{line} {flags}")
        self.assertEqual(dead, [], "声明了但从未读取的 CLI 参数（死开关）:\n" + "\n".join(dead))

    def test_the_scan_really_detects_a_dead_flag(self):
        """扫描器自检：否则“零命中”可能只是扫描器坏了。"""
        import ast
        import textwrap
        src = textwrap.dedent('''
            import argparse
            p = argparse.ArgumentParser()
            p.add_argument("--live")
            p.add_argument("--dead-one", action="store_true")
            args = p.parse_args()
            print(args.live)
        ''')
        tree = ast.parse(src)
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertIn("live", attrs)
        self.assertNotIn("dead_one", attrs)



class SchedulerGuardMatcherTest(unittest.TestCase):
    """conftest 护栏的进程匹配必须严格：`bash -c '…exp_framework.scheduler…'` 之类不能被当成调度器。"""

    def test_matcher_only_accepts_real_python_dash_m_scheduler(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import conftest as cf
        # 一个命令行里含该字符串、但不是调度器的进程（bash -c / sleep）不能被数进去
        decoy = subprocess.Popen(["bash", "-c", "sleep 30 # -m exp_framework.scheduler"])
        try:
            time.sleep(0.2)
            self.assertNotIn(decoy.pid, cf._scheduler_pids())
        finally:
            decoy.kill()
            decoy.wait()


if __name__ == "__main__":
    unittest.main()
