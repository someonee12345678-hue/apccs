"""Gemini research, quota accounting and citation verification.

Inputs: research jobs, model profiles and source pages. Outputs: results, citation reports and SQLite records. Errors: harness, configuration and storage errors.
"""
from __future__ import annotations

import difflib
import enum
import hashlib
import html
import json
import os
import random
import re
import time
import unicodedata
from collections import Counter, deque
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, get_args, get_origin, get_type_hints
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, Request as url_request, build_opener, urlopen
from zoneinfo import ZoneInfo

# A7 readability gate: new modules write through the repo's reviewed helpers rather than
# opening files or databases at a dynamic path themselves (same pattern as apccs2_traces).
from apccs_genesis import _connect as open_sqlite_file
from apccs_q1_part3 import _b31_write_atomic as atomic_replace

DEFAULT_CONFIG = Path(__file__).with_suffix(".json")
DEFAULT_OUTPUT = Path.home() / ".apccs" / "gemini"
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True)
class Limits:
    rpm: int
    tpm: int
    rpd: int

    @property
    def available(self) -> bool:
        """Inputs: model limits. Outputs: whether request allowances are positive. Errors: none."""
        return self.rpd > 0 and self.rpm > 0


@dataclass(frozen=True)
class ModelProfile:
    name: str
    max_input: int
    max_output: int
    sampling_params: bool
    thinking_levels: tuple[str, ...]
    default_thinking: str
    price_in: float
    price_out: float
    search_on_free: bool
    search_on_paid: bool
    limits: dict[str, Limits]

    def limits_for(self, tier: str) -> Limits:
        """Inputs: a tier name. Outputs: its limits or zero allowance. Errors: none."""
        return self.limits.get(tier, Limits(0, 0, 0))

    def search_allowed(self, tier: str) -> bool:
        """Inputs: a tier name. Outputs: whether paid-tier grounding is enabled. Errors: none."""
        return tier == "paid" and self.search_on_paid

    def cost_usd(self, prompt_tokens: int, output_tokens: int, thought_tokens: int) -> float:
        # Thinking tokens are billed as output tokens.
        """Inputs: prompt, response and thought token counts. Outputs: estimated dollar cost. Errors: none."""
        return (prompt_tokens * self.price_in + (output_tokens + thought_tokens) * self.price_out) / 1_000_000

    def lower_thinking(self, level: str | None) -> str | None:
        """One step down the thinking ladder, or None if already at the bottom.

        Inputs: a thinking level or the default. Outputs: the next lower level or None. Errors: none.
        """
        lvl = level or self.default_thinking
        if lvl not in self.thinking_levels:
            return self.thinking_levels[0]
        i = self.thinking_levels.index(lvl)
        return self.thinking_levels[i - 1] if i > 0 else None


@dataclass(frozen=True)
class HarnessConfig:
    tier: str
    ledger_path: Path
    results_dir: Path
    daily_budget_usd: float
    timeout_s: int
    max_attempts_per_model: int
    backoff_base_s: float
    backoff_max_s: float
    overload_switch_after: int
    max_repair_passes: int
    allow_private_on_free: bool
    store: bool
    quota_timezone: str
    chains: dict[str, list[str]]
    models: dict[str, ModelProfile]
    trusted_domains: tuple[str, ...] = field(default_factory=tuple)
    fuzzy_threshold: float = 0.9
    fetch_timeout_s: int = 30
    user_agent: str = "research-harness/0.1"

    def chain(self, name: str) -> list[ModelProfile]:
        """Inputs: a fallback chain name. Outputs: ordered model profiles. Errors: KeyError for an undefined chain or profile."""
        if name not in self.chains:
            raise KeyError(f"unknown chain {name!r}; known: {sorted(self.chains)}")
        missing = [m for m in self.chains[name] if m not in self.models]
        if missing:
            raise KeyError(f"chain {name!r} names models with no profile: {missing}")
        return [self.models[m] for m in self.chains[name]]


