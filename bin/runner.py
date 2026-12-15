#!/usr/bin/env python3
"""claude-runner: runs plans that chat marks ready in a project repo, with claude-autopilot, unattended.

  runner.py poll     one cycle over every project (the systemd timer runs this every 5 minutes)
  runner.py status   what the runner last did for each project
  runner.py projects [--discover]   the projects it would poll: the config's, plus every repository the GitHub
                     token reaches that has a .runner/ folder (--discover previews that even if the config turns it off)

Repo protocol, on each project's branch (see README.md):
  .autopilot/<plan>/SPEC.md, tasks.json   the plan, written by chat
  .runner/ready        plan id to run; each new commit to this file is a new go signal
  .runner/pause        while present: start nothing, and stop a running plan after saving its state
  .runner/cancel       a plan id: drop that plan (stop it if running)
  .runner/evidence.sh  optional: called as `bash evidence.sh OUT_DIR` in the work tree after a run
  .runner/check        a check job: each new commit runs it once as `bash check OUT_DIR`, without an agent
The runner pushes autopilot/<plan> (work), runner/status (status.json, REPORT.md), evidence/<plan> and
runner/check (check.json, output.txt, out-*). A project it sees for the first time gets runner/status "watching".

Two clones per project. The control clone talks to GitHub and is never touched by a run; the work clone
fetches from the control clone, and autopilot's work tree lives beside it. Everything the runner reads,
executes or pushes comes from the control clone, so a run cannot redirect a push or swap the evidence script.
Standard library only; Linux. Runs never modify this repository.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

AUTOPILOT_URL = "https://github.com/Timothy1102/claude-autopilot"
AUTOPILOT_COMMIT = "76e34db2c030718818adc23dad8c65cefeab9b9c"  # reviewed 2026-11-09; patched by patches/autopilot/
MIN_CLAUDE = (2, 1, 259)
PLAN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
HOME = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME / "bin"))
import screens  # noqa: E402  (changed-screen comparison)
DATA = Path(os.environ.get("CLAUDE_RUNNER_DATA", Path.home() / ".local/share/claude-runner"))
STATE = Path(os.environ.get("CLAUDE_RUNNER_STATE", Path.home() / ".local/state/claude-runner"))
CONFIG = Path(os.environ.get("CLAUDE_RUNNER_CONFIG", Path.home() / ".config/claude-runner/config.toml"))
CREDENTIALS = Path(os.environ.get("CLAUDE_RUNNER_CREDENTIALS", Path.home() / ".git-credentials"))
GITHUB_API = os.environ.get("CLAUDE_RUNNER_GITHUB_API", "https://api.github.com")
DEFAULTS = {"min_free_gb": 50, "max_total_usd": 15, "heartbeat_minutes": 3, "evidence_keep": 5,
            "evidence_max_mb": 50, "claude_bin": "claude", "autopilot": "", "projects": [],
            "discover": True, "exclude": [], "check_timeout_minutes": 90}
RESUMABLE = ("running", "paused", "refused")
SAFE_GIT = ["-c", "core.hooksPath=/dev/null", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60"]
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "claude-runner", "GIT_AUTHOR_EMAIL": "claude-runner@localhost",
           "GIT_COMMITTER_NAME": "claude-runner", "GIT_COMMITTER_EMAIL": "claude-runner@localhost"}
LOCK = []  # the poll lock's file; autopilot inherits it so a second poll cannot start while a plan still runs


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


def git(repo, *args, data=None, check=True, timeout=900):
    """Run git with hooks off and stall detection; returns stdout as text, or raises with stderr when check."""
    p = subprocess.run(["git", *SAFE_GIT, *args], cwd=repo, input=data, capture_output=True, timeout=timeout,
                       env={**os.environ, **GIT_ENV})
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout.decode(errors="replace").strip()


def load_config():
    conf = dict(DEFAULTS)
    if CONFIG.exists():
        conf.update(tomllib.loads(CONFIG.read_text()))
    return conf


def repo_key(url):
    """owner/name, lower case, for comparing repository URLs."""
    parts = url.rstrip("/").removesuffix(".git").replace(":", "/").split("/")
    return "/".join(parts[-2:]).lower()


def github_token():
    """The runner's GitHub token, from the git credential store it pushes with."""
    try:
        lines = CREDENTIALS.read_text().split()
    except OSError:
        return None
    for line in lines:
        u = urllib.parse.urlsplit(line)
        if u.hostname == "github.com" and u.password:
            return urllib.parse.unquote(u.password)
    return None


