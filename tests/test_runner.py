"""End-to-end tests for bin/runner.py against a local bare repo, with stand-ins for claude and autopilot.

Run: python3 -m unittest discover -s tests
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import runner  # noqa: E402

FAKE_CLAUDE = """#!/bin/sh
case "$1" in --version) echo "2.1.400 (Claude Code)" ;; *) echo "OK" ;; esac
"""

# Stands in for autopilot: makes the worktree and branch, commits once, writes state.json and REPORT.md,
# records its arguments, and honours fake_sleep / fake_exit from the plan.
FAKE_AUTOPILOT = textwrap.dedent("""\
    import json, os, subprocess, sys, time
    from pathlib import Path
    tasks = Path(sys.argv[2]); plan = json.loads(tasks.read_text()); pid = plan["plan_id"]
    run = tasks.parent / "run"; run.mkdir(exist_ok=True)
    with open(run / "argv.log", "a") as f:
        f.write(" ".join(sys.argv[3:]) + "\\n")
    repo = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=tasks.parent, text=True).strip())
    wt = repo.parent / f"{repo.name}.autopilot-{pid}"
    if not wt.exists():
        subprocess.run(["git", "worktree", "add", "-q", "-b", f"autopilot/{pid}", str(wt), "main"], cwd=repo, check=True)
    def save(status):
        state = {"plan_id": pid, "tasks": {"T01": {"status": status, "attempts": 1}}}
        (run / "state.json").write_text(json.dumps(state))
        (run / "REPORT.md").write_text(f"# report {pid}: T01 {status}\\n")
    save("running")
    try:
        time.sleep(plan.get("fake_sleep", 0))
    except KeyboardInterrupt:
        save("pending"); (run / "interrupted").write_text("yes"); sys.exit(130)
    if plan.get("fake_tamper"):
        subprocess.run(["git", "config", "remote.origin.push", "refs/heads/autopilot/x:refs/heads/main"], cwd=wt, check=True)
    if plan.get("fake_pull_runner"):  # someone updates the runner's own repository while the plan runs
        subprocess.run(["git", "pull", "-q", "--ff-only"], cwd=os.environ["CLAUDE_RUNNER_HOME"], check=True)
    if plan.get("fake_edit_runner"):
        (Path(os.environ["CLAUDE_RUNNER_HOME"]) / "f.txt").write_text("edited")
    (wt / "work.txt").write_text(pid + "\\n")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    import os; env = {**os.environ, **env}
    subprocess.run(["git", "add", "-A"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-qm", "work", "--allow-empty"], cwd=wt, check=True, env=env)
    (run / "tmpdir.log").write_text(os.environ.get("TMPDIR", "unset"))
    if plan.get("fake_lane"):  # what bin/lane.py would leave after a verify command
        (run / "lanes").mkdir(exist_ok=True)
        (run / "lanes" / "windows-T01.json").write_text(json.dumps(plan["fake_lane"]))
        (run / "lane-env.log").write_text(" ".join(os.environ.get(k, "-") for k in (
            "CLAUDE_RUNNER_PROJECT", "CLAUDE_RUNNER_PROJECT_URL", "CLAUDE_RUNNER_BASE_BRANCH", "CLAUDE_RUNNER_PLAN",
            "CLAUDE_RUNNER_RUN_DIR")))
    save(plan.get("fake_status", "done"))
    sys.exit(plan.get("fake_exit", 0))
""")

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.remote = self.tmp / "proj.git"
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.seed = self.tmp / "seed"
        sh(self.tmp, "git", "clone", "-q", str(self.remote), str(self.seed))
        sh(self.seed, "git", "checkout", "-q", "-b", "main")
        self.commit({"README.md": "proj\n", ".runner/evidence.sh": 'echo shot > "$1/shot.txt"\n'})
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text(FAKE_CLAUDE)
        (bin_dir / "claude").chmod(0o755)
        (bin_dir / "autopilot.py").write_text(FAKE_AUTOPILOT)
        self.config = self.tmp / "config.toml"
        self.write_config()
        self.saved = (runner.DATA, runner.STATE, runner.CONFIG, os.environ.get("ANTHROPIC_API_KEY"),
                      runner.CREDENTIALS, runner.GITHUB_API)
        runner.DATA, runner.STATE, runner.CONFIG = self.tmp / "data", self.tmp / "state", self.config
        runner.CREDENTIALS = self.tmp / "no-credentials"  # never the machine's real token in tests
        os.environ.pop("ANTHROPIC_API_KEY", None)
        self.addCleanup(self.restore)
        self.name = runner.Project({"url": str(self.remote)}, runner.DEFAULTS).name

    def restore(self):
        runner.DATA, runner.STATE, runner.CONFIG, key, runner.CREDENTIALS, runner.GITHUB_API = self.saved
        if key is not None:
            os.environ["ANTHROPIC_API_KEY"] = key

    def write_config(self, **extra):
        values = {"min_free_gb": 0, "heartbeat_minutes": 0.01, "evidence_keep": 5,
                  "claude_bin": str(self.tmp / "bin" / "claude"), "autopilot": str(self.tmp / "bin" / "autopilot.py"),
                  **extra}
        lines = [f"{k} = {json.dumps(v)}" for k, v in values.items()]
        lines += ["[[projects]]", f"url = {json.dumps(str(self.remote))}"]
        self.config.write_text("\n".join(lines) + "\n")

    def commit(self, files, remove=()):
        for name, text in files.items():
            Path(self.seed, name).parent.mkdir(parents=True, exist_ok=True)
            Path(self.seed, name).write_text(text)
        for name in remove:
            sh(self.seed, "git", "rm", "-q", name)
        sh(self.seed, "git", "add", "-A")
        sh(self.seed, "git", "commit", "-qm", "change")
        sh(self.seed, "git", "push", "-q", "origin", "main")

    def plan(self, plan_id, **extra):
        tasks = {"plan_id": plan_id, "base_branch": "main", "defaults": {"review": True}, "tasks": [{"id": "T01"}],
                 **extra}
        self.commit({f".autopilot/{plan_id}/tasks.json": json.dumps(tasks), f".autopilot/{plan_id}/SPEC.md": "spec\n",
                     ".runner/ready": plan_id + "\n"})

    def branches(self):
        return sh(self.remote, "git", "for-each-ref", "--format=%(refname:strip=2)", "refs/heads").split()

    def status(self):
        return json.loads(sh(self.remote, "git", "show", "runner/status:status.json"))

    def argv_log(self, plan_id):
        path = runner.DATA / "work" / self.name / ".autopilot" / plan_id / "run" / "argv.log"
        return path.read_text().splitlines() if path.exists() else []

    def poll(self):
        return runner.poll()

    def test_nothing_ready_only_says_it_is_watching(self):
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.branches(), ["main", "runner/status"])
        self.assertEqual(self.status()["state"], "watching")
        first = sh(self.remote, "git", "rev-parse", "runner/status")
        self.poll()
        self.assertEqual(sh(self.remote, "git", "rev-parse", "runner/status"), first, "announced only once")

    def test_existing_status_is_not_replaced_by_watching(self):
        self.plan("p1")
        self.poll()
        (runner.STATE / f"{self.name}.json").unlink()  # as on a new machine: no memory of earlier runs
        self.commit({"README.md": "changed\n"}, remove=[".runner/ready"])
        self.poll()
        self.assertEqual(self.status()["state"], "finished")

    def check_result(self):
        return (json.loads(sh(self.remote, "git", "show", "runner/check:check.json")),
                sh(self.remote, "git", "show", "runner/check:output.txt"))

    def test_check_job_runs_once_per_commit_and_reports(self):
        self.commit({".runner/check": 'echo "in $(basename "$PWD"), project $CLAUDE_RUNNER_PROJECT"\n'
                                      'echo data > "$1/result.txt"\nexit 3\n'})
        self.poll()
        info, output = self.check_result()
        self.assertEqual((info["state"], info["exit_code"]), ("finished", 3))
        self.assertIn(f"project {self.name}", output)
        self.assertEqual(sh(self.remote, "git", "show", "runner/check:out-result.txt"), "data")
        self.assertEqual(info["commit"], sh(self.seed, "git", "rev-parse", "HEAD"))
        first = sh(self.remote, "git", "rev-parse", "runner/check")
        self.poll()
        self.assertEqual(sh(self.remote, "git", "rev-parse", "runner/check"), first, "not run again")
        self.commit({".runner/check": "echo second\n"})
        self.poll()
        info, output = self.check_result()
        self.assertEqual((info["exit_code"], output.strip()), (0, "second"))

    def test_check_job_is_stopped_at_its_time_limit(self):
        self.write_config(check_timeout_minutes=0.02)
        self.commit({".runner/check": "echo start\nsleep 30 &\nsleep 30\n"})
        started = time.monotonic()
        self.poll()
        self.assertLess(time.monotonic() - started, 20)
        info, output = self.check_result()
        self.assertEqual((info["state"], info["exit_code"]), ("stopped", None))
        self.assertIn("was stopped", output)
        self.assertEqual(subprocess.run(["pgrep", "-f", "sleep 30"], capture_output=True).returncode, 1,
                         "nothing left running")

    def test_check_job_waits_while_paused(self):
        self.commit({".runner/pause": "", ".runner/check": "echo hi\n"})
        self.poll()
        self.assertNotIn("runner/check", self.branches())
        self.commit({}, remove=[".runner/pause"])
        self.poll()
        self.assertEqual(self.check_result()[0]["exit_code"], 0)

    def test_check_job_comes_before_a_plan(self):
        self.commit({".runner/check": "echo checked\n"})
        self.plan("p1")
        self.poll()
        self.assertEqual(self.check_result()[1].strip(), "checked")
        self.assertEqual(self.status()["state"], "finished")

    def test_ready_plan_runs_and_publishes(self):
        self.plan("p1")
        self.assertEqual(self.poll(), 0)
        self.assertIn("autopilot/p1", self.branches())
        status = self.status()
        self.assertEqual(status["state"], "finished")
        self.assertEqual(status["tasks"]["T01"]["status"], "done")
        self.assertEqual(status["evidence"], "evidence/p1")
        self.assertEqual(status["warnings"], [])
        self.assertIn("report p1", sh(self.remote, "git", "show", "runner/status:REPORT.md"))
        self.assertEqual(sh(self.remote, "git", "show", "evidence/p1:shot.txt"), "shot")
        self.assertEqual(sh(self.remote, "git", "rev-list", "--count", "runner/status"), "1")
        self.assertIn("--retry-failed", self.argv_log("p1")[0])

    def test_same_signal_runs_once(self):
        self.plan("p1")
        self.poll()
        self.poll()
        self.assertEqual(len(self.argv_log("p1")), 1)

    def test_new_signal_for_same_plan_retries(self):
        self.plan("p1")
        self.poll()
        self.commit({".runner/ready": "p1\nanswered T01\n"})
        self.poll()
        log = self.argv_log("p1")
        self.assertEqual(len(log), 2)
        self.assertIn("--retry-failed", log[1])

    def test_pause_defers_then_resumes(self):
        self.commit({".runner/pause": ""})
        self.plan("p1")
        self.poll()
        self.assertEqual(self.status()["state"], "paused")
        self.assertEqual(self.argv_log("p1"), [])
        self.commit({}, remove=[".runner/pause"])
        self.poll()
        self.assertEqual(self.status()["state"], "finished")
        self.assertIn("--retry-failed", self.argv_log("p1")[0])

    def test_pause_during_run_stops_and_resume_does_not_retry(self):
        self.plan("p1", fake_sleep=30)
        thread = threading.Thread(target=self.poll)
        thread.start()
        time.sleep(3)
        self.commit({".runner/pause": ""})
        thread.join(timeout=60)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.status()["state"], "paused")
        run = runner.DATA / "work" / self.name / ".autopilot" / "p1" / "run"
        self.assertTrue((run / "interrupted").exists())
        tasks = json.loads(Path(self.seed, ".autopilot/p1/tasks.json").read_text())
        tasks["fake_sleep"] = 0
        self.commit({".autopilot/p1/tasks.json": json.dumps(tasks)}, remove=[".runner/pause"])
        self.poll()
        self.assertEqual(self.status()["state"], "finished")
        self.assertNotIn("--retry-failed", self.argv_log("p1")[1])

    def test_cancel_drops_the_plan(self):
        self.plan("p1")
        self.commit({".runner/cancel": "p1\n"})
        self.poll()
        self.assertEqual(self.status()["state"], "cancelled")
        self.assertEqual(self.argv_log("p1"), [])

    def test_api_key_refuses(self):
        os.environ["ANTHROPIC_API_KEY"] = "x"
        self.plan("p1")
        self.poll()
        self.assertEqual(self.status()["state"], "refused")
        self.assertIn("ANTHROPIC_API_KEY", self.status()["message"])
        os.environ.pop("ANTHROPIC_API_KEY")
        self.poll()
        self.assertEqual(self.status()["state"], "finished")

    def test_disk_floor_refuses(self):
        self.write_config(min_free_gb=10**9)
        self.plan("p1")
        self.poll()
        self.assertIn("GB free", self.status()["message"])

    def test_review_off_is_warned(self):
        self.plan("p1", defaults={"review": False})
        self.poll()
        self.assertIn("review is off for T01", self.status()["warnings"][0])

    def test_failed_run_reports_error(self):
        self.plan("p1", fake_exit=1)
        self.poll()
        status = self.status()
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["exit_code"], 1)
        self.assertNotIn("evidence", status)

    def test_missing_plan_files_reported(self):
        self.commit({".runner/ready": "nope\n"})
        self.poll()
        self.assertIn("cannot use .autopilot/nope/tasks.json", self.status()["message"])

    def test_plan_id_must_match_tasks_json(self):
        self.plan("p1")
        self.commit({".runner/ready": "p2\n", ".autopilot/p2/tasks.json": '{"plan_id": "p1", "tasks": []}'})
        self.poll()
        self.assertIn("plan_id 'p1'", self.status()["message"])

    def test_unsafe_plan_id_refused(self):
        self.commit({".runner/ready": "x:main\n"})
        main_before = sh(self.remote, "git", "rev-parse", "main")
        self.poll()
        self.assertIn("plan ids may use only", self.status()["message"])
        self.assertEqual(sh(self.remote, "git", "rev-parse", "main"), main_before)

    def test_tampering_with_git_config_blocks_publishing(self):
        self.plan("p1", fake_tamper=True)
        main_before = sh(self.remote, "git", "rev-parse", "main")
        self.poll()
        status = self.status()
        self.assertEqual(status["state"], "error")
        self.assertIn("Nothing was published", status["message"])
        self.assertIn("the work clone's git config", status["message"])
        self.assertNotIn("autopilot/p1", self.branches())
        self.assertEqual(sh(self.remote, "git", "rev-parse", "main"), main_before)

    def runner_repo(self):
        """A stand-in for the runner's own repository: a clone of a remote that has one more commit to pull."""
        origin, home, pusher = self.tmp / "runner-origin.git", self.tmp / "runner-home", self.tmp / "runner-pusher"
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(origin))
        sh(self.tmp, "git", "clone", "-q", str(origin), str(pusher))
        (pusher / "f.txt").write_text("one")
        sh(pusher, "git", "add", "-A")
        sh(pusher, "git", "commit", "-qm", "one")
        sh(pusher, "git", "push", "-q", "origin", "main")
        sh(self.tmp, "git", "clone", "-q", str(origin), str(home))
        (pusher / "f.txt").write_text("two")
        sh(pusher, "git", "commit", "-qam", "two")
        sh(pusher, "git", "push", "-q", "origin", "main")
        saved = runner.HOME
        runner.HOME = home
        self.addCleanup(lambda: setattr(runner, "HOME", saved))
        return home

    def test_pulling_the_runner_during_a_run_does_not_block_publishing(self):
        home = self.runner_repo()
        self.plan("p1", fake_pull_runner=True)
        self.poll()
        status = self.status()
        self.assertEqual(status["state"], "finished")
        self.assertIn("autopilot/p1", self.branches())
        self.assertTrue(any("updated during this run" in w for w in status["warnings"]))
        self.assertEqual((home / "f.txt").read_text(), "two")

    def test_editing_the_runner_during_a_run_is_named_and_blocks_publishing(self):
        self.runner_repo()
        self.plan("p1", fake_edit_runner=True)
        self.poll()
        status = self.status()
        self.assertEqual(status["state"], "error")
        self.assertIn("the files of the runner's repository", status["message"])
        self.assertNotIn("autopilot/p1", self.branches())

    def test_blocked_task_needs_you_and_keeps_evidence(self):
        self.plan("p1", fake_status="blocked")
        self.poll()
        self.assertEqual(self.status()["state"], "needs-you")
        self.assertIn("evidence/p1", self.branches())
        self.poll()
        self.assertEqual(len(self.argv_log("p1")), 1)

    def test_pending_tasks_left_is_stopped(self):
        self.plan("p1", fake_status="pending")
        self.poll()
        self.assertEqual(self.status()["state"], "stopped")

    def test_evidence_with_background_process_and_bad_bytes(self):
        self.commit({".runner/evidence.sh": 'printf "\\377\\n"; sleep 300 & echo shot > "$1/shot.txt"\n'})
        self.plan("p1")
        started = time.time()
        self.poll()
        self.assertLess(time.time() - started, 60)
        self.assertEqual(self.status()["evidence"], "evidence/p1")
        self.assertEqual(sh(self.remote, "git", "show", "evidence/p1:shot.txt"), "shot")
        self.assertEqual(json.loads((runner.STATE / f"{self.name}.json").read_text())["result"], "finished")

    def test_each_run_gets_a_private_temp_folder(self):
        self.commit({".runner/evidence.sh": 'echo "$TMPDIR" > "$1/evidence-tmpdir.txt"\n'})
        self.plan("p1")
        self.poll()
        log = runner.DATA / "work" / self.name / ".autopilot" / "p1" / "run" / "tmpdir.log"
        used = Path(log.read_text())
        self.assertEqual(used.parent, runner.DATA / "tmp")
        self.assertEqual(sh(self.remote, "git", "show", "evidence/p1:evidence-tmpdir.txt"), str(used))
        self.assertFalse(used.exists(), "the run's temp folder is removed afterwards")

    def test_windows_lane_results_reach_status_and_evidence(self):
        os.environ["RUNNER_LANE_POWERSHELL"] = "none"  # no Windows here: the evidence step reports "skipped"
        self.addCleanup(os.environ.pop, "RUNNER_LANE_POWERSHELL", None)
        self.plan("p1", fake_lane={"task": "T01", "status": "failed", "required": False, "message": "C2065"})
        self.poll()
        status = self.status()
        self.assertEqual(status["lanes"]["T01"]["status"], "failed")
        self.assertIn("Windows lane (advisory): T01 failed - C2065", status["warnings"])
        self.assertEqual(status["state"], "finished", "an advisory lane does not change the outcome")
        self.assertEqual(json.loads(sh(self.remote, "git", "show", "evidence/p1:lane-windows-T01.json"))["status"],
                         "failed")
        self.assertEqual(json.loads(sh(self.remote, "git", "show", "evidence/p1:windows-evidence.json"))["status"],
                         "skipped")
        run_dir = runner.DATA / "work" / self.name / ".autopilot" / "p1" / "run"
        project, url, branch, plan_id, run = (run_dir / "lane-env.log").read_text().split()
        self.assertEqual((project, url, branch, plan_id, Path(run)), (self.name, str(self.remote), "main", "p1", run_dir))

    def test_no_lane_no_windows_evidence(self):
        self.plan("p1")
        self.poll()
        self.assertNotIn("lanes", self.status())
        files = sh(self.remote, "git", "ls-tree", "--name-only", "evidence/p1").split()
        self.assertFalse([f for f in files if "windows" in f])

    def screens_script(self):
        """evidence.sh that draws screens from the tree: work.txt exists only after the fake autopilot's commit."""
        tool = Path(__file__).resolve().parent / "pngtool.py"
        return textwrap.dedent(f"""\
            out="$1"
            echo run >> "$CLAUDE_RUNNER_DATA/evidence-runs-$([ -f work.txt ] && echo after || echo before).log"
            python3 {tool} "$out/same.png" 10 10 10
            if [ -f work.txt ]; then
                python3 {tool} "$out/settings.png" 10 10 10 2 2
                python3 {tool} "$out/new-panel.png" 50 60 70
            else
                python3 {tool} "$out/settings.png" 10 10 10
                python3 {tool} "$out/old-panel.png" 50 60 70
            fi
            echo log text > "$out/notes.txt"
            """)

    def test_only_changed_screens_are_kept_with_their_before(self):
        self.commit({".runner/evidence.sh": self.screens_script()})
        self.plan("p1")
        self.poll()
        status = self.status()
        self.assertEqual(status["screens"], {"changed": [{"name": "settings.png", "percent": 2.08}],
                                             "new": ["new-panel.png"], "unchanged": ["same.png"],
                                             "removed": ["old-panel.png"]})
        files = sh(self.remote, "git", "ls-tree", "--name-only", "evidence/p1").split()
        for name in ("settings.png", "before-settings.png", "new-panel.png", "notes.txt", "screens.json"):
            self.assertIn(name, files)
        self.assertNotIn("same.png", files)
        self.assertNotIn("old-panel.png", files)

    def test_before_screens_are_cached_per_base_commit(self):
        self.commit({".runner/evidence.sh": self.screens_script()})
        self.plan("p1")
        self.poll()
        self.commit({".runner/ready": "p1\n# again\n"})  # a retry: main moves, the plan's base does not
        self.poll()
        self.assertEqual(self.status()["screens"]["changed"][0]["name"], "settings.png")
        self.assertEqual((runner.DATA / "evidence-runs-before.log").read_text().count("run"), 1,
                         "the base commit's screens come from the cache the second time")
        self.assertEqual((runner.DATA / "evidence-runs-after.log").read_text().count("run"), 2)

    def test_screens_unavailable_keeps_all_screens(self):
        tool = Path(__file__).resolve().parent / "pngtool.py"
        script = f'[ -f work.txt ] || exit 0\npython3 {tool} "$1/only-after.png" 1 2 3\n'
        self.commit({".runner/evidence.sh": script})
        self.plan("p1")
        self.poll()
        self.assertEqual(self.status()["screens"]["new"], ["only-after.png"])
        self.assertIn("only-after.png", sh(self.remote, "git", "ls-tree", "--name-only", "evidence/p1").split())

    def test_old_evidence_pruned(self):
        self.write_config(evidence_keep=2)
        for plan_id in ("p1", "p2", "p3"):
            self.plan(plan_id)
            self.poll()
            time.sleep(1.1)  # distinct commit times
        evidence = sorted(b for b in self.branches() if b.startswith("evidence/"))
        self.assertEqual(evidence, ["evidence/p2", "evidence/p3"])

    def test_old_worktrees_removed(self):
        for plan_id in ("p1", "p2"):
            self.plan(plan_id)
            self.poll()
        worktrees = sorted(p.name for p in (runner.DATA / "work").glob(f"{self.name}.autopilot-*"))
        self.assertEqual(worktrees, [f"{self.name}.autopilot-p2"])

    def test_second_poll_waits_for_the_lock(self):
        runner.STATE.mkdir(parents=True, exist_ok=True)
        with open(runner.STATE / "lock", "w") as held:
            import fcntl
            fcntl.flock(held, fcntl.LOCK_EX)
            self.plan("p1")
            self.assertEqual(self.poll(), 0)
            self.assertEqual(self.argv_log("p1"), [])


if __name__ == "__main__":
    unittest.main()
