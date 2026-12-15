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

## Which projects it polls

The ones listed in `config.toml`, plus every repository the runner's GitHub token can reach that has a `.runner/` folder on its default branch. GitHub's list for a token also includes every public repository it can merely read, so the folder is what opts a repository in. To add a project: commit anything under `.runner/` (chat does this when it bootstraps a project) and give the token access to the repository, which pushing needs anyway. To drop one: remove it from the token, or list it under `exclude = ["owner/name"]` in the config. The runner reads the token from its git credential store and asks GitHub for the list on every poll; if GitHub cannot be reached it uses the last list. It never polls its own repository. `runner.py projects --discover` prints the list without polling; `discover = false` in the config turns this off.

The first time it sees a repository without a `runner/status` branch, it pushes one with state `watching`, so a chat can tell that the runner can see the repository. A repository with no `.runner/` files costs one fetch per poll and nothing else.

## How a project talks to the runner

Everything goes through the project's repo on GitHub. On its main branch, chat commits:

| File | Meaning |
| --- | --- |
| `.autopilot/<plan>/SPEC.md`, `tasks.json` | The plan, in autopilot's format |
| `.runner/ready` | The plan id to run (must equal `plan_id` in its `tasks.json`). Every new commit to this file is a new go signal; a new signal for the same plan retries its blocked and failed tasks |
| `.runner/pause` | While present, nothing starts, and a running plan stops after saving its state; removing it resumes |
| `.runner/cancel` | A plan id to drop, stopping it if it is running |
| `.runner/evidence.sh` | Optional. Called as `bash evidence.sh OUT_DIR` in the work tree after a finished run; files it writes become evidence. The main branch's copy is used, so a run cannot change it |
| `.runner/check` | A check job: each new commit to it runs it once, as `bash check OUT_DIR`, in a work tree of the branch's tip, with no agent and a 90-minute limit (`check_timeout_minutes`). Chat uses it for audits and other machine-side checks, then reads the result itself |

The runner pushes, never to main:

| Branch | Contents |
| --- | --- |
| `autopilot/<plan>` | The committed work, one commit per passing task |
| `runner/status` | `status.json` (state, tasks, heartbeat, warnings) and `REPORT.md`; a single commit, replaced on every update |
| `evidence/<plan>` | Evidence files, the report and the final status; the newest 5 per project are kept |
| `runner/check` | The last check job: `check.json` (state, exit code, timings), `output.txt` (the last 200 KB) and `out-*` (files it wrote, up to 20 MB) |

**Changed screens.** When `evidence.sh` writes PNG screenshots, the runner also runs it on the plan's base commit (in a work tree of its own under `~/.local/share/claude-runner/base/`, which keeps its build; the shots are cached per commit under `screens/`) and compares them by file name, pixel by pixel. Unchanged screens are left out of the evidence; changed ones are pushed with their before version as `before-<name>`, and `screens.json` (also `status.json` → `screens`) lists changed (with the share of pixels that differ), new, unchanged and removed screens. Other evidence files are pushed as before. For this to work, a project's screenshots need stable names and nothing run-specific on screen (commit hash, clock, random data), and the capture code belongs behind a build option that is on in debug builds (which the gate builds) and off in release builds.

**What a run can and cannot touch.** Each project has two clones under `~/.local/share/claude-runner`. The control clone talks to GitHub and is the only place the runner reads control files, the evidence script and pushes from; the work clone fetches from the control clone, and the agents work in a work tree beside it. Git hooks are disabled for every runner git call, plan ids are restricted to letters, digits, `.`, `_` and `-` and must match `tasks.json`, and if a run changes the work clone's git config or hooks, or the files or commit of this repository, nothing is published and the error names what changed. Pulling an update into this repository while a plan runs is allowed (a fast-forward to a commit GitHub's `main` already has) and shows up as a warning in the status; the running plan keeps the code it started with. The check is a tripwire, not a security boundary, because a worker runs as the same Linux user as the runner. **On WSL the isolation stops at Linux files (accepted by the owner, 2026-11-23).** By default WSL mounts the Windows drive at `/mnt/c` and lets Linux programs run Windows programs (interop), so a worker running as `claude-runner` could read Windows files and run Windows commands with the owner's rights. The separate user still keeps workers out of the owner's Linux home folder, but on WSL the boundary is about that of running Claude Code yourself. Closing it would take a dedicated WSL distro with `automount` and `interop` turned off in its own `/etc/wsl.conf`; that was considered and declined. Keep credentials such as Kaggle tokens out of Windows folders you don't want workers to read.

