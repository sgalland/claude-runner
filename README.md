# claude-runner

A small runner that executes approved plans unattended on Sean's own machine, on his Claude subscription. Chat plans the work and commits it to a project repo; the runner picks it up, runs it with [claude-autopilot](https://github.com/Timothy1102/claude-autopilot) and Claude Code, and pushes the results back. GitHub is the only link: the machine reaches out, nothing reaches in.

The design and its limits are in the spec, [Local Agentic Runner](https://claude.ai/artifact/U7GKTVMVUGeuN4Bcr2nkDJ). The rule that matters most: **runs never modify this repository.** Only Sean changes it.

## Status

Trial. Only the containment check and the first trial exist. The watcher, control files, evidence branch and status reporting come after the trial passes.

## Layout

| Path | What it is |
| --- | --- |
| `bin/contain.py` | Containment check, run as a verify command after every task: file allowlist, diff and markdown budgets, disk floor and worktree cap |
| `tests/test_contain.py` | Its tests: `python3 -m unittest discover -s tests` |
| `trial/run-trial.sh` | Runner trial 1: installs autopilot at a reviewed commit, runs a two-task plan on a separate clone of asset-foundry, pushes the result branch |
| `trial/plan/` | The trial plan (`SPEC.md`, `tasks.json`) |

## Running the trial

From any shell, including fish:

```
git clone https://github.com/sgalland/claude-runner ~/claude-runner
bash ~/claude-runner/trial/run-trial.sh
```

Everything it creates lives under `~/.local/share/claude-runner`. Your `~/Projects` checkouts are not touched. Rerunning resumes an interrupted trial; `--reset` starts over.
