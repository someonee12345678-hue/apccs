# Claude usage policy (automatic)

Worded by Claude, 11 Dec 2026, from the Owner's standing preferences 10, 20 and 24 and rules 33 to 37. Every Claude run, scheduled or not, follows it. The Owner is never asked about usage.

## 1. First step of every run
1. Post `claude-run: <run name>` as a comment on the "Claude desk (auto)" issue.
2. Read only that issue's body. If it says `Nothing for Claude.` and the run has no job named in its own prompt, end in one line, with no log and no message to the Owner.
3. Do the desk items allowed by the tier (section 3), oldest first.

## 2. Who does what (cheapest capable worker first; Claude last)
| Work | Goes to |
|---|---|
| Writing or fixing code | The lane router (`plan/lane_register.json`, from #398) picks the lane: Codex CI first, then ChatGPT, then local Qwen4 when it reports in. Claude never builds (rule 33). |
| Merging green builder PRs, dispatching queued jobs, re-running checks | The lane router and the auto-merge gate (free GitHub Actions). Claude doesn't poll for these. |
| Web and paper research, triage, summaries | The lane router's research lanes (ChatGPT, then DeepSeek through Kado for research that is not legal, kid or private), the phone's night harvest. OpenCode, Gemini, Jules and Muse are off (removed by the Owner, 11 to 16 Dec 2026). |
| PR review | Tests, then Codex review, then ChatGPT as checker. Claude looks only at PRs the desk lists. |
| Rulings, wording, audits of results, decisions only the Owner can make, a fix after two failed builder tries | Claude. |

## 3. Tiers (from the desk's estimate of Claude's weekly usage; the week resets Tuesday 13:00 Vancouver time)
- **GREEN (below 50%)**: normal oversight.
- **AMBER (50 to 74%)**: desk items, rulings and protected-path reviews only. No research, no polishing, no logs beyond one line. Scheduled check-ins at most every 6 hours.
- **RED (75 to 89%)**: only a red main, an `escalate` item, a STOP issue, a security problem or a decision for the Owner. At most two scheduled runs a day.
- **STOP (90% and above)**: one desk read a day. Everything else waits; green work keeps merging through the tests and the gate (rule 35 fallback). The backlog is audited after the reset.

## 4. Reading
- Before opening any plan file, log or ledger, run `python3 scripts/ask_docs.py "<question>"` and read only the line ranges it prints.
- For research questions, run Opencode- `python3 research/library/tools/ask_library.py "<question>" --k 8` first.
- Never read `plan/QUEUE.md` or `plan/WORK_ORDERS.md` whole.

## 5. Sessions and state cards
- Every run works on one topic. It starts by reading only that topic's state card (`python3 scripts/state_card.py read <topic>`) plus `scripts/ask_docs.py` lookups, never old chat history.
- Its last step rewrites the card (`scripts/state_card.py write <topic> <file>`): decided, open, next step, links, at most 300 words.
- Scheduled runs start in a fresh session each time. Their prompt is the topic's card plus "follow plan/CLAUDE_USAGE_POLICY.md". They never wake a long chat.
- A chat or session hands off to a fresh one after 25 heavy rounds or 50 light rounds (SG-1 numbers), with a handoff of at most 300 words (state, decisions, open items).

## 6. When the Owner mentions Claude's usage
Post one comment on the desk issue: `usage NN%` with his number and the date he said it. The newest reading wins.
