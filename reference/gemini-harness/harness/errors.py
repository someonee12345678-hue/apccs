"""Error taxonomy: turn every Gemini failure into one decision - retry, switch model, or stop.

Sources: ai.google.dev API errors + troubleshooting pages (2026-10-27), rate-limit page, and
429 quotaId patterns seen in the wild (see docs/SOURCES.md).
"""
from __future__ import annotations

import enum
import re
from dataclasses import dataclass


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


def _retry_delay(details: dict | None) -> float | None:
    """Pull google.rpc.RetryInfo.retryDelay ('17s') out of an error body."""
    if not isinstance(details, dict):
        return None
    for d in details.get("error", {}).get("details", []) or []:
        if isinstance(d, dict) and d.get("@type", "").endswith("RetryInfo"):
            m = _DURATION.match(str(d.get("retryDelay", "")))
            if m:
                return float(m.group(1))
    return None


def _quota_ids(details: dict | None) -> list[str]:
    ids: list[str] = []
    if not isinstance(details, dict):
        return ids
    for d in details.get("error", {}).get("details", []) or []:
        if isinstance(d, dict) and d.get("@type", "").endswith("QuotaFailure"):
            for v in d.get("violations", []) or []:
                q = v.get("quotaId") or v.get("quotaMetric") or ""
                ids.append(str(q))
    return ids


def classify_http_error(code: int, status: str | None, message: str | None, details: dict | None) -> Decision:
    """Map an HTTP error from the API to an action."""
    msg = (message or "").lower()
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
