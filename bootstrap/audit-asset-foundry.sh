#!/usr/bin/env bash
# Machine-side bootstrap audit of Asset Foundry, run as the claude-runner user (the one that runs plans):
#   sudo machinectl shell claude-runner@ /bin/bash /path/to/audit-asset-foundry.sh [--full]
# Clones the repo fresh into ~/audit, runs the gate, breaks things in the clone only, and writes ~/audit-report.txt.
set -uo pipefail
full=0; [ "${1:-}" = "--full" ] && full=1
URL=https://github.com/sgalland/asset-foundry
A="$HOME/audit"; R="$HOME/audit-report.txt"
# A private temp folder, as the runner gives each run (a shared /tmp can hold other users' leftovers).
export TMPDIR="$HOME/tmp"; mkdir -p "$TMPDIR"
export CLAUDE_RUNNER_DATA="${CLAUDE_RUNNER_DATA:-$HOME/.local/share/claude-runner}"
rm -rf "$A"; mkdir -p "$A"; : > "$R"
say() { printf '%s\n' "$*" | tee -a "$R"; }
secs() { local s=$SECONDS; "$@"; local rc=$?; echo "$((SECONDS - s))" > "$A/last-secs"; return $rc; }
run_gate() { # label, args... ; logs to $A/<label>.log, returns the gate's exit code
    local label="$1"; shift
    secs tools/ci/check.sh "$@" > "$A/$label.log" 2>&1; local rc=$?
    say "  $label: exit $rc, $(cat "$A/last-secs") s; $(grep -E 'tests passed|tests failed' "$A/$label.log" | tr '\n' ' ')"
    grep -E '^(PASS|FAIL)  ' "$A/$label.log" | grep FAIL | sed 's/^/    /' | tee -a "$R"
    return $rc
}

say "== Environment ($(date -Is), user $(id -un))"
say "  PATH has ~/.local/bin: $(case ":$PATH:" in *":$HOME/.local/bin:"*) echo yes;; *) echo NO;; esac)"
for t in cmake ninja git python3 gcc clang-format clang-tidy vulkaninfo claude; do
    p="$(command -v "$t" || command -v "$HOME/.local/bin/$t" || true)"; say "  $t: ${p:-MISSING}"
done
say "  clang-format: $("$HOME/.local/bin/clang-format" --version 2>&1 | head -1)"
say "  clang-tidy:   $("$HOME/.local/bin/clang-tidy" --version 2>&1 | grep -i 'LLVM version' | head -1)"
say "  lavapipe icd: $(ls /usr/share/vulkan/icd.d/lvp_icd*.json 2>&1 | head -1)"
say "  ANTHROPIC_API_KEY set: $([ -n "${ANTHROPIC_API_KEY:-}" ] && echo YES-UNSET-IT || echo no)"
say "  free disk: $(df -h --output=avail "$HOME" | tail -1 | tr -d ' ')   cores: $(nproc)"
say "  DISPLAY='${DISPLAY:-}' WAYLAND_DISPLAY='${WAYLAND_DISPLAY:-}' (gate is run with both unset below)"

say; say "== Clone"
git clone -q "$URL" "$A/asset-foundry" 2>&1 | tee -a "$R"
cd "$A/asset-foundry" || { say "CLONE FAILED (token?)"; exit 1; }
say "  main at $(git rev-parse --short HEAD)"
git config core.hooksPath /dev/null
unset DISPLAY WAYLAND_DISPLAY

say; say "== Items 1,3,5,7: quick gate, first (cold) run"
run_gate quick-cold --quick; cold=$?
say; say "== Items 4,5: same code again (stability and rebuild time)"
run_gate quick-warm --quick; warm=$?
say "  stable: $([ "$cold" = "$warm" ] && echo "same exit code both runs" || echo "DIFFERENT results")"
say "  ctest summaries: $(grep -h 'tests passed' "$A"/quick-*.log | tr '\n' '|')"
say "  tests listed by ctest: $(ctest --preset linux-debug -N 2>/dev/null | tail -1)"

if [ "$cold" != 0 ]; then
    say; say "== Gate is red on this machine; the checks that follow are meaningless. Failing steps are above."
    say "  See $A/quick-cold.log"; say "Report: $R"; exit 1
fi

say; say "== Item 2: does the gate fail when it should? (edits are reverted after each)"
printf '\nTEST_CASE("audit_break")\n{\n    REQUIRE(false);\n}\n' >> tests/unit/test_strings.cpp
run_gate break-test --quick; rc=$?
say "  broken test -> gate exit $rc $([ "$rc" != 0 ] && echo '(correct)' || echo '(WRONG: gate passed a failing test)')"
git checkout -q -- .
printf '\n#error "audit break"\n' >> src/core/paths.cpp
run_gate break-build --quick; rc=$?
say "  broken build -> gate exit $rc $([ "$rc" != 0 ] && echo '(correct)' || echo '(WRONG: gate passed a broken build)')"
git checkout -q -- .
printf 'int  BadlyFormatted( ){return 1;}\n' >> src/core/paths.cpp
run_gate break-format --quick; rc=$?
say "  misformatted source -> gate exit $rc $([ "$rc" != 0 ] && echo '(correct)' || echo '(WRONG)')"
git checkout -q -- .
git status --short | sed 's/^/  leftover: /' | tee -a "$R"

say; say "== The repo's real .runner/evidence.sh, with no display"
ev="$A/evidence"; mkdir -p "$ev"
if [ -f .runner/evidence.sh ]; then
    ( bash .runner/evidence.sh "$ev" ) > "$A/evidence-run.log" 2>&1; rc=$?
    say "  evidence.sh exit $rc (must be 0); log: $(tr '\n' ' ' < "$A/evidence-run.log" | head -c 300)"
    say "  files: $(cd "$ev" && ls -l | awk 'NR>1 {print $9" "$5}' | tr '\n' ',')"
    say "  evidence size: $(du -sk "$ev" | cut -f1) KB (limit 51200 KB)"
else
    say "  .runner/evidence.sh is MISSING on main"
fi
say "  app processes left running (none expected): $(pgrep -u "$(id -u)" -f "build/linux-debug/src/asset-foundry" | head -3 || true)"

if [ "$full" = 1 ]; then
    say; say "== Full gate (release build + clang-tidy)"
    run_gate full
fi

say; say "== Item 6: format check stability"
say "  pinned by the gate: it refuses any clang-format that is not 18.x ($("$HOME/.local/bin/clang-format" --version 2>/dev/null | head -1))"

say; say "== Disk used by the audit: $(du -sh "$A" | cut -f1)"
[ "${KEEP:-0}" = 1 ] || rm -rf "$A/asset-foundry"
say "Report: $R   (logs kept in $A; delete with: rm -rf $A)"
