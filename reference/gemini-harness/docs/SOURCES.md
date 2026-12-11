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
