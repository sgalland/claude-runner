# Runner trial 1: command-line tests and `--version`

## Status and authority

This is a **trial of the unattended runner**, approved by the owner (Sean) on 2026-11-09. It runs outside the phase process in `docs/plan/README.md`: there is no phase document, and this SPEC is the complete instruction for this plan. The work lands on the throwaway branch `autopilot/runner-trial-1`, which will never be merged. Every other rule in `CLAUDE.md` still applies: code style, naming, `check.sh` as the gate, no spec changes.

## Goal

1. Unit tests for the command-line parser (`af::app::ParseCommandLine`), which currently has none.
2. A `--version` option that prints the app version and exits.

## Non-goals

- No changes to `docs/`, `README.md`, `CLAUDE.md`, specs, phase documents or decisions.
- No new user-visible UI, strings or settings.
- No refactoring of the parser beyond what `--version` needs.

## Decisions

- **D1.** The version comes from the CMake project version (`project(AssetFoundry VERSION ...)`), passed to the `af_app` target as the compile definition `AF_VERSION`, a string such as `"0.0.1"`.
- **D2.** `--version` sets a new `bool version` field in `CliOptions`. `main` then prints exactly `Asset Foundry <version>` followed by a newline to stdout and returns 0, **before** SDL or graphics are initialised, so it works with no display.
- **D3.** `--version` is listed in `CommandLineHelp()` in the same style as the other options. The help text is where the option is documented; nothing else is.
- **D4.** Tests live in `tests/unit/test_cli.cpp`, use Catch2 v3 like the other unit tests, and every test case carries the tag `[cli]`.

## Conventions

- Follow `CLAUDE.md` code rules: C++20, clang-format Microsoft style, `PascalCase` functions, `camelCase` variables.
- Imitate `tests/unit/test_navigation.cpp` and `tests/unit/test_commands.cpp` for test structure.
- Invalid input is reported by throwing `af::Error` (`src/core/error.h`); tests check that with `REQUIRE_THROWS_AS`.

## Verification

Each task's verify commands run in order and all must pass:

1. **Containment check** (`contain.py`): lists the only files the task may change and its size budgets. A change to any other file, or over budget, fails the task. If a task truly cannot be done inside its files, return `blocked` and say why.
2. `tools/ci/check.sh --quick`: format, lints, debug build and all tests.
3. The `[cli]` tests, and for T02 the `--version` output check.

## When to return `blocked`

Only if a task cannot be completed within its allowed files and budgets, or a decision above contradicts the code as it stands. Everything else: decide, log one line in `DECISIONS.md`, and continue.
