"""safe_call：收尾序列的错误隔离（错误作为数据，不丢、不阻断后续步骤）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from exp_framework.utils.errors import safe_call  # noqa: E402


class SafeCallTest(unittest.TestCase):
    def test_returns_value_and_records_nothing_on_success(self):
        errs = []
        self.assertEqual(safe_call("add", lambda a, b=0: a + b, 2, b=3,
                                   errors=errs), 5)
        self.assertEqual(errs, [])

    def test_records_label_type_and_message_and_returns_default(self):
        errs = []

        def boom():
            raise RuntimeError("disk full")
        self.assertEqual(safe_call("step.a", boom, errors=errs, default=-1), -1)
        self.assertEqual(errs, ["step.a: RuntimeError: disk full"])

    def test_default_is_none(self):
        errs = []
        self.assertIsNone(safe_call("x", lambda: 1 / 0, errors=errs))
        self.assertIn("ZeroDivisionError", errs[0])

    def test_a_failing_step_does_not_block_later_steps(self):
        errs, ran = [], []
        for name, fn in (("a", lambda: ran.append("a")),
                         ("b", lambda: 1 / 0),
                         ("c", lambda: ran.append("c"))):
            safe_call(name, fn, errors=errs)
        self.assertEqual(ran, ["a", "c"])
        self.assertEqual(len(errs), 1)
        self.assertTrue(errs[0].startswith("b: "))

    def test_errors_accumulate_in_the_shared_list(self):
        errs = ["earlier"]
        safe_call("x", lambda: 1 / 0, errors=errs)
        safe_call("y", lambda: int("z"), errors=errs)
        self.assertEqual([e.split(":")[0] for e in errs], ["earlier", "x", "y"])

    def test_does_not_swallow_keyboard_interrupt_or_system_exit(self):
        """只隔离 Exception；中断/退出信号必须向上传播（由 runner 最外层兜底放锁）。"""
        for exc in (KeyboardInterrupt, SystemExit):
            with self.subTest(exc=exc.__name__):
                def raiser(e=exc):
                    raise e()
                with self.assertRaises(exc):
                    safe_call("x", raiser, errors=[])


if __name__ == "__main__":
    unittest.main(verbosity=2)
