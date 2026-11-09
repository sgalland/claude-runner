"""Tests for bin/contain.py. Run: python3 -m unittest discover -s tests"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import contain  # noqa: E402

LOOSE_DISK = ["--min-free-gb", "0", "--max-worktree-gb", "1000"]


class ContainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@example.com"],
                    ["git", "config", "user.name", "t"]):
            subprocess.run(cmd, check=True)
        self.write("src/a.cpp", "int a;\n")
        self.write("README.md", "# readme\n")
        self.write(".autopilot/p1/DECISIONS.md", "# Decisions\n")
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-qm", "base"], check=True)

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def write(self, path, text):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)

    def check(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = contain.main([*args, *LOOSE_DISK])
        return code, out.getvalue()

    def test_clean_tree_passes(self):
        self.assertEqual(self.check("--allow", "src/*")[0], 0)

    def test_allowed_change_passes(self):
        self.write("src/a.cpp", "int a;\nint b;\n")
        self.write("src/sub/new.cpp", "int c;\n")
        code, out = self.check("--allow", "src/*")
        self.assertEqual(code, 0, out)
        self.assertIn("changed: 2 files (1 new), 2 lines added", out)

    def test_change_outside_allowlist_fails(self):
        self.write("README.md", "# readme\nmore\n")
        code, out = self.check("--allow", "src/*", "--max-md-lines", "100")
        self.assertEqual(code, 1)
        self.assertIn("outside the allowed paths: README.md", out)

    def test_untracked_file_outside_allowlist_fails(self):
        self.write("docs/extra.txt", "x\n")
        code, out = self.check("--allow", "src/*")
        self.assertEqual(code, 1)
        self.assertIn("docs/extra.txt", out)

    def test_deleted_file_counts(self):
        os.remove("README.md")
        code, out = self.check("--allow", "src/*")
        self.assertEqual(code, 1)
        self.assertIn("README.md (D)", out)

    def test_plan_logs_always_allowed(self):
        self.write(".autopilot/p1/DECISIONS.md", "# Decisions\n- [T01] chose x\n")
        self.assertEqual(self.check("--allow", "src/*")[0], 0)

    def test_other_plan_files_are_not_allowed(self):
        self.write(".autopilot/p1/SPEC.md", "changed\n")
        code, out = self.check("--allow", "src/*")
        self.assertEqual(code, 1)
        self.assertIn(".autopilot/p1/SPEC.md", out)

    def test_file_budget(self):
        for i in range(3):
            self.write(f"src/f{i}.cpp", "x\n")
        code, out = self.check("--allow", "src/*", "--max-files", "2")
        self.assertEqual(code, 1)
        self.assertIn("3 files changed; the budget is 2", out)

    def test_new_file_budget(self):
        self.write("src/f1.cpp", "x\n")
        self.write("src/f2.cpp", "x\n")
        code, out = self.check("--allow", "src/*", "--max-new-files", "1")
        self.assertEqual(code, 1)
        self.assertIn("2 new files; the budget is 1", out)

    def test_line_budget_counts_tracked_and_untracked(self):
        self.write("src/a.cpp", "int a;\n" + "x\n" * 5)
        self.write("src/new.cpp", "y\n" * 5)
        code, out = self.check("--allow", "src/*", "--max-added-lines", "9")
        self.assertEqual(code, 1)
        self.assertIn("10 lines added; the budget is 9", out)

    def test_markdown_budget(self):
        self.write("src/notes.md", "a\nb\n")
        code, out = self.check("--allow", "src/*")
        self.assertEqual(code, 1)
        self.assertIn("2 markdown lines added; the budget is 0", out)

    def test_rename_counts_both_paths(self):
        Path("lib").mkdir()
        subprocess.run(["git", "mv", "src/a.cpp", "lib/a.cpp"], check=True, capture_output=True)
        code, out = self.check("--allow", "src/*")
        self.assertEqual(code, 1)
        self.assertIn("lib/a.cpp", out)

    def test_disk_floor(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = contain.main(["--allow", "src/*", "--min-free-gb", "1e9"])
        self.assertEqual(code, 1)
        self.assertIn("GB free; the floor is", out.getvalue())

    def test_worktree_cap(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = contain.main(["--allow", "src/*", "--min-free-gb", "0", "--max-worktree-gb", "0"])
        self.assertEqual(code, 1)
        self.assertIn("worktree is", out.getvalue())

    def test_runs_from_a_subdirectory(self):
        self.write("README.md", "# readme\nmore\n")
        os.chdir("src")
        code, out = self.check("--allow", "src/*", "--max-md-lines", "100")
        self.assertEqual(code, 1)
        self.assertIn("README.md", out)


if __name__ == "__main__":
    unittest.main()
