# Gemini research harness

A reliable wrapper around the Gemini API for research. It retries what can be retried, waits for
quota instead of crashing into it, falls back to another model, checks every answer in code, and
fetches every cited page to confirm the quote is really there. Every attempt, token and cent goes
into a SQLite ledger.

Design write-up (limits, failure modes, architecture): the Claude Doc "Gemini research harness:
limits, failure modes and design". Sources with dates: `docs/SOURCES.md`.

## Layout

| Path | What it does |
|---|---|
| `config.toml` | Every Gemini fact the harness relies on: tier, models, limits, prices, fallback chains, budget, trusted domains |
| `harness/transport.py` | The only code that talks to Google (google-genai SDK, `generate_content`). SDK retries off; harness owns them |
| `harness/client.py` | `GeminiHarness.run(Job)`: privacy gate, idempotency, fallback chain, retries, finish-reason handling, validation, repair |
| `harness/errors.py` | Turns every HTTP error and finish reason into one action: retry, next model, stop job, stop all |
| `harness/limiter.py` | Waits before Google would answer 429 (RPM, input TPM per minute; RPD per Pacific day) |
| `harness/ledger.py` | SQLite: jobs, attempts, quota, citations, spend |
| `harness/validate.py` | Empty, too short, repetitive, invalid JSON, schema failures, repair prompt |
| `harness/schemas.py` | Pydantic schemas sent to Gemini and used to validate its answers |
| `harness/verify.py` | Fetches each cited page, checks the quote (exact, then fuzzy), marks trusted domains |
| `harness/research.py` | Research pipeline + optional second-model support check + Markdown/JSON report |
| `harness/chunker.py` | Token math: budget per pass, paragraph-safe chunks with offsets, map and reduce prompts |
| `tests/test_harness.py` | 17 offline tests with a fake transport (no key, no network) |
| `.github/workflows/gemini-harness.yml` | Daily scheduled run on GitHub Actions; commits ledger and results back |

## Run it

```
pip install -r requirements.txt
export GEMINI_API_KEY=...            # never commit the key; on GitHub it is a repository secret
python tests/test_harness.py          # offline checks
python -m harness status
python -m harness research "question" --source https://www.bclaws.gov.bc.ca/... --no-search
python -m harness run jobs/inbox      # every *.json job; done ones move to jobs/done
```

Exit codes: 0 ok, 2 something needs review or failed, 3 daily quota used up, 4 budget, billing or key problem.

## Two research modes

1. **Sources given (`source_urls`)**: the harness fetches the pages itself and Gemini answers only
   from them. Works on the free tier, cheapest, and every citation can be checked. Use this for law.
2. **Google Search grounding (`use_search`)**: Gemini finds sources. Paid tier only. Citations come
   back as redirect links and can be wrong, so the verifier fetches each one and checks the quote.

## Rules the harness enforces

- `tier = "free"`: private data (`data_class = "private"`) is refused, because Google uses free-tier
  prompts to improve its products. Search grounding is skipped on free.
- `tier = "paid"`: stops at `daily_budget_usd` (estimated from token counts and config prices).
- Gemini 3.6+ and 4 ignore temperature/top_p/top_k; the harness only sends them to models that use them.
- A safety or prohibited-content stop is never retried: the job is marked `blocked` for a person.
- A research result is `checked` only when every quote was found on a fetched page from a trusted
  domain and the support check agreed; anything else is `needs_human_review`.

## Running without a computer

- **GitHub Actions (main path)**: put this folder in a private repo, add the `GEMINI_API_KEY`
  secret, drop job files into `jobs/inbox`. The workflow runs daily after the Pacific-midnight quota
  reset and on demand (Run workflow button in the GitHub app or site). Public repos run free; on
  GitHub Free, private repos have a monthly included amount and are blocked, not charged, when it
  runs out if no payment method is on file.
- **Google Colab**: open a notebook, `pip install` the requirements, upload the folder, set the key
  with Colab's Secrets panel. Good for trying prompts by hand.
- **Termux on the phone**: Python runs there; installing pydantic may need to compile native code,
  so treat it as optional.

## Next to build

- Interactions API transport (Google's new main API) with `store=False`.
- PDF text extraction in `verify.py` (court PDFs).
- Batch mode for large overnight jobs (half price on paid tier).
- Context caching for the Oracle Prime primer when it is reused across many documents.
- Source adapters: BC Laws CiviX API (King's Printer Licence), CanLII (check its API terms first).
