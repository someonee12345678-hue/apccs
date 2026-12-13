# FAILSAFE — what happens when one part fails (Claude, 2026-11-27)

The Owner's rule (27 Nov 11:24): "you need to have a failsafe plan if one part of the project starts to fail." RULEBOOK 32 says no part is live until it has a row here.

| Part | How it fails | What notices | What takes over | What prevents it |
|---|---|---|---|---|
| **GitHub Actions** (tests, guard, auto-merge gate, email-reply commands, Jules dispatch, daily status) | The 2,000 free minutes a month for private repositories run out. Jobs stop. The default spending limit is $0, so nothing is charged. It can also fail in a GitHub outage. | GitHub's emails at 75%, 90% and 100%: Muse opens an apccs issue labelled `needs-claude` (Owner's standing job). The minutes tripwire (W19). The Claude runner sees jobs that never started. | Nothing is lost; pull requests wait. Muse's audits, Codex reviews and the DeepSeek bridge don't use Actions and keep working. After the reset on the 1st, the runner re-runs the checks on waiting pull requests and replays the Owner's email-reply commands left during the outage (W19 step 1). The Owner can still merge by hand. | W19: cut waste (now about 9 job-minutes per apccs change: tests run twice and the gate wakes three times), and saver mode from 75%. Option, the Owner's decision only: a public repository gets unlimited free minutes, but only after the gate accepts pull requests from the Owner and known bots alone. |
| **Claude** (weekly allowance) | Runs out before Tuesday 13:00 | The usage % at each run | The scheduled runner pauses. Muse, Codex and DeepSeek keep going; nothing urgent waits on chat. | RULEBOOK 24; heavy work delegated |
| **Muse** | Stops auditing, or its platform refuses a read | A merged "Batch" pull request with no "Post-merge audit" comment after 24 h | Codex review comments remain; the Claude runner audits the missing ones at its next run | Standing jobs only (RULEBOOK 31) |
| **Builders** (Jules, Codex tasks, DeepSeek code lane) | Jules key refused (#261); Codex has no cloud environment; the phone is off | "Jules key not accepted" or a `jules-stuck` issue; a directed batch with no pull request after 12 h | The next lane in plan/WORKERS.md; last of all the Claude builder (from 1 Dec) | WORKERS.md routing |
| **DeepSeek phone bridge** | Phone asleep, app closed, or chat signed out | A [DeepSeek] issue unanswered after 6 h | The request goes to another lane; nothing depends on the bridge alone | Text-only use until it can choose a target repository |
| **Google Drive** | The old account is full (RULEBOOK 13) | A write fails | Muse's Builder Reports on the new account; logs in the Claude Project | The Owner's account move (open) |

## Update 2026-11-27 12:50 (Claude): apccs is public
- On 27 Nov the Owner made apccs public. Before that, the two Drive files linked in it were set to Restricted, and they are checked. Standard GitHub-hosted runners are free in public repositories, so apccs's Actions minutes no longer count. In November, apccs used about 1,270 of the roughly 1,800 minutes.
- The 2,000 free minutes now cover only the private repositories: uclrcde, omniguide and corolla-obd, about 500 a month. W19's trim and tripwire still apply to those three.
- The checks on #267 were re-run at 19:49 UTC and passed, and the gate merged it. The other repositories wait for the 1 Dec reset (issue #268).
- A public repository's gate still merges only pull requests whose branch is inside apccs itself (gate rule 5). A pull request from a fork waits for the Owner.

## Update 2026-11-27 18:00 (Claude): every repository that uses Actions is public
uclrcde, omniguide and corolla-obd went public at 17:54. Before that, Claude checked their full history: no keys or tokens, made-up data only, every linked Google file Restricted, and every gate refusing pull requests from forks. The Actions row's failure ("minutes used up") can now happen only in the private repositories, and they don't use Actions. A GitHub outage still follows that row.

## Gaps raised by DeepSeek's critic review (deepseek-phone-bridge #13, 27 Nov) — status
- **Owner unreachable for days.** Nothing needs him day to day: merges are automatic, and builds and reviews wait in queues. What would stop is anything only he can do: the phone's Folder Agent (chat jobs wait), logins and money. Takeover: jobs wait, with no loss. Open: a "phone not watching for 24 h" line in the bridge status page (Batch PB-3 shows the last job time).
- **Public repositories leaking something.** History was scanned on 27 Nov before each went public: no keys, made-up data only. GitHub secret scanning is free for public repositories; whether it is on is NOT CHECKED, and turning it on is the Owner's tap. Takeover if a key leaks: revoke the key first, then make the repository private.
- **All AI reviewers wrong together.** Reviews come from different providers (Batch PB-2 enforces independence from the builder), and every pull request must pass the repository's own tests. A human spot-check is the Owner's choice, never required (RULEBOOK 28).

## Muse feeder (apccs #430, Claude, 12 Dec 2026)

| Part | How it fails | What notices | What takes over | What prevents it |
|---|---|---|---|---|
| **Muse feeder** (Opencode- `muse-feeder.yml`, `tools/muse_feeder.py`) and the **Gemini lane** (`gemini-research.yml`) | Muse stops at a permission prompt or stops taking jobs; Muse reaches its 190 million token research cap; Gemini's daily free quota runs out; QUEUE_TOKEN or GEMINI_API_KEY is missing; the feeder run itself fails. | The feeder, on every issue event and every 30 minutes: a taken job with no push, reply or PR for 2 working hours (09:00–22:00 Vancouver), or nothing taken for 2 working hours while jobs wait. It posts one notice that mentions the Owner on the "Muse feeder ledger" issue (GitHub emails him). A failed feeder run shows red in Actions and the next event or half hour runs it again. | The stalled or overflow batch moves to the Gemini API harness by itself (draft PR on `gemini/<issue>`). A batch Gemini can't take (no source pages, a child's profile data) gets `needs-claude` for a Claude session. Quota used up: the batch waits for the 00:20 Pacific run, with one line on the issue. Missing token or key: everything else keeps running and the one-line link to add it is posted once a day. | Bundles with their sites listed up front, so Muse approves each once; one GitHub write per bundle; Gemini only gets batches with source pages; the phone runner skips `muse-lane` jobs so two lanes never do the same job. |

## Audit trail (#423)

| Part | How it fails | What notices | What takes over | What prevents it |
|---|---|---|---|---|
| Conductor audit | API, storage or report update fails | The tick records the error type | The next unpaused tick retries. An unavailable trace leaves its CLI command in the report. | Stable event IDs, overlapping reads and a single report edited in place |

## Job costs (#424)

| Part | How it fails | What notices | What takes over | What prevents it |
|---|---|---|---|---|
| Job fit cost report | A log expires or GitHub discovery fails | Job fit shows unknown usage or an unavailable report | The next scan retries. Existing flags survive a failed discovery. | Only attributable measurements count. A flag changes order for one kind and leaves the fallback available. |
