"""Offline tests: no API key, no network. Run:  python -m pytest -q   (or  python tests/test_harness.py)"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from harness import GeminiHarness, Job, PolicyBlocked, QuotaExhausted, load_config  # noqa: E402
from harness.chunker import plan_budget, split_text  # noqa: E402
from harness.errors import Action, classify_http_error  # noqa: E402
from harness.research import research  # noqa: E402
from harness.transport import ApiError, NormalizedResponse  # noqa: E402
from harness.verify import Fetched, find_quote, html_to_text  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def sleep(self, s):
        self.slept.append(s)
        self.t += s

    def now(self):
        return self.t


class FakeTransport:
    """Plays back a script of responses/errors per model."""

    def __init__(self, script: dict[str, list]):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list = []

    def generate(self, req):
        self.calls.append(req)
        item = self.script[req.model].pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def count_tokens(self, model, text):
        return len(text) // 4


def ok(text, fr="STOP", usage=None, grounding=None):
    return NormalizedResponse(text, fr, None, usage or {"prompt_tokens": 100, "output_tokens": 50}, grounding or {})


def make(tmp_path, script, tier="free"):
    cfg = load_config(ROOT / "config.toml")
    object.__setattr__(cfg, "ledger_path", tmp_path / "ledger.sqlite")
    object.__setattr__(cfg, "tier", tier)
    clock = FakeClock()
    t = FakeTransport(script)
    h = GeminiHarness(cfg, t, sleep=clock.sleep, rng=lambda: 0.5, clock=clock.now)
    return h, t, clock


def test_retry_503_then_success(tmp_path):
    h, t, clock = make(tmp_path, {"gemini-3.8-flash": [ApiError(503, "UNAVAILABLE", "overloaded"), ok("hello")]})
    r = h.run(Job(prompt="hi"))
    assert r.ok and r.text == "hello" and r.model == "gemini-3.8-flash"
    assert len(clock.slept) == 1 and r.attempts == 2


def test_overload_switches_model(tmp_path):
    e = ApiError(503, "UNAVAILABLE", "overloaded")
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [e, e], "gemini-3.6-flash": [ok("from 3.6")]})
    r = h.run(Job(prompt="hi"))
    assert r.model == "gemini-3.6-flash"


def test_daily_quota_falls_back(tmp_path):
    body = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                   "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [ApiError(429, "RESOURCE_EXHAUSTED", "quota", body)],
                              "gemini-3.6-flash": [ok("fallback")]})
    r = h.run(Job(prompt="hi"))
    assert r.model == "gemini-3.6-flash"
    assert h.ledger.quota_used("gemini-3.8-flash")[2] is True   # marked exhausted for the day


def test_retryinfo_delay_honoured():
    body = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "17s"}]}}
    d = classify_http_error(429, "RESOURCE_EXHAUSTED", "rate", body)
    assert d.action is Action.RETRY and d.wait_s == 17.0


def test_local_limiter_stops_at_rpd(tmp_path):
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [ok(f"a{i}") for i in range(30)],
                              "gemini-3.6-flash": [], "gemini-3.5-flash-lite": []})
    for i in range(18):                       # 20 RPD x 0.9 safety margin = 18
        h.run(Job(prompt=f"q{i}", chain="research"))
    # Next one: 3.8 out of local allowance; 3.6 and Flash-Lite have empty scripts -> would raise IndexError if called
    h.limiter.ledger.mark_exhausted("gemini-3.6-flash")
    h.limiter.ledger.mark_exhausted("gemini-3.5-flash-lite")
    try:
        h.run(Job(prompt="one too many"))
        raise AssertionError("expected QuotaExhausted")
    except QuotaExhausted:
        pass


def test_rpm_window_waits(tmp_path):
    h, t, clock = make(tmp_path, {"gemini-3.8-flash": [ok(f"a{i}") for i in range(6)]})
    for i in range(5):                        # 5 RPM x 0.9 -> 4 per minute, 5th waits
        h.run(Job(prompt=f"q{i}"))
    assert any(s > 50 for s in clock.slept)


def test_max_tokens_lowers_thinking(tmp_path):
    trunc = NormalizedResponse("", "MAX_TOKENS", None, {"prompt_tokens": 10, "output_tokens": 0, "thought_tokens": 8000})
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [trunc, ok("done")]})
    h.run(Job(prompt="hi", max_output_tokens=8192))
    assert t.calls[0].thinking_level == "medium" and t.calls[1].thinking_level == "low"


def test_schema_repair_loop(tmp_path):
    bad = ok('{"verdict": "maybe", "reason": "x"}')
    good = ok('{"verdict": "supported", "reason": "quote says so"}')
    h, t, _ = make(tmp_path, {"gemini-3.5-flash-lite": [bad, good]})
    r = h.run(Job(prompt="check", schema="support_verdict", chain="verify"))
    assert r.parsed["verdict"] == "supported"
    assert "Your previous answer failed an automatic check" in t.calls[1].prompt


def test_safety_stop_is_not_retried(tmp_path):
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [ok("", fr="SAFETY")]})
    try:
        h.run(Job(prompt="x"))
        raise AssertionError("expected JobFailed")
    except Exception as e:
        assert "needs a person to review" in str(e)
    assert len(t.calls) == 1


def test_private_blocked_on_free(tmp_path):
    h, t, _ = make(tmp_path, {})
    try:
        h.run(Job(prompt="client file", data_class="private"))
        raise AssertionError("expected PolicyBlocked")
    except PolicyBlocked:
        pass
    assert t.calls == []
    row = h.ledger.db.execute("SELECT request FROM jobs").fetchone()[0]
    assert "client file" not in row          # private text never stored


def test_search_skipped_on_free_tier(tmp_path):
    h, t, _ = make(tmp_path, {})
    try:
        h.run(Job(prompt="q", use_search=True))
        raise AssertionError("expected failure: no model allows search on free")
    except Exception as e:
        assert "no model" in str(e) or "chain" in str(e)
    assert t.calls == []


def test_idempotent_rerun_costs_nothing(tmp_path):
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [ok("once")]})
    a = h.run(Job(prompt="same"))
    b = h.run(Job(prompt="same"))
    assert b.from_ledger and b.text == "once" and len(t.calls) == 1


def test_paid_cost_and_param_stripping(tmp_path):
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [ok("x", usage={"prompt_tokens": 1_000_000, "output_tokens": 0,
                                                                   "thought_tokens": 0})]}, tier="paid")
    r = h.run(Job(prompt="p", sampling={"temperature": 0.2}))
    assert abs(r.cost_usd - 0.75) < 1e-9
    assert t.calls[0].sampling is None       # 3.8 Flash ignores temperature: not sent


def test_quote_matching():
    page = html_to_text("<html><body><p>A tenant may end a periodic tenancy by giving the landlord "
                        "notice to end the tenancy.</p><script>x=1</script></body></html>")
    assert find_quote("may end a periodic tenancy by giving the landlord notice", page)[0] == "verified"
    assert find_quote("may end a periodic tenancy by giving landlord notice", page)[0] == "near_match"
    assert find_quote("the landlord must pay damages", page)[0] == "quote_not_found"


def test_research_pipeline_flags_fabricated_quote(tmp_path):
    answer = {"question": "q", "answer": "a", "gaps": [], "findings": [
        {"claim": "real", "source_url": "https://www.bclaws.gov.bc.ca/x", "quote": "notice to end the tenancy",
         "jurisdiction": "BC", "confidence": "high"},
        {"claim": "made up", "source_url": "https://example.com/y", "quote": "words that are not there",
         "jurisdiction": "BC", "confidence": "high"}]}
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [ok(json.dumps(answer))],
                              "gemini-3.5-flash-lite": [ok('{"verdict":"supported","reason":"r"}')]})
    pages = {"https://www.bclaws.gov.bc.ca/x": Fetched("https://www.bclaws.gov.bc.ca/x", 200, "give notice to end the tenancy"),
             "https://example.com/y": Fetched("https://example.com/y", 200, "something else entirely")}
    rep = research(h, "q", use_search=False, fetch=lambda u: pages[u])
    st = {c["claim"]: (c["status"], c["trusted"], c["support"]) for c in rep["citations"]}
    assert st["real"] == ("verified", True, "supported")
    assert st["made up"][0] == "quote_not_found"
    assert rep["status"] == "needs_human_review"


def test_chunker_respects_budget():
    text = "\n\n".join(f"Paragraph {i} " + "word " * 300 for i in range(40))
    budget = 2000
    chunks = split_text(text, budget)
    assert all(c.tokens <= budget for c in chunks) and len(chunks) > 5
    assert chunks[0].start == 0 and chunks[-1].end == len(text)
    assert plan_budget(1_048_576) > 200_000


def test_source_urls_path_works_on_free_tier(tmp_path):
    answer = {"question": "q", "answer": "a", "gaps": [], "findings": [
        {"claim": "c", "source_url": "https://www2.gov.bc.ca/p", "quote": "one clear month",
         "jurisdiction": "BC", "confidence": "high"}]}
    h, t, _ = make(tmp_path, {"gemini-3.8-flash": [ok(json.dumps(answer))],
                              "gemini-3.5-flash-lite": [ok('{"verdict":"supported","reason":"r"}')]})
    pages = {"https://www2.gov.bc.ca/p": Fetched("https://www2.gov.bc.ca/p", 200, "Give at least one clear month of notice.")}
    rep = research(h, "q", source_urls=["https://www2.gov.bc.ca/p"], fetch=lambda u: pages[u])
    assert "SOURCE URL: https://www2.gov.bc.ca/p" in t.calls[0].prompt and t.calls[0].use_search is False
    assert rep["status"] == "checked"


if __name__ == "__main__":
    import tempfile
    import inspect
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                if "tmp_path" in inspect.signature(fn).parameters:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("ok  ", name)
            except Exception as e:
                failed += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if failed else 0)
