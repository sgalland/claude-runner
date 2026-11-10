#!/usr/bin/env bash
# Runner trials (spec: "Trial plan"). Run one while you are at the machine:
#   bash ~/Projects/claude-runner/trial/run-trial.sh sandbox            start, or resume an interrupted trial
#   bash ~/Projects/claude-runner/trial/run-trial.sh sandbox --reset    throw the previous trial away and start over
# Each trial is a folder next to this script holding trial.env (PROJECT_URL, PLAN_ID), SPEC.md and tasks.json.
#
# Everything it creates lives under ~/.local/share/claude-runner (autopilot, a separate clone of the
# project, the trial worktree). Your own ~/Projects checkouts are never touched.
# Ctrl+C is safe: rerunning resumes where it stopped.
set -euo pipefail

RUNNER_HOME="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="${CLAUDE_RUNNER_DATA:-$HOME/.local/share/claude-runner}"
AUTOPILOT_URL=https://github.com/Timothy1102/claude-autopilot
AUTOPILOT_COMMIT=76e34db2c030718818adc23dad8c65cefeab9b9c # reviewed 2026-11-09
MIN_CLAUDE=2.1.259
MIN_FREE_GB=50
MAX_TOTAL_USD=15 # autopilot's client-side estimate; a usage brake, not a bill
export CLAUDE_RUNNER_HOME="$RUNNER_HOME" # contain.py is found through this in the verify commands
export CLAUDE_RUNNER_DATA="$DATA"        # the plan's setup keeps a shared dependency cache under it

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }

usage="usage: run-trial.sh <trial> [--reset]   (trials: $(find "$RUNNER_HOME/trial" -mindepth 2 -maxdepth 2 -name trial.env -printf "%h\n" | xargs -n1 basename | sort | tr '\n' ' '))"
trial="${1:-}"
trial_dir="$RUNNER_HOME/trial/$trial"
[ -n "$trial" ] && [ -f "$trial_dir/trial.env" ] || die "$usage"
reset=0
case "${2:-}" in
    --reset) reset=1 ;;
    "") ;;
    *) die "$usage" ;;
esac
PROJECT_URL="" PLAN_ID=""
# shellcheck source=/dev/null
. "$trial_dir/trial.env"
[ -n "$PROJECT_URL" ] && [ -n "$PLAN_ID" ] || die "$trial_dir/trial.env must set PROJECT_URL and PLAN_ID."
repo_name="$(basename "$PROJECT_URL" .git)"

# --- preflight (spec: Run lifecycle, step 2) ------------------------------------------------------
say "Preflight"
[ -z "${ANTHROPIC_API_KEY:-}" ] || die "ANTHROPIC_API_KEY is set. Unset it so the run uses your subscription instead of API billing."
command -v claude >/dev/null || die "claude is not on PATH."
command -v python3 >/dev/null || die "python3 is not on PATH."
command -v git >/dev/null || die "git is not on PATH."
claude_version="$(claude --version | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)"
[ "$(printf '%s\n%s\n' "$MIN_CLAUDE" "$claude_version" | sort -V | head -n 1)" = "$MIN_CLAUDE" ] \
    || die "Claude Code $claude_version is older than $MIN_CLAUDE."
mkdir -p "$DATA"
free_gb="$(df -Pk "$DATA" | awk 'NR == 2 { printf "%d", $4 / 1048576 }')"
[ "$free_gb" -ge "$MIN_FREE_GB" ] || die "Only $free_gb GB free on the disk holding $DATA; the floor is $MIN_FREE_GB GB."
echo "Checking the Claude Code login with one tiny request..."
login_reply="$(timeout 180 claude -p 'Reply with the single word OK.' --model claude-haiku-5-5 </dev/null 2>&1 || true)"
printf '%s' "$login_reply" | grep -qiw 'ok' || die "Claude Code did not answer. Run 'claude' and log in, then try again. It said: $login_reply"
echo "Claude Code $claude_version, logged in, no API key set, $free_gb GB free."

# --- engine ---------------------------------------------------------------------------------------
say "Installing claude-autopilot at the reviewed commit"
autopilot="$DATA/autopilot"
[ -d "$autopilot/.git" ] || git clone -q "$AUTOPILOT_URL" "$autopilot"
git -C "$autopilot" fetch -q origin
git -C "$autopilot" -c advice.detachedHead=false checkout -q "$AUTOPILOT_COMMIT"
python3 "$autopilot/autopilot.py" --version

