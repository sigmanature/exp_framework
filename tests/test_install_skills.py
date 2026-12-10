"""scripts/install_skills.py：只做符号链接；不覆盖别人的东西；不在临时目录里装；卸载只动自己的链接。

全部在临时 home 里进行，不碰真实的 ~/.agents、~/.kiro、~/.claude、~/.codex。
"""
from __future__ import annotations

import importlib.util
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("install_skills", ROOT / "scripts" / "install_skills.py")
isk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(isk)


class Base(unittest.TestCase):
    def setUp(self):
        # 仓库副本放在 ~/.cache 下：脚本拒绝在系统临时目录里安装，所以测试里的“长期仓库”不能放 /tmp
        cache = Path.home() / ".cache"
        cache.mkdir(exist_ok=True)
        self.base = Path(tempfile.mkdtemp(prefix="expf_isk_", dir=str(cache)))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.repo = self.base / "repo"
        for name in ("alpha", "beta"):
            (self.repo / "skills" / name).mkdir(parents=True)
            (self.repo / "skills" / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
        (self.repo / "skills" / "not_a_skill").mkdir()          # 没有 SKILL.md，不该被装
        self.home = self.base / "home"
        for t in isk.TOOLS:
            (self.home / t).mkdir(parents=True)

    def run_it(self, fn, **kw):
        out = io.StringIO()
        rc = fn(self.home, self.repo, out=out, **kw)
        return rc, out.getvalue()


class InstallTest(Base):
    def test_links_follow_the_existing_convention(self):
        rc, _ = self.run_it(isk.install)
        self.assertEqual(rc, 0)
        for name in ("alpha", "beta"):
            unified = self.home / ".agents" / "skills" / name
            self.assertTrue(unified.is_symlink())
            self.assertEqual(unified.resolve(), (self.repo / "skills" / name).resolve())
            for t in isk.TOOLS:
                link = self.home / t / name
                self.assertTrue(link.is_symlink(), link)
                self.assertEqual(os.readlink(link), f"../../.agents/skills/{name}", "相对链接，和已有的 skill 一致")
                self.assertTrue((link / "SKILL.md").is_file(), "链接解析后真的能读到 SKILL.md")

    def test_only_directories_with_a_skill_md_are_installed(self):
        self.run_it(isk.install)
        self.assertFalse((self.home / ".agents" / "skills" / "not_a_skill").exists())

    def test_a_tool_that_is_not_installed_is_skipped_not_created(self):
        shutil.rmtree(self.home / ".codex")
        rc, _ = self.run_it(isk.install)
        self.assertEqual(rc, 0)
        self.assertFalse((self.home / ".codex").exists(), "没装的工具，不替人创建它的目录")
        self.assertTrue((self.home / ".kiro" / "skills" / "alpha").is_symlink())

    def test_running_twice_changes_nothing_and_says_so(self):
        self.run_it(isk.install)
        rc, text = self.run_it(isk.install)
        self.assertEqual(rc, 0)
        self.assertNotIn("[链接]", text)
        self.assertIn("[已就绪]", text)

    def test_dry_run_writes_nothing(self):
        rc, text = self.run_it(isk.install, dry_run=True)
        self.assertEqual(rc, 0)
        self.assertIn("[将链接]", text)
        self.assertFalse((self.home / ".agents").exists())
        for t in isk.TOOLS:
            self.assertEqual(list((self.home / t).iterdir()), [])

    def test_an_existing_real_directory_is_never_overwritten(self):
        (self.home / ".kiro" / "skills" / "alpha").mkdir()
        (self.home / ".kiro" / "skills" / "alpha" / "mine.txt").write_text("别动", encoding="utf-8")
        rc, text = self.run_it(isk.install)
        self.assertEqual(rc, 2, "有冲突要用非零退出码告诉调用者")
        self.assertIn("[跳过]", text)
        self.assertEqual((self.home / ".kiro" / "skills" / "alpha" / "mine.txt").read_text(encoding="utf-8"), "别动")
        self.assertTrue((self.home / ".claude" / "skills" / "alpha").is_symlink(), "冲突只影响那一处，别的照装")

    def test_a_link_pointing_somewhere_else_is_reported_not_replaced(self):
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (self.home / ".agents" / "skills").mkdir(parents=True)
        (self.home / ".agents" / "skills" / "alpha").symlink_to(elsewhere)
        rc, text = self.run_it(isk.install)
        self.assertEqual(rc, 2)
        self.assertIn("已是指向", text)
        self.assertEqual((self.home / ".agents" / "skills" / "alpha").resolve(), elsewhere.resolve())

    def test_refuses_to_install_from_a_temp_directory(self):
        """链接指向系统临时目录里的仓库，重启或清理后就悬空，AI 工具加载不到。"""
        tmp_repo = Path(tempfile.mkdtemp(prefix="expf_isk_tmp_"))
        self.addCleanup(shutil.rmtree, tmp_repo, True)
        (tmp_repo / "skills" / "x").mkdir(parents=True)
        (tmp_repo / "skills" / "x" / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
        out = io.StringIO()
        rc = isk.install(self.home, tmp_repo, out=out)
        self.assertEqual(rc, 1)
        self.assertIn("拒绝安装", out.getvalue())
        self.assertFalse((self.home / ".agents").exists())

    def test_no_skills_is_an_error_not_a_silent_success(self):
        shutil.rmtree(self.repo / "skills")
        rc, text = self.run_it(isk.install)
        self.assertEqual(rc, 1)
        self.assertIn("没有 skill", text)


class UninstallTest(Base):
    def test_removes_only_links_that_point_to_this_repo(self):
        self.run_it(isk.install)
        other = self.base / "other_alpha"
        other.mkdir()
        (self.home / ".claude" / "skills" / "alpha").unlink()
        (self.home / ".claude" / "skills" / "alpha").symlink_to(other)         # 同名但指向别处
        rc, _ = self.run_it(isk.uninstall)
        self.assertEqual(rc, 0)
        self.assertFalse((self.home / ".kiro" / "skills" / "alpha").exists())
        self.assertFalse((self.home / ".agents" / "skills" / "beta").exists())
        self.assertTrue((self.home / ".claude" / "skills" / "alpha").is_symlink(), "指向别处的同名链接不能动")
        self.assertTrue(other.is_dir())

    def test_never_removes_a_real_directory(self):
        d = self.home / ".kiro" / "skills" / "alpha"
        d.mkdir()
        (d / "f").write_text("x", encoding="utf-8")
        self.run_it(isk.uninstall)
        self.assertTrue((d / "f").is_file())

    def test_dry_run_removes_nothing(self):
        self.run_it(isk.install)
        _, text = self.run_it(isk.uninstall, dry_run=True)
        self.assertIn("[将移除]", text)
        self.assertTrue((self.home / ".kiro" / "skills" / "alpha").is_symlink())

    def test_nothing_to_remove_says_so(self):
        _, text = self.run_it(isk.uninstall)
        self.assertIn("没有指向本仓库的链接", text)


class RealRepoSkillsTest(unittest.TestCase):
    def test_the_real_skills_are_discovered(self):
        names = {p.name for p in isk.skill_dirs(ROOT)}
        self.assertEqual(names, {"expf-run", "expf-config", "expf-extend"})


if __name__ == "__main__":
    unittest.main()
