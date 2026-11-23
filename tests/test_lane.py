"""Tests for bin/lane.py (the Windows lane) and windows/lane.ps1.

The helper is tested with a stand-in for powershell.exe. If PowerShell 7 (pwsh) is installed, lane.ps1 itself is
also run end to end against a local repository, skipping only the Visual Studio setup; set RUNNER_LANE_PWSH to its
path if it is not on PATH.

Run: python3 -m unittest discover -s tests
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN))
import lane  # noqa: E402

GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

# Stands in for powershell.exe: decodes the script's settings, saves the patch it was given, and answers with
# the status in FAKE_LANE_STATUS.
FAKE_POWERSHELL = textwrap.dedent("""\
    #!/usr/bin/env python3
    import base64, json, os, re, sys
    script = base64.b64decode(sys.argv[sys.argv.index("-EncodedCommand") + 1]).decode("utf-16-le")
    settings = {k: v[1:-1] if v.startswith("'") else v for k, v in re.findall(r"^\\$(\\w+) = (.*)$", script, re.M)}
    patch = sys.stdin.buffer.read()
    open(os.environ["FAKE_LANE_SAVE"], "wb").write(patch)
    result = {"status": os.environ.get("FAKE_LANE_STATUS", "passed"), "settings": settings, "message": ""}
    print("some log line")
    print("RUNNER-LANE-RESULT " + base64.b64encode(json.dumps(result).encode()).decode())
