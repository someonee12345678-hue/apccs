# Rules for any AI building in this repository

Claude, Codex and any other coding agent must follow this file exactly.

**Merging (Owner, 25 Dec 2026: "I don't want that rule").** A builder bot may mark its own pull request ready for review when its work is done. It never merges by hand, pushes to `main`, force-pushes, deletes `main` or approves its own work. The auto-merge gate (`.github/workflows/auto-merge-gate.yml`, rules in `code/apccs2_automerge_rules.py`) merges it, and only when all of these hold: the branch starts with an approved bot prefix (`BUILDERS` in that file: codex-ci/, codex/, muse/, chatgpt/, copilot/, hermes/, factory/, claude/, and opencode/, whose lane is off), from this repository, not a fork; "Frozen files and all tests" ran on GitHub Actions for the newest commit and passed, the APCCS guard passed, and every other check finished without failure; the branch is not behind `main`; and the existing holds (draft, hold label, STOP, kid profile, daily cap, Batches 41-49) don't apply. `main` keeps its ruleset: no deletion, no force-push, required checks. Pull requests that change protected files (`.github/`, `runner/`, `tools/`, this file and the others listed in the rules) still wait for the Owner's merge, so the gate can never change its own rules.

## The project

APCCS is a Python library: Python 3.11 or newer, standard library only. The code lives in `code/`, and every `code/test_*.py` file is a test file. Work arrives in batches of five numbered instructions, listed in `plan/QUEUE.md`.

## Hard rules

1. **Never edit, rename or delete** anything in `.github/` or `tools/`, or `AGENTS.md`, `CLAUDE.md`, `BUILDER_RUNBOOK.md` and `PROJECTS.md`. A guard check blocks any pull request that does. Changes to these come only from the owner.
2. **`plan/` only grows.** New batch wording from the architect may be added to the end of `plan/QUEUE.md`, copied word for word from the architect's file. Existing wording is never changed.
3. **`code/apccs_core.py` and `code/test_apccs_core.py` are frozen** (instructions 1–100, checkpoint CP-100). Their fingerprints are checked on every run.
4. **Other code files are append-only.** New code for a batch is added to the end of the module `plan/QUEUE.md` names for that batch: `code/apccs_q1_part2.py` unless the plan says otherwise (Gemini's plan puts Batches 31–39 in `code/apccs_q1_part3.py`). Every existing byte stays exactly as it is. New files are fine, and a file the plan declares frozen is never changed again.
5. **Tests only grow.** New test classes go in the matching test file (for example `code/test_apccs_q1_part3.py`), inserted just before its final `if __name__ == "__main__":` block, which must stay last. Never remove or rename an existing test.
6. **Standard library only.** No `pip install`, no new dependencies, and no network calls except to `127.0.0.1` inside tests. Tests write only inside temporary folders.
7. **Every test file must run on its own** as `python3 test_<name>.py` from the `code/` folder and exit with a non-zero code if any test fails.
8. **Tests must check real behaviour.** Each instruction gets at least one test of normal use and one of bad input. Name tests after their instruction number, for example `test_141_...`. Never write a test that always passes.
9. **No fake work:** no placeholder or stub functions, no padding comments, no `eval` or `exec`, no `DROP TABLE`, no deleting files outside temporary folders.
10. **Canary:** each batch's test class prints that batch's canary line (for example `Canary check: T = W -> compass`) when it runs, as the APCCS process requires.
11. **No secrets or personal details:** no API keys, passwords, tokens, keystore files, real names, email addresses or phone numbers. Use made-up data such as `person@example.com`.
12. **Do only what was asked.** Build the instructions as worded in `plan/QUEUE.md`. If the wording is missing, unclear or can't be done within these rules, say so in the pull request instead of guessing.
13. New code modules use the `apccs2_` prefix; `code/apccs_*.py` is capped at 32 by a frozen test.

## Before you finish

Run this from the repository root and put its summary table in the pull request description:

```
python3 tools/run_all_tests.py
```

The Part 2 test file should finish in about 5 seconds; if it grows past that, report the real time honestly. Never report a result you did not see.

## Read first (added 2026-11-05 with the Owner's tap)

Before any work, read `plan/RULEBOOK.md` and `plan/QUESTION_LEDGER.csv` in the apccs repository (someonee12345678-hue/apccs). If a ledger row answers your question, use it instead of asking the Owner.

New Mission Control features go in code/apccs2_panels/ and web/mission_panels/ — do not append to apccs_mission_server.py or dashboard.js.
No job goes to a lane that plan/lane_register.json says can't do it. Before any merge or new job, read the 'Lane register (auto)' issue; a cause marked escalate goes to the Owner, never retried.
