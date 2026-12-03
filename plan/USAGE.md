# Usage ledger

Read before routing any job (RULEBOOK rule 37). Update a row through a pull request; the newest dated reading wins.

States:
- **OK**
- **LOW**: about a quarter or less left, or the bot says so
- **OUT**: the limit was hit; skip the bot until it resets
- **UNKNOWN**: no reading yet

Times are Vancouver time.

| Bot | Plan | Limit shape | Resets | Last known state | When | Recorded by |
|---|---|---|---|---|---|---|
| Claude | Claude subscription | 5-hour sessions plus a weekly cap | weekly, Tuesday 13:00 | OK: weekly reset 2026-12-01 13:00 (was "3 weekly usage left" on 30 Nov) | 2026-12-01 | the Owner's words; Claude can't read its own meter |
| ChatGPT (chat) | Plus | rolling caps per model; no meter shown | rolling | OK ("plenty of usage left") | 2026-11-30 11:11 | the Owner |
| Codex | Plus (same ChatGPT login) | 5-hour and weekly windows, shown on Codex's usage page | per window | OUT until 2026-12-02 16:36 (the Owner). Reviews may be out too. GitHub task requests fail ("create an environment"), and the new workflows repo isn't offered in Codex's picker | 2026-12-01 17:36 | the Owner |
| DeepSeek (phone bridge) | free web chat | no published cap; "server busy" at peak times | none | OK (folder watch stable for days) | 2026-12-01 13:00 | the Owner; bridge job state (UL-1) |
| Muse | Meta | not published | unknown | UNKNOWN. The Owner is watching it | 2026-12-01 14:14 | the Owner |
| Jules | Google AI Ultra | daily task count | daily | OUT: key refused (apccs #261) | 2026-12-01 | key check |
| Gemini | Google AI Ultra | not published | unknown | UNKNOWN. Help step for Muse only (rule 29) | none yet | none yet |
| NVIDIA NIM (build.nvidia.com) | free NVIDIA Developer Program | per-model rate limits, about 40 requests a minute; NVIDIA doesn't publish one quota; for prototyping and development, not production | none (rate window) | OK, key made 2026-12-01; saved as workflows secret NVIDIA_API_KEY once the Owner adds it | 2026-12-01 20:08 | the OpenCode runner's USAGE comments |
| SambaNova Cloud | free tier (no payment method linked) | per-model rate limits | per window | OK, key made 2026-12-01; secret SAMBANOVA_API_KEY | 2026-12-01 20:08 | the OpenCode runner's USAGE comments |
| Groq | free tier | per-model requests and tokens a minute and a day; small tokens-per-minute on big models, so only for small jobs | per minute and per day | OK, key made 2026-12-01; secret GROQ_API_KEY | 2026-12-01 20:08 | the OpenCode runner's USAGE comments |
| GitHub Actions minutes | GitHub free plan | monthly minutes. Public repositories (apccs, uclrcde) don't use them; private ones (deepseek-phone-bridge and others) do | monthly | OUT on 2026-11-27 (GitHub's email); a new month has begun since, not yet checked | 2026-11-27 | GitHub's email |

## Keys that expire

Claude warns the Owner 14 days before each date, with the direct renewal link (rule 35, addition).

| Key | Saved as | Made | Expires | Renew at |
|---|---|---|---|---|
| Tailscale auth key (reusable, ephemeral) | Workflows secret TS_AUTHKEY | 2026-12-01 | about 2027-03-01 | https://console.tailscale.com/admin/settings/keys |
| Fine-grained GitHub token (Workflows, apccs, uclrcde) | Workflows secret BUILDER_TOKEN | 2026-12-01 | about 2027-03-01 | https://github.com/settings/personal-access-tokens |
| Codex sign-in (auth.json) | Workflows secret CODEX_AUTH_JSON | not yet made | goes stale after about 8 days unused; the runner refreshes it weekly | https://github.com/someonee12345678-hue/Workflows/actions/workflows/codex-sign-in.yml |