def note(text):
    """Log a discovery problem once, not on every poll."""
    path = STATE / "discovery-note.txt"
    old = path.read_text() if path.exists() else ""
    if text != old:
        STATE.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if text:
            log(f"discovery: {text}")


def github_get(url, token):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=30)


def opted_in(full_name, token):
    """Whether a repository has a .runner/ folder on its default branch (a 404 means no)."""
    try:
        with github_get(f"{GITHUB_API}/repos/{full_name}/contents/.runner", token):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def discover():
    """Repositories the runner's token can reach that opt in with a .runner/ folder. GitHub also lists every
    public repository the token can merely read, so being listed alone is not enough. If GitHub cannot be
    asked, the last list is used."""
    cache = STATE / "discovered.json"
    token = github_token()
    if not token:
        note("no GitHub token in the git credential store; only the config's projects are polled")
        return []
    urls, url = [], f"{GITHUB_API}/user/repos?per_page=100"
    try:
        repos = []
        while url:
            with github_get(url, token) as reply:
                repos += [r for r in json.loads(reply.read()) if not r.get("archived")]
                links = re.findall(r'<([^>]+)>;\s*rel="next"', reply.headers.get("Link") or "")
                url = links[0] if links else None
        urls = [r["html_url"] for r in repos if opted_in(r["full_name"], token)]
    except (OSError, ValueError, KeyError) as e:  # urllib's errors are OSErrors
        note(f"cannot list the token's repositories ({e}); using the last list")
        try:
            return json.loads(cache.read_text())
        except (OSError, ValueError):
            return []
    note("")
    STATE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(sorted(urls)))
    return sorted(urls)


def projects(conf):
    """The config's projects, then every repository the token reaches (unless excluded), never this runner's own."""
    own = git(HOME, "remote", "get-url", "origin", check=False)
    skip = {repo_key(u) for u in conf["exclude"]} | ({repo_key(own)} if own else set())
    found = [dict(p) for p in conf["projects"]]
    seen = {repo_key(p["url"]) for p in found}
    for url in discover() if conf["discover"] else []:
        if repo_key(url) not in seen | skip:
            found.append({"url": url})
            seen.add(repo_key(url))
    return [p for p in found if repo_key(p["url"]) not in skip]


