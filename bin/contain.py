#!/usr/bin/env python3
"""Containment check for one unattended task (runner spec: Containment).

Run from the task's worktree as a verify command. It inspects every change since the last commit
(modified, added, deleted, renamed and untracked files) and fails if the task went outside its scope:

  - a changed path that matches no --allow pattern
  - more changed files, new files or added lines than the budgets allow
  - more added markdown lines than --max-md-lines (documents are off by default)
  - free disk below --min-free-gb, or the worktree larger than --max-worktree-gb

The autopilot plan logs (.autopilot/<plan>/PROGRESS.md and DECISIONS.md) are always allowed.
Patterns use fnmatch rules, where * also matches across directories: 'src/app/*' covers subfolders.

Exit 0 = contained, 1 = violation (the report says what to revert), 2 = usage or git error.
Standard library only.
"""

import argparse
import fnmatch
import os
import shutil
import subprocess
import sys

PLAN_LOGS = (".autopilot/*/PROGRESS.md", ".autopilot/*/DECISIONS.md")
GIB = 1024**3


def git(*args):
    p = subprocess.run(["git", *args], capture_output=True, text=True)
    if p.returncode != 0:
        print(f"contain: git {' '.join(args)} failed: {p.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    return p.stdout


def changed_paths():
    """{path: status} for everything that differs from HEAD, including untracked files."""
    out = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries = out.split("\0")
    changes = {}
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if status[0] in "RC":  # rename/copy: the next entry is the old path, which also changed
            old = entries[i]
            i += 1
            changes[old] = "D"
            changes[path] = "A"
        elif status == "??" or "A" in status:
            changes[path] = "A"
        elif "D" in status:
            changes[path] = "D"
        else:
            changes[path] = "M"
    return changes


def added_lines(changes):
    """{path: lines added} for tracked changes (diff against HEAD) and new untracked files."""
    added = {}
    for line in git("diff", "HEAD", "--numstat", "-z", "--no-renames").split("\0"):
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] != "-":  # '-' = binary
            added[parts[2]] = int(parts[0])
    for path, status in changes.items():
        if status == "A" and path not in added and os.path.isfile(path):
            try:
                with open(path, "rb") as f:
                    data = f.read()
                if b"\0" not in data:
                    added[path] = data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
            except OSError:
                pass
    return added


def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fail a task that changed things outside its scope.")
    ap.add_argument("--allow", action="append", default=[], metavar="PATTERN",
                    help="path pattern the task may change (repeatable)")
    ap.add_argument("--max-files", type=int, default=10, help="most files changed (default 10)")
    ap.add_argument("--max-new-files", type=int, default=3, help="most new files (default 3)")
    ap.add_argument("--max-added-lines", type=int, default=400, help="most lines added in total (default 400)")
    ap.add_argument("--max-md-lines", type=int, default=0, help="most markdown lines added (default 0)")
    ap.add_argument("--min-free-gb", type=float, default=50.0, help="free-space floor (default 50)")
    ap.add_argument("--max-worktree-gb", type=float, default=20.0, help="worktree size cap (default 20)")
    args = ap.parse_args(argv)
    if not args.allow:
        ap.error("at least one --allow pattern is required")

    root = git("rev-parse", "--show-toplevel").strip()
    os.chdir(root)

    changes = {p: s for p, s in changed_paths().items() if not matches(p, PLAN_LOGS)}
    added = {p: n for p, n in added_lines(changes).items() if p in changes}
    problems = []

    outside = sorted(p for p in changes if not matches(p, args.allow))
    for p in outside:
        problems.append(f"outside the allowed paths: {p} ({changes[p]})")

    new_files = sorted(p for p, s in changes.items() if s == "A")
    total_added = sum(added.values())
    md_added = sum(n for p, n in added.items() if p.lower().endswith(".md"))
    if len(changes) > args.max_files:
        problems.append(f"{len(changes)} files changed; the budget is {args.max_files}")
    if len(new_files) > args.max_new_files:
        problems.append(f"{len(new_files)} new files; the budget is {args.max_new_files}")
    if total_added > args.max_added_lines:
        problems.append(f"{total_added} lines added; the budget is {args.max_added_lines}")
    if md_added > args.max_md_lines:
        problems.append(f"{md_added} markdown lines added; the budget is {args.max_md_lines}")

    free_gb = shutil.disk_usage(root).free / GIB
    tree_gb = dir_size(root) / GIB
    if free_gb < args.min_free_gb:
        problems.append(f"only {free_gb:.1f} GB free; the floor is {args.min_free_gb:g} GB")
    if tree_gb > args.max_worktree_gb:
        problems.append(f"worktree is {tree_gb:.1f} GB; the cap is {args.max_worktree_gb:g} GB")

    print("containment check")
    print(f"  allowed: {', '.join(args.allow)}")
    print(f"  changed: {len(changes)} files ({len(new_files)} new), {total_added} lines added "
          f"({md_added} markdown)")
    print(f"  disk: {free_gb:.1f} GB free, worktree {tree_gb:.2f} GB")
    for p in sorted(changes):
        print(f"    {changes[p]} {p} (+{added.get(p, 0)})")
    if problems:
        print("CONTAINMENT FAILED:")
        for p in problems:
            print(f"  - {p}")
        print("Revert the changes outside the task's scope, or report the task as blocked if it "
              "cannot be done within these limits. Do not change this check.")
        return 1
    print("CONTAINED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
