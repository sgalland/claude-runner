# Windows lane (optional, advisory by default)

On WSL the runner can also check each task on Windows, with Visual Studio, on the same machine. Agents still work only in WSL; the lane only builds and tests.

- **In a plan:** add `python3 "$CLAUDE_RUNNER_HOME/bin/lane.py" check --task T01` to a task's `verify`, after the Linux gate. Set `verify_timeout_minutes` to at least 60. `--required` makes a Windows failure fail the task; without it the result is advisory: recorded in `status.json` (`lanes`) and as a warning, never failing the task.
- **In the project:** `tools/ci/check.ps1`, the Windows gate. It runs from the repository root in a Visual Studio x64 developer environment and exits non-zero on failure. If `RUNNER_LANE_OUT` is set, it copies the runnable program there. Optional: `.runner/evidence.ps1 OUT_DIR` for Windows evidence (screenshots from the real GPU).
- **What happens:** `bin/lane.py` turns the work tree (earlier tasks plus this task's changes) into a patch against the plan's base commit and runs `windows/lane.ps1` through `powershell.exe`. That script finds Visual Studio, keeps its own clone under `%USERPROFILE%\runner-lane\src\<project>` (fetched from GitHub with your Windows git login), applies the patch, and runs `check.ps1` as it is at the base commit, so a task cannot change the gate. Nothing is written to shared folders.
- **Runnable builds:** a passing check's program is kept in `%USERPROFILE%\runner-lane\builds\<project>\`, newest three, under 10 GB (`latest` points at the newest). Logs are in `runner-lane\logs`; the run's evidence branch also has them (`lane-windows-*`).
- **Without Windows** (no `powershell.exe`), the lane reports `skipped`. Projects without `tools/ci/check.ps1` at the base commit also get `skipped`.
- **Trust:** the Windows gate builds and runs code the agents wrote, as your Windows user. That is the WSL interop exposure described in [safety.md](safety.md), used on purpose.

Manual check from the runner account, in a project's work clone:

```
python3 ~/Projects/claude-runner/bin/lane.py check --task manual --project NAME --url https://github.com/OWNER/REPO
```
