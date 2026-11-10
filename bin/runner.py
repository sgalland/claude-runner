#!/usr/bin/env python3
"""claude-runner: runs plans that chat marks ready in a project repo, with claude-autopilot, unattended.

  runner.py poll     one cycle over every project (the systemd timer runs this every 5 minutes)
  runner.py status   what the runner last did for each project

Repo protocol, on each project's branch (see the spec, "Architecture"):
  .autopilot/<plan>/SPEC.md, tasks.json   the plan, written by chat
  .runner/ready        plan id to run; each new commit to this file is a new go signal
  .runner/pause        while present: start nothing, and stop a running plan after saving its state
  .runner/cancel       a plan id: drop that plan (stop it if running)
  .runner/evidence.sh  optional: called as `bash evidence.sh OUT_DIR` in the worktree after a run
The runner pushes autopilot/<plan> (work), runner/status (status.json, REPORT.md) and evidence/<plan>.
Standard library only; Linux. Runs never modify this repository.
"""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import datetime
from pathlib import Path

AUTOPILOT_URL = "https://github.com/Timothy1102/claude-autopilot"
AUTOPILOT_COMMIT = "76e34db2c030718818adc23dad8c65cefeab9b9c"  # reviewed 2026-11-09
MIN_CLAUDE = (2, 1, 259)
HOME = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("CLAUDE_RUNNER_DATA", Path.home() / ".local/share/claude-runner"))
STATE = Path(os.environ.get("CLAUDE_RUNNER_STATE", Path.home() / ".local/state/claude-runner"))
CONFIG = Path(os.environ.get("CLAUDE_RUNNER_CONFIG", Path.home() / ".config/claude-runner/config.toml"))
DEFAULTS = {"min_free_gb": 50, "max_total_usd": 15, "heartbeat_minutes": 3, "evidence_keep": 5,
            "evidence_max_mb": 50, "claude_bin": "claude", "autopilot": "", "projects": []}
RESUMABLE = ("running", "paused", "refused")
IDENT = {"GIT_AUTHOR_NAME": "claude-runner", "GIT_AUTHOR_EMAIL": "claude-runner@localhost",
         "GIT_COMMITTER_NAME": "claude-runner", "GIT_COMMITTER_EMAIL": "claude-runner@localhost"}


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg):
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "runner.log"
    if path.exists() and path.stat().st_size > 5_000_000:
        path.replace(path.with_suffix(".log.1"))
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{now()} {msg}\n")
    print(msg, flush=True)


def git(repo, *args, data=None, env=None, check=True):
    """Run git in repo; returns stdout as text (or raises with stderr when check)."""
    p = subprocess.run(["git", *args], cwd=repo, input=data, capture_output=True,
                       env={**os.environ, **(env or {})})
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout.decode(errors="replace").strip()


def load_config():
    conf = dict(DEFAULTS)
    if CONFIG.exists():
        conf.update(tomllib.loads(CONFIG.read_text()))
    return conf


