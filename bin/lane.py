#!/usr/bin/env python3
"""Windows lane: check a task's changes with the project's Windows gate, through WSL interop.

As a verify command, after the Linux gate:
    python3 "$CLAUDE_RUNNER_HOME/bin/lane.py" check --task T01 [--required] [--timeout-minutes 45]
The runner calls it once more after a run, for evidence from the real Windows machine:
    lane.py evidence --out DIR

It snapshots the work tree (earlier tasks' commits, this task's uncommitted changes and untracked files) as a
patch against the plan's base commit, which is on GitHub, and passes it on standard input to windows/lane.ps1,
run by powershell.exe with -EncodedCommand. That script applies the patch to its own clone under
%USERPROFILE%\\runner-lane and runs the project's tools/ci/check.ps1 (as it is at the base commit, so a task
cannot change the gate). Nothing is written to shared folders.

The plan's verify_timeout_minutes must be at least --timeout-minutes + 15 (default 45, so 60), or autopilot stops
the lane first and the task fails even in advisory mode. The first check of a project on Windows clones it and
builds from scratch, so give a large project a longer --timeout-minutes.

Advisory by default: it exits 0 whatever happens, and the result goes to the run folder for the runner's status.
With --required, anything but "passed" fails the task. Without Windows (no powershell.exe) the result is
"skipped". Outside the runner (a manual test), pass --project and --url and the result is printed.
"""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
SCRIPT = HOME / "windows" / "lane.ps1"
MARK = "RUNNER-LANE-RESULT "
MAX_COMMAND = 32000  # Windows limits a command line to 32767 characters
EVIDENCE_MAX = 40 * 1024**2


def git(*args, env=None):
    p = subprocess.run(["git", *args], capture_output=True, env=env, timeout=600)
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout


def powershell():
    override = os.environ.get("RUNNER_LANE_POWERSHELL")
    if override:
        return None if override == "none" else override
    fixed = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    return shutil.which("powershell.exe") or (str(fixed) if fixed.exists() else None)


def base_commit():
    branch = os.environ.get("CLAUDE_RUNNER_BASE_BRANCH", "main")
    for ref in (f"origin/{branch}", branch):
        try:
            return git("merge-base", "HEAD", ref).decode().strip()
        except RuntimeError:
            continue
    raise RuntimeError(f"this work tree has no merge base with {branch}")