def load_config(path: str | Path = DEFAULT_CONFIG) -> HarnessConfig:
    """Inputs: a JSON configuration path. Outputs: typed harness settings. Errors: unreadable files or invalid configuration."""
    path = Path(path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    base = path.parent
    h = raw["harness"]
    if path.resolve() == DEFAULT_CONFIG.resolve():
        ledger_path = DEFAULT_OUTPUT / Path(h["ledger_path"]).name
        results_dir = DEFAULT_OUTPUT / Path(h["results_dir"]).name
    else:
        ledger_path = base / h["ledger_path"]
        results_dir = base / h["results_dir"]
    if h["tier"] not in ("free", "paid"):
        raise ValueError("harness.tier must be 'free' or 'paid'")
    models = {}
    for name, m in raw["models"].items():
        models[name] = ModelProfile(
            name=name,
            max_input=int(m["max_input"]),
            max_output=int(m["max_output"]),
            sampling_params=bool(m["sampling_params"]),
            thinking_levels=tuple(m["thinking_levels"]),
            default_thinking=m["default_thinking"],
            price_in=float(m["price_in"]),
            price_out=float(m["price_out"]),
            search_on_free=bool(m.get("search_on_free", False)),
            search_on_paid=bool(m.get("search_on_paid", True)),
            limits={t: Limits(int(v["rpm"]), int(v["tpm"]), int(v["rpd"])) for t, v in m["limits"].items()},
        )
    v = raw.get("verify", {})
    return HarnessConfig(
        tier=h["tier"],
        ledger_path=ledger_path,
        results_dir=results_dir,
        daily_budget_usd=float(h["daily_budget_usd"]),
        timeout_s=int(h["timeout_s"]),
        max_attempts_per_model=int(h["max_attempts_per_model"]),
        backoff_base_s=float(h["backoff_base_s"]),
        backoff_max_s=float(h["backoff_max_s"]),
        overload_switch_after=int(h["overload_switch_after"]),
        max_repair_passes=int(h["max_repair_passes"]),
        allow_private_on_free=bool(h["allow_private_on_free"]),
        store=bool(h["store"]),
        quota_timezone=h["quota_timezone"],
        chains={k: list(vv) for k, vv in raw["chains"].items()},
        models=models,
        trusted_domains=tuple(v.get("trusted_domains", ())),
        fuzzy_threshold=float(v.get("fuzzy_threshold", 0.9)),
        fetch_timeout_s=int(v.get("fetch_timeout_s", 30)),
        user_agent=v.get("user_agent", "research-harness/0.1"),
    )


class Action(enum.Enum):
    RETRY = "retry"                # same model, after a wait
    NEXT_MODEL = "next_model"      # this model can't do it now; try the next in the chain
    STOP_JOB = "stop_job"          # this job can't succeed by retrying; record and stop
    STOP_ALL = "stop_all"          # nothing should run (budget, auth, billing)


@dataclass
class Decision:
    action: Action
    reason: str
    wait_s: float | None = None    # server-suggested wait (RetryInfo), if any


class HarnessError(Exception):
    """Base for errors the harness raises to its caller."""


class PolicyBlocked(HarnessError):
    """The harness refused to send this request (e.g. private data on the free tier)."""


class BudgetExceeded(HarnessError):
    """Daily spend cap reached, or Google's spending cap hit."""


class QuotaExhausted(HarnessError):
    """Every model in the chain is out of daily quota."""


class TooLarge(HarnessError):
    """Prompt is larger than the model's input window: chunk it first."""


class JobFailed(HarnessError):
    def __init__(self, reason: str, attempts: int):
        super().__init__(reason)
        self.reason = reason
        self.attempts = attempts


_DURATION = re.compile(r"^(\d+(?:\.\d+)?)s$")


def _error_details(body: dict | None) -> list:
    error = body.get("error") if isinstance(body, dict) else None
    entries = error.get("details") if isinstance(error, dict) else None
    return entries if isinstance(entries, list) else []


def _retry_delay(details: dict | None) -> float | None:
    """Pull google.rpc.RetryInfo.retryDelay ('17s') out of an error body."""
    for d in _error_details(details):
        if isinstance(d, dict) and str(d.get("@type")).endswith("RetryInfo"):
            m = _DURATION.match(str(d.get("retryDelay", "")))
            if m:
                return float(m.group(1))
    return None


def _quota_ids(details: dict | None) -> list[str]:
    ids: list[str] = []
    for d in _error_details(details):
        if isinstance(d, dict) and str(d.get("@type")).endswith("QuotaFailure"):
            violations = d.get("violations")
            if isinstance(violations, list):
                ids.extend(str(v.get("quotaId") or v.get("quotaMetric") or "")
                           for v in violations if isinstance(v, dict))
    return ids


def classify_http_error(code: int, status: str | None, message: str | None, details: dict | None) -> Decision:
    """Map an HTTP error from the API to an action.

    Inputs: HTTP status and Google error fields. Outputs: action, reason and optional retry delay. Errors: none for API errors.
    """
    msg = str(message or "").lower()
    wait = _retry_delay(details)
    qids = " ".join(_quota_ids(details)).lower()

    if code == 429:
        if "spending cap" in msg or "spend" in qids:
            return Decision(Action.STOP_ALL, "spending cap reached (429)")
        if "limit: 0" in msg:
            return Decision(Action.NEXT_MODEL, "model has no allowance on this tier (limit: 0)")
        if "perday" in qids or "per day" in msg or "requestsperday" in msg:
            return Decision(Action.NEXT_MODEL, "daily quota used up for this model (resets midnight Pacific)")
        return Decision(Action.RETRY, "per-minute rate limit (429)", wait)
    if code == 402:
        return Decision(Action.STOP_ALL, "prepay credit balance is $0 (402); do not retry")
    if code == 403:
        return Decision(Action.STOP_ALL, f"permission denied (403): key, billing or project problem: {message}")
    if code == 400:
        if "free tier" in msg or status == "FAILED_PRECONDITION":
            return Decision(Action.STOP_ALL, "free tier not available here; billing needed (400)")
        if "too many states" in msg or "schema" in msg:
            return Decision(Action.STOP_JOB, "schema too complex for constrained decoding (400): simplify it")
        if "temperature" in msg or "top_p" in msg or "top_k" in msg or "thinking" in msg:
            return Decision(Action.NEXT_MODEL, f"parameter not supported by this model (400): {message}")
        return Decision(Action.STOP_JOB, f"bad request (400): {message}")
    if code == 404:
        return Decision(Action.NEXT_MODEL, f"model or file not found (404): {message}")
    if code in (408, 499, 500, 504):
        return Decision(Action.RETRY, f"transient server error ({code})", wait)
    if code == 503:
        return Decision(Action.RETRY, "model overloaded (503)", wait)
    if 500 <= code < 600:
        return Decision(Action.RETRY, f"server error ({code})", wait)
    return Decision(Action.STOP_JOB, f"unexpected HTTP {code}: {message}")


# Finish reasons (google.genai.types.FinishReason) -> what to do with the answer.
FINISH_RETRY = {"MALFORMED_FUNCTION_CALL", "MALFORMED_RESPONSE", "MISSING_THOUGHT_SIGNATURE",
                "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS", "OTHER", "FINISH_REASON_UNSPECIFIED"}
FINISH_BLOCKED = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "MODEL_ARMOR", "LANGUAGE"}


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id      TEXT PRIMARY KEY,
  idem_key    TEXT UNIQUE,
  kind        TEXT,
  chain       TEXT,
  data_class  TEXT,
  status      TEXT,          -- queued | running | done | failed | blocked
  created_at  REAL,
  updated_at  REAL,
  model_used  TEXT,
  attempts    INTEGER DEFAULT 0,
  cost_usd    REAL DEFAULT 0,
  request     TEXT,          -- JSON (prompt text omitted for private jobs)
  result      TEXT,          -- JSON
  error       TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id         TEXT,
  model          TEXT,
  attempt_no     INTEGER,
  started_at     REAL,
  ended_at       REAL,
  outcome        TEXT,       -- ok | retry | next_model | stop_job | stop_all | invalid | repair
  http_code      INTEGER,
  finish_reason  TEXT,
  prompt_tokens  INTEGER,
  output_tokens  INTEGER,
  thought_tokens INTEGER,
  tool_tokens    INTEGER,
  cost_usd       REAL,
  detail         TEXT
);
CREATE TABLE IF NOT EXISTS quota (
  model         TEXT,
  day_pt        TEXT,        -- YYYY-MM-DD in Pacific time (Google's reset clock)
  requests      INTEGER DEFAULT 0,
  input_tokens  INTEGER DEFAULT 0,
  exhausted     INTEGER DEFAULT 0,
  PRIMARY KEY (model, day_pt)
);
CREATE TABLE IF NOT EXISTS citations (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id       TEXT,
  claim        TEXT,
  url          TEXT,
  final_url    TEXT,
  http_status  INTEGER,
  trusted      INTEGER,
  quote        TEXT,
  status       TEXT,         -- verified | near_match | quote_not_found | fetch_failed | no_quote
  score        REAL,
  support      TEXT,         -- supported | partial | unsupported | unchecked
  checked_at   REAL
);
CREATE INDEX IF NOT EXISTS attempts_job ON attempts(job_id);
"""


class Ledger:
    def __init__(self, path: str | Path, tz: str = "America/Los_Angeles"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = open_sqlite_file(self.path)   # sets row_factory to sqlite3.Row
        self.db.executescript(SCHEMA)
        self.tz = ZoneInfo(tz)

    # ------------------------------------------------------------ time
    def day_pt(self, now: float | None = None) -> str:
        """Inputs: an optional Unix timestamp. Outputs: quota day in the configured timezone. Errors: invalid timestamps."""
        return datetime.fromtimestamp(time.time() if now is None else now, self.tz).strftime("%Y-%m-%d")

    # ------------------------------------------------------------ jobs
    def find_done(self, idem_key: str) -> dict | None:
        """Inputs: an idempotency key. Outputs: a completed job or None. Errors: SQLite errors."""
        row = self.db.execute("SELECT * FROM jobs WHERE idem_key=? AND status='done'", (idem_key,)).fetchone()
        return dict(row) if row else None

    def find_by_idem(self, idem_key: str) -> dict | None:
        """Inputs: an idempotency key. Outputs: any matching job or None. Errors: SQLite errors."""
        row = self.db.execute("SELECT * FROM jobs WHERE idem_key=?", (idem_key,)).fetchone()
        return dict(row) if row else None

    def start_job(self, job_id: str, idem_key: str, kind: str, chain: str, data_class: str, request: dict) -> None:
        """Inputs: job identifiers and request metadata. Outputs: a running ledger entry. Errors: SQLite or JSON errors."""
        now = time.time()
        self.db.execute(
            "INSERT INTO jobs(job_id,idem_key,kind,chain,data_class,status,created_at,updated_at,request) "
            "VALUES(?,?,?,?,?,'running',?,?,?) "
            "ON CONFLICT(job_id) DO UPDATE SET status='running', updated_at=excluded.updated_at",
            (job_id, idem_key, kind, chain, data_class, now, now, json.dumps(request)),
        )
        self.db.commit()

    def finish_job(self, job_id: str, status: str, *, model: str | None = None, result: Any = None,
                   error: str | None = None) -> None:
        """Inputs: job ID and final outcome. Outputs: completed ledger state with aggregate attempts and cost. Errors: SQLite or JSON errors."""
        agg = self.db.execute("SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) c FROM attempts WHERE job_id=?",
                              (job_id,)).fetchone()
        self.db.execute(
            "UPDATE jobs SET status=?, updated_at=?, model_used=?, attempts=?, cost_usd=?, result=?, error=? "
            "WHERE job_id=?",
            (status, time.time(), model, agg["n"], agg["c"],
             json.dumps(result) if result is not None else None, error, job_id),
        )
        self.db.commit()

    def job(self, job_id: str) -> dict | None:
        """Inputs: a job ID. Outputs: its ledger row or None. Errors: SQLite errors."""
        row = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ attempts
    def log_attempt(self, job_id: str, model: str, attempt_no: int, started: float, outcome: str, *,
                    http_code: int | None = None, finish_reason: str | None = None,
                    usage: dict | None = None, cost: float = 0.0, detail: str = "") -> None:
        """Inputs: model, outcome, HTTP status and usage. Outputs: one attempt row. Errors: SQLite errors."""
        u = usage or {}
        self.db.execute(
            "INSERT INTO attempts(job_id,model,attempt_no,started_at,ended_at,outcome,http_code,finish_reason,"
            "prompt_tokens,output_tokens,thought_tokens,tool_tokens,cost_usd,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, model, attempt_no, started, time.time(), outcome, http_code, finish_reason,
             u.get("prompt_tokens", 0), u.get("output_tokens", 0), u.get("thought_tokens", 0),
             u.get("tool_tokens", 0), cost, detail[:2000]),
        )
        self.db.commit()

    def spend_today(self) -> float:
        # Attempts started since midnight Pacific.
        """Inputs: stored attempts in the current quota day. Outputs: estimated dollar spend. Errors: SQLite errors."""
        day = self.day_pt()
        midnight = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=self.tz).timestamp()
        row = self.db.execute("SELECT COALESCE(SUM(cost_usd),0) c FROM attempts WHERE started_at>=?",
                              (midnight,)).fetchone()
        return float(row["c"])

    # ------------------------------------------------------------ quota
    def quota_used(self, model: str) -> tuple[int, int, bool]:
        """Inputs: a model name. Outputs: daily requests, input tokens and exhaustion state. Errors: SQLite errors."""
        row = self.db.execute("SELECT requests,input_tokens,exhausted FROM quota WHERE model=? AND day_pt=?",
                              (model, self.day_pt())).fetchone()
        return (row["requests"], row["input_tokens"], bool(row["exhausted"])) if row else (0, 0, False)

    def quota_add(self, model: str, requests: int, input_tokens: int) -> None:
        """Inputs: model and quota increments. Outputs: updated counters. Errors: SQLite errors."""
        self.db.execute(
            "INSERT INTO quota(model,day_pt,requests,input_tokens) VALUES(?,?,?,?) "
            "ON CONFLICT(model,day_pt) DO UPDATE SET requests=requests+excluded.requests, "
            "input_tokens=input_tokens+excluded.input_tokens",
            (model, self.day_pt(), requests, input_tokens),
        )
        self.db.commit()

    def mark_exhausted(self, model: str) -> None:
        """Inputs: a model name. Outputs: exhaustion recorded for its quota day. Errors: SQLite errors."""
        self.db.execute(
            "INSERT INTO quota(model,day_pt,exhausted) VALUES(?,?,1) "
            "ON CONFLICT(model,day_pt) DO UPDATE SET exhausted=1", (model, self.day_pt()))
        self.db.commit()

    # ------------------------------------------------------------ citations
    def log_citation(self, job_id: str, c: dict) -> None:
        """Inputs: a job ID and verified citation metadata. Outputs: one citation row. Errors: SQLite errors."""
        self.db.execute(
            "INSERT INTO citations(job_id,claim,url,final_url,http_status,trusted,quote,status,score,support,checked_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, c.get("claim"), c.get("url"), c.get("final_url"), c.get("http_status"),
             int(bool(c.get("trusted"))), c.get("quote"), c.get("status"), c.get("score"),
             c.get("support", "unchecked"), time.time()),
        )
        self.db.commit()

    def status_report(self) -> dict:
        """Inputs: current job, quota and spend records. Outputs: a status dictionary. Errors: SQLite errors."""
        day = self.day_pt()
        q = [dict(r) for r in self.db.execute("SELECT * FROM quota WHERE day_pt=?", (day,))]
        jobs = {r["status"]: r["n"] for r in self.db.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
        return {"day_pt": day, "spend_today_usd": round(self.spend_today(), 4), "quota_today": q, "jobs": jobs}


# Leave headroom: Google says its stated limits are not guaranteed.
SAFETY_MARGIN = 0.9


class Limiter:
    def __init__(self, ledger: Ledger, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.ledger = ledger
        self.sleep = sleep
        self.clock = clock
        self._req: dict[str, deque[float]] = {}
        self._tok: dict[str, deque[tuple[float, int]]] = {}

    def day_left(self, model: str, limits: Limits) -> int:
        """Inputs: a model and its limits. Outputs: remaining requests under the safety margin. Errors: SQLite errors."""
        used, _, exhausted = self.ledger.quota_used(model)
        if exhausted:
            return 0
        return max(0, int(limits.rpd * SAFETY_MARGIN) - used) if limits.rpd > 1 else max(0, limits.rpd - used)

    def acquire(self, model: str, limits: Limits, est_tokens: int) -> bool:
        """Block until a request fits the minute windows. False if the day's allowance is gone.

        Inputs: a model, its limits and estimated tokens. Outputs: whether a request was reserved. Errors: SQLite errors.
        """
        if not limits.available or self.day_left(model, limits) <= 0:
            return False
        rpm = max(1, int(limits.rpm * SAFETY_MARGIN))
        tpm = max(1, int(limits.tpm * SAFETY_MARGIN)) if limits.tpm else 0
        reqs = self._req.setdefault(model, deque())
        toks = self._tok.setdefault(model, deque())
        while True:
            now = self.clock()
            while reqs and now - reqs[0] >= 60:
                reqs.popleft()
            while toks and now - toks[0][0] >= 60:
                toks.popleft()
            used_tok = sum(t for _, t in toks)
            wait = 0.0
            if len(reqs) >= rpm:
                wait = max(wait, 60 - (now - reqs[0]) + 0.05)
            if tpm and toks and used_tok + est_tokens > tpm:
                wait = max(wait, 60 - (now - toks[0][0]) + 0.05)
            if wait <= 0:
                reqs.append(now)
                toks.append((now, est_tokens))
                self.ledger.quota_add(model, 1, est_tokens)
                return True
            self.sleep(wait)


@dataclass
class ApiError(Exception):
    code: int
    status: str | None
    message: str | None
    details: dict | None = None

    def __str__(self) -> str:
        return f"HTTP {self.code} {self.status}: {self.message}"


@dataclass
class Request:
    model: str
    prompt: str
    system: str | None = None
    max_output_tokens: int | None = None
    thinking_level: str | None = None
    json_schema: dict | None = None
    use_search: bool = False
    use_url_context: bool = False
    sampling: dict | None = None          # temperature etc, only sent to models that accept them
    timeout_s: int = 180


@dataclass
class NormalizedResponse:
    text: str
    finish_reason: str | None
    block_reason: str | None
    usage: dict = field(default_factory=dict)          # prompt/output/thought/tool tokens
    grounding: dict = field(default_factory=dict)      # {"queries": [], "chunks": [{uri,title}], "supports": []}
    url_context: list = field(default_factory=list)
    model_version: str | None = None
    raw: Any = None


class Transport(Protocol):
    def generate(self, req: Request) -> NormalizedResponse:
        """Inputs: model, prompt and request options. Outputs: the normalized model response. Errors: ApiError on request failure."""
        ...
    def count_tokens(self, model: str, text: str) -> int:
        """Inputs: a model name and source text. Outputs: server token count. Errors: ApiError on request failure."""
        ...


class _NoRedirect(HTTPRedirectHandler):
    """Keep the API key on the fixed Gemini endpoint."""

    def redirect_request(self, req: url_request, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        """Inputs: attempted API redirect. Outputs: no redirected request. Errors: HTTPError for the redirect response."""
        raise HTTPError(req.full_url, code, msg, headers, fp)


class GenerateContentTransport:
    """Gemini REST client. The harness owns retries."""

    def __init__(self, *, opener=None):
        self._open = opener or build_opener(_NoRedirect()).open

    def _post(self, model: str, operation: str, body: dict, timeout: int) -> dict:
        key = os.environ.get("GEMINI_API_KEY")
        if not key or not key.strip():
            raise ApiError(403, "PERMISSION_DENIED", "Set GEMINI_API_KEY in the environment")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='')}:{operation}"
        request = url_request(url, data=json.dumps(body).encode(), method="POST",
                             headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with self._open(request, timeout=timeout) as response:
                return _json_object(response.read())
        except HTTPError as error:
            with error:
                try:
                    details = _json_object(error.read())
                except (ValueError, OSError, HTTPException):
                    details = None
            problem = (details or {}).get("error")
            problem = problem if isinstance(problem, dict) else {}
            message = problem.get("message") or str(error.reason)
            if isinstance(message, str):
                message = message.replace(key, "<redacted>")
            raise ApiError(error.code, problem.get("status"), message, details) from None
        except (OSError, HTTPException) as error:
            reason = error.reason if isinstance(error, URLError) else error
            code = 504 if isinstance(reason, TimeoutError) else 503
            raise ApiError(code, "TRANSPORT", type(reason).__name__) from None
        except ValueError:
            raise ApiError(502, "TRANSPORT", "invalid JSON response") from None

    def generate(self, req: Request) -> NormalizedResponse:
        """Inputs: model, prompt and request options. Outputs: the normalized model response. Errors: ApiError on request failure."""
        body = {"contents": [{"parts": [{"text": req.prompt}]}]}
        generation = {}
        version = re.match(r"gemini-(\d+)(?:\.(\d+))?(?:-|$)", req.model)
        accepts_sampling = not version or (int(version[1]), int(version[2] or 0)) < (3, 6)
        if req.sampling and accepts_sampling:
            for name, wire_name in (("temperature", "temperature"), ("top_p", "topP"),
                                    ("top_k", "topK"), ("candidate_count", "candidateCount")):
                if name in req.sampling:
                    generation[wire_name] = req.sampling[name]
        if req.system:
            body["systemInstruction"] = {"parts": [{"text": req.system}]}
        if req.max_output_tokens:
            generation["maxOutputTokens"] = req.max_output_tokens
        if req.thinking_level:
            generation["thinkingConfig"] = {"thinkingLevel": req.thinking_level.upper()}
        if req.json_schema is not None:
            generation.update(responseMimeType="application/json", responseJsonSchema=req.json_schema)
        if generation:
            body["generationConfig"] = generation
        tools = [tool for enabled, tool in ((req.use_search, {"googleSearch": {}}),
                                            (req.use_url_context, {"urlContext": {}})) if enabled]
        if tools:
            body["tools"] = tools
        data = self._post(req.model, "generateContent", body, req.timeout_s)
        try:
            return _normalize_response(data)
        except (AttributeError, TypeError, IndexError, ValueError):
            raise ApiError(502, "TRANSPORT", "malformed generateContent response") from None

    def count_tokens(self, model: str, text: str) -> int:
        """Inputs: a model name and source text. Outputs: server token count. Errors: ApiError on request failure."""
        body = {"contents": [{"parts": [{"text": text}]}]}
        return int(self._post(model, "countTokens", body, 180).get("totalTokens") or 0)


def _json_object(raw: bytes) -> dict:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _normalize_response(data: dict) -> NormalizedResponse:
    metadata = data.get("usageMetadata") or {}
    usage = {name: int(metadata.get(key) or 0) for name, key in (
        ("prompt_tokens", "promptTokenCount"), ("output_tokens", "candidatesTokenCount"),
        ("thought_tokens", "thoughtsTokenCount"), ("tool_tokens", "toolUsePromptTokenCount"),
        ("cached_tokens", "cachedContentTokenCount"),
    )} if metadata else {}
    feedback = data.get("promptFeedback") or {}
    block = feedback.get("blockReason")
    candidate = (data.get("candidates") or [{}])[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(part["text"] for part in parts if part.get("text") and not part.get("thought"))
    grounding = {}
    gm = candidate.get("groundingMetadata")
    if gm:
        grounding = {
            "queries": gm.get("webSearchQueries") or [],
            "chunks": [{"uri": c["web"].get("uri"), "title": c["web"].get("title")}
                       for c in gm.get("groundingChunks") or [] if c.get("web")],
            "supports": [_grounding_support(s) for s in gm.get("groundingSupports") or []],
        }
    url_metadata = (candidate.get("urlContextMetadata") or {}).get("urlMetadata") or []
    urls = [{"url": m.get("retrievedUrl"), "status": m.get("urlRetrievalStatus")} for m in url_metadata]
    return NormalizedResponse(text, candidate.get("finishReason"), block, usage, grounding, urls,
                              data.get("modelVersion"), data)


def _grounding_support(support: dict) -> dict:
    segment = support.get("segment") or {}
    return {"start": segment.get("startIndex"), "end": segment.get("endIndex"), "text": segment.get("text"),
            "chunks": support.get("groundingChunkIndices") or []}


def estimate_tokens(text: str) -> int:
    """Cheap, offline estimate (~4 characters per token for English). Use count_tokens when it matters.

    Inputs: text. Outputs: an approximate token count using character length. Errors: none.
    """
    return max(1, len(text) // 4 + 1)


@dataclass
class Finding:
    claim: str = field(metadata={"description": "One factual statement, in plain words."})
    source_url: str = field(metadata={"description": "Full https URL of the page the claim comes from."})
    quote: str = field(metadata={"description": "Exact words copied from the page. At most 80 words."})
    jurisdiction: str = field(metadata={"description": "e.g. BC, Canada (federal), Ontario, or 'n/a'."})
    confidence: Literal["high", "medium", "low"]


@dataclass
class ResearchAnswer:
    question: str
    answer: str = field(metadata={"description": "Direct answer in 2 to 6 sentences. Say 'not found' if needed."})
    findings: list[Finding] = field(metadata={"maxItems": 20, "description": "Claims with sources and quotes."})
    gaps: list[str] = field(metadata={"maxItems": 10, "description": "What the sources could not confirm."})


@dataclass
class SupportVerdict:
    verdict: Literal["supported", "partial", "unsupported"]
    reason: str = field(metadata={"description": "One sentence."})


@dataclass
class DocSection:
    heading: str
    start_marker: str = field(metadata={"description": "First 8 to 12 words, copied exactly."})
    purpose: str
    key_points: list[str] = field(metadata={"maxItems": 8})


@dataclass
class DocMap:
    doc_type: str
    sections: list[DocSection] = field(metadata={"maxItems": 40})


SCHEMA_VALUE = Finding | ResearchAnswer | SupportVerdict | DocSection | DocMap
SCHEMAS = {"research_answer": ResearchAnswer, "support_verdict": SupportVerdict, "doc_map": DocMap}


def build_json_schema(model: Any) -> dict:
    """Inputs: a schema dataclass or supported field type. Outputs: a Gemini JSON Schema. Errors: TypeError for unsupported types."""
    origin = get_origin(model)
    if model is str:
        return {"type": "string"}
    if origin is Literal:
        return {"type": "string", "enum": list(get_args(model))}
    if origin is list:
        return {"type": "array", "items": build_json_schema(get_args(model)[0])}
    hints = get_type_hints(model)
    properties = {f.name: {**build_json_schema(hints[f.name]), **f.metadata} for f in fields(model)}
    return {"type": "object", "properties": properties, "required": list(properties)}


def validate_schema(data: Any, model: type[SCHEMA_VALUE]) -> tuple[SCHEMA_VALUE | None, list[str]]:
    """Parse a schema into dataclasses and return all validation errors.

    Inputs: decoded JSON and a schema type. Outputs: a dataclass or a list of located validation errors. Errors: none for invalid JSON values.
    """
    errors: list[str] = []
    parsed = _parse_value(data, model, "", errors)
    return (None if errors else parsed), errors


def _parse_value(value, kind, path: str, errors: list[str], max_items=None):
    origin = get_origin(kind)
    if kind is str or origin is Literal:
        if not isinstance(value, str):
            errors.append(f"{path}: expected a string")
        elif origin is Literal and value not in get_args(kind):
            errors.append(f"{path}: expected one of {', '.join(get_args(kind))}")
        return value
    if origin is list:
        if not isinstance(value, list):
            errors.append(f"{path}: expected an array")
            return None
        if max_items is not None and len(value) > max_items:
            errors.append(f"{path}: at most {max_items} items")
            value = value[:max_items]
        item_kind = get_args(kind)[0]
        return [_parse_value(item, item_kind, f"{path}.{i}", errors) for i, item in enumerate(value)]
    if not isinstance(value, dict):
        errors.append(f"{path or 'output'}: expected an object")
        return None
    start = len(errors)
    parsed = {}
    hints = get_type_hints(kind)
    for f in fields(kind):
        name = f"{path}.{f.name}" if path else f.name
        if f.name not in value:
            errors.append(f"{name}: required field")
            continue
        parsed[f.name] = _parse_value(value[f.name], hints[f.name], name, errors, f.metadata.get("maxItems"))
    if kind is Finding:
        _check_finding(parsed, path, errors)
    return kind(**parsed) if len(errors) == start else None


def _check_finding(finding: dict, path: str, errors: list[str]) -> None:
    url = finding.get("source_url")
    if isinstance(url, str) and not _is_web_url(url):
        errors.append(f"{path}.source_url: expected a full http:// or https:// URL")
    excerpt = finding.get("quote")
    if isinstance(excerpt, str):
        words = len(excerpt.split())
        if not words:
            errors.append(f"{path}.quote: quote is empty")
        elif words > 80:
            errors.append(f"{path}.quote: quote has {words} words; max 80")


@dataclass
class Check:
    ok: bool
    problem: str = ""
    parsed: SCHEMA_VALUE | None = None


def looks_repetitive(text: str) -> str:
    """Catch the looping failure Google documents (repeated lines, tokens, newlines).

    Inputs: model text. Outputs: a repetition finding or an empty string. Errors: none.
    """
    if re.search(r"(\n\s*){12,}", text):
        return "long run of blank lines"
    if re.search(r"(.{1,8})\1{25,}", text, flags=re.S):
        return "a short token repeated many times"
    lines = [l.strip() for l in text.splitlines() if len(l.strip()) > 20]
    if lines:
        line, n = Counter(lines).most_common(1)[0]
        if n >= 5:
            return f"the same line repeated {n} times"
    return ""


def check_text(text: str, *, min_chars: int = 1) -> Check:
    """Inputs: model text and minimum length. Outputs: a quality verdict. Errors: invalid text is reported in the verdict."""
    if not text or not text.strip():
        return Check(False, "empty answer")
    if len(text.strip()) < min_chars:
        return Check(False, f"answer too short ({len(text.strip())} < {min_chars} characters)")
    rep = looks_repetitive(text)
    if rep:
        return Check(False, f"repetitive output: {rep}")
    return Check(True)


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t


def check_json(text: str, model: type[SCHEMA_VALUE]) -> Check:
    """Inputs: model text and a schema type. Outputs: a verdict with parsed data on success. Errors: JSON and schema errors become a failed verdict."""
    base = check_text(text)
    if not base.ok:
        return base
    try:
        data = json.loads(_strip_fences(text))
    except json.JSONDecodeError as e:
        return Check(False, f"not valid JSON ({e.msg} at char {e.pos}); output may be truncated")
    parsed, errors = validate_schema(data, model)
    if errors:
        return Check(False, "schema check failed: " + "; ".join(errors[:12]))
    return Check(True, parsed=parsed)


def repair_prompt(original_prompt: str, bad_output: str, problem: str) -> str:
    """Second pass that shows the model its own mistake. Bounded by max_repair_passes in config.

    Inputs: original prompt, rejected output and validation problem. Outputs: bounded corrective prompt. Errors: none.
    """
    clipped = bad_output if len(bad_output) < 20000 else bad_output[:20000] + "\n...[cut]"
    return (
        f"{original_prompt}\n\n---\nYour previous answer failed an automatic check.\n"
        f"Problem: {problem}\nPrevious answer:\n{clipped}\n\n"
        "Return the corrected answer only. Keep every field the schema requires. "
        "Do not invent sources or quotes to fill a field: if you cannot support a claim, remove it and list it under gaps."
    )


class _TextOnly(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Inputs: a parsed HTML opening tag and attributes. Outputs: text boundary or updated skip state. Errors: none."""
        if tag in self.SKIP:
            self._skip += 1
        elif tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        """Inputs: a parsed HTML closing tag. Outputs: updated skip state. Errors: none."""
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        """Inputs: text parsed from HTML. Outputs: visible text accumulated by the parser. Errors: none."""
        if not self._skip:
            self.out.append(data)


def html_to_text(raw: str) -> str:
    """Inputs: HTML source. Outputs: text without markup or scripts. Errors: HTML parser errors."""
    p = _TextOnly()
    p.feed(raw)
    return html.unescape("".join(p.out))


def normalise(s: str) -> str:
    """Inputs: page text or a quote. Outputs: comparable Unicode words. Errors: none."""
    s = unicodedata.normalize("NFKC", s).lower()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def find_quote(quote: str, page_text: str, threshold: float = 0.9) -> tuple[str, float]:
    """Inputs: quote, source text and fuzzy threshold. Outputs: match status and score. Errors: none."""
    q, t = normalise(quote), normalise(page_text)
    if not q:
        return "no_quote", 0.0
    if f" {q} " in f" {t} ":
        return "verified", 1.0
    # Fuzzy: slide a window of the quote's length over the page, in word steps.
    qw, tw = q.split(), t.split()
    n = len(qw)
    best = 0.0
    if n:
        # Small pages: every word position. Big pages: a cheap filter first, on words the quote shares.
        qset = set(qw)
        step = 1 if len(tw) < 20000 else max(1, n // 4)
        for i in range(0, max(1, len(tw) - n + 2), step):
            if len(tw) >= 20000 and sum(w in qset for w in tw[i:i + n]) < n // 2:
                continue
            for size in (n - 1, n, n + 1):   # the quote may drop or add a word
                if size < 1:
                    continue
                r = difflib.SequenceMatcher(None, q, " ".join(tw[i:i + size])).ratio()
                if r > best:
                    best = r
            if best >= 0.99:
                break
    return ("near_match" if best >= threshold else "quote_not_found"), round(best, 3)


def is_trusted(url: str, trusted: tuple[str, ...]) -> bool:
    """Inputs: source URL and trusted domain suffixes. Outputs: whether the host matches. Errors: invalid URLs return False."""
    if not _is_web_url(url):
        return False
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in trusted)


@dataclass
class Fetched:
    final_url: str
    status: int
    text: str
    error: str = ""


def _is_web_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def http_fetch(url: str, timeout_s: int = 30, user_agent: str = "research-harness/0.1") -> Fetched:
    """Inputs: URL, timeout and user agent. Outputs: page text and final HTTP status. Errors: fetch failures are recorded in Fetched."""
    if not _is_web_url(url):
        return Fetched(url, 0, "", "expected a public HTTP(S) page URL")
    try:
        request = url_request(url, headers={"User-Agent": user_agent})
        with urlopen(request, timeout=timeout_s) as response:
            final_url, status = response.geturl(), response.status
            content_type = response.headers.get_content_type()
            charset = response.headers.get_content_charset() or "utf-8"
            if content_type == "application/pdf":
                return Fetched(final_url, status, "", "PDF: extract text before checking (not built yet)")
            limit = 8 * 1024 * 1024
            raw = response.read(limit + 1)
        if len(raw) > limit:
            return Fetched(final_url, status, "", "page exceeds the 8 MiB fetch limit")
        try:
            text = raw.decode(charset, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
    except HTTPError as error:
        with error:
            return Fetched(error.geturl(), error.code, "", f"HTTP {error.code}")
    except (OSError, HTTPException, ValueError) as error:
        return Fetched(url, 0, "", f"{type(error).__name__}: {error}")
    if content_type == "text/html" or text.lstrip().startswith("<"):
        text = html_to_text(text)
    return Fetched(final_url, status, text)


def verify_findings(findings: list[dict], *, trusted: tuple[str, ...], threshold: float = 0.9,
                    fetch: Callable[[str], Fetched] | None = None) -> list[dict]:
    """findings: [{claim, source_url, quote, ...}] -> same dicts plus verification fields.

    Inputs: findings, trusted domains, threshold and optional fetcher. Outputs: citation records. Errors: injected fetcher errors propagate.
    """
    cache: dict[str, Fetched] = {}
    out = []
    for f in findings:
        url = f.get("source_url") or f.get("url") or ""
        rec = {"claim": f.get("claim"), "url": url, "quote": f.get("quote", ""),
               "trusted": is_trusted(url, trusted)}
        if url not in cache:
            cache[url] = http_fetch(url) if fetch is None else fetch(url)
        page = cache[url]
        rec.update(final_url=page.final_url, http_status=page.status)
        rec["trusted"] = is_trusted(page.final_url, trusted)
        if page.error or page.status >= 400 or not page.text:
            rec.update(status="fetch_failed", score=0.0, error=page.error or f"HTTP {page.status}")
        else:
            st, score = find_quote(rec["quote"], page.text, threshold)
            rec.update(status=st, score=score)
        rec["support"] = "unchecked"
        out.append(rec)
    return out


def summarise(checked: list[dict]) -> dict:
    """Inputs: verified citation records. Outputs: counts, domain names and review status. Errors: malformed records."""
    total = len(checked)
    by = {}
    for c in checked:
        by[c["status"]] = by.get(c["status"], 0) + 1
    usable = [c for c in checked if c["status"] in ("verified", "near_match")]
    return {
        "total": total,
        "by_status": by,
        "usable": len(usable),
        "untrusted_domains": sorted({urlparse(c["final_url"] or c["url"]).hostname or "" for c in checked
                                     if not c["trusted"]}),
        "needs_human_review": total == 0 or len(usable) < total or any(not c["trusted"] for c in usable),
    }


@dataclass
class Chunk:
    index: int
    start: int          # character offset in the original text
    end: int
    text: str
    tokens: int


def plan_budget(max_input: int, *, fill_ratio: float = 0.25, overhead_tokens: int = 2000,
                reserve_output: int = 8192) -> int:
    """Inputs: input window, fill ratio and reserves. Outputs: target tokens per pass. Errors: none."""
    return max(1000, int(max_input * fill_ratio) - overhead_tokens - reserve_output)


_SPLIT = re.compile(r"\n\s*\n")   # blank line = paragraph boundary


def split_text(text: str, budget_tokens: int, *, overlap_paras: int = 1,
               count: Callable[[str], int] = estimate_tokens) -> list[Chunk]:
    """Inputs: text, token budget and counting function. Outputs: paragraph chunks and original offsets. Errors: counting function errors propagate."""
    paras: list[tuple[int, int]] = []
    pos = 0
    for m in _SPLIT.finditer(text):
        if m.start() > pos:
            paras.append((pos, m.start()))
        pos = m.end()
    if pos < len(text):
        paras.append((pos, len(text)))

    chunks: list[Chunk] = []
    i = 0
    while i < len(paras):
        start_i = i
        tok = 0
        while i < len(paras):
            t = count(text[paras[i][0]:paras[i][1]])
            if tok and tok + t > budget_tokens:
                break
            tok += t
            i += 1
            if tok >= budget_tokens:   # a single huge paragraph becomes its own chunk
                break
        s, e = paras[start_i][0], paras[i - 1][1]
        chunks.append(Chunk(len(chunks), s, e, text[s:e], tok))
        if i < len(paras):
            i = max(start_i + 1, i - overlap_paras)
    return chunks


def map_prompts(task: str, chunks: list[Chunk], doc_name: str) -> list[str]:
    """Inputs: task, chunks and document label. Outputs: one prompt per chunk. Errors: none."""
    n = len(chunks)
    return [
        f"{c.text}\n\n---\nThis is part {c.index + 1} of {n} of '{doc_name}' "
        f"(characters {c.start}-{c.end}). Based only on the text above: {task}\n"
        "If this part does not contain the answer, say so in the gaps field; do not guess."
        for c in chunks
    ]


def reduce_prompt(task: str, partial_answers: list[str]) -> str:
    """Inputs: task and partial answers. Outputs: a consolidation prompt. Errors: none."""
    joined = "\n\n".join(f"[Part {i + 1}]\n{a}" for i, a in enumerate(partial_answers))
    return (f"{joined}\n\n---\nAbove are answers from separate parts of one document set. "
            f"Combine them into one answer to: {task}\n"
            "Keep every source and quote exactly as given. Where parts disagree, list both and say so in gaps.")


class StopAll(HarnessError):
    """Auth, billing or permission problem: stop the whole queue, a person must fix it."""


RECITATION_HINT = ("\n\nWrite the answer in your own words. Copy at most 25 consecutive words from any source, "
                   "and only inside a quote field.")


@dataclass
class Job:
    prompt: str
    chain: str = "research"
    kind: str = "research"
    system: str | None = None
    schema: str | None = None              # a key of SCHEMAS
    data_class: str = "public"             # "public" or "private" (case files, names, client facts)
    use_search: bool = False
    use_url_context: bool = False
    thinking_level: str | None = None
    max_output_tokens: int | None = None
    min_chars: int = 1
    sampling: dict | None = None
    job_id: str | None = None

    def idem_key(self) -> str:
        """Inputs: job options. Outputs: a stable digest without the caller-supplied ID. Errors: JSON encoding errors."""
        d = asdict(self)
        d.pop("job_id")
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


@dataclass
class Result:
    job_id: str
    ok: bool
    text: str = ""
    parsed: dict | None = None
    model: str | None = None
    attempts: int = 0
    cost_usd: float = 0.0
    grounding: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    from_ledger: bool = False


class GeminiHarness:
    def __init__(self, config: HarnessConfig, transport: Transport, *, ledger: Ledger | None = None,
                 sleep: Callable[[float], None] = time.sleep, rng: Callable[[], float] = random.random,
                 clock: Callable[[], float] = time.monotonic):
        self.cfg = config
        self.transport = transport
        self.ledger = ledger or Ledger(config.ledger_path, config.quota_timezone)
        self.sleep = sleep
        self.rng = rng
        self.limiter = Limiter(self.ledger, sleep=sleep, clock=clock)

    # ------------------------------------------------------------------ helpers
    def _backoff(self, attempt: int, server_wait: float | None) -> float:
        if server_wait is not None:
            return server_wait + self.rng() * 1.0
        cap = min(self.cfg.backoff_max_s, self.cfg.backoff_base_s * (2 ** (attempt - 1)))
        return cap * (0.5 + 0.5 * self.rng())          # full jitter in [cap/2, cap]

    # Smallest output cap worth sending when the budget forces a lower cap.
    MIN_AFFORDABLE_OUTPUT = 1024

    def _check_budget(self, profile: ModelProfile | None = None, prompt_tokens: int = 0,
                      max_out: int | None = None) -> int | None:
        """Inputs: the model, estimated prompt tokens and output cap of the next request.
        Outputs: the output cap to send, lowered when the remaining daily budget cannot cover the
        worst case (prompt plus a full-length answer, thinking included). Errors: BudgetExceeded."""
        if self.cfg.tier != "paid":
            return max_out
        spent = self.ledger.spend_today()
        if spent >= self.cfg.daily_budget_usd:
            raise BudgetExceeded(f"daily budget ${self.cfg.daily_budget_usd:.2f} reached")
        if profile is None:
            return max_out
        remaining = self.cfg.daily_budget_usd - spent
        cap = min(max_out or profile.max_output, profile.max_output)
        if profile.cost_usd(prompt_tokens, cap, 0) <= remaining:
            return max_out
        input_cost = profile.cost_usd(prompt_tokens, 0, 0)
        affordable = int((remaining - input_cost) * 1_000_000 / profile.price_out) if profile.price_out > 0 else cap
        if affordable < min(cap, self.MIN_AFFORDABLE_OUTPUT):
            raise BudgetExceeded(
                f"the next request could cost up to ${profile.cost_usd(prompt_tokens, cap, 0):.4f}, "
                f"more than the ${remaining:.4f} left of the ${self.cfg.daily_budget_usd:.2f} daily budget")
        return affordable

    @staticmethod
    def _thinking(profile: ModelProfile, wanted: str | None) -> str:
        return wanted if wanted in profile.thinking_levels else profile.default_thinking

    def _record(self, job: Job) -> dict:
        d = asdict(job)
        if job.data_class == "private":   # never keep private text in the ledger's request column
            d["prompt"] = f"<private sha256={hashlib.sha256(job.prompt.encode()).hexdigest()[:16]} len={len(job.prompt)}>"
            if d.get("system"):
                d["system"] = "<private>"
        return d

    # ------------------------------------------------------------------ main entry
    def run(self, job: Job) -> Result:
        """Inputs: a job and its model chain. Outputs: a new or cached result. Errors: policy, quota, stop or job failure."""
        if not isinstance(job.prompt, str) or (job.system is not None and not isinstance(job.system, str)):
            raise ValueError("prompt and system instructions must be strings")
        if not isinstance(job.min_chars, int) or job.min_chars < 1:
            raise ValueError("min_chars must be a positive integer")
        if job.max_output_tokens is not None and (
            not isinstance(job.max_output_tokens, int) or job.max_output_tokens < 1
        ):
            raise ValueError("max_output_tokens must be a positive integer")
        if job.data_class not in ("public", "private"):
            raise ValueError("data_class must be public or private")
        if job.job_id is not None and not _JOB_ID.fullmatch(job.job_id):
            raise ValueError("job_id must contain only letters, digits, underscores or hyphens")
        if job.schema is not None and job.schema not in SCHEMAS:
            raise ValueError(f"unknown schema {job.schema!r}")
        chain = self.cfg.chain(job.chain)
        idem = job.idem_key()
        done = self.ledger.find_done(idem)
        if done and (job.data_class != "private" or self.cfg.tier != "free"):
            res = json.loads(done["result"] or "{}")
            return Result(done["job_id"], True, res.get("text", ""), res.get("parsed"), done["model_used"],
                          done["attempts"], done["cost_usd"], res.get("grounding", {}), res.get("notes", []), True)

        prev = self.ledger.find_by_idem(idem)       # an earlier failed/blocked run of the same job
        job_id = prev["job_id"] if prev else (job.job_id or idem[:16])
        existing = self.ledger.job(job_id)
        if existing and existing["idem_key"] != idem:
            raise ValueError("job_id already belongs to a different job")
        if existing and existing["status"] == "blocked" and existing["attempts"]:
            raise JobFailed(existing["error"], existing["attempts"])
        self.ledger.start_job(job_id, idem, job.kind, job.chain, job.data_class, self._record(job))

        if job.data_class == "private" and self.cfg.tier == "free":
            reason = ("private data is not sent on the free tier: Google uses free-tier prompts to improve "
                      "its products.")
            self.ledger.finish_job(job_id, "blocked", error=reason)
            raise PolicyBlocked(reason)

        schema_model = SCHEMAS[job.schema] if job.schema else None
        json_schema = build_json_schema(schema_model) if schema_model else None
        est = estimate_tokens(job.prompt + (job.system or ""))
        notes: list[str] = []
        last_problem = "no model in the chain could run"
        quota_skips = 0
        too_big = 0

        for profile in chain:
            limits = profile.limits_for(self.cfg.tier)
            if not limits.available:
                notes.append(f"{profile.name}: no allowance on the {self.cfg.tier} tier, skipped")
                quota_skips += 1
                continue
            if job.use_search and not profile.search_allowed(self.cfg.tier):
                notes.append(f"{profile.name}: Google Search grounding not available on the {self.cfg.tier} tier, skipped")
                continue
            if est > int(profile.max_input * 0.95):
                self.ledger.finish_job(job_id, "failed", error="prompt larger than the model window")
                raise TooLarge(f"~{est} tokens exceed the safe input size for {profile.name}; split the job")
            tpm_cap = int(limits.tpm * SAFETY_MARGIN) if limits.tpm else 0
            if tpm_cap and est > tpm_cap:
                # Waiting can never make this fit: the whole request is bigger than a minute's allowance.
                notes.append(f"{profile.name}: ~{est} tokens exceed its {tpm_cap} tokens-per-minute allowance, skipped")
                last_problem = f"~{est} tokens exceed every model's per-minute token allowance; split the job"
                too_big += 1
                continue

            outcome = self._run_on_model(job, job_id, profile, limits, schema_model, json_schema, notes)
            if isinstance(outcome, Result):
                return outcome
            last_problem = outcome
            if outcome.startswith("quota:"):
                quota_skips += 1

        if too_big == len(chain):
            self.ledger.finish_job(job_id, "failed", error=last_problem)
            raise TooLarge(last_problem)
        self.ledger.finish_job(job_id, "failed", error=last_problem)
        if quota_skips == len(chain):
            raise QuotaExhausted("every model in the chain is out of quota for today (resets midnight Pacific)")
        raise JobFailed(last_problem, attempts=self.ledger.job(job_id)["attempts"])

    # ------------------------------------------------------------------ one model
    def _run_on_model(self, job, job_id, profile, limits, schema_model, json_schema, notes) -> Result | str:
        prompt = job.prompt
        thinking = self._thinking(profile, job.thinking_level)
        max_out = job.max_output_tokens
        attempt = repairs = overloads = recitations = 0
        while attempt < self.cfg.max_attempts_per_model:
            attempt += 1
            attempt_tokens = estimate_tokens(prompt + (job.system or ""))
            tpm_cap = int(limits.tpm * SAFETY_MARGIN) if limits.tpm else 0
            if tpm_cap and attempt_tokens > tpm_cap:
                notes.append(f"{profile.name}: ~{attempt_tokens} tokens exceed its {tpm_cap} tokens-per-minute allowance")
                return f"too large: ~{attempt_tokens} tokens exceed {profile.name}'s per-minute token allowance; split the job"
            try:
                send_max_out = self._check_budget(profile, attempt_tokens, max_out)
            except BudgetExceeded as error:
                self.ledger.finish_job(job_id, "failed", error=str(error))
                raise
            if send_max_out != max_out:
                notes.append(f"{profile.name}: output capped at {send_max_out} tokens to stay inside the daily budget")
            if not self.limiter.acquire(profile.name, limits, attempt_tokens):
                self.ledger.mark_exhausted(profile.name)
                notes.append(f"{profile.name}: daily quota used up")
                return "quota: daily allowance used up"
            started = time.time()
            req = Request(
                model=profile.name, prompt=prompt, system=job.system, max_output_tokens=send_max_out,
                thinking_level=thinking, json_schema=json_schema, use_search=job.use_search,
                use_url_context=job.use_url_context,
                sampling=job.sampling if profile.sampling_params else None,
                timeout_s=self.cfg.timeout_s,
            )
            try:
                resp = self.transport.generate(req)
            except ApiError as e:
                d = classify_http_error(e.code, e.status, e.message, e.details)
                self.ledger.log_attempt(job_id, profile.name, attempt, started, d.action.value,
                                        http_code=e.code, detail=d.reason)
                if d.action is Action.STOP_ALL:
                    self.ledger.finish_job(job_id, "failed", error=d.reason)
                    if "spend" in d.reason or "402" in d.reason:
                        raise BudgetExceeded(d.reason)
                    raise StopAll(d.reason)
                if d.action is Action.STOP_JOB:
                    self.ledger.finish_job(job_id, "failed", error=d.reason)
                    raise JobFailed(d.reason, attempt)
                if d.action is Action.NEXT_MODEL:
                    if "daily" in d.reason or "limit: 0" in d.reason:
                        self.ledger.mark_exhausted(profile.name)
                        notes.append(f"{profile.name}: {d.reason}")
                        return "quota: " + d.reason
                    notes.append(f"{profile.name}: {d.reason}")
                    return d.reason
                if e.code == 503:
                    overloads += 1
                    if overloads >= self.cfg.overload_switch_after:
                        notes.append(f"{profile.name}: overloaded {overloads} times, switched model")
                        return "overloaded"
                self.sleep(self._backoff(attempt, d.wait_s))
                continue

            usage = resp.usage
            cost = profile.cost_usd(usage.get("prompt_tokens", 0), usage.get("output_tokens", 0),
                                    usage.get("thought_tokens", 0)) if self.cfg.tier == "paid" else 0.0
            fr = resp.finish_reason

            def log(outcome: str, detail: str = "") -> None:
                """Inputs: attempt outcome and detail. Outputs: one ledger attempt. Errors: SQLite errors."""
                self.ledger.log_attempt(job_id, profile.name, attempt, started, outcome,
                                        finish_reason=fr, usage=usage, cost=cost, detail=detail)

            if resp.block_reason:
                reason = f"prompt blocked by Gemini safety ({resp.block_reason}); needs a person to review"
                log("stop_job", reason)
                self.ledger.finish_job(job_id, "blocked", error=reason)
                raise JobFailed(reason, attempt)
            if fr in FINISH_BLOCKED:
                reason = f"answer stopped by Gemini ({fr}); needs a person to review"
                log("stop_job", reason)
                self.ledger.finish_job(job_id, "blocked", error=reason)
                raise JobFailed(reason, attempt)
            if fr == "RECITATION":
                recitations += 1
                log("retry", "recitation stop")
                if recitations > 1:
                    return "recitation stop twice"
                prompt = prompt + RECITATION_HINT
                continue
            if fr == "MAX_TOKENS":
                thought, out = usage.get("thought_tokens", 0), usage.get("output_tokens", 0)
                lower = profile.lower_thinking(thinking)
                # The limit this request really had: no cap sent means the model's own maximum.
                effective = send_max_out if send_max_out is not None else profile.max_output
                if thought > out and lower:
                    log("retry", f"truncated: thinking used {thought} tokens; thinking {thinking}->{lower}")
                    thinking = lower
                elif send_max_out != max_out:
                    log("next_model", f"truncated at {effective}: the daily budget left allows no longer answer")
                    notes.append(f"{profile.name}: answer cut short by the daily budget")
                    return "output cut short by the daily budget: raise the budget or split the job"
                elif effective < profile.max_output:
                    new = min(profile.max_output, max(2 * effective, 8192))
                    log("retry", f"truncated at {effective}; raising output cap to {new}")
                    max_out = new
                else:
                    log("next_model", "truncated at the model's maximum output")
                    return "output longer than the model's maximum: split the job"
                continue
            if fr in FINISH_RETRY or not resp.text:
                log("retry", f"finish={fr} empty={not resp.text}")
                self.sleep(self._backoff(attempt, None))
                continue

            chk = check_json(resp.text, schema_model) if schema_model else check_text(resp.text, min_chars=job.min_chars)
            if not chk.ok:
                if repairs < self.cfg.max_repair_passes:
                    repairs += 1
                    attempt -= 1            # a repair pass does not use up a retry
                    log("repair", chk.problem)
                    prompt = repair_prompt(job.prompt, resp.text, chk.problem)
                    continue
                log("invalid", chk.problem)
                notes.append(f"{profile.name}: {chk.problem}")
                return f"invalid output: {chk.problem}"

            if job.use_search and not resp.grounding.get("chunks"):
                notes.append("search was on but Gemini returned no grounding sources: treat as ungrounded")
            log("ok")
            parsed = asdict(chk.parsed) if chk.parsed else None
            result_body = {"text": resp.text, "parsed": parsed, "grounding": resp.grounding,
                           "url_context": resp.url_context, "notes": notes, "model_version": resp.model_version}
            self.ledger.finish_job(job_id, "done", model=profile.name, result=result_body)
            row = self.ledger.job(job_id)
            return Result(job_id, True, resp.text, parsed, profile.name, row["attempts"], row["cost_usd"],
                          resp.grounding, notes)
        return f"{profile.name}: gave up after {self.cfg.max_attempts_per_model} attempts"


SYSTEM = (
    "You are a careful research assistant for Canadian legal information (not legal advice). "
    "Use only sources you actually read. Every claim needs a source_url and an exact quote copied from that page. "
    "Prefer official sources: CanLII, BC Laws, Justice Laws, court and government sites. "
    "If the sources do not answer the question, say 'not found' and explain what is missing in gaps. "
    "Never invent a case name, citation, section number, URL or quote."
)


def build_prompt(question: str, source_text: str | None = None) -> str:
    """Inputs: a question and optional collected text. Outputs: the research prompt. Errors: none."""
    if source_text:
        return (f"{source_text}\n\n---\nBased only on the material above, answer: {question}\n"
                "Each finding's source_url must be the URL given for the material it quotes.")
    return f"Research question: {question}"


def gather_sources(urls: list[str], fetch: Callable[[str], Fetched], max_chars_per_source: int = 120_000) -> tuple[str, list[str]]:
    """Deterministic retrieval: the harness fetches the pages itself and hands Gemini the text.

    Inputs: URLs, a fetcher and character limit. Outputs: source text and fetch notes. Errors: injected fetcher errors propagate.
    """
    parts, notes = [], []
    for u in urls:
        page = fetch(u)
        if page.error or page.status >= 400 or not page.text:
            notes.append(f"source not fetched: {u} ({page.error or 'HTTP ' + str(page.status)})")
            continue
        text = page.text.strip()
        if len(text) > max_chars_per_source:
            notes.append(f"source cut to {max_chars_per_source} characters: {page.final_url} (use chunker for full text)")
            text = text[:max_chars_per_source]
        parts.append(f"SOURCE URL: {page.final_url}\n{text}")
    return "\n\n=====\n\n".join(parts), notes


def research(h: GeminiHarness, question: str, *, source_text: str | None = None, use_search: bool = True,
             data_class: str = "public", support_check: bool = True, fetch: Callable[[str], Fetched] | None = None,
             source_urls: list[str] | None = None) -> dict:
    """Inputs: question, source material and verification options. Outputs: citation-checked research report. Errors: invalid inputs or harness errors."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be a non-empty string")
    if source_text is not None and not isinstance(source_text, str):
        raise ValueError("source_text must be a string")
    if source_urls is not None and (
        not isinstance(source_urls, list) or any(not isinstance(url, str) for url in source_urls)
    ):
        raise ValueError("source_urls must be a list of URL strings")
    if data_class not in ("public", "private"):
        raise ValueError("data_class must be public or private")
    if data_class == "private" and h.cfg.tier == "free":
        raise PolicyBlocked("private data is not sent on the free tier")
    def _fetch_page(url: str) -> Fetched:
        return http_fetch(url, h.cfg.fetch_timeout_s, h.cfg.user_agent)

    fetch = fetch or _fetch_page
    source_notes: list[str] = []
    if source_urls:
        fetched, source_notes = gather_sources(source_urls, fetch)
        source_text = "\n\n".join(x for x in (source_text, fetched) if x) or None
        if not source_text:
            raise ValueError("none of the source_urls could be fetched: " + "; ".join(source_notes))
    job = Job(prompt=build_prompt(question, source_text), system=SYSTEM, schema="research_answer",
              chain="research", kind="research", data_class=data_class,
              use_search=use_search and source_text is None, thinking_level="medium")
    res = h.run(job)
    findings = (res.parsed or {}).get("findings", [])
    checked = verify_findings(findings, trusted=h.cfg.trusted_domains, threshold=h.cfg.fuzzy_threshold,
                              fetch=fetch)

    support_cost = 0.0
    if support_check:
        for c in checked:
            if c["status"] not in ("verified", "near_match"):
                continue
            sj = Job(prompt=(f"Claim: {c['claim']}\nQuote from {c['final_url']}:\n\"{c['quote']}\"\n\n"
                             "Does the quote, read on its own, support the claim? Answer with the schema."),
                     schema="support_verdict", chain="verify", kind="support_check", data_class=data_class,
                     thinking_level="low")
            try:
                checked_by = h.run(sj)
                support_cost += checked_by.cost_usd
                v = checked_by.parsed or {}
                c["support"] = v.get("verdict", "unchecked")
                c["support_reason"] = v.get("reason", "")
            except (BudgetExceeded, StopAll, QuotaExhausted):
                raise
            except HarnessError as e:  # a failed check leaves the citation 'unchecked', never 'supported'
                c["support"] = "unchecked"
                c["support_reason"] = f"check failed: {e}"

    for c in checked:
        h.ledger.log_citation(res.job_id, c)
    summary = summarise(checked)
    if any(c["status"] != "verified" or c["support"] != "supported" for c in checked):
        summary["needs_human_review"] = True
    return {
        "job_id": res.job_id,
        "model": res.model,
        "answer": (res.parsed or {}).get("answer", res.text),
        "gaps": (res.parsed or {}).get("gaps", []),
        "citations": checked,
        "summary": summary,
        "grounding_sources": res.grounding.get("chunks", []),
        "notes": source_notes + res.notes,
        "research_cost_usd": res.cost_usd,
        "support_check_cost_usd": support_cost,
        "cost_usd": res.cost_usd + support_cost,   # the whole operation: research plus every support check
        "status": "needs_human_review" if summary["needs_human_review"] else "checked",
    }


def publish_report(report: dict, results_dir: Path) -> Path:
    """Inputs: a report and results directory. Outputs: JSON and Markdown files. Errors: invalid job ID or filesystem failure."""
    if not _JOB_ID.fullmatch(report["job_id"]):
        raise ValueError("invalid report job_id")
    results_dir.mkdir(parents=True, exist_ok=True)
    p = results_dir / f"{report['job_id']}.json"
    atomic_replace(p, json.dumps(report, indent=2, ensure_ascii=False))
    md = [f"# Research result {report['job_id']}", "", f"Status: **{report['status']}**  ",
          f"Model: {report['model']}  Cost: ${report['cost_usd']:.4f}", "", "## Answer", "", report["answer"], "",
          "## Citations", "", "| Status | Support | Trusted | Source | Claim |", "|---|---|---|---|---|"]
    for c in report["citations"]:
        md.append(f"| {c['status']} | {c['support']} | {'yes' if c['trusted'] else 'no'} | {c['final_url'] or c['url']} | "
                  f"{(c['claim'] or '').replace('|', '/')} |")
    if report["gaps"]:
        md += ["", "## Gaps", ""] + [f"- {g}" for g in report["gaps"]]
    if report["notes"]:
        md += ["", "## Harness notes", ""] + [f"- {n}" for n in report["notes"]]
    atomic_replace(results_dir / f"{report['job_id']}.md", "\n".join(md) + "\n")
    return p