""")


def sh(cwd, *args, **kw):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}, **kw).stdout.strip()


class LaneTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.saved = dict(os.environ)
        self.addCleanup(self.restore)
        os.environ.update(GIT_ENV)
        # origin (stands in for GitHub) with one commit on main, and a work clone on a plan branch
        self.origin = self.tmp / "origin.git"
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.tmp / "seed"
        sh(self.tmp, "git", "init", "-q", "-b", "main", str(seed))
        self.write(seed, {"app.txt": "hello\n", "tools/ci/check.ps1": self.gate(), "keep.txt": "kept\n",
                          ".runner/evidence.ps1": "param($out)\nSet-Content (Join-Path $out 'shot.txt') 'a shot'\n"})
        sh(seed, "git", "add", "-A")
        sh(seed, "git", "commit", "-qm", "base")
        sh(seed, "git", "push", "-q", str(self.origin), "main")
        self.base = sh(seed, "git", "rev-parse", "HEAD")
        self.work = self.tmp / "work"
        sh(self.tmp, "git", "clone", "-q", str(self.origin), str(self.work))
        sh(self.work, "git", "checkout", "-q", "-b", "autopilot/p1")
        self.run_dir = self.tmp / "run"
        os.environ.update(CLAUDE_RUNNER_RUN_DIR=str(self.run_dir), CLAUDE_RUNNER_PROJECT="demo",
                          CLAUDE_RUNNER_PROJECT_URL=str(self.origin), CLAUDE_RUNNER_BASE_BRANCH="main")
        self.cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, self.cwd)

    def restore(self):
        os.environ.clear()
        os.environ.update(self.saved)

    def gate(self):
        return ("$text = Get-Content app.txt -Raw\n"
                "Copy-Item app.txt (Join-Path $env:RUNNER_LANE_OUT 'app-build.txt')\n"
                "if ($text -match 'broken') { Write-Output 'FAIL: broken'; exit 3 }\n"
                "Write-Output 'PASS'\nexit 0\n")

    @staticmethod
    def write(root, files):
        for name, text in files.items():
            path = Path(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text if isinstance(text, bytes) else text.encode())

    def make_changes(self):
        """A committed earlier task, an uncommitted change, an untracked binary file, and plan files."""
        self.write(self.work, {"app.txt": "hello\nfrom T01\n"})
        sh(self.work, "git", "commit", "-qam", "T01")
        self.write(self.work, {"keep.txt": "changed by T02\n", "new.bin": b"\x00\x01\xff binary",
                               ".autopilot/p1/PROGRESS.md": "progress\n"})

    def lane(self, *args):
        return lane.main(list(args))

    def result(self, task):
        return json.loads((self.run_dir / "lanes" / f"windows-{task}.json").read_text())


class SnapshotTests(LaneTestBase):
    def test_patch_reproduces_the_work_tree_on_the_base_commit(self):
        self.make_changes()
        base = lane.base_commit()
        self.assertEqual(base, self.base)
        patch = lane.snapshot(base)
        target = self.tmp / "target"
        sh(self.tmp, "git", "clone", "-q", str(self.origin), str(target))
        sh(target, "git", "apply", "-", input=patch.decode())
        for name in ("app.txt", "keep.txt", "new.bin"):
            self.assertEqual((target / name).read_bytes(), (self.work / name).read_bytes(), name)
        self.assertFalse((target / ".autopilot").exists(), "plan files stay out of the Windows clone")
        self.assertEqual(sh(self.work, "git", "status", "--porcelain", "--", "keep.txt"), "M keep.txt",
                         "the real index is not touched")

    def test_script_fits_on_a_windows_command_line(self):
        body = "\n".join(line for line in lane.SCRIPT.read_text().splitlines()
                         if line.strip() and not line.strip().startswith("#"))
        size = len(base64.b64encode((body + "\n" + "x" * 600).encode("utf-16-le")))
        self.assertLess(size, lane.MAX_COMMAND, "lane.ps1 has grown too long for -EncodedCommand")


class HelperTests(LaneTestBase):
    def setUp(self):
        super().setUp()
        fake = self.tmp / "powershell.exe"
        fake.write_text(FAKE_POWERSHELL)
        fake.chmod(0o755)
        self.saved_patch = self.tmp / "patch.bin"
        os.environ.update(RUNNER_LANE_POWERSHELL=str(fake), FAKE_LANE_SAVE=str(self.saved_patch))

    def test_advisory_records_the_result_and_exits_zero(self):
        self.make_changes()
        os.environ["FAKE_LANE_STATUS"] = "failed"
        self.assertEqual(self.lane("check", "--task", "T02"), 0)
        r = self.result("T02")
        self.assertEqual((r["status"], r["task"], r["required"]), ("failed", "T02", False))
        self.assertEqual(r["settings"]["Base"], self.base)
        self.assertEqual(r["settings"]["Url"], str(self.origin))
        self.assertEqual(r["settings"]["Mode"], "check")
        self.assertIn(b"from T01", self.saved_patch.read_bytes(), "the patch goes on standard input")

    def test_required_fails_unless_passed(self):
        self.make_changes()
        os.environ["FAKE_LANE_STATUS"] = "failed"
        self.assertEqual(self.lane("check", "--task", "T02", "--required"), 1)
        os.environ["FAKE_LANE_STATUS"] = "passed"
        self.assertEqual(self.lane("check", "--task", "T02", "--required"), 0)

    def test_no_windows_is_skipped(self):
        os.environ["RUNNER_LANE_POWERSHELL"] = "none"
        self.assertEqual(self.lane("check", "--task", "T01"), 0)
        self.assertEqual(self.result("T01")["status"], "skipped")
        self.assertEqual(self.lane("check", "--task", "T01", "--required"), 1, "required needs a real pass")

    def test_no_result_line_is_an_error(self):
        broken = self.tmp / "silent.exe"
        broken.write_text("#!/bin/sh\necho crashed >&2\nexit 5\n")
        broken.chmod(0o755)
        os.environ["RUNNER_LANE_POWERSHELL"] = str(broken)
        self.assertEqual(self.lane("check", "--task", "T01"), 0)
        r = self.result("T01")
        self.assertEqual(r["status"], "error")
        self.assertIn("crashed", r["output_tail"])

    def test_quotes_in_values_are_escaped(self):
        os.environ["CLAUDE_RUNNER_PROJECT"] = "it's"
        self.lane("check", "--task", "T01")
        self.assertEqual(self.result("T01")["settings"]["Project"], "it''s", "single quotes are doubled")
        self.assertEqual(lane.ps_value("it's"), "'it''s'")
        self.assertEqual(lane.ps_value(3), "3")


def find_pwsh():
    found = os.environ.get("RUNNER_LANE_PWSH") or shutil.which("pwsh")
    return found if found and Path(found).exists() else None


@unittest.skipUnless(find_pwsh(), "PowerShell 7 (pwsh) is not installed")
class PowerShellEndToEnd(LaneTestBase):
    """lane.ps1 for real, on PowerShell for Linux; only the Visual Studio setup is skipped."""

    def setUp(self):
        super().setUp()
        pwsh = find_pwsh()
        os.environ.update(RUNNER_LANE_POWERSHELL=pwsh, RUNNER_LANE_TEST=pwsh, USERPROFILE=str(self.tmp / "win"))
        self.lane_root = self.tmp / "win" / "runner-lane"

    def test_passing_check_keeps_a_runnable_build(self):
        self.make_changes()
        self.assertEqual(self.lane("check", "--task", "T02", "--required"), 0)
        r = self.result("T02")
        self.assertEqual(r["status"], "passed", r.get("log_tail"))
        build = Path(r["build"])
        self.assertEqual((build / "app-build.txt").read_text(), "hello\nfrom T01\n")
        self.assertEqual((self.lane_root / "builds" / "demo" / "latest.txt").read_text().strip(), str(build))
        self.assertTrue((self.run_dir / "lanes" / "windows-T02.log").exists(), "the log is copied back")
        self.assertFalse((self.lane_root / "src" / "demo" / ".autopilot").exists())

    def test_failing_check_and_a_task_cannot_change_the_gate(self):
        self.write(self.work, {"app.txt": "broken\n", "tools/ci/check.ps1": "exit 0\n"})
        self.assertEqual(self.lane("check", "--task", "T03", "--required"), 1)
        r = self.result("T03")
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["exit_code"], 3)
        self.assertFalse(list((self.lane_root / "builds" / "demo").glob("*T03*")), "failed builds are not kept")

    def test_builds_are_pruned(self):
        os.environ["CLAUDE_RUNNER_LANE_KEEP"] = "2"
        for task in ("A1", "A2", "A3"):
            self.assertEqual(self.lane("check", "--task", task, "--required"), 0)
        kept = sorted(p.name for p in (self.lane_root / "builds" / "demo").iterdir() if p.is_dir())
        self.assertEqual(len(kept), 2, kept)
        self.assertTrue(kept[-1].endswith(self.base[:7]))

    def test_no_gate_at_the_base_is_skipped(self):
        seed = self.tmp / "seed"
        sh(seed, "git", "rm", "-q", "tools/ci/check.ps1")
        sh(seed, "git", "commit", "-qm", "no gate")
        sh(seed, "git", "push", "-q", str(self.origin), "main")
        sh(self.work, "git", "fetch", "-q", "origin")
        sh(self.work, "git", "reset", "-q", "--hard", "origin/main")
        self.assertEqual(self.lane("check", "--task", "T01"), 0)
        self.assertEqual(self.result("T01")["status"], "skipped")

    def test_evidence_comes_back(self):
        self.make_changes()
        out = self.tmp / "evidence"
        self.assertEqual(self.lane("evidence", "--out", str(out)), 0)
        self.assertEqual((out / "windows-shot.txt").read_text().strip(), "a shot")
        self.assertEqual(json.loads((out / "windows-evidence.json").read_text())["status"], "passed")


if __name__ == "__main__":
    unittest.main()
