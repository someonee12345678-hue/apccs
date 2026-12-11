"""Offline tests for the standard-library Gemini harness.

Inputs: made-up prompts, pages and Gemini responses. Outputs: offline test results and a batch canary. Errors: assertion failures exit nonzero.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request as url_request

from apccs2_gemini_harness import (
    Action, ApiError, BudgetExceeded, Fetched, GeminiHarness, GenerateContentTransport,
    Job, JobFailed, NormalizedResponse, PolicyBlocked, QuotaExhausted, Request,
    ResearchAnswer, StopAll, TooLarge, build_json_schema, classify_http_error, find_quote,
    html_to_text, load_config, plan_budget, research, split_text, validate_schema,
)


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def sleep(self, s: float) -> None:
        """Inputs: seconds to wait. Outputs: updated fake time and recorded delay. Errors: none."""
        self.slept.append(s)
        self.t += s

    def now(self) -> float:
        """Inputs: fake clock state. Outputs: fake monotonic time. Errors: none."""
        return self.t


class FakeTransport:
    """Plays back a script of responses/errors per model."""

    def __init__(self, script: dict[str, list]):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list = []

    def generate(self, req: Request) -> NormalizedResponse:
        """Inputs: a Gemini request. Outputs: next scripted response. Errors: scripted failure or unexpected call."""
        self.calls.append(req)
        item = self.script[req.model].pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def count_tokens(self, model: str, text: str) -> int:
        """Inputs: model and text. Outputs: deterministic token estimate. Errors: none."""
        return len(text) // 4


def ok(text: str, fr: str = "STOP", usage: dict | None = None,
       grounding: dict | None = None) -> NormalizedResponse:
    """Inputs: response text, finish reason and optional metadata. Outputs: a normalized fixture. Errors: none."""
    return NormalizedResponse(text, fr, None, usage or {"prompt_tokens": 100, "output_tokens": 50}, grounding or {})


def make(tmp_path: Path, script: dict[str, list], tier: str = "free") -> tuple[GeminiHarness, FakeTransport, FakeClock]:
    """Inputs: scratch path, fake response script and tier. Outputs: harness, fake clock and transport. Errors: fixture setup errors."""
    cfg = replace(load_config(), ledger_path=tmp_path / "ledger.sqlite", tier=tier)
    clock = FakeClock()
    t = FakeTransport(script)
    h = GeminiHarness(cfg, t, sleep=clock.sleep, rng=lambda: 0.5, clock=clock.now)
    return h, t, clock


class ApccsGeminiHarnessTests(unittest.TestCase):
    def _temp_path(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def make(self, path: Path, script: dict[str, list], tier: str = "free") -> tuple[GeminiHarness, FakeTransport, FakeClock]:
        """Inputs: scratch path, fake response script and tier. Outputs: harness, fake clock and transport. Errors: fixture setup errors."""
        harness, transport, clock = make(path, script, tier)
        self.addCleanup(harness.ledger.db.close)
        return harness, transport, clock

    def test_gh_1_retry_503_then_success(self) -> None:
        """Inputs: a transient overload followed by success. Outputs: verified behavior. Errors: assertion failure."""
        print("Canary check: GH-1 -> harness")
        tmp_path = self._temp_path()
        h, t, clock = self.make(tmp_path, {"gemini-3.8-flash": [ApiError(503, "UNAVAILABLE", "overloaded"), ok("hello")]})
        r = h.run(Job(prompt="hi"))
        self.assertTrue(r.ok and r.text == "hello" and r.model == "gemini-3.8-flash")
        self.assertTrue(len(clock.slept) == 1 and r.attempts == 2)


    def test_gh_1_overload_switches_model(self) -> None:
        """Inputs: two overloads and a fallback model. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        e = ApiError(503, "UNAVAILABLE", "overloaded")
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [e, e], "gemini-3.6-flash": [ok("from 3.6")]})
        r = h.run(Job(prompt="hi"))
        self.assertTrue(r.model == "gemini-3.6-flash")


    def test_gh_1_daily_quota_falls_back(self) -> None:
        """Inputs: a per-day quota error and a fallback success. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        body = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                       "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ApiError(429, "RESOURCE_EXHAUSTED", "quota", body)],
                                  "gemini-3.6-flash": [ok("fallback")]})
        r = h.run(Job(prompt="hi"))
        self.assertTrue(r.model == "gemini-3.6-flash")
        self.assertTrue(h.ledger.quota_used("gemini-3.8-flash")[2] is True)


    def test_gh_1_retryinfo_delay_honoured(self) -> None:
        """Inputs: a quota error containing RetryInfo. Outputs: verified behavior. Errors: assertion failure."""
        body = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "17s"}]}}
        d = classify_http_error(429, "RESOURCE_EXHAUSTED", "rate", body)
        self.assertTrue(d.action is Action.RETRY and d.wait_s == 17.0)


    def test_gh_1_local_limiter_stops_at_rpd(self) -> None:
        """Inputs: requests that reach the local daily allowance. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok(f"a{i}") for i in range(30)],
                                  "gemini-3.6-flash": [], "gemini-3.5-flash-lite": []})
        for i in range(18):                       # 20 RPD x 0.9 safety margin = 18
            h.run(Job(prompt=f"q{i}", chain="research"))
        # Next one: 3.8 out of local allowance; 3.6 and Flash-Lite have empty scripts -> would raise IndexError if called
        h.limiter.ledger.mark_exhausted("gemini-3.6-flash")
        h.limiter.ledger.mark_exhausted("gemini-3.5-flash-lite")
        with self.assertRaises(QuotaExhausted):
            h.run(Job(prompt="one too many"))


    def test_gh_1_rpm_window_waits(self) -> None:
        """Inputs: five requests inside an RPM window. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, clock = self.make(tmp_path, {"gemini-3.8-flash": [ok(f"a{i}") for i in range(6)]})
        for i in range(5):                        # 5 RPM x 0.9 -> 4 per minute, 5th waits
            h.run(Job(prompt=f"q{i}"))
        self.assertTrue(any(s > 50 for s in clock.slept))


    def test_gh_1_max_tokens_lowers_thinking(self) -> None:
        """Inputs: a response truncated by thought tokens. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        trunc = NormalizedResponse("", "MAX_TOKENS", None, {"prompt_tokens": 10, "output_tokens": 0, "thought_tokens": 8000})
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [trunc, ok("done")]})
        h.run(Job(prompt="hi", max_output_tokens=8192))
        self.assertTrue(t.calls[0].thinking_level == "medium" and t.calls[1].thinking_level == "low")


    def test_gh_1_schema_repair_loop(self) -> None:
        """Inputs: a bad verdict followed by a corrected verdict. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        bad = ok('{"verdict": "maybe", "reason": "x"}')
        good = ok('{"verdict": "supported", "reason": "quote says so"}')
        h, t, _ = self.make(tmp_path, {"gemini-3.5-flash-lite": [bad, good]})
        r = h.run(Job(prompt="check", schema="support_verdict", chain="verify"))
        self.assertTrue(r.parsed["verdict"] == "supported")
        self.assertTrue("Your previous answer failed an automatic check" in t.calls[1].prompt)


    def test_gh_1_safety_stop_is_not_retried(self) -> None:
        """Inputs: a safety block followed by the same submitted job. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok("", fr="SAFETY")]})
        for _ in range(2):
            with self.assertRaisesRegex(JobFailed, "needs a person to review"):
                h.run(Job(prompt="x"))
        self.assertTrue(len(t.calls) == 1)


    def test_gh_1_private_blocked_on_free(self) -> None:
        """Inputs: private text and an attempted free-tier override. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {})
        h.cfg = replace(h.cfg, allow_private_on_free=True)
        with self.assertRaises(PolicyBlocked):
            h.run(Job(prompt="client file", data_class="private"))
        self.assertTrue(t.calls == [])
        row = h.ledger.db.execute("SELECT request FROM jobs").fetchone()[0]
        self.assertTrue("client file" not in row)


    def test_gh_1_search_skipped_on_free_tier(self) -> None:
        """Inputs: a free-tier job that requests Search. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {})
        h.cfg = replace(h.cfg, models={name: replace(p, search_on_free=True) for name, p in h.cfg.models.items()})
        with self.assertRaisesRegex(JobFailed, "no model"):
            h.run(Job(prompt="q", use_search=True))
        self.assertTrue(t.calls == [])


    def test_gh_1_idempotent_rerun_costs_nothing(self) -> None:
        """Inputs: two identical jobs and one response. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok("once")]})
        a = h.run(Job(prompt="same"))
        b = h.run(Job(prompt="same"))
        self.assertTrue(b.from_ledger and b.text == "once" and len(t.calls) == 1)


    def test_gh_1_paid_cost_and_param_stripping(self) -> None:
        """Inputs: fixture usage metadata and unsupported sampling settings. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok("x", usage={"prompt_tokens": 1_000_000, "output_tokens": 0,
                                                                       "thought_tokens": 0})]}, tier="paid")
        r = h.run(Job(prompt="p", sampling={"temperature": 0.2}))
        self.assertTrue(abs(r.cost_usd - 0.75) < 1e-9)
        self.assertTrue(t.calls[0].sampling is None)


    def test_gh_1_paid_output_cap_fits_remaining_budget(self) -> None:
        """Inputs: a small daily budget on the paid tier. Outputs: the request's output cap is lowered so its
        worst-case cost fits what is left, and a request that cannot fit is refused before it is sent. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok("short answer")]}, tier="paid")
        h.cfg = replace(h.cfg, daily_budget_usd=0.01)
        profile = h.cfg.models["gemini-3.8-flash"]
        r = h.run(Job(prompt="p"))
        sent = t.calls[0].max_output_tokens
        self.assertTrue(r.ok and sent is not None and sent < profile.max_output)
        self.assertLessEqual(profile.cost_usd(1, sent, 0), 0.01)
        self.assertTrue(any("daily budget" in n for n in r.notes))

        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok("never sent")]}, tier="paid")
        h.cfg = replace(h.cfg, daily_budget_usd=0.002)
        with self.assertRaises(BudgetExceeded):
            h.run(Job(prompt="p"))
        self.assertEqual(t.calls, [])


    def test_gh_1_prompt_over_minute_token_allowance_is_refused(self) -> None:
        """Inputs: a prompt larger than every chain model's tokens-per-minute allowance. Outputs: a size error
        before any request is sent, instead of waiting and retrying a request that can never fit. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, clock = self.make(tmp_path, {})
        with self.assertRaises(TooLarge) as caught:
            h.run(Job(prompt="x" * 1_000_000))
        self.assertIn("split the job", str(caught.exception))
        self.assertEqual(t.calls, [])
        self.assertEqual(clock.slept, [])


    def test_gh_1_quote_matching(self) -> None:
        """Inputs: a real quote, a near match and fabricated words. Outputs: verified behavior. Errors: assertion failure."""
        page = html_to_text("<html><body><p>A tenant may end a periodic tenancy by giving the landlord "
                            "notice to end the tenancy.</p><script>x=1</script></body></html>")
        self.assertTrue(find_quote("may end a periodic tenancy by giving the landlord notice", page)[0] == "verified")
        self.assertTrue(find_quote("may end a periodic tenancy by giving landlord notice", page)[0] == "near_match")
        self.assertTrue(find_quote("the landlord must pay damages", page)[0] == "quote_not_found")


    def test_gh_1_research_pipeline_flags_fabricated_quote(self) -> None:
        """Inputs: two citations including a fabricated quote. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        answer = {"question": "q", "answer": "a", "gaps": [], "findings": [
            {"claim": "real", "source_url": "https://www.bclaws.gov.bc.ca/x", "quote": "notice to end the tenancy",
             "jurisdiction": "BC", "confidence": "high"},
            {"claim": "made up", "source_url": "https://example.com/y", "quote": "words that are not there",
             "jurisdiction": "BC", "confidence": "high"}]}
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok(json.dumps(answer))],
                                  "gemini-3.5-flash-lite": [ok('{"verdict":"supported","reason":"r"}')]})
        pages = {"https://www.bclaws.gov.bc.ca/x": Fetched("https://www.bclaws.gov.bc.ca/x", 200, "give notice to end the tenancy"),
                 "https://example.com/y": Fetched("https://example.com/y", 200, "something else entirely")}
        rep = research(h, "q", use_search=False, fetch=lambda u: pages[u])
        st = {c["claim"]: (c["status"], c["trusted"], c["support"]) for c in rep["citations"]}
        self.assertTrue(st["real"] == ("verified", True, "supported"))
        self.assertTrue(st["made up"][0] == "quote_not_found")
        self.assertTrue(rep["status"] == "needs_human_review")


    def test_gh_1_research_cost_includes_support_checks(self) -> None:
        """Inputs: a paid research run with one verified citation and its support check. Outputs: the report's
        cost is research plus support check, matching the ledger. Errors: assertion failure."""
        tmp_path = self._temp_path()
        answer = {"question": "q", "answer": "a", "gaps": [], "findings": [
            {"claim": "real", "source_url": "https://www.bclaws.gov.bc.ca/x", "quote": "notice to end the tenancy",
             "jurisdiction": "BC", "confidence": "high"}]}
        usage = {"prompt_tokens": 100, "output_tokens": 50, "thought_tokens": 0}
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok(json.dumps(answer), usage=usage)],
                                       "gemini-3.5-flash-lite": [ok('{"verdict":"supported","reason":"r"}', usage=usage)]},
                            tier="paid")
        pages = {"https://www.bclaws.gov.bc.ca/x": Fetched("https://www.bclaws.gov.bc.ca/x", 200, "give notice to end the tenancy")}
        rep = research(h, "q", use_search=False, fetch=lambda u: pages[u])
        ledger_total = h.ledger.db.execute("SELECT COALESCE(SUM(cost_usd),0) FROM attempts").fetchone()[0]
        self.assertGreater(rep["support_check_cost_usd"], 0)
        self.assertAlmostEqual(rep["cost_usd"], rep["research_cost_usd"] + rep["support_check_cost_usd"])
        self.assertAlmostEqual(rep["cost_usd"], ledger_total)


    def test_gh_1_truncation_at_model_maximum_does_not_shrink_the_cap(self) -> None:
        """Inputs: a job with no output cap whose answer is cut at the model's maximum. Outputs: the harness moves
        to the next model instead of retrying with a smaller cap. Errors: assertion failure."""
        tmp_path = self._temp_path()
        h, t, _ = self.make(tmp_path, {})
        top = h.cfg.models["gemini-3.8-flash"].max_output
        cut = NormalizedResponse("x", "MAX_TOKENS", None, {"prompt_tokens": 10, "output_tokens": top, "thought_tokens": 0})
        t.script = {"gemini-3.8-flash": [cut], "gemini-3.6-flash": [ok("whole answer")]}
        r = h.run(Job(prompt="hi"))
        self.assertEqual(r.model, "gemini-3.6-flash")
        self.assertEqual([c.max_output_tokens for c in t.calls if c.model == "gemini-3.8-flash"], [None])


    def test_gh_1_chunker_respects_budget(self) -> None:
        """Inputs: a multi-paragraph document and token budget. Outputs: verified behavior. Errors: assertion failure."""
        text = "\n\n".join(f"Paragraph {i} " + "word " * 300 for i in range(40))
        budget = 2000
        chunks = split_text(text, budget)
        self.assertTrue(all(c.tokens <= budget for c in chunks) and len(chunks) > 5)
        self.assertTrue(chunks[0].start == 0 and chunks[-1].end == len(text))
        self.assertTrue(plan_budget(1_048_576) > 200_000)


    def test_gh_1_source_urls_path_works_on_free_tier(self) -> None:
        """Inputs: a free-tier question with a fetched source. Outputs: verified behavior. Errors: assertion failure."""
        tmp_path = self._temp_path()
        answer = {"question": "q", "answer": "a", "gaps": [], "findings": [
            {"claim": "c", "source_url": "https://www2.gov.bc.ca/p", "quote": "one clear month",
             "jurisdiction": "BC", "confidence": "high"}]}
        h, t, _ = self.make(tmp_path, {"gemini-3.8-flash": [ok(json.dumps(answer))],
                                  "gemini-3.5-flash-lite": [ok('{"verdict":"supported","reason":"r"}')]})
        pages = {"https://www2.gov.bc.ca/p": Fetched("https://www2.gov.bc.ca/p", 200, "Give at least one clear month of notice.")}
        rep = research(h, "q", source_urls=["https://www2.gov.bc.ca/p"], fetch=lambda u: pages[u])
        self.assertTrue("SOURCE URL: https://www2.gov.bc.ca/p" in t.calls[0].prompt and t.calls[0].use_search is False)
        self.assertTrue(rep["status"] == "checked")

    def test_gh_1_rest_request_and_response(self) -> None:
        """Inputs: four model names and a recorded REST response. Outputs: verified behavior. Errors: assertion failure."""
        recorded = {
            "candidates": [{
                "content": {"parts": [{"text": "hidden", "thought": True}, {"text": "visible"}]},
                "finishReason": "STOP",
                "groundingMetadata": {
                    "webSearchQueries": ["sample"],
                    "groundingChunks": [{"web": {"uri": "https://example.com/source", "title": "Example"}}],
                    "groundingSupports": [{"segment": {"startIndex": 0, "endIndex": 7, "text": "visible"},
                                           "groundingChunkIndices": [0]}],
                },
                "urlContextMetadata": {"urlMetadata": [
                    {"retrievedUrl": "https://example.com/source", "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_SUCCESS"},
                ]},
            }],
            "usageMetadata": {"promptTokenCount": 19, "candidatesTokenCount": 7, "thoughtsTokenCount": 5,
                              "toolUsePromptTokenCount": 3, "cachedContentTokenCount": 2},
            "modelVersion": "fixture-version",
        }
        schema = build_json_schema(ResearchAnswer)

        def open_fixture(request: url_request, *, timeout: int) -> io.BytesIO:
            """Inputs: request and timeout. Outputs: recorded REST response stream. Errors: malformed request fails assertions."""
            self.assertEqual(request.full_url, endpoint)
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("X-goog-api-key"), "fixture-only")
            self.assertEqual(request.get_header("Content-type"), "application/json")
            self.assertEqual(timeout, 12)
            body = json.loads(request.data)
            self.assertEqual(body["contents"], [{"parts": [{"text": "Question"}]}])
            self.assertEqual(body["systemInstruction"], {"parts": [{"text": "Instructions"}]})
            self.assertEqual(body["tools"], [{"googleSearch": {}}, {"urlContext": {}}])
            self.assertEqual(body["generationConfig"], generation)
            return io.BytesIO(json.dumps(recorded).encode())

        with patch.dict(os.environ, {"GEMINI_API_KEY": "fixture-only"}, clear=True):
            for model in ("gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash", "gemini-4-argon"):
                with self.subTest(model=model):
                    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                    generation = {"thinkingConfig": {"thinkingLevel": "HIGH"}, "maxOutputTokens": 256,
                                  "responseMimeType": "application/json", "responseJsonSchema": schema}
                    if model == "gemini-3.5-flash-lite":
                        generation.update(temperature=0.2, topP=0.5, topK=4)
                    transport = GenerateContentTransport(opener=open_fixture)
                    response = transport.generate(Request(
                        model, "Question", system="Instructions", max_output_tokens=256, thinking_level="high",
                        json_schema=schema, use_search=True, use_url_context=True, timeout_s=12,
                        sampling={"temperature": 0.2, "top_p": 0.5, "top_k": 4},
                    ))
                    self.assertEqual(response.text, "visible")
                    self.assertEqual(response.finish_reason, "STOP")
                    self.assertEqual(response.model_version, "fixture-version")
                    self.assertEqual(response.usage, {"prompt_tokens": 19, "output_tokens": 7, "thought_tokens": 5,
                                                      "tool_tokens": 3, "cached_tokens": 2})
                    self.assertEqual(response.grounding["supports"][0]["chunks"], [0])
                    self.assertEqual(response.url_context[0]["url"], "https://example.com/source")

    def test_gh_1_rest_errors(self) -> None:
        """Inputs: a recorded HTTP error, connection failures and a missing key. Outputs: verified behavior. Errors: assertion failure."""
        request = Request("gemini-3.8-flash", "test")
        details = {"error": {"status": "RESOURCE_EXHAUSTED", "message": "wait", "details": [
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "17s"},
        ]}}
        errors = [
            (HTTPError("https://example.com", 429, "quota", {}, io.BytesIO(json.dumps(details).encode())), 429),
            (URLError(TimeoutError()), 504),
            (URLError(ConnectionError()), 503),
        ]
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fixture-only"}, clear=True):
            for problem, code in errors:
                with self.subTest(code=code), patch("urllib.request.urlopen", side_effect=AssertionError):
                    def open_failure(*args: object, **kwargs: object) -> io.BytesIO:
                        """Inputs: request arguments. Outputs: none. Errors: scripted HTTP or connection exception."""
                        raise problem

                    with self.assertRaises(ApiError) as captured:
                        GenerateContentTransport(opener=open_failure).generate(request)
                    self.assertEqual(captured.exception.code, code)
                    if code == 429:
                        self.assertEqual(captured.exception.details, details)
                        self.assertEqual(captured.exception.status, "RESOURCE_EXHAUSTED")
                        self.assertEqual(captured.exception.message, "wait")
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "unused-fixture"}, clear=True):
            with self.assertRaisesRegex(ApiError, "GEMINI_API_KEY"):
                GenerateContentTransport(opener=self.fail).generate(request)

    def test_gh_1_validation_returns_limit_errors(self) -> None:
        """Inputs: an answer with invalid fields and excessive list lengths. Outputs: verified behavior. Errors: assertion failure."""
        finding = {"claim": "A claim", "source_url": "file:///page", "quote": "word " * 81,
                   "jurisdiction": "n/a", "confidence": "uncertain"}
        data = {"question": "q", "answer": "a", "findings": [finding] + [None] * 20, "gaps": ["gap"] * 11}
        parsed, errors = validate_schema(data, ResearchAnswer)
        self.assertIsNone(parsed)
        for expected in ("at most 20 items", "at most 10 items", "max 80", "source_url", "confidence"):
            self.assertTrue(any(expected in error for error in errors), errors)

    def test_gh_1_stop_errors_during_support_check(self) -> None:
        """Inputs: fatal HTTP responses from the support model. Outputs: verified behavior. Errors: assertion failure."""
        answer = {"question": "q", "answer": "a", "findings": [
            {"claim": "c", "source_url": "https://www.gov.bc.ca/a", "quote": "copy this text",
             "jurisdiction": "n/a", "confidence": "high"},
        ], "gaps": []}
        for index, (code, message, expected) in enumerate([
            (402, "no credit", BudgetExceeded), (403, "denied", StopAll),
            (429, "spending cap", BudgetExceeded), (400, "free tier unavailable", StopAll),
        ]):
            ledger_folder = self._temp_path() / str(index)
            h, t, _ = self.make(ledger_folder, {
                "gemini-3.8-flash": [ok(json.dumps(answer))],
                "gemini-3.5-flash-lite": [ApiError(code, None, message)],
            })
            with self.subTest(code=code), self.assertRaises(expected):
                research(h, "q", use_search=False, fetch=lambda url: Fetched(url, 200, "copy this text"))
            self.assertEqual(len(t.calls), 2)

    def test_gh_1_review_when_evidence_is_inexact_or_unchecked(self) -> None:
        """Inputs: a near match and an exact quote with no support check. Outputs: verified behavior. Errors: assertion failure."""
        answer = {"question": "q", "answer": "a", "findings": [
            {"claim": "c", "source_url": "https://www.gov.bc.ca/a",
             "quote": "may end a periodic tenancy by giving landlord notice",
             "jurisdiction": "n/a", "confidence": "high"},
        ], "gaps": []}
        h, _, _ = self.make(self._temp_path(), {
            "gemini-3.8-flash": [ok(json.dumps(answer))],
            "gemini-3.5-flash-lite": [ok('{"verdict":"supported","reason":"r"}')],
        })
        near = research(h, "q", use_search=False, fetch=lambda url: Fetched(
            url, 200, "may end a periodic tenancy by giving the landlord notice",
        ))
        self.assertEqual(near["citations"][0]["status"], "near_match")
        self.assertEqual(near["status"], "needs_human_review")
        unchecked = research(h, "q", use_search=False, support_check=False, fetch=lambda url: Fetched(
            url, 200, answer["findings"][0]["quote"],
        ))
        self.assertEqual(unchecked["citations"][0]["status"], "verified")
        self.assertEqual(unchecked["status"], "needs_human_review")


if __name__ == "__main__":
    unittest.main()