def preflight(conf):
    """Why a run must not start now, or None."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "ANTHROPIC_API_KEY is set; runs must use the subscription, not API billing."
    claude = shutil.which(conf["claude_bin"])
    if not claude:
        return f"{conf['claude_bin']} is not on PATH."
    out = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=60).stdout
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
    """autopilot at the pinned commit with this repository's patches/autopilot/*.patch applied in order.
    A stamp records commit and patches; when either changes, the copy is reset and patched again."""
    if conf["autopilot"]:
        return Path(conf["autopilot"])
    repo = DATA / "autopilot"
    patches = sorted((HOME / "patches" / "autopilot").glob("*.patch"))
    stamp = hashlib.sha256(AUTOPILOT_COMMIT.encode() + b"".join(p.read_bytes() for p in patches)).hexdigest()
    stamp_file = DATA / "autopilot.stamp"
    if not (repo / ".git").exists():
        git(DATA, "clone", "-q", AUTOPILOT_URL, str(repo))
    current = stamp_file.read_text().strip() if stamp_file.exists() else ""
    if current != stamp or git(repo, "rev-parse", "HEAD") != AUTOPILOT_COMMIT:
        stamp_file.unlink(missing_ok=True)
        if git(repo, "cat-file", "-t", AUTOPILOT_COMMIT, check=False) != "commit":
            git(repo, "fetch", "-q", "origin")
        git(repo, "-c", "advice.detachedHead=false", "checkout", "-q", "--force", AUTOPILOT_COMMIT)
        git(repo, "clean", "-fdq")
        for patch in patches:
            git(repo, "apply", str(patch))
        stamp_file.write_text(stamp + "\n")
    return repo / "autopilot.py"


def process_tree(pid):
    """[(pid, start time)] of every descendant; the start time tells a reused pid from the original."""
    info = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
            info[int(stat.parent.name)] = (int(fields[1]), fields[19])
        except (OSError, IndexError, ValueError):
            continue
    found, todo = [], [pid]
    while todo:
        parent = todo.pop()
        for child, (ppid, start) in info.items():
            if ppid == parent:
                found.append((child, start))
                todo.append(child)
    return found


def signal_same(procs, sig):
    """Signal the group of each original process still alive; returns how many were."""
    alive = 0
    for pid, start in procs:
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19] != start:
                continue
            os.killpg(os.getpgid(pid), sig)
            alive += 1
        except (OSError, IndexError):
            continue
    return alive


def stop(proc):
    """Interrupt autopilot (it saves state and resets the running task), then end anything it left behind."""
    procs = process_tree(proc.pid)
    try:
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    except ProcessLookupError:
        proc.wait()
    if signal_same(procs, signal.SIGTERM):
        time.sleep(10)
        signal_same(procs, signal.SIGKILL)


class Project:
    def __init__(self, pconf, conf):
        self.url, self.branch, self.conf = pconf["url"], pconf.get("branch", "main"), conf
        parts = self.url.rstrip("/").removesuffix(".git").replace(":", "/").split("/")
        self.name = "-".join(p for p in parts[-2:] if p)
        self.control_dir = DATA / "control" / self.name
        self.work = DATA / "work" / self.name
        self.state_file = STATE / f"{self.name}.json"

    def worktree(self, plan_id):
        return self.work.parent / f"{self.name}.autopilot-{plan_id}"

    def load_state(self):
        return json.loads(self.state_file.read_text()) if self.state_file.exists() else {}

    def save_state(self, **values):
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self.load_state(), **values, "updated": now()}, indent=2))
        tmp.replace(self.state_file)

    def fetch(self):
        git(self.control_dir, "fetch", "-q", "--prune", "origin")

    def sync(self):
        """Bring both clones to the branch's tip; the work clone only ever fetches from the control clone."""
        if not (self.control_dir / ".git").exists():
            self.control_dir.parent.mkdir(parents=True, exist_ok=True)
            git(self.control_dir.parent, "clone", "-q", "--no-checkout", self.url, str(self.control_dir))
        self.fetch()
        if not (self.work / ".git").exists():
            self.work.parent.mkdir(parents=True, exist_ok=True)
            git(self.work.parent, "clone", "-q", "--no-checkout", str(self.control_dir), str(self.work))
        git(self.work, "remote", "set-url", "origin", str(self.control_dir))
        ref = f"refs/remotes/origin/{self.branch}"
        git(self.work, "fetch", "-q", "origin", f"+{ref}:{ref}")
        git(self.work, "checkout", "-q", "-B", self.branch, f"origin/{self.branch}")
        git(self.work, "reset", "-q", "--hard", f"origin/{self.branch}")

    def remote_text(self, path):
        """A file's text on the project's branch as the control clone last fetched it, or None."""
        p = subprocess.run(["git", "show", f"origin/{self.branch}:{path}"], cwd=self.control_dir,
                           capture_output=True, timeout=60)
        return p.stdout.decode(errors="replace") if p.returncode == 0 else None

    def ready(self):
        text = self.remote_text(".runner/ready")
        if not text or not text.split():
            return None, None
        return text.split()[0], git(self.control_dir, "log", "-1", "--format=%H", f"origin/{self.branch}", "--",
                                    ".runner/ready")

    def check_request(self):
        """The check job's script and the last commit that touched it, or (None, None)."""
        text = self.remote_text(".runner/check")
        if text is None:
            return None, None
        return text, git(self.control_dir, "log", "-1", "--format=%H", f"origin/{self.branch}", "--", ".runner/check")

    def announce(self):
        """The first time this project is seen, tell its repo that the runner is watching it (unless it already
        has a status from earlier runs)."""
        if self.load_state().get("announced"):
            return
        if not git(self.control_dir, "rev-parse", "--verify", "-q", "refs/remotes/origin/runner/status", check=False):
            self.push_status({"project": self.name, "state": "watching",
                              "message": "claude-runner polls this repository; nothing has been signalled yet"})
        self.save_state(announced=True)

    def control(self):
        try:
            self.fetch()
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            log(f"{self.name}: fetch failed, using the last known flags: {e}")
        cancel = self.remote_text(".runner/cancel")
        return self.remote_text(".runner/pause") is not None, cancel.split()[0] if cancel and cancel.split() else None

    def push(self, src, dest, *extra):
        git(self.control_dir, "push", "-q", *extra, "origin", f"{src}:refs/heads/{dest}")

    def push_files(self, dest, files, message):
        """Push files as the single commit of branch dest (no history kept)."""
        entries = []
        for name, content in sorted(files.items()):
            blob = git(self.control_dir, "hash-object", "-w", "--stdin", data=content)
            entries.append(f"100644 blob {blob}\t{name}")
        tree = git(self.control_dir, "mktree", data=("\n".join(entries) + "\n").encode())
        self.push(git(self.control_dir, "commit-tree", tree, "-m", message), dest, "-f")

    def push_status(self, status, report=None):
        files = {"status.json": json.dumps({**status, "updated": now()}, indent=2).encode() + b"\n"}
        if report and report.exists():
            files["REPORT.md"] = report.read_bytes()
        try:
            self.push_files("runner/status", files, f"runner status: {status['state']}")
        except (RuntimeError, subprocess.TimeoutExpired) as e:  # a status push must never break a run
            log(f"{self.name}: status push failed: {e}")

    def publish_work(self, plan_id):
        """Copy the work branch into the control clone, then push it from there."""
        if not git(self.work, "rev-parse", "--verify", "-q", f"refs/heads/autopilot/{plan_id}", check=False):
            return False
        git(self.control_dir, "fetch", "-q", str(self.work),
            f"+refs/heads/autopilot/{plan_id}:refs/runner/work/{plan_id}")
        self.push(f"refs/runner/work/{plan_id}", f"autopilot/{plan_id}", "-f")
        return True

    def prune_evidence(self):
        git(self.control_dir, "fetch", "-q", "--prune", "origin", "+refs/heads/evidence/*:refs/runner-evidence/*")
        refs = git(self.control_dir, "for-each-ref", "--sort=-committerdate", "--format=%(refname:strip=2)",
                   "refs/runner-evidence").split()
        for name in refs[self.conf["evidence_keep"]:]:
            git(self.control_dir, "push", "-q", "origin", "--delete", f"refs/heads/evidence/{name}", check=False)
            log(f"{self.name}: deleted old evidence/{name}")


