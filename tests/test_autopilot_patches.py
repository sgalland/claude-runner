"""Tests for ensure_autopilot: the pinned autopilot with patches/autopilot/*.patch applied.

A local repository stands in for claude-autopilot. If RUNNER_AUTOPILOT_SRC points at a real clone of
claude-autopilot, the real patches are also checked against the real pinned commit, including the bug they fix.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import runner  # noqa: E402

ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def sh(cwd, *args, data=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, input=data, env=ENV).stdout


class EnsureAutopilotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.saved = (runner.DATA, runner.HOME, runner.AUTOPILOT_URL, runner.AUTOPILOT_COMMIT)
        self.addCleanup(self.restore)
        upstream = self.tmp / "upstream"
        sh(self.tmp, "git", "init", "-q", "-b", "main", str(upstream))
        (upstream / "autopilot.py").write_text("text=True\n")
        sh(upstream, "git", "add", "-A")
        sh(upstream, "git", "commit", "-qm", "v1")
        commit = sh(upstream, "git", "rev-parse", "HEAD").decode().strip()
        (upstream / "autopilot.py").write_text("newer upstream\n")
        sh(upstream, "git", "commit", "-qam", "v2")
        self.home = self.tmp / "runner-home"
        (self.home / "patches" / "autopilot").mkdir(parents=True)
        runner.DATA, runner.HOME = self.tmp / "data", self.home
        runner.DATA.mkdir()
        runner.AUTOPILOT_URL, runner.AUTOPILOT_COMMIT = str(upstream), commit
        self.conf = {**runner.DEFAULTS}

    def restore(self):
        runner.DATA, runner.HOME, runner.AUTOPILOT_URL, runner.AUTOPILOT_COMMIT = self.saved

    def patch(self, name, old, new):
        diff = (f"--- a/autopilot.py\n+++ b/autopilot.py\n@@ -1 +1 @@\n-{old}\n+{new}\n")
        (self.home / "patches" / "autopilot" / name).write_text(diff)

    def test_pinned_commit_with_patches_applied(self):
        self.patch("0001-fix.patch", "text=True", 'text=True, errors="replace"')
        script = runner.ensure_autopilot(self.conf)
        self.assertEqual(script.read_text(), 'text=True, errors="replace"\n')
        self.assertEqual(runner.git(script.parent, "rev-parse", "HEAD"), runner.AUTOPILOT_COMMIT)

    def test_unchanged_patches_are_not_reapplied(self):
        self.patch("0001-fix.patch", "text=True", "patched")
        script = runner.ensure_autopilot(self.conf)
        script.write_text("left alone\n")  # only to see whether the second call resets the copy
        runner.ensure_autopilot(self.conf)
        self.assertEqual(script.read_text(), "left alone\n")

    def test_a_changed_patch_resets_and_reapplies(self):
        self.patch("0001-fix.patch", "text=True", "first")
        script = runner.ensure_autopilot(self.conf)
        self.patch("0001-fix.patch", "text=True", "second")
        runner.ensure_autopilot(self.conf)
        self.assertEqual(script.read_text(), "second\n")

    def test_no_patches_is_the_plain_pinned_commit(self):
        script = runner.ensure_autopilot(self.conf)
        self.assertEqual(script.read_text(), "text=True\n")

    def test_a_patch_that_does_not_apply_fails_loudly_and_leaves_no_stamp(self):
        self.patch("0001-bad.patch", "something else", "x")
        with self.assertRaises(RuntimeError):
            runner.ensure_autopilot(self.conf)
        self.assertFalse((runner.DATA / "autopilot.stamp").exists(), "the next poll tries again")


@unittest.skipUnless(os.environ.get("RUNNER_AUTOPILOT_SRC"), "set RUNNER_AUTOPILOT_SRC to a claude-autopilot clone")
class RealPatchTest(unittest.TestCase):
    """The real patches on the real pinned commit, and the celadon-lang issue #44 crash they fix."""

    def test_invalid_utf8_in_a_staged_diff_and_in_verify_output(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        src = tmp / "autopilot"
        sh(tmp, "git", "clone", "-q", os.environ["RUNNER_AUTOPILOT_SRC"], str(src))
        sh(src, "git", "-c", "advice.detachedHead=false", "checkout", "-q", runner.AUTOPILOT_COMMIT)
        for patch in sorted((ROOT / "patches" / "autopilot").glob("*.patch")):
            sh(src, "git", "apply", str(patch))
        repo = tmp / "repo"
        sh(tmp, "git", "init", "-q", "-b", "main", str(repo))
        (repo / "e0007.cldn").write_bytes(b"\xff\xfe invalid\n")
        sh(repo, "git", "add", "-A")
        sh(repo, "git", "commit", "-qm", "base")
        (repo / "e0007.cldn").write_bytes(b"\xff\xfe invalid\n\xfe more\n")
        sh(repo, "git", "add", "-A")
        spec = importlib.util.spec_from_file_location("autopilot_patched", src / "autopilot.py")
        autopilot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(autopilot)
        old = os.environ.get("GIT_CONFIG_GLOBAL")
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        self.addCleanup(lambda: os.environ.pop("GIT_CONFIG_GLOBAL") if old is None else
                        os.environ.__setitem__("GIT_CONFIG_GLOBAL", old))
        self.assertIn("more", autopilot.git(repo, "diff", "--cached", "HEAD"))
        self.assertEqual(autopilot.run("printf '\\xff bad'", repo, shell=True).stdout, "� bad")


if __name__ == "__main__":
    unittest.main()
