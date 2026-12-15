"""Tests for the tamper guard: a pull of the runner's repository during a run is allowed, real changes are not."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import runner  # noqa: E402

ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout.strip()


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin, self.home, self.pusher = root / "origin.git", root / "runner", root / "pusher"
        sh(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        sh(root, "clone", "-q", str(self.origin), str(self.pusher))
        self.commit(self.pusher, "one")
        sh(self.pusher, "push", "-q", "origin", "main")
        sh(root, "clone", "-q", str(self.origin), str(self.home))
        sh(root, "init", "-q", str(root / "work"))
        self.proj = SimpleNamespace(work=root / "work")
        self.old_home, runner.HOME = runner.HOME, self.home
        self.before = runner.fingerprint(self.proj)

    def tearDown(self):
        runner.HOME = self.old_home
        self.tmp.cleanup()

    def commit(self, repo, text):
        (repo / "f.txt").write_text(text)
        sh(repo, "add", "-A")
        sh(repo, "commit", "-q", "-m", text)

    def report(self):
        return runner.tamper_report(self.before, runner.fingerprint(self.proj))

    def test_nothing_changed(self):
        self.assertEqual(self.report(), ([], []))

    def test_pull_during_the_run_is_allowed_and_noted(self):
        self.commit(self.pusher, "two")
        sh(self.pusher, "push", "-q", "origin", "main")
        sh(self.home, "pull", "-q", "--ff-only")
        changes, notes = self.report()
        self.assertEqual(changes, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("updated during this run", notes[0])

    def test_local_commit_is_reported(self):
        self.commit(self.home, "mine")
        changes, notes = self.report()
        self.assertEqual(len(changes), 1)
        self.assertIn("the runner repository's commit", changes[0])
        self.assertEqual(notes, [])

    def test_edited_file_is_reported(self):
        (self.home / "f.txt").write_text("edited")
        changes, _ = self.report()
        self.assertEqual(len(changes), 1)
        self.assertIn("files of the runner's repository", changes[0])

    def test_new_untracked_file_is_reported(self):
        (self.home / "new.py").write_text("x")
        self.assertEqual(len(self.report()[0]), 1)

    def test_rewind_is_reported(self):
        self.commit(self.pusher, "two")
        sh(self.pusher, "push", "-q", "origin", "main")
        sh(self.home, "pull", "-q", "--ff-only")
        self.before = runner.fingerprint(self.proj)
        sh(self.home, "reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(len(self.report()[0]), 1)

    def test_work_clone_config_change_is_named(self):
        sh(self.proj.work, "config", "core.hooksPath", "/tmp/x")
        changes, _ = self.report()
        self.assertEqual(len(changes), 1)
        self.assertIn("the work clone's git config", changes[0])

    def test_work_clone_hook_is_named(self):
        hook = self.proj.work / ".git" / "hooks" / "post-commit"
        hook.write_text("#!/bin/sh\n")
        changes, _ = self.report()
        self.assertEqual(len(changes), 1)
        self.assertIn("the work clone's git hooks", changes[0])

    def test_two_changes_are_both_named(self):
        sh(self.proj.work, "config", "user.name", "x")
        (self.home / "f.txt").write_text("edited")
        self.assertEqual(len(self.report()[0]), 2)


if __name__ == "__main__":
    unittest.main()