# --- project clone --------------------------------------------------------------------------------
work="$DATA/work"
project="$work/$repo_name"
worktree="$work/$repo_name.autopilot-$PLAN_ID"
mkdir -p "$work"
if [ "$reset" = 1 ]; then
    say "Removing the previous trial"
    if [ -d "$project/.git" ]; then
        git -C "$project" worktree remove --force "$worktree" 2>/dev/null || true
        git -C "$project" branch -D "autopilot/$PLAN_ID" 2>/dev/null || true
        rm -rf "$project/.autopilot/$PLAN_ID"
    fi
    rm -rf "$worktree"
fi
say "Preparing a separate clone of $repo_name"
[ -d "$project/.git" ] || git clone -q "$PROJECT_URL" "$project"
git -C "$project" fetch -q origin
git -C "$project" checkout -q main
git -C "$project" merge -q --ff-only origin/main

plan="$project/.autopilot/$PLAN_ID"
mkdir -p "$plan"
cp "$trial_dir/SPEC.md" "$trial_dir/tasks.json" "$plan/"
python3 "$autopilot/autopilot.py" validate "$plan/tasks.json"
python3 "$autopilot/autopilot.py" run "$plan/tasks.json" --dry-run

# --- run ------------------------------------------------------------------------------------------
say "Running the $trial plan. You can leave it; Ctrl+C is safe."
kb_before="$(du -sk "$work" | cut -f1)"
started="$(date +%s)"
set +e
python3 "$autopilot/autopilot.py" run "$plan/tasks.json" --max-total-usd "$MAX_TOTAL_USD" 2>&1 | tee "$DATA/last-run.log"
rc=${PIPESTATUS[0]}
set -e
minutes=$(( ($(date +%s) - started) / 60 ))

# --- results --------------------------------------------------------------------------------------
say "Collecting results"
kb_after="$(du -sk "$work" | cut -f1)"
kb_worktree="$(du -sk "$worktree" 2>/dev/null | cut -f1 || echo 0)"
free_after="$(df -Pk "$DATA" | awk 'NR == 2 { printf "%d", $4 / 1048576 }')"
stray="$(git -C "$project" status --porcelain --untracked-files=all | grep -v " \.autopilot/" || true)"

results="$worktree/.autopilot/$PLAN_ID/results"
mkdir -p "$results"
cp "$plan/run/REPORT.md" "$plan/run/state.json" "$plan/run/autopilot.log" "$results/" 2>/dev/null || true
[ -f "$plan/run/live.log" ] && tail -n 5000 "$plan/run/live.log" > "$results/live-tail.log"
tail -n 3000 "$DATA/last-run.log" > "$results/run-output.log"
# Full worker sessions, including each verify failure; compressed because they can be large.
[ -d "$plan/run/logs" ] && tar -czf "$results/session-logs.tar.gz" -C "$plan/run" logs
{
    [ "$rc" = 0 ] || echo "THE RUN STOPPED EARLY (exit $rc); see run-output.log. A failed setup step means the baseline gate is red."
    echo "trial: $PLAN_ID"
    echo "autopilot exit code: $rc"
    echo "wall time: $minutes min"
    echo "claude code: $claude_version"
    echo "autopilot commit: $AUTOPILOT_COMMIT"
    echo "runner data before: $(( kb_before / 1024 )) MB, after: $(( kb_after / 1024 )) MB"
    echo "trial worktree: $(( kb_worktree / 1024 )) MB"
    echo "free disk after: $free_after GB"
    echo "changes left in the project clone outside .autopilot/: ${stray:-none}"
} > "$results/summary.txt"
cat "$results/summary.txt"

say "Pushing the trial branch so Claude can review it from chat"
git -C "$worktree" add -f ".autopilot/$PLAN_ID/results"
git -C "$worktree" commit -q -m "runner trial: results" || true
git -C "$worktree" push -q -f origin "autopilot/$PLAN_ID"

say "Done. Tell Claude in chat that the trial finished."
echo "Report: $plan/run/REPORT.md"
echo "The branch autopilot/$PLAN_ID is a throwaway; it is never merged."