RUNNER_COMMIT = "the runner repository's commit"


def fingerprint(proj):
    """What a run must not change: the work clone's git config and hooks, and the runner's own repository."""
    def digest(*chunks):
        return hashlib.sha256(b"\0".join(chunks)).hexdigest()[:12]

    git_dir = proj.work / ".git"
    config = git_dir / "config"
    hooks = [p.name.encode() + (p.read_bytes() if p.is_file() else b"") for p in sorted((git_dir / "hooks").glob("*"))]
    return {"the work clone's git config": digest(config.read_bytes() if config.is_file() else b""),
            "the work clone's git hooks": digest(*hooks),
            "the files of the runner's repository": digest(git(HOME, "status", "--porcelain", check=False).encode()),
            RUNNER_COMMIT: git(HOME, "rev-parse", "HEAD", check=False)}


def runner_updated(old, new):
    """True when the runner's repository moved forward to a commit that GitHub's main already has: an update
    someone pulled while the plan ran. A local commit, a rewind or a switch to another history is not one."""
    def ancestor(a, b):
        p = subprocess.run(["git", *SAFE_GIT, "merge-base", "--is-ancestor", a, b], cwd=HOME, capture_output=True,
                           env={**os.environ, **GIT_ENV})
        return p.returncode == 0

    return bool(old and new) and ancestor(old, new) and ancestor(new, "origin/main")


def tamper_report(before, after):
    """(changes, notes): what differs between two fingerprints, and what changed but is allowed.

    This is a tripwire, not a security boundary: a worker runs as the same Linux user as the runner."""
    changes, notes = [], []
    for name, old in before.items():
        new = after.get(name)
        if new == old:
            continue
        if name == RUNNER_COMMIT and runner_updated(old, new):
            notes.append(f"the runner was updated during this run ({old[:7]} to {new[:7]}); the run kept using "
                         "the code it started with")
        else:
            changes.append(f"{name} ({old[:12] or 'none'} -> {(new or 'none')[:12]})")
    return changes, notes


