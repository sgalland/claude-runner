# Sandbox trial 1: unique words, JSON output, a separate parser

## Status and authority

Approved by the owner (Sean) on 2026-11-10 as a trial of the unattended runner. The work lands on the throwaway branch `autopilot/sandbox-trial-1`. This SPEC and each task's instructions are the complete instructions; `CLAUDE.md` rules apply.

## Goal

1. `textstats` also counts unique words.
2. `textstats --json` prints the counts as JSON for scripts.
3. Argument parsing moves out of `main.cpp` into its own unit with unit tests.

## Non-goals

- No changes to the counting rules for lines, words or characters.
- No new dependencies, tools or documents.

## Decisions

- **D1. Unique words.** `Stats` gains `std::size_t uniqueWords`: the number of distinct words, comparing ASCII letters case-insensitively (`The` and `the` are the same word). Words are split exactly as `words` already is.
- **D2. JSON output.** `textstats --json [FILE]` prints exactly `{"lines":L,"words":W,"chars":C,"uniqueWords":U}` and a newline, with no spaces. Without `--json`, output stays `L W C` exactly as today. `--json` is listed in the `--help` text. An unknown option still prints usage and exits 2.
- **D3. Parser unit.** `src/cli.h` and `src/cli.cpp` define `struct CliOptions { bool json = false; bool help = false; std::string file; }` and `CliOptions ParseArgs(int argc, char** argv)`, which throws `std::invalid_argument` for an unknown option or more than one file. `main.cpp` uses it. Its unit tests are in `tests/test_cli.cpp` and run as the ctest test named `cli`.

## Verification

Each task's verify commands run in order and all must pass:

1. **Containment check** (`contain.py`): the only files the task may change, and size budgets. Any other change, or going over budget, fails the task.
2. `./verify.sh`: format check, warnings-as-errors build, all tests.
3. The task's own checks.

## When to return `blocked`

Only if a task cannot be completed within its allowed files and budgets, or a decision above contradicts the code. Say exactly what is missing. Everything else: decide, log one line in `DECISIONS.md`, and continue.