The remaining limit: agents run as the same Linux user as the runner, so an agent that deliberately edits files outside its work tree could still reach the control clone. The containment check and Claude Code's permission mode make that unlikely, not impossible.

Each run also gets its own temp folder (`TMPDIR`, under `~/.local/share/claude-runner/tmp`), emptied before the run and removed after it, so a project's tests cannot collide with other users' leftovers in the shared `/tmp`.

Before each run it checks: no `ANTHROPIC_API_KEY`, Claude Code 2.1.259 or newer and logged in, and 50 GB free. A plan without review turned on runs, with a warning in its status.

## Windows lane (optional, advisory by default)

On WSL the runner can also check each task on Windows, with Visual Studio, on the same machine. Agents still work only in WSL; the lane only builds and tests.

- **In a plan:** add `python3 "$CLAUDE_RUNNER_HOME/bin/lane.py" check --task T01` to a task's `verify`, after the Linux gate. Set `verify_timeout_minutes` to at least 60. `--required` makes a Windows failure fail the task; without it the result is advisory: recorded in `status.json` (`lanes`) and as a warning, never failing the task.
- **In the project:** `tools/ci/check.ps1`, the Windows gate. It runs from the repository root in a Visual Studio x64 developer environment and exits non-zero on failure. If `RUNNER_LANE_OUT` is set, it copies the runnable program there. Optional: `.runner/evidence.ps1 OUT_DIR` for Windows evidence (screenshots from the real GPU).
- **What happens:** `bin/lane.py` turns the work tree (earlier tasks plus this task's changes) into a patch against the plan's base commit and runs `windows/lane.ps1` through `powershell.exe`. That script finds Visual Studio, keeps its own clone under `%USERPROFILE%\runner-lane\src\<project>` (fetched from GitHub with your Windows git login), applies the patch, and runs `check.ps1` as it is at the base commit, so a task cannot change the gate. Nothing is written to shared folders.
- **Runnable builds:** a passing check's program is kept in `%USERPROFILE%\runner-lane\builds\<project>\`, newest three, under 10 GB (`latest` points at the newest). Logs are in `runner-lane\logs`; the run's evidence branch also has them (`lane-windows-*`).
- **Without Windows** (no `powershell.exe`), the lane reports `skipped`. Projects without `tools/ci/check.ps1` at the base commit also get `skipped`.
- **Trust:** the Windows gate builds and runs code the agents wrote, as your Windows user. That is the WSL interop exposure accepted above, used on purpose.

Manual check from the runner account, in a project's work clone:

```
python3 ~/Projects/claude-runner/bin/lane.py check --task manual --project NAME --url https://github.com/OWNER/REPO
```

## Layout

| Path | What it is |
| --- | --- |
| `bin/runner.py` | The runner: `poll` (one cycle) and `status` |
| `bin/contain.py` | Containment check, run as a verify command after every task |
| `bin/lane.py`, `windows/lane.ps1` | The Windows lane |
| `bin/screens.py` | Changed-screen comparison (a small PNG reader) |
| `patches/autopilot/*.patch` | Fixes applied, in order, to the pinned claude-autopilot copy (`AUTOPILOT_COMMIT` in `bin/runner.py`); the runner re-applies them when they or the pin change. `0001` decodes subprocess output with replacement instead of strict UTF-8 (celadon-lang issue #44: invalid UTF-8 test data crashed the review step) |
| `install.sh` | Installs the config and the systemd timer |
| `tests/` | `python3 -m unittest discover -s tests`: containment checks, and full poll cycles against a local bare repo with stand-ins for Claude and autopilot |
| `trial/` | `run-trial.sh <trial>` runs one plan by hand; `sandbox/` passed on 2026-11-10 |

Local state: `~/.local/state/claude-runner/` (one JSON file per project, `runner.log`). Clones and work trees: `~/.local/share/claude-runner/control/` and `work/`.

## Run results

`status.json`'s `state` is one of: `running`, `finished` (every task done), `needs-you` (a task is blocked or failed: answer it in the plan and send a new signal), `stopped` (tasks left pending, usually the usage budget: send a new signal to continue), `paused`, `cancelled`, `refused` (a preflight check failed; retried every poll), or `error`.

## Setting up a machine in one command (Ubuntu or WSL2)

`bootstrap/setup-wsl.sh` does the steps below for Ubuntu, including Ubuntu in WSL2 (systemd must be on). Run it as your own user:

```
bash ~/Projects/claude-runner/bootstrap/setup-wsl.sh --project https://github.com/sgalland/asset-foundry \
    --pip "clang-format==18.1.8 clang-tidy==23.1.4" --packages "<apt packages the project needs>"
```

It installs packages, creates the `claude-runner` user, installs Claude Code for it, stores a GitHub token you type in (never echoed), checks the Claude login, installs the runner and adds each `--project` to the config. Two steps are yours: the Claude login (`/login` as the runner user; the script tells you and stops, then run it again) and the token. Use `--dry-run` to see what it would do. On WSL it ends by printing the PowerShell block that keeps WSL running while you are away: a scheduled task at logon that starts `wsl.exe --exec sleep infinity` through `conhost.exe --headless`, so it has no window that could be closed by accident (a visible keep-alive window was closed by mistake more than once). `wsl -l -v` should show the distro as Running with no terminal open. It has been tested only as a dry run so far; the first real run on a clean machine is its test.

`bootstrap/audit-asset-foundry.sh` is the machine-side check that goes with bootstrapping Asset Foundry: run it as the runner user (`sudo machinectl shell claude-runner@ /bin/bash /path/to/audit-asset-foundry.sh --full`).

## Running as a separate Linux user

Agents then cannot read your own files (SSH keys, Kaggle and browser credentials), because your home folder is closed to other users. Steps, from your normal account (fish works for every line):

1. Create the user and keep its services running without a login:
   ```
   sudo useradd --create-home --shell /bin/bash claude-runner
   sudo loginctl enable-linger claude-runner
   ```
2. Open a shell as that user with a working systemd user session (`sudo -iu` lacks one):
   ```
   sudo machinectl shell claude-runner@
   ```
3. In that shell, give it Claude Code (if `claude` lives under your home folder, install it again for this user the same way you did for yourself), then log in with your subscription: run `claude` and use `/login`.
4. Create a fine-grained GitHub token limited to `claude-runner`, `runner-sandbox` and the project repos, with *Contents: Read and write*. Store it for this user only:
   ```
   git config --global credential.helper store
   printf 'protocol=https\nhost=github.com\nusername=sgalland\npassword=%s\n' 'PASTE-TOKEN' | git credential approve
   ```
5. Install the runner as this user:
   ```
   git clone https://github.com/sgalland/claude-runner ~/Projects/claude-runner
   bash ~/Projects/claude-runner/install.sh
   ```
6. Back in your own account, remove your copy of the timer so only one runner polls:
   ```
   bash ~/Projects/claude-runner/install.sh --uninstall
   ```

The new user starts with no memory of past runs, so it runs the current ready plan of each project once more; for the sandbox that doubles as the check that the setup works. GitHub branch protection needs GitHub Pro for private repos, so on the free plan nothing on GitHub's side stops a push to `main`: the runner only ever pushes `autopilot/*`, `runner/status` and `evidence/*`, and the token is limited to the repos above.