def review_warnings(plan):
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


def lane_summary(run_dir):
    """Windows lane results per task (bin/lane.py writes them), newest result per task."""
    lanes = {}
    for f in sorted((run_dir / "lanes").glob("windows-*.json")):
        try:
            r = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        lanes[r.get("task", f.stem[8:])] = {k: r[k] for k in ("status", "required", "seconds", "message", "build")
                                            if r.get(k) not in (None, "")}
    return lanes


def lane_warnings(lanes):
    return [f"Windows lane{'' if r.get('required') else ' (advisory)'}: {task} {r['status']}"
            + (f" - {r['message']}" if r.get("message") else "")
            for task, r in sorted(lanes.items()) if r.get("status") not in ("passed", "skipped")]


def outcome(tasks):
    """finished: all done. needs-you: something blocked or failed. stopped: tasks left pending (budget or limit)."""
    states = {t.get("status") for t in tasks.values()}
    if states & {"blocked", "failed", "skipped"}:
        return "needs-you"
    return "finished" if states and states <= {"done"} else "stopped"


def run_script(script, cwd, out, env, minutes, keep=20000):
    """Runs `bash script OUT` in cwd with a time limit, ending anything it leaves running.
    Returns (the last `keep` bytes of its output, exit code or None when it was stopped)."""
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(["bash", str(script), str(out)], cwd=cwd, stdout=output, stderr=subprocess.STDOUT,
                                start_new_session=True, env=env)
        stopped = b""
        try:
            proc.wait(timeout=minutes * 60)
        except subprocess.TimeoutExpired:
            stopped = f"\n{Path(script).name} ran over {minutes:g} minutes and was stopped\n".encode()
        finally:
            try:  # also ends anything it left running in the background
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        output.seek(0)
        return output.read()[-keep:] + stopped, None if stopped else proc.returncode


def run_evidence_script(script, cwd, out, env):
    """evidence.sh with a 20-minute limit. Returns (output, whether it finished)."""
    output, code = run_script(script, cwd, out, env, 20)
    return output, code is not None


def run_check(proj, script, sha):
    """A check job: .runner/check from the branch's tip, run as `bash check OUT_DIR` in a work tree of that tip,
    with no agent. Its output, exit code and the files it writes to OUT_DIR go to the runner/check branch.
    Chat uses it to run audits and other commands on this machine and read the results itself."""
    proj.save_state(check_sha=sha)  # recorded first: a check that crashes the runner does not run again
    head = git(proj.work, "rev-parse", f"origin/{proj.branch}")
    info = {"project": proj.name, "check_commit": sha, "commit": head, "state": "running", "started": now()}
    try:
        proj.push_files("runner/check", {"check.json": json.dumps(info, indent=2).encode() + b"\n"},
                        "check job: running")
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        log(f"{proj.name}: check status push failed: {e}")
    try:
        files, output, code, seconds = check_job(proj, script, head)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        files, output, code, seconds = {}, f"the check job could not run: {e}\n".encode(), None, 0
        info["error"] = str(e)
    state = "error" if "error" in info else "finished" if code is not None else "stopped"
    info.update(state=state, exit_code=code, finished=now(), seconds=seconds)
    files["check.json"] = json.dumps(info, indent=2).encode() + b"\n"
    files["output.txt"] = output
    proj.push_files("runner/check", files, f"check job: exit {code}")
    log(f"{proj.name}: check job {sha[:7]} exit {code}")


