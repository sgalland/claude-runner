# Safety model

What the runner does to keep an unattended run contained, and where those protections stop. Read this before you point it at anything you can't afford to lose.

## What a run can and cannot touch

Each project has two clones under `~/.local/share/claude-runner`. The control clone talks to GitHub and is the only place the runner reads control files, the evidence script and pushes from; the work clone fetches from the control clone, and the agents work in a work tree beside it. So a run cannot redirect a push or swap the evidence script.

- Git hooks are disabled for every runner git call.
- Plan ids are restricted to letters, digits, `.`, `_` and `-`, and must match `tasks.json`.
- `bin/contain.py` runs as a verify command after every task and enforces its file allowlist and size budgets.
- Each run gets its own temp folder (`TMPDIR`, under `~/.local/share/claude-runner/tmp`), emptied before the run and removed after it, so a project's tests cannot collide with other users' leftovers in the shared `/tmp`.
- The runner only pushes `autopilot/*`, `runner/status`, `runner/check` and `evidence/*`, never a project's main branch. GitHub's branch protection for private repositories needs a paid plan, so on a free plan nothing on GitHub's side stops a push to main: limit the token to the repositories the runner should work on, and nothing else.

## The tamper check

If a run changes the work clone's git config or hooks, or the files or commit of this repository, nothing is published and the status error names what changed. Pulling an update into this repository while a plan runs is allowed (a fast-forward to a commit GitHub's `main` already has) and only produces a warning; the running plan keeps the code it started with. This check is a tripwire, not a security boundary: a worker runs as the same Linux user as the runner.

## The limits

- **Same user.** Agents run as the same Linux user as the runner, so an agent that deliberately edits files outside its work tree could reach the control clone. The containment check and Claude Code's permission mode make that unlikely, not impossible. Running the runner as its own Linux user (see [setup](setup.md)) keeps agents out of your own home folder: SSH keys, browser and other tool credentials are closed to them.
- **WSL isolation stops at Linux files.** By default WSL mounts the Windows drive at `/mnt/c` and lets Linux programs run Windows programs (interop), so a worker running as the runner user can read Windows files and run Windows commands with your rights. On WSL the boundary is then about that of running Claude Code yourself. Closing it takes a dedicated WSL distro with `automount` and `interop` turned off in its own `/etc/wsl.conf`; the author considered that and accepted the exposure on his own machine. You should decide for yours, and keep credentials you don't want workers to read out of Windows folders.
- **Untrusted input.** A worker that reads untrusted text (a web page, a dependency's README) can be steered by it. Write rules for the worker into the project's `CLAUDE.md` and its plan (stay inside the repository, use fakes for external services, never look for credentials); nothing enforces them beyond the checks above.

## Cost control

`max_total_usd` stops a run from starting new tasks once autopilot's usage estimate passes it, and the runner refuses to run while `ANTHROPIC_API_KEY` is set, so a run uses your subscription and can't bill API usage. On a subscription the estimate is a brake on your usage allowance, not a bill; it is shared with your own interactive use.
