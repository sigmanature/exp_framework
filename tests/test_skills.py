"""skills/ 与命令行对账：skill 不会悄悄过期，也不会漏掉命令。

  1. 每个 skill 有合法的 frontmatter（name 等于目录名、description 非空），篇幅不膨胀；
  2. 每个 `expf` 子命令至少出现在某个 skill 里（新增子命令却没写进 skill → 红灯），豁免项显式列出并写明原因；
  3. skill 里提到的 `expf <子命令>` 都真实存在，其后写的 `--选项` 也都在该子命令的参数里；
  4. skill 里引用的仓库路径都真实存在；
  5. 描述是“软提示”：不能写成强制的先后顺序（用户明确要求过）。
"""
from __future__ import annotations

import argparse
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
MAX_LINES = 70            # 约定“约 60 行”，留一点余量；更长就该拆或删

# 不要求出现在 skill 里的子命令，以及原因（显式列出，不悄悄放过）
EXEMPT = {
    "sched": "前台跑常驻调度器，是 `ensure-sched` 的底层；人和 AI 不会直接调用",
    "ui": "图形界面，给人用，AI 不能操作；在 README 里介绍",
    "config": "共享偏好（编辑器命令模板等），和跑实验无关",
}


def parser_info():
    """{子命令: {该子命令的全部选项字符串}}"""
    from exp_framework import cli
    out = {}
    for a in cli.build_parser()._actions:
        if isinstance(a, argparse._SubParsersAction):
            for name, sp in a.choices.items():
                opts = set()
                for act in sp._actions:
                    opts.update(act.option_strings)
                out[name] = opts
    return out


def skill_files():
    return sorted(SKILLS.glob("*/SKILL.md"))


def split_frontmatter(text):
    m = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
    return (m.group(1), text[m.end():]) if m else (None, text)


def frontmatter_fields(fm):
    """极简解析：顶层 `key: 值` 或 `key: >` 后跟缩进的折叠文本。"""
    fields, key = {}, None
    for line in fm.splitlines():
        m = re.match(r"^([a-z_]+):\s*(.*)$", line)
        if m:
            key = m.group(1)
            fields[key] = "" if m.group(2) in (">", "|") else m.group(2)
        elif key and line.startswith("  "):
            fields[key] = (fields[key] + " " + line.strip()).strip()
    return fields


def commands_in(text):
    """[(子命令, 同一行 `expf 子命令` 之后写的 --选项集合)]，也覆盖 `expf a / b / c` 这种写法。"""
    found = []
    for line in text.splitlines():
        for m in re.finditer(r"expf\s+([a-z][a-z\-]*)((?:\s*[/|]\s*[a-z][a-z\-]*)*)", line):
            words = [m.group(1)] + re.findall(r"[a-z][a-z\-]*", m.group(2) or "")
            tail = line[m.end():]
            opts = set(re.findall(r"(?<![\w-])(--[a-z][a-z\-]*)", tail))
            found.append((words, opts))
    return found


class RootSkillTest(unittest.TestCase):
    """仓库根的 SKILL.md 经 ~/.agents/skills/exp_framework 被加载。它只做路由：名字固定、指向三个子 skill、命令和路径都真实存在。"""

    def setUp(self):
        self.text = (ROOT / "SKILL.md").read_text(encoding="utf-8")

    def test_name_is_fixed_because_an_installed_link_depends_on_it(self):
        fm, body = split_frontmatter(self.text)
        fields = frontmatter_fields(fm)
        self.assertEqual(fields["name"], "exp_framework")
        self.assertIn("优先", fields["description"])
        self.assertLessEqual(len(self.text.splitlines()), 50, "根 SKILL.md 只做路由")

    def test_it_routes_to_every_real_skill_and_to_nothing_else(self):
        real = {f.parent.name for f in skill_files()}
        routed = set(re.findall(r"`(expf-[a-z]+)`", self.text))
        self.assertEqual(routed, real)

    def test_its_commands_and_paths_exist(self):
        info = parser_info()
        for words, opts in commands_in(self.text):
            for w in words:
                self.assertIn(w, info, w)
        for m in re.finditer(r"`((?:examples|docs|scripts)/[A-Za-z0-9_./\-]*[A-Za-z0-9_/])`", self.text):
            self.assertTrue((ROOT / m.group(1)).exists(), m.group(1))
        self.assertTrue((ROOT / "README.md").is_file())