def check_job(proj, script, head):
    tree = DATA / "check" / proj.name
    if (tree / ".git").exists():
        git(tree, "checkout", "-q", "--force", "--detach", head)
        git(tree, "clean", "-fdq")  # ignored build folders stay between checks
    else:
        tree.parent.mkdir(parents=True, exist_ok=True)
        git(proj.work, "worktree", "add", "-q", "--force", "--detach", str(tree), head)
    run_tmp = DATA / "tmp" / f"{proj.name}-check"
    shutil.rmtree(run_tmp, ignore_errors=True)
    run_tmp.mkdir(parents=True)
    env = {**os.environ, "CLAUDE_RUNNER_HOME": str(HOME), "CLAUDE_RUNNER_DATA": str(DATA), "TMPDIR": str(run_tmp),
           "CLAUDE_RUNNER_PROJECT": proj.name, "CLAUDE_RUNNER_PROJECT_URL": proj.url,
           "CLAUDE_RUNNER_BASE_BRANCH": proj.branch}
    started = time.monotonic()
    files = {}
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "check").write_text(script)
        out = Path(tmp, "out")
        out.mkdir()
        output, code = run_script(Path(tmp, "check"), tree, out, env, proj.conf["check_timeout_minutes"],
                                  keep=200_000)
        limit = 20 * 1024**2
        for f in sorted(out.iterdir()):
            if f.is_file() and sum(len(v) for v in files.values()) + f.stat().st_size <= limit:
                files[f"out-{f.name}"] = f.read_bytes()
    shutil.rmtree(run_tmp, ignore_errors=True)
    return files, output, code, int(time.monotonic() - started)


def base_screens(proj, worktree, script, env):
    """The evidence of the plan's base commit, cached per commit under DATA/screens: the "before" for
    changed-screen evidence. Taken in a work tree of its own (DATA/base), which keeps its build between runs."""
    sha = git(worktree, "merge-base", "HEAD", f"origin/{proj.branch}")
    root = DATA / "screens" / proj.name
    cache = root / sha
    if (cache / ".done").exists():
        return cache, b"(before screens from the cache)\n"
    base = DATA / "base" / proj.name
    if (base / ".git").exists():
        git(base, "checkout", "-q", "--force", "--detach", sha)
        git(base, "clean", "-fdq")  # ignored build folders stay, so builds are incremental
    else:
        base.parent.mkdir(parents=True, exist_ok=True)
        git(proj.work, "worktree", "add", "-q", "--force", "--detach", str(base), sha)
    shutil.rmtree(cache, ignore_errors=True)
    cache.mkdir(parents=True)
    log, finished = run_evidence_script(script, base, cache, env)
    if finished:
        (cache / ".done").write_text(sha + "\n")
    for old in sorted(root.iterdir(), key=lambda d: d.stat().st_mtime, reverse=True)[3:]:
        shutil.rmtree(old, ignore_errors=True)
    return (cache if finished else None), log


def capture_evidence(proj, plan_id, worktree, status, report, env=None, run_dir=None):
    script = proj.remote_text(".runner/evidence.sh")  # from the control clone: a run cannot rewrite it
    files = {}
    if report.exists():
        files["REPORT.md"] = report.read_bytes()
    lane_files = sorted((run_dir / "lanes").glob("windows-*")) if run_dir else []
    for f in lane_files:  # the Windows lane's results and logs
        files[f"lane-{f.name}"] = f.read_bytes()[-1024**2:]
    limit = proj.conf["evidence_max_mb"] * 1024**2
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp, "out")
        out.mkdir()
        if lane_files:  # the plan used the Windows lane: evidence from the Windows side too
            try:
                p = subprocess.run([sys.executable, str(HOME / "bin" / "lane.py"), "evidence", "--out", str(out)],
                                   cwd=worktree, env=env, capture_output=True, timeout=45 * 60)
                files["lane-evidence-log.txt"] = (p.stdout + p.stderr)[-20000:]
            except subprocess.TimeoutExpired:
                files["lane-evidence-log.txt"] = b"lane.py evidence ran over 45 minutes and was stopped\n"
        if script:
            script_file = Path(tmp, "evidence.sh")
            script_file.write_text(script)
            files["evidence-log.txt"], _ = run_evidence_script(script_file, worktree, out, env)
            if any(f.suffix.lower() == ".png" for f in out.iterdir()):
                try:  # keep only the screens this run changed, with their "before" versions
                    before, log = base_screens(proj, worktree, script_file, env)
                    files["evidence-base-log.txt"] = log
                    status["screens"] = screens.compare(before, out) if before else {
                        "error": "evidence.sh did not finish on the base commit; all screens kept"}
                except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                    status["screens"] = {"error": f"no before screens ({e}); all screens kept"}
                files["screens.json"] = json.dumps(status["screens"], indent=2).encode() + b"\n"
        files["status.json"] = json.dumps(status, indent=2).encode() + b"\n"
        for f in sorted(out.iterdir()):
            if not f.is_file():
                continue
            if sum(len(v) for v in files.values()) + f.stat().st_size > limit:
                return f"evidence over {proj.conf['evidence_max_mb']} MB; not pushed"
            files[f"evidence-{f.name}" if f.name in files else f.name] = f.read_bytes()
    proj.push_files(f"evidence/{plan_id}", files, f"evidence for {plan_id}")
    proj.prune_evidence()
    return None


