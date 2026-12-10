# APCCS

APCCS is the builder line for the owner's projects: the rules, checks and tests that every new piece of code has to pass before it is accepted.

## Start here: the owner's projects are SEPARATE

This repository builds more than one project. Never report them as one. Read `PROJECTS.md` (the master list) first, then the project map in the Claude Project "Unified TV Channel App", doc `claude/00_START_HERE_project_map.md`.

| Project | Repository | One line |
|---|---|---|
| OmniGuide | `omniguide` | The free TV channel app. Not legal. |
| UCLRCDE | `uclrcde` | Canadian (BC) legal research engine. Not part of the TV app. |
| APCCS | `apccs` | This builder bot and control panel. |

Every scheduled run starts with no memory. Status notes (issue #71, the daily email) must give one line per project, with that project's own "waiting on the owner" items.

## How a batch of work goes through

1. The architect (Gemini) writes the next batches of instructions. They are kept, word for word, in `plan/QUEUE.md`.
2. A scheduled Claude run builds the next batch and opens a pull request. It follows `BUILDER_RUNBOOK.md` and the rules in `AGENTS.md`.
3. GitHub runs two checks on its own servers, which uses no phone battery:
   - **APCCS tests** confirms the frozen files are unchanged and every test passes.
   - **APCCS guard** confirms no protected file was touched, existing code only grew, and no test was removed.
4. Both green ✅ → the owner taps **Merge**. That merge is the acceptance. Anything red ❌ → don't merge; the next run looks at it.
5. To stop everything, add a file named `STOP` to `main`, or open an issue whose title starts with `STOP`.

## What is in this repository

| Path | What it is |
|---|---|
| `code/` | APCCS itself. The first 100 instructions are frozen; everything else only grows. |
| `plan/QUEUE.md` | The batches still to build, word for word. Only grows. |
| `tools/run_all_tests.py` | Runs every check. GitHub uses it; anyone can run it by hand. |
| `.github/workflows/` | The two GitHub checks. |
| `AGENTS.md` | The rules every builder AI must follow. |
| `BUILDER_RUNBOOK.md` | What a scheduled builder run does, step by step. |
| `audit/probes/` | Notes from the Codex connection tests on 2026-10-29. |
| `PROJECT_STATE.md` | An earlier status note (October 15). |

## Where this copy of the code came from

Copied on 2026-10-29 from `APCCS_MASTER_BUILD.zip` in the owner's Google Drive (Shared project), build `B28_Q1_PART2_20261029`:

- Instructions 1–135 were accepted by Muse through Checkpoint 135.
- Instructions 136–140 (Batch 28) were auto-accepted at Checkpoint 140 (Muse record APPCS-0078).

The Drive zip remains the full recovery copy up to instruction 140. It also holds logs and state databases, which are deliberately not copied here.

| File | SHA-256 fingerprint |
|---|---|
| `code/apccs_core.py` (frozen) | `276d635f9e54d4177fd18ba0e39d360f6f6663772b1127a636a702ba89cc7603` |
| `code/test_apccs_core.py` (frozen) | `fb5a99dfb37b5b499b08775ab8c8ccb00871c60ffde2630528c852d961f7fd93` |
| `code/apccs_q1_part2.py` | `e1102c2899a87ab1ca9a64d44ccf08c6703e44b8d11d11b2f5059b4ba065bbbb` |
| `code/test_apccs_q1_part2.py` | `bf5e7f2ca8ad54f6db7ac6e9446afac146e98ca103adfe379645fa7732ea179a` |

## Keep this repository private

One frozen test uses the owner's real name as sample text for the name-hiding check. That is fine while the repository is private, but it would be public if the repository were made public.

## Mission Control v2 on Android

In Termux, from the APCCS checkout, run `sh scripts/termux_start_mission.sh`.
For exact Vancouver daylight-saving rules on the phone, run `pip install tzdata` (or `pkg install tzdata`).
Keep Termux running and open [Mission Control](http://127.0.0.1:8765/) in Chrome.
Open Chrome's three-dot menu and tap **Add to Home screen**. Use the new icon to
reopen the dashboard. If your existing `~/.apccs_mission.json` sets a custom port,
use that port in Chrome.

The server uses your phone's signed-in GitHub CLI first. It can also read
`APCCS_GITHUB_READ_TOKEN` from the environment. With neither available, the
dashboard loads public repositories and names sources that need sign-in.
After the first live view, the server refreshes every five minutes while Termux
is running. Tap **Refresh** to check immediately. Saved data lives beside the existing GitHub cache, or in
`~/.cache/apccs/` when no settings file is present. The **As of** time is shown
in Vancouver time and reflects the oldest available source. The screen marks
offline and stale data.

- Green means the lane moved in the last six hours.
- Red means the lane's latest item reports an error or failed run.
- Grey means the lane is idle or has no activity available.
- Tap a box in **Flow** to jump to its lane. Tap a live item to open it on GitHub.

Open [the static demo](web/mission/demo.html) in a browser to preview every
lane with made-up data. It works from the checkout without the local server.
The phone server also supports [demo mode](http://127.0.0.1:8765/?demo=1).
