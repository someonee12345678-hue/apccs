# APCCS Gemini harness handoff

Run from the repository root with Python 3.11 or newer. Set GEMINI_API_KEY in
the environment before running research. Status and offline tests work without it.

    python3 scripts/gemini_harness_run.py status
    python3 scripts/gemini_harness_run.py research "What does the source say?" --source https://example.com/page
    python3 scripts/gemini_harness_run.py run /path/to/jobs
    python3 code/test_apccs2_gemini_harness.py

The CLI defaults to ~/.apccs/gemini/ and accepts --out for another directory
outside the checkout. The material below documents the original reference,
including its dependency, workflow and storage instructions. The APCCS port uses
the standard library and writes its ledger and reports locally.

---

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

---

# Sources (read 2026-12-11; dates are each page's own "last updated" or post date where shown)

Google, official
- Rate limits (tiers, per-project limits, Pacific reset, batch limits, spend limits): https://ai.google.dev/gemini-api/docs/rate-limits (no page date; stored copy 2026-11-02)
- Pricing (free vs paid, "used to improve our products", grounding allowance, price changes Dec 1 2026 / Jan 1 2027): https://ai.google.dev/gemini-api/docs/pricing (stored copy 2026-10-27)
- Models list: https://ai.google.dev/models/gemini (updated 2026-10-28)
- Gemini 3.8 Flash model page (1,048,576 in / 65,536 out, capabilities, minimal thinking errors): https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash (latest update Sep 2026)
- What's new in Gemini 3.8 Flash (remove temperature/top_p/top_k/candidate_count, thinking_level): https://ai.google.dev/gemini-api/docs/generate-content/whats-new-gemini-3.8 (updated 2026-10-13)
- Gemini 3 developer guide (temperature 1.0, thinking_level vs thinking_budget 400, no free 3.1 Pro): https://ai.google.dev/gemini-api/docs/gemini-3 (updated 2026-10-09, marked deprecated)
- Thinking (levels per model, max_output_tokens includes thinking, thought signatures): https://ai.google.dev/gemini-api/docs/thinking.md.txt
- API errors (400/402/403/404/429/499/500/503/504): https://ai.google.dev/gemini-api/docs/generate-content/api-errors (updated 2026-10-27)
- Troubleshooting (retry 429/503/408/5xx with backoff and jitter, RECITATION, repetition, sampling params ignored on 3.6+/4): https://ai.google.dev/gemini-api/docs/troubleshooting (updated 2026-10-27)
- Structured outputs (shape guaranteed, meaning not; minLength etc. ignored; complex schemas 400): https://ai.google.dev/gemini-api/docs/structured-output.md.txt
- Grounding with Google Search (metadata, redirect URIs, 1,500 RPD default, $14/1,000 after 5,000/month): https://ai.google.dev/gemini-api/docs/generate-content/google-search (updated 2026-10-28)
- URL context (20 URLs, 34 MB each, public pages only, no paywalls/Docs/YouTube): https://ai.google.dev/gemini-api/docs/url-context (updated 2026-10-13)
- File input methods (inline 100 MB / 50 MB PDF, Files API 2 GB, 20 GB, 48 h): https://ai.google.dev/gemini-api/docs/file-input-methods.md.txt
- Interactions API (generateContent "legacy, fully supported"; store on by default; 55 days paid / 1 day free): https://ai.google.dev/gemini-api/docs/interactions-overview.md (updated 2026-10-15)
- Google Cloud credits for AI Pro/Ultra in AI Studio: https://blog.google/innovation-and-ai/technology/developers-tools/google-cloud-credits-gdp-ai-studio/ (2026-11-13)

Third party (dated readings, not Google-published)
- Per-model free/Tier 1 numbers and 429 quotaId meanings: https://www.aifreeapi.com/en/posts/gemini-api-rate-limits-per-tier (updated 2026-11-15)
- Ultra credit amounts ($40 Ultra 5x, $100 Ultra 20x, $10 Pro) and claim steps: https://flaviocopes.com/google-ai-ultra-api-credits.md (2026-11-26)
- Fabricated URLs with grounding: https://discuss.ai.google.dev/t/hallucinated-urls-with-grounding/92512 (2025-07)
- Grounding metadata missing when search runs during thinking (3.5 Flash): https://discuss.ai.google.dev/t/billedtoolcalls-and-groundingmetadata-missing-from-generatecontent-response-but-ai-studio-logs-show-billed-searches-gemini-3-5-flash/174074 (2026-07)

Running it
- GitHub Actions billing (public repos free; Free plan includes $12/month compute for private; blocked without a payment method): https://docs.github.com/en/billing/concepts/product-billing/github-actions
- BC Laws CiviX API (King's Printer Licence): https://www.bclaws.gov.bc.ca/civix/template/complete/api/index.html

SDK checked: google-genai 3.9.0 (installed and inspected 2026-12-11): FinishReason includes MAX_TOKENS,
SAFETY, RECITATION, SPII, MALFORMED_FUNCTION_CALL, MISSING_THOUGHT_SIGNATURE, MALFORMED_RESPONSE;
ThinkingLevel MINIMAL..XHIGH; HttpOptions.timeout is milliseconds; HttpRetryOptions controls SDK retries.