def run_plan(proj, plan_id, ready_sha, autopilot, retry):
    conf = proj.conf
    tasks = proj.work / ".autopilot" / plan_id / "tasks.json"
    run_dir, report = tasks.parent / "run", tasks.parent / "run" / "REPORT.md"
    worktree = proj.worktree(plan_id)
    status = {"project": proj.name, "plan": plan_id, "ready_commit": ready_sha, "state": "running",
              "started": now(), "branch": f"autopilot/{plan_id}", "warnings": []}
    try:
        plan = json.loads(tasks.read_text())
        if plan.get("plan_id") != plan_id:
            raise ValueError(f"tasks.json says plan_id {plan.get('plan_id')!r}, .runner/ready says {plan_id!r}")
    except (OSError, ValueError) as e:
        proj.save_state(ready_sha=ready_sha, plan=plan_id, result="error")
        proj.push_status({**status, "state": "error", "message": f"cannot use .autopilot/{plan_id}/tasks.json: {e}"})
        return
    status["warnings"] = review_warnings(plan)
    proj.save_state(ready_sha=ready_sha, plan=plan_id, result="running", retry=False)
    proj.push_status(status)
    log(f"{proj.name}: running {plan_id}")
    before = fingerprint(proj)
    run_dir.mkdir(parents=True, exist_ok=True)
    # Each run gets its own temp folder: /tmp is shared between Linux users, and a project's tests that keep
    # fixed folders there (such as /tmp/af_tests) collide with another user's leftovers. It is emptied before the
    # run and removed after it, so it cannot grow without bound.
    run_tmp = DATA / "tmp" / f"{proj.name}-{plan_id}"
    shutil.rmtree(run_tmp, ignore_errors=True)
    run_tmp.mkdir(parents=True)
    env = {**os.environ, "CLAUDE_RUNNER_HOME": str(HOME), "CLAUDE_RUNNER_DATA": str(DATA), "TMPDIR": str(run_tmp),
           # for bin/lane.py (the Windows lane), which runs as a verify command
           "CLAUDE_RUNNER_PROJECT": proj.name, "CLAUDE_RUNNER_PROJECT_URL": proj.url,
           "CLAUDE_RUNNER_BASE_BRANCH": proj.branch, "CLAUDE_RUNNER_PLAN": plan_id,
           "CLAUDE_RUNNER_RUN_DIR": str(run_dir)}
    # A new go signal retries blocked and failed tasks (chat answered them); a resume after a pause or a
    # crash only continues. --force-clean: the work tree belongs to the runner, so leftovers are discarded.
    cmd = [sys.executable, str(autopilot), "run", str(tasks), "--force-clean",
           "--max-total-usd", str(conf["max_total_usd"]), "--claude-bin", conf["claude_bin"]]
    if retry:
        cmd.insert(4, "--retry-failed")
    stopped_by = None
    with open(run_dir / "runner-output.log", "a", encoding="utf-8") as out:
        proc = subprocess.Popen(cmd, cwd=proj.work, stdout=out, stderr=subprocess.STDOUT, env=env,
                                start_new_session=True, pass_fds=[LOCK[0].fileno()] if LOCK else [])
        while True:
            try:
                proc.wait(timeout=conf["heartbeat_minutes"] * 60)
                break
            except subprocess.TimeoutExpired:
                pass
            paused, cancel = proj.control()
            if paused or cancel == plan_id:
                stopped_by = "paused" if paused else "cancelled"
                log(f"{proj.name}: {stopped_by}; stopping {plan_id}")
                stop(proc)
                break
            proj.push_status({**status, "tasks": task_summary(run_dir), "lanes": lane_summary(run_dir)}, report)
    tasks_now = task_summary(run_dir)
    result = stopped_by or (outcome(tasks_now) if proc.returncode == 0 else "error")
    changes, notes = tamper_report(before, fingerprint(proj))
    status["warnings"] += notes
    tampered = bool(changes)
    if tampered:
        result = "error"
        status["message"] = (f"the run changed {'; '.join(changes)}. Nothing was published. Inspect the work "
                             "clone and the runner's repository before running again.")
    elif result == "error":
        status["message"] = (run_dir / "runner-output.log").read_text(errors="replace")[-3000:]
    status.update(state=result, exit_code=proc.returncode, finished=now(), tasks=tasks_now)
    lanes = lane_summary(run_dir)
    if lanes:
        status["lanes"] = lanes
        status["warnings"] += lane_warnings(lanes)
    if not tampered and not proj.publish_work(plan_id):
        status["warnings"].append(f"no branch autopilot/{plan_id} was created")
    proj.save_state(result=result)  # before evidence: a failure there must not leave the plan "running"
    if result in ("finished", "needs-you") and worktree.exists():
        try:
            problem = capture_evidence(proj, plan_id, worktree, status, report, env, run_dir)
            status["evidence"] = problem or f"evidence/{plan_id}"
        except Exception as e:  # noqa: BLE001 - evidence is best effort
            status["evidence"] = f"capture failed: {e}"
    shutil.rmtree(run_tmp, ignore_errors=True)
    for other in proj.work.parent.glob(f"{proj.name}.autopilot-*"):
        if other != worktree:
            git(proj.work, "worktree", "remove", "--force", str(other), check=False)
    proj.push_status(status, report)
    log(f"{proj.name}: {plan_id} {result}")