def preflight(conf):
    """Why a run must not start now, or None."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "ANTHROPIC_API_KEY is set; runs must use the subscription, not API billing."
    claude = shutil.which(conf["claude_bin"])
    if not claude:
        return f"{conf['claude_bin']} is not on PATH."
    out = subprocess.run([claude, "--version"], capture_output=True, text=True).stdout
    try:
        version = tuple(int(x) for x in out.split()[0].split(".")[:3])
    except (IndexError, ValueError):
        return f"cannot read the Claude Code version from {out!r}."
    if version < MIN_CLAUDE:
        return f"Claude Code {out.split()[0]} is older than {'.'.join(map(str, MIN_CLAUDE))}."
    DATA.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(DATA).free / 1024**3
    if free < conf["min_free_gb"]:
        return f"only {free:.0f} GB free; the floor is {conf['min_free_gb']} GB."
    try:
        reply = subprocess.run([claude, "-p", "Reply with the single word OK.", "--model", "claude-haiku-5-5"],
                               capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
        if "ok" not in reply.stdout.lower().split():
            return f"Claude Code did not answer (logged out?): {(reply.stdout + reply.stderr).strip()[:300]}"
    except subprocess.TimeoutExpired:
        return "Claude Code did not answer within 3 minutes."
    return None


def ensure_autopilot(conf):
    if conf["autopilot"]:
        return Path(conf["autopilot"])
    repo = DATA / "autopilot"
    if not (repo / ".git").exists():
        subprocess.run(["git", "clone", "-q", AUTOPILOT_URL, str(repo)], check=True)
    if git(repo, "rev-parse", "HEAD") != AUTOPILOT_COMMIT:
        git(repo, "fetch", "-q", "origin")
        git(repo, "-c", "advice.detachedHead=false", "checkout", "-q", AUTOPILOT_COMMIT)
    return repo / "autopilot.py"


def descendants(pid):
    children = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
            children.setdefault(int(fields[1]), []).append(int(stat.parent.name))
        except (OSError, IndexError, ValueError):
            continue
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def stop(proc):
    """Interrupt autopilot (it saves state and resets the running task), then end any worker it left."""
    workers = descendants(proc.pid)
    try:
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=60)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        proc.kill()
        proc.wait()
    for pid in workers:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


class Project:
    def __init__(self, pconf, conf):
        self.url, self.branch, self.conf = pconf["url"], pconf.get("branch", "main"), conf
        self.name = Path(self.url.rstrip("/")).name.removesuffix(".git")
        self.clone = DATA / "work" / self.name
        self.state_file = STATE / f"{self.name}.json"

    def load_state(self):
        return json.loads(self.state_file.read_text()) if self.state_file.exists() else {}

    def save_state(self, **values):
        STATE.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({**self.load_state(), **values, "updated": now()}, indent=2))

    def sync(self):
        if not (self.clone / ".git").exists():
            self.clone.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "-q", self.url, str(self.clone)], check=True)
        git(self.clone, "fetch", "-q", "origin")
        git(self.clone, "checkout", "-q", self.branch)
        git(self.clone, "merge", "-q", "--ff-only", f"origin/{self.branch}")

    def remote_text(self, path):
        """A file's text on the project's branch at origin, or None."""
        p = subprocess.run(["git", "show", f"origin/{self.branch}:{path}"], cwd=self.clone, capture_output=True)
        return p.stdout.decode(errors="replace") if p.returncode == 0 else None

    def ready(self):
        text = self.remote_text(".runner/ready")
        if not text or not text.split():
            return None, None
        return text.split()[0], git(self.clone, "log", "-1", "--format=%H", f"origin/{self.branch}", "--",
                                    ".runner/ready")

    def control(self):
        git(self.clone, "fetch", "-q", "origin", self.branch, check=False)
        cancel = self.remote_text(".runner/cancel")
        return self.remote_text(".runner/pause") is not None, cancel.split()[0] if cancel and cancel.split() else None

    def push_files(self, ref, files, message):
        """Push files as the single commit of branch ref (no history kept)."""
        entries = []
        for name, content in sorted(files.items()):
            blob = git(self.clone, "hash-object", "-w", "--stdin", data=content)
            entries.append(f"100644 blob {blob}\t{name}")
        tree = git(self.clone, "mktree", data=("\n".join(entries) + "\n").encode())
        commit = git(self.clone, "commit-tree", tree, "-m", message, env=IDENT)
        git(self.clone, "push", "-q", "-f", "origin", f"{commit}:refs/heads/{ref}")

    def push_status(self, status, report=None):
        files = {"status.json": json.dumps({**status, "updated": now()}, indent=2).encode() + b"\n"}
        if report and report.exists():
            files["REPORT.md"] = report.read_bytes()
        try:
            self.push_files("runner/status", files, f"runner status: {status['state']}")
        except RuntimeError as e:  # a status push must never break a run
            log(f"{self.name}: status push failed: {e}")

    def prune_evidence(self):
        git(self.clone, "fetch", "-q", "--prune", "origin", "+refs/heads/evidence/*:refs/runner-evidence/*")
        refs = git(self.clone, "for-each-ref", "--sort=-committerdate", "--format=%(refname:strip=2)",
                   "refs/runner-evidence").split()
        for name in refs[self.conf["evidence_keep"]:]:
            git(self.clone, "push", "-q", "origin", "--delete", f"evidence/{name}", check=False)
            log(f"{self.name}: deleted old evidence/{name}")


def review_warnings(tasks_path):
    plan = json.loads(tasks_path.read_text())
    default = plan.get("defaults", {}).get("review", False)
    off = [t["id"] for t in plan.get("tasks", []) if not t.get("review", default)]
    return [f"review is off for {', '.join(off)}; nothing checks those diffs against the spec"] if off else []


def task_summary(run_dir):
    try:
        tasks = json.loads((run_dir / "state.json").read_text())["tasks"]
    except (OSError, ValueError, KeyError):
        return {}
    return {tid: {k: t.get(k) for k in ("status", "attempts", "commit", "question", "reason") if t.get(k)}
            for tid, t in tasks.items()}


def capture_evidence(proj, plan_id, worktree, status, report):
    script = proj.remote_text(".runner/evidence.sh")  # the branch's version: a run cannot rewrite it
    files = {"status.json": json.dumps(status, indent=2).encode() + b"\n"}
    if report.exists():
        files["REPORT.md"] = report.read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        if script:
            Path(tmp, "evidence.sh").write_text(script)
            out = Path(tmp, "out")
            out.mkdir()
            p = subprocess.run(["bash", str(Path(tmp, "evidence.sh")), str(out)], cwd=worktree, capture_output=True,
                               text=True, timeout=1200)
            files["evidence-log.txt"] = (p.stdout + p.stderr)[-20000:].encode()
            for f in sorted(out.iterdir()):
                if f.is_file():
                    files[f.name] = f.read_bytes()
    if sum(len(v) for v in files.values()) > proj.conf["evidence_max_mb"] * 1024**2:
        return f"evidence over {proj.conf['evidence_max_mb']} MB; not pushed"
    proj.push_files(f"evidence/{plan_id}", files, f"evidence for {plan_id}")
    proj.prune_evidence()
    return None


def run_plan(proj, plan_id, ready_sha, autopilot, retry):
    conf = proj.conf
    tasks = proj.clone / ".autopilot" / plan_id / "tasks.json"
    run_dir, report = tasks.parent / "run", tasks.parent / "run" / "REPORT.md"
    worktree = proj.clone.parent / f"{proj.name}.autopilot-{plan_id}"
    status = {"project": proj.name, "plan": plan_id, "ready_commit": ready_sha, "state": "running",
              "started": now(), "branch": f"autopilot/{plan_id}", "warnings": []}
    if not tasks.exists():
        proj.save_state(ready_sha=ready_sha, plan=plan_id, result="error")
        proj.push_status({**status, "state": "error", "message": f"no plan at .autopilot/{plan_id}/tasks.json"})
        return
    status["warnings"] = review_warnings(tasks)
    proj.save_state(ready_sha=ready_sha, plan=plan_id, result="running", retry=False)
    proj.push_status(status)
    log(f"{proj.name}: running {plan_id}")
    run_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "CLAUDE_RUNNER_HOME": str(HOME), "CLAUDE_RUNNER_DATA": str(DATA)}
    # A new go signal retries blocked and failed tasks (chat answered them); a resume after a pause or a
    # crash only continues. --force-clean: the worktree belongs to the runner, so leftovers are discarded.
    cmd = [sys.executable, str(autopilot), "run", str(tasks), "--force-clean",
           "--max-total-usd", str(conf["max_total_usd"]), "--claude-bin", conf["claude_bin"]]
    if retry:
        cmd.insert(4, "--retry-failed")
    result = None
    with open(run_dir / "runner-output.log", "a", encoding="utf-8") as out:
        proc = subprocess.Popen(cmd, cwd=proj.clone, stdout=out, stderr=subprocess.STDOUT, env=env,
                                start_new_session=True)
        while proc.poll() is None:
            try:
                proc.wait(timeout=conf["heartbeat_minutes"] * 60)
                break
            except subprocess.TimeoutExpired:
                pass
            paused, cancel = proj.control()
            if paused or cancel == plan_id:
                result = "paused" if paused else "cancelled"
                log(f"{proj.name}: {result}; stopping {plan_id}")
                stop(proc)
                break
            proj.push_status({**status, "tasks": task_summary(run_dir)}, report)
    rc = proc.returncode
    if result is None:
        result = "finished" if rc == 0 else "error"
    status.update(state=result, exit_code=rc, finished=now(), tasks=task_summary(run_dir))
    if result == "error":
        status["message"] = (run_dir / "runner-output.log").read_text(errors="replace")[-3000:]
    if git(proj.clone, "rev-parse", "--verify", "-q", f"refs/heads/autopilot/{plan_id}", check=False):
        git(proj.clone, "push", "-q", "-f", "origin", f"autopilot/{plan_id}")
    if result == "finished" and worktree.exists():
        try:
            problem = capture_evidence(proj, plan_id, worktree, status, report)
            status["evidence"] = problem or f"evidence/{plan_id}"
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            status["evidence"] = f"capture failed: {e}"
    for other in proj.clone.parent.glob(f"{proj.name}.autopilot-*"):
        if other != worktree:
            git(proj.clone, "worktree", "remove", "--force", str(other), check=False)
    proj.save_state(result=result)
    proj.push_status(status, report)
    log(f"{proj.name}: {plan_id} {result}")


def poll_project(proj, autopilot_fn):
    proj.sync()
    plan_id, ready_sha = proj.ready()
    if not plan_id:
        return
    state = proj.load_state()
    new = ready_sha != state.get("ready_sha")
    if not new and state.get("result") not in RESUMABLE:
        return
    paused, cancel = proj.control()
    retry = new or state.get("retry", False)  # a go signal deferred by a pause or a refusal keeps its retry
    base = {"project": proj.name, "plan": plan_id, "ready_commit": ready_sha}
    if cancel == plan_id:
        if state.get("result") != "cancelled" or new:
            proj.save_state(ready_sha=ready_sha, plan=plan_id, result="cancelled")
            proj.push_status({**base, "state": "cancelled"})
        return
    if paused:
        if state.get("result") != "paused" or new:
            proj.save_state(ready_sha=ready_sha, plan=plan_id, result="paused", retry=retry)
            proj.push_status({**base, "state": "paused", "message": ".runner/pause is present"})
        return
    problem = preflight(proj.conf)
    if problem:
        log(f"{proj.name}: refused: {problem}")
        proj.save_state(ready_sha=ready_sha, plan=plan_id, result="refused", retry=retry)
        proj.push_status({**base, "state": "refused", "message": problem})
        return
    run_plan(proj, plan_id, ready_sha, autopilot_fn(), retry=retry)


def poll():
    conf = load_config()
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another poll is running")
            return 0
        cached = []

        def autopilot():
            if not cached:
                cached.append(ensure_autopilot(conf))
            return cached[0]

        failed = 0
        for pconf in conf["projects"]:
            proj = Project(pconf, conf)
            try:
                poll_project(proj, autopilot)
            except Exception as e:  # noqa: BLE001 - one broken project must not stop the others
                failed += 1
                log(f"{proj.name}: poll failed: {e}")
        return 1 if failed else 0


def show_status():
    conf = load_config()
    for pconf in conf["projects"]:
        proj = Project(pconf, conf)
        st = proj.load_state()
        print(f"{proj.name}: {st.get('result', 'idle')} {st.get('plan', '')} (updated {st.get('updated', 'never')})")
    return 0


def main(argv):
    if argv[1:] == ["poll"]:
        return poll()
    if argv[1:] == ["status"]:
        return show_status()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