def snapshot(base):
    """The work tree, untracked files included, as a binary patch against base. The real index is not touched."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp, "index"))}
        git("read-tree", "HEAD", env=env)
        git("add", "-A", env=env)
        tree = git("write-tree", env=env).decode().strip()
    return git("diff", "--binary", "--full-index", base, tree, "--", ".", ":(exclude).autopilot")


def ps_value(v):
    return str(v) if isinstance(v, int) else "'" + str(v).replace("'", "''") + "'"


def run_lane(mode, task, base, patch, timeout_minutes, conf):
    exe = powershell()
    if not exe:
        return {"status": "skipped", "message": "no powershell.exe: not running on WSL, or interop is off"}
    if not Path(exe).exists() and not shutil.which(exe):
        return {"status": "skipped", "message": f"{exe} not found"}
    body = [line for line in SCRIPT.read_text().splitlines() if line.strip() and not line.strip().startswith("#")]
    header = {"Mode": mode, "Project": conf["project"], "Url": conf["url"], "Base": base, "Task": task,
              "TimeoutMinutes": timeout_minutes, "KeepBuilds": conf["keep"], "MaxBuildsGB": conf["max_gb"]}
    lines = [f"${k} = {ps_value(v)}" for k, v in header.items()]
    if os.environ.get("RUNNER_LANE_TEST"):
        lines.append(f"$LaneTest = {ps_value(os.environ['RUNNER_LANE_TEST'])}")
    encoded = base64.b64encode("\n".join(lines + body).encode("utf-16-le")).decode()
    if len(encoded) > MAX_COMMAND:
        return {"status": "error", "message": f"lane.ps1 is too long for a command line ({len(encoded)} characters)"}
    cmd = [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    cwd = "/mnt/c" if Path("/mnt/c").is_dir() else None  # a Windows program needs a Windows working folder
    try:
        p = subprocess.run(cmd, input=patch, capture_output=True, cwd=cwd, timeout=(timeout_minutes + 10) * 60)
    except subprocess.TimeoutExpired:
        return {"status": "error", "message": f"powershell.exe did not finish within {timeout_minutes + 10} minutes"}
    except OSError as e:
        return {"status": "error", "message": f"cannot start {exe}: {e}"}
    out = p.stdout.decode(errors="replace")
    for line in reversed(out.splitlines()):
        if line.startswith(MARK):
            try:
                return json.loads(base64.b64decode(line[len(MARK):].strip()))
            except ValueError as e:
                return {"status": "error", "message": f"unreadable result from lane.ps1: {e}"}
    return {"status": "error", "message": f"lane.ps1 gave no result (powershell.exe exit {p.returncode})",
            "output_tail": (out + p.stderr.decode(errors="replace"))[-3000:]}


def linux_path(path):
    """A Windows path as this side can read it (/mnt/c/...), or None."""
    if not path:
        return None
    if Path(path).exists():
        return Path(path)
    try:
        p = subprocess.run(["wslpath", "-u", path], capture_output=True, text=True, timeout=30)
    except OSError:
        return None
    found = Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None
    return found if found and found.exists() else None


def settings(args):
    url = args.url or os.environ.get("CLAUDE_RUNNER_PROJECT_URL")
    if not url:
        try:
            url = git("remote", "get-url", "origin").decode().strip()
        except RuntimeError:
            url = ""
    return {"project": args.project or os.environ.get("CLAUDE_RUNNER_PROJECT") or Path.cwd().name, "url": url,
            "keep": int(os.environ.get("CLAUDE_RUNNER_LANE_KEEP", "3")),
            "max_gb": int(os.environ.get("CLAUDE_RUNNER_LANE_MAX_GB", "10"))}


def check(args):
    try:
        base = base_commit()
        result = run_lane("check", args.task, base, snapshot(base), args.timeout_minutes, settings(args))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        result = {"status": "error", "message": str(e)}
    result.update(task=args.task, required=args.required)
    run_dir = os.environ.get("CLAUDE_RUNNER_RUN_DIR")
    if run_dir:
        lanes = Path(run_dir) / "lanes"
        lanes.mkdir(parents=True, exist_ok=True)
        (lanes / f"windows-{args.task}.json").write_text(json.dumps(result, indent=2) + "\n")
        log = linux_path(result.get("log"))
        if log:
            (lanes / f"windows-{args.task}.log").write_bytes(log.read_bytes()[-1024**2:])
    status = result["status"]
    print(f"Windows lane ({'required' if args.required else 'advisory'}): {status}"
          + (f" - {result['message']}" if result.get("message") else "")
          + (f"; runnable build: {result['build']}" if result.get("build") else ""))
    if status not in ("passed", "skipped"):
        print(result.get("log_tail") or result.get("output_tail") or "")
    if not run_dir:
        print(json.dumps({k: v for k, v in result.items() if k != "log_tail"}, indent=2))
    return 1 if args.required and status != "passed" else 0


def evidence(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        base = base_commit()
        result = run_lane("evidence", "evidence", base, snapshot(base), args.timeout_minutes, settings(args))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        result = {"status": "error", "message": str(e)}
    folder = linux_path(result.get("evidence_dir"))
    copied, total = [], 0
    if folder:
        for f in sorted(folder.iterdir()):
            if f.is_file() and total + f.stat().st_size <= EVIDENCE_MAX:
                total += f.stat().st_size
                shutil.copyfile(f, out / f"windows-{f.name}")
                copied.append(f.name)
    result["copied"] = copied
    (out / "windows-evidence.json").write_text(json.dumps(result, indent=2) + "\n")
    print(f"Windows evidence: {result['status']}, {len(copied)} files" +
          (f" - {result['message']}" if result.get("message") else ""))
    return 0


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    for name in ("check", "evidence"):
        s = sub.add_parser(name)
        s.add_argument("--project", help="name for the Windows-side folders (default: the runner's project)")
        s.add_argument("--url", help="GitHub URL (default: the runner's project, or this clone's origin)")
        s.add_argument("--timeout-minutes", type=int, default=45 if name == "check" else 20)
        if name == "check":
            s.add_argument("--task", required=True)
            s.add_argument("--required", action="store_true", help="fail the task unless Windows passes")
        else:
            s.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    return check(args) if args.mode == "check" else evidence(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
