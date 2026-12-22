# claude-runner

An unattended plan runner for one developer's own machine. You plan work with Claude in chat and commit the plan to a project repo; the runner picks it up, runs it with [claude-autopilot](https://github.com/Timothy1102/claude-autopilot) and Claude Code on your Claude subscription, checks every task against the project's own gate, and pushes the results and evidence back to the repo for you to review. GitHub is the only link: the machine reaches out, nothing reaches in.

The rule that matters most: **runs never modify this repository.** Only the owner of the machine changes it.

## What it is, and what it is not

- **Linux only.** That includes Ubuntu in WSL2 (with systemd on). The optional [Windows lane](docs/windows-lane.md) adds a Windows build check on top, from WSL.
- **A Claude subscription, not an API key.** The runner refuses to start while `ANTHROPIC_API_KEY` is set, so a run can't bill API usage by accident. It has no support for API gateways, proxies or other model providers.
- **One person, one machine.** There is no shared queue and no multi-user setup.
- **It never merges.** It pushes `autopilot/<plan>`, `runner/status`, `evidence/<plan>` and `runner/check`, never a project's main branch. You review and merge.
- **MIT licensed.** Forking it to fit another environment is fine; see [LICENSE](LICENSE) and [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

## Quick start

You need Linux or WSL2 with systemd, Python 3.11 or newer, git, and [Claude Code](https://docs.claude.com/en/docs/claude-code/overview) 2.1.259 or newer, logged in with your subscription.

```
git clone https://github.com/OWNER/claude-runner ~/Projects/claude-runner     # your copy or fork
bash ~/Projects/claude-runner/install.sh
```

`install.sh` writes `~/.config/claude-runner/config.toml` and a systemd user timer that runs `bin/runner.py poll` every 5 minutes. After a `git pull`, run it again. `install.sh --uninstall` removes the timer.

Then give the runner a GitHub token in your git credential store, with *Contents: Read and write* on the project repositories (set it explicitly, because GitHub's form defaults it to "No access"):

```
git config --global credential.helper store
printf 'protocol=https\nhost=github.com\nusername=YOUR-GITHUB-USERNAME\npassword=%s\n' 'PASTE-TOKEN' | git credential approve
```

To enable a project, commit anything under `.runner/` to its default branch (a `.runner/evidence.sh`, say) and make sure the token covers the repository. The runner then finds it by itself. For a dedicated runner user and a one-command setup of a whole machine, see [docs/setup.md](docs/setup.md). To check that it works: `python3 bin/runner.py status` and `~/.local/state/claude-runner/runner.log`.

## How a project talks to the runner

Everything goes through the project's repo on GitHub. On its main branch, you (or Claude in chat) commit:

| File | Meaning |
| --- | --- |
| `.autopilot/<plan>/SPEC.md`, `tasks.json` | The plan, in autopilot's format |
| `.runner/ready` | The plan id to run (must equal `plan_id` in its `tasks.json`). Every new commit to this file is a new go signal; a new signal for the same plan retries its blocked and failed tasks |
| `.runner/pause` | While present, nothing starts, and a running plan stops after saving its state; removing it resumes |
| `.runner/cancel` | A plan id to drop, stopping it if it is running |
| `.runner/evidence.sh` | Optional. Called as `bash evidence.sh OUT_DIR` in the work tree after a finished run; files it writes become evidence. The main branch's copy is used, so a run cannot change it |
| `.runner/check` | A check job: each new commit to it runs it once, as `bash check OUT_DIR`, in a work tree of the branch's tip, with no agent and a time limit (`check_timeout_minutes`). Use it for audits and other machine-side checks, then read the result |

The runner pushes, never to main:

| Branch | Contents |
| --- | --- |
| `autopilot/<plan>` | The committed work, one commit per passing task |
| `runner/status` | `status.json` (state, tasks, heartbeat, warnings) and `REPORT.md`; a single commit, replaced on every update |
| `evidence/<plan>` | Evidence files, the report and the final status; the newest few per project are kept |
| `runner/check` | The last check job: `check.json` (state, exit code, timings), `output.txt` (the last 200 KB) and `out-*` (files it wrote, up to 20 MB) |

### Run results

`status.json`'s `state` is one of:

| State | Meaning |
| --- | --- |
| `watching` | The runner can see the repository and has nothing to run (it pushes this the first time it sees a repository with no `runner/status`, so you can tell it is connected) |
| `running` | A plan is running; the heartbeat updates every few minutes |
| `finished` | Every task is done |
| `needs-you` | A task is blocked or failed: read its question in `REPORT.md`, answer it in the plan, send a new signal |
| `stopped` | Tasks are left pending, usually because the usage estimate passed `max_total_usd`: send a new signal to continue |
| `paused` / `cancelled` | `.runner/pause` or `.runner/cancel` was committed |
| `refused` | A preflight check failed (the message says which); retried on every poll |
| `error` | Something broke; the message says what |

## Which projects it polls

The ones listed in `config.toml`, plus every repository the runner's GitHub token can reach that has a `.runner/` folder on its default branch. GitHub's list for a token also includes every public repository it can merely read, so the folder is what opts a repository in. To drop one: remove it from the token, or list it under `exclude = ["owner/name"]`. The runner reads the token from its git credential store and asks GitHub for the list on every poll; if GitHub cannot be reached it uses the last list. It never polls its own repository. `runner.py projects --discover` prints the list without polling; `discover = false` turns discovery off. A repository with no `.runner/` files costs nothing.

## Configuration

`~/.config/claude-runner/config.toml`. Every key is optional.

| Key | Default | Meaning |
| --- | --- | --- |
| `min_free_gb` | `50` | Refuse to start a run below this much free disk |
| `max_total_usd` | `15` | The usage estimate (autopilot's, at API prices; nothing is billed on a subscription) at which a run stops starting new tasks and ends `stopped`. It applies **per go signal**, so a long plan can need several signals. Raise it for plans on larger models |
| `heartbeat_minutes` | `3` | How often a running plan pushes its status and checks for pause or cancel |
| `evidence_keep` | `5` | Evidence branches kept per project; older ones are deleted |
| `evidence_max_mb` | `50` | Evidence larger than this is not pushed |
| `check_timeout_minutes` | `90` | Time limit for a `.runner/check` job |
| `claude_bin` | `claude` | The Claude Code executable |
| `autopilot` | (managed) | Path to an `autopilot.py` to use instead of the pinned, patched copy the runner manages |
| `discover` | `true` | Poll repositories found through the token (see above) |
| `exclude` | `[]` | `"owner/name"` entries never polled |
| `[[projects]]` | none | `url` (and optionally `branch`, default `main`) of a repository to poll explicitly |

Before each run the runner checks: no `ANTHROPIC_API_KEY`, Claude Code 2.1.259 or newer and logged in, and free disk above the floor. A plan without review turned on runs, with a warning in its status.

## Changed-screen evidence

When `evidence.sh` writes PNG screenshots, the runner also runs it on the plan's base commit (in a work tree of its own that keeps its build; the shots are cached per commit) and compares them by file name, pixel by pixel. Unchanged screens are left out of the evidence; changed ones are pushed with their before version as `before-<name>`, and `screens.json` (also `status.json` → `screens`) lists changed (with the share of pixels that differ), new, unchanged and removed screens. Other evidence files are pushed as before. For this to work, a project's screenshots need stable names and nothing run-specific on screen (commit hash, clock, random data), and the capture code belongs behind a build option that is on in debug builds (which the gate builds) and off in release builds.

## Safety model

Runs happen in clones the runner owns, hooks are off for every runner git call, a containment check enforces each task's file allowlist, and the control files the runner executes come from a clone no run can touch. The limits are real, though: agents run as the same Linux user as the runner, and on WSL a worker can reach Windows files. Read [docs/safety.md](docs/safety.md) before you point it at anything you can't afford to lose.

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| Nothing happens after a signal | The signal must be a new commit to `.runner/ready` on the default branch (a re-signal needs a changed file, such as a second comment line). Check `runner.py status` and `runner.log`. The timer must be running: `systemctl --user list-timers claude-runner.timer` |
| `refused` | The message says why: `ANTHROPIC_API_KEY` is set, Claude Code is logged out or too old, or disk is low |
| `stopped`, tasks pending | The usage estimate passed `max_total_usd`. Raise it and send a new signal |
| `needs-you` | A task is blocked or failed. Its question is in `REPORT.md` on `runner/status` |
| `error`: "the run changed ..." | The tamper check fired and nothing was published; the message names what changed (the work clone's git config or hooks, or the files or commit of this repository). Pulling an update into this repository while a plan runs is allowed and only warns. Inspect the work clone, then send a new signal |
| `poll failed ... could not read Username` | The runner's git credential store has no token (or a global `credential.helper` points at something that doesn't work from the service). Store the token as in the quick start |
| WSL stops while you are away | Keep WSL running with a hidden scheduled task, see [docs/setup.md](docs/setup.md) |
| The first run is very slow | It downloads the project's dependencies; later runs reuse them |

## Layout

| Path | What it is |
| --- | --- |
| `bin/runner.py` | The runner: `poll` (one cycle), `status`, and `projects [--discover]` |
| `bin/contain.py` | Containment check, run as a verify command after every task |
| `bin/lane.py`, `windows/lane.ps1` | The optional Windows lane |
| `bin/screens.py` | Changed-screen comparison (a small PNG reader) |
| `patches/autopilot/*.patch` | Fixes applied, in order, to the pinned claude-autopilot copy (`AUTOPILOT_COMMIT` in `bin/runner.py`); the runner re-applies them when they or the pin change. `0001` decodes subprocess output with replacement instead of strict UTF-8, so invalid UTF-8 in a project's test data can't crash the review step. Autopilot stays pinned: its newer versions run verify commands in parallel by default and keep plans out of the work branch, both of which this runner's protocol relies on |
| `install.sh` | Installs the config and the systemd timer |
| `bootstrap/setup-wsl.sh` | One-command machine setup for Ubuntu or WSL2 ([docs/setup.md](docs/setup.md)) |
| `docs/` | [Setup](docs/setup.md), [safety](docs/safety.md), [Windows lane](docs/windows-lane.md) |
| `tests/` | `python3 -m unittest discover -s tests`: containment, full poll cycles against a local bare repo with stand-ins for Claude and autopilot, discovery, the tamper guard, the Windows lane, screen comparison and the autopilot patches. Some tests skip unless PowerShell 7 (`RUNNER_LANE_PWSH`) or a claude-autopilot clone (`RUNNER_AUTOPILOT_SRC`) is available |
| `trial/` | `run-trial.sh <trial>` runs one plan by hand. `sandbox/` is the author's original trial; it targets his scratch repository (edit `trial.env` and supply a repo with the code it expects before using it) |

Local state: `~/.local/state/claude-runner/` (one JSON file per project, `runner.log`). Clones and work trees: `~/.local/share/claude-runner/`.

## License

MIT. claude-autopilot, which the runner downloads and patches at run time, is MIT as well; see [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).
