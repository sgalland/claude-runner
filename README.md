# claude-runner

A small runner that executes approved plans unattended on Sean's own machine, on his Claude subscription. Chat plans the work and commits it to a project repo; the runner picks it up, runs it with [claude-autopilot](https://github.com/Timothy1102/claude-autopilot) and Claude Code, and pushes the results back. GitHub is the only link: the machine reaches out, nothing reaches in.

The design and its limits are in the spec, [Local Agentic Runner](https://claude.ai/artifact/U7GKTVMVUGeuN4Bcr2nkDJ). The rule that matters most: **runs never modify this repository.** Only Sean changes it.

## Install

From any shell, including fish:

```
git clone https://github.com/sgalland/claude-runner ~/Projects/claude-runner
bash ~/Projects/claude-runner/install.sh
```

This writes `~/.config/claude-runner/config.toml` (the projects to poll) and a systemd user timer that runs `bin/runner.py poll` every 5 minutes. After `git pull`, run `install.sh` again. `install.sh --uninstall` removes the timer.

## How a project talks to the runner

Everything goes through the project's repo on GitHub. On its main branch, chat commits:

| File | Meaning |
| --- | --- |
| `.autopilot/<plan>/SPEC.md`, `tasks.json` | The plan, in autopilot's format |
| `.runner/ready` | The plan id to run (must equal `plan_id` in its `tasks.json`). Every new commit to this file is a new go signal; a new signal for the same plan retries its blocked and failed tasks |
| `.runner/pause` | While present, nothing starts, and a running plan stops after saving its state; removing it resumes |
| `.runner/cancel` | A plan id to drop, stopping it if it is running |
| `.runner/evidence.sh` | Optional. Called as `bash evidence.sh OUT_DIR` in the work tree after a finished run; files it writes become evidence. The main branch's copy is used, so a run cannot change it |

The runner pushes, never to main:

| Branch | Contents |
| --- | --- |
| `autopilot/<plan>` | The committed work, one commit per passing task |
| `runner/status` | `status.json` (state, tasks, heartbeat, warnings) and `REPORT.md`; a single commit, replaced on every update |
| `evidence/<plan>` | Evidence files, the report and the final status; the newest 5 per project are kept |

**What a run can and cannot touch.** Each project has two clones under `~/.local/share/claude-runner`. The control clone talks to GitHub and is the only place the runner reads control files, the evidence script and pushes from; the work clone fetches from the control clone, and the agents work in a work tree beside it. Git hooks are disabled for every runner git call, plan ids are restricted to letters, digits, `.`, `_` and `-` and must match `tasks.json`, and if a run changes the work clone's git config or hooks, or this repository, nothing is published. The remaining limit: agents run as the same Linux user as the runner, so an agent that deliberately edits files outside its work tree could still reach the control clone. The containment check and Claude Code's permission mode make that unlikely, not impossible.

Before each run it checks: no `ANTHROPIC_API_KEY`, Claude Code 2.1.259 or newer and logged in, and 50 GB free. A plan without review turned on runs, with a warning in its status.

## Layout

| Path | What it is |
| --- | --- |
| `bin/runner.py` | The runner: `poll` (one cycle) and `status` |
| `bin/contain.py` | Containment check, run as a verify command after every task |
| `install.sh` | Installs the config and the systemd timer |
| `tests/` | `python3 -m unittest discover -s tests`: containment checks, and full poll cycles against a local bare repo with stand-ins for Claude and autopilot |
| `trial/` | `run-trial.sh <trial>` runs one plan by hand; `sandbox/` passed on 2026-11-10 |

Local state: `~/.local/state/claude-runner/` (one JSON file per project, `runner.log`). Clones and work trees: `~/.local/share/claude-runner/control/` and `work/`.

## Run results

`status.json`'s `state` is one of: `running`, `finished` (every task done), `needs-you` (a task is blocked or failed: answer it in the plan and send a new signal), `stopped` (tasks left pending, usually the usage budget: send a new signal to continue), `paused`, `cancelled`, `refused` (a preflight check failed; retried every poll), or `error`.