def poll_project(proj, autopilot_fn):
    proj.sync()
    proj.announce()
    script, check_sha = proj.check_request()
    if check_sha and check_sha != proj.load_state().get("check_sha"):
        paused, _ = proj.control()
        free = shutil.disk_usage(DATA).free / 1024**3
        if paused:
            pass  # waits until the pause is removed
        elif free < proj.conf["min_free_gb"]:
            log(f"{proj.name}: check job waits: only {free:.0f} GB free")
        else:
            run_check(proj, script, check_sha)
    plan_id, ready_sha = proj.ready()
    if not plan_id:
        return
    state = proj.load_state()
    new = ready_sha != state.get("ready_sha")
    if not new and state.get("result") not in RESUMABLE:
        return
    base = {"project": proj.name, "plan": plan_id, "ready_commit": ready_sha}
    if not PLAN_ID.fullmatch(plan_id):
        proj.save_state(ready_sha=ready_sha, plan=plan_id, result="error")
        proj.push_status({**base, "state": "error", "message": "plan ids may use only letters, digits, . _ and -"})
        return
    paused, cancel = proj.control()
    retry = new or state.get("retry", False)  # a go signal deferred by a pause or a refusal keeps its retry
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
    run_plan(proj, plan_id, ready_sha, autopilot_fn(), retry)


def poll():
    conf = load_config()
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another poll or plan is running")
            return 0
        LOCK[:] = [lock]
        cached = []

        def autopilot():
            if not cached:
                cached.append(ensure_autopilot(conf))
            return cached[0]

        failed = 0
        try:
            plist = projects(conf)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            log(f"discovery failed, polling the config's projects only: {e}")
            plist = conf["projects"]
        for pconf in plist:
            proj = Project(pconf, conf)
            try:
                poll_project(proj, autopilot)
            except Exception as e:  # noqa: BLE001 - one broken project must not stop the others
                failed += 1
                log(f"{proj.name}: poll failed: {e}")
        LOCK.clear()
        return 1 if failed else 0


def show_status():
    conf = load_config()
    for pconf in projects(conf):
        proj = Project(pconf, conf)
        st = proj.load_state()
        print(f"{proj.name}: {st.get('result', 'idle')} {st.get('plan', '')} (updated {st.get('updated', 'never')})")
    return 0


def main(argv):
    if argv[1:] == ["poll"]:
        return poll()
    if argv[1:] == ["status"]:
        return show_status()
    if argv[1:2] == ["projects"] and set(argv[2:]) <= {"--discover"}:  # what would be polled, without polling
        conf = load_config()
        if "--discover" in argv:  # preview discovery even while the config turns it off
            conf["discover"] = True
        for pconf in projects(conf):
            print(pconf["url"])
        note_file = STATE / "discovery-note.txt"
        if note_file.exists() and note_file.read_text():
            print(f"(note: {note_file.read_text()})")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