class FrontmatterTest(unittest.TestCase):
    def test_there_are_skills_and_each_is_wellformed(self):
        files = skill_files()
        self.assertEqual([f.parent.name for f in files], ["expf-config", "expf-extend", "expf-run"])
        for f in files:
            with self.subTest(skill=f.parent.name):
                fm, body = split_frontmatter(f.read_text(encoding="utf-8"))
                self.assertIsNotNone(fm, "缺 frontmatter")
                fields = frontmatter_fields(fm)
                self.assertEqual(fields.get("name"), f.parent.name, "name 必须等于目录名，否则工具认不出")
                self.assertGreater(len(fields.get("description", "")), 60, "description 太短，模型无从判断何时该用它")
                self.assertTrue(body.strip().startswith("#"), "正文以标题开头")

    def test_each_skill_stays_short(self):
        for f in skill_files():
            n = len(f.read_text(encoding="utf-8").splitlines())
            with self.subTest(skill=f.parent.name):
                self.assertLessEqual(n, MAX_LINES, f"{n} 行：skill 是入口不是手册，细节放 docs 里、这里只指路")

    def test_descriptions_are_soft_prompts_not_mandated_sequences(self):
        """用户明确要求：skill 描述带“优先用 expf”的软提示，不规定先 validate 再 apply 之类的固定顺序；也不禁止直接用 adb/ssh。"""
        for f in skill_files():
            fm, body = split_frontmatter(f.read_text(encoding="utf-8"))
            desc = frontmatter_fields(fm)["description"]
            with self.subTest(skill=f.parent.name):
                self.assertIn("优先", desc)
                for forbidden in ("必须先", "务必先", "禁止直接", "不得直接", "绝不能直接", "先 validate", "先 check"):
                    self.assertNotIn(forbidden, desc + body)


class CommandsTest(unittest.TestCase):
    def setUp(self):
        self.info = parser_info()
        self.assertGreater(len(self.info), 20, "没取到子命令，多半是解析器取法坏了")
        self.text = {f.parent.name: f.read_text(encoding="utf-8") for f in skill_files()}

    def test_every_subcommand_appears_in_some_skill_unless_exempt_with_a_reason(self):
        mentioned = set()
        for text in self.text.values():
            for words, _ in commands_in(text):
                mentioned.update(words)
        missing = sorted(c for c in self.info if c not in mentioned and c not in EXEMPT)
        self.assertEqual(missing, [], "新增的子命令没有写进任何 skill：补进 expf-run / expf-config / expf-extend，"
                                      "或者在 EXEMPT 里写明为什么不需要")
        for name, why in EXEMPT.items():
            self.assertIn(name, self.info, f"EXEMPT 里的 {name} 已不是子命令，删掉这一项")
            self.assertTrue(why.strip())

    def test_every_command_a_skill_mentions_exists_and_so_does_every_option(self):
        bad = []
        seen = 0
        for skill, text in self.text.items():
            for words, opts in commands_in(text):
                for w in words:
                    seen += 1
                    if w not in self.info:
                        bad.append(f"{skill}: 不存在的子命令 expf {w}")
                if words[0] in self.info and len(words) == 1:
                    for o in opts:
                        if o not in self.info[words[0]] and o != "--help":
                            bad.append(f"{skill}: expf {words[0]} 没有选项 {o}")
        self.assertGreater(seen, 30, "扫描器几乎没扫到东西，多半是正则坏了")
        self.assertEqual(bad, [])

    def test_the_scanner_itself_catches_a_wrong_command_and_a_wrong_option(self):
        """自检：否则“零问题”可能只是扫描器坏了。"""
        w, o = commands_in("跑 `expf frobnicate --x` 然后 `expf run --nope`")[0]
        self.assertNotIn(w[0], self.info)
        w2, o2 = commands_in("`expf run --nope`")[0]
        self.assertIn("--nope", o2)
        self.assertNotIn("--nope", self.info["run"])
        self.assertEqual(commands_in("`expf status / list / log`")[0][0], ["status", "list", "log"])


class PathsTest(unittest.TestCase):
    def test_every_repo_path_a_skill_points_to_exists(self):
        bad = []
        refs = 0
        for f in skill_files():
            text = f.read_text(encoding="utf-8")
            for m in re.finditer(r"`((?:examples|docs|samplers|config|src)/[A-Za-z0-9_./\-]*[A-Za-z0-9_/])`", text):
                refs += 1
                if not (ROOT / m.group(1)).exists():
                    bad.append(f"{f.parent.name}: {m.group(1)}")
        self.assertGreater(refs, 5)
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
