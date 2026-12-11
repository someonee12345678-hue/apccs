"""GeminiHarness: the reliable front door to Gemini.

One call = one job. For each job it:
  1. refuses private data on the free tier (privacy gate)
  2. returns a finished identical job from the ledger instead of paying twice (idempotency)
  3. walks the model fallback chain, skipping models with no allowance on this tier
  4. waits for quota before calling (limiter), stops at the daily budget
  5. retries transient errors with exponential backoff + full jitter, honouring Google's RetryInfo
  6. handles finish reasons: MAX_TOKENS (lower thinking / raise output cap), RECITATION (reword),
     SAFETY family (stop, human review), malformed/empty (retry)
  7. validates text and JSON in code, with a bounded repair loop
  8. writes every attempt, token count and cost to the ledger
"""
from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .config import HarnessConfig, ModelProfile
from .errors import (FINISH_BLOCKED, FINISH_RETRY, Action, BudgetExceeded, HarnessError, JobFailed,
                     PolicyBlocked, QuotaExhausted, TooLarge, classify_http_error)
from .ledger import Ledger
from .limiter import Limiter
from .schemas import SCHEMAS
from .transport import ApiError, Request, Transport, estimate_tokens
from .validate import check_json, check_text, repair_prompt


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
    schema: str | None = None              # a key of schemas.SCHEMAS
    data_class: str = "public"             # "public" or "private" (case files, names, client facts)
    use_search: bool = False
    use_url_context: bool = False
    thinking_level: str | None = None
    max_output_tokens: int | None = None
    min_chars: int = 1
    sampling: dict | None = None
    job_id: str | None = None

    def idem_key(self) -> str:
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

    def _check_budget(self) -> None:
        if self.cfg.tier == "paid" and self.ledger.spend_today() >= self.cfg.daily_budget_usd:
            raise BudgetExceeded(f"daily budget ${self.cfg.daily_budget_usd:.2f} reached")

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
        idem = job.idem_key()
        done = self.ledger.find_done(idem)
        if done:
            res = json.loads(done["result"] or "{}")
            return Result(done["job_id"], True, res.get("text", ""), res.get("parsed"), done["model_used"],
                          done["attempts"], done["cost_usd"], res.get("grounding", {}), res.get("notes", []), True)

        prev = self.ledger.find_by_idem(idem)       # an earlier failed/blocked run of the same job
        job_id = prev["job_id"] if prev else (job.job_id or idem[:16])
        self.ledger.start_job(job_id, idem, job.kind, job.chain, job.data_class, self._record(job))

        if job.data_class == "private" and self.cfg.tier == "free" and not self.cfg.allow_private_on_free:
            reason = ("private data is not sent on the free tier: Google uses free-tier prompts to improve "
                      "its products. Switch the project to the paid tier or mark the job public.")
            self.ledger.finish_job(job_id, "blocked", error=reason)
            raise PolicyBlocked(reason)

        schema_model = SCHEMAS[job.schema] if job.schema else None
        json_schema = schema_model.model_json_schema() if schema_model else None
        est = estimate_tokens(job.prompt + (job.system or ""))
        notes: list[str] = []
        last_problem = "no model in the chain could run"
        quota_skips = 0
        chain = self.cfg.chain(job.chain)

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
                raise TooLarge(f"~{est} tokens > {profile.name} window {profile.max_input}; chunk it (chunker.py)")

            outcome = self._run_on_model(job, job_id, profile, limits, schema_model, json_schema, est, notes)
            if isinstance(outcome, Result):
                return outcome
            last_problem = outcome
            if outcome.startswith("quota:"):
                quota_skips += 1

        self.ledger.finish_job(job_id, "failed", error=last_problem)
        if quota_skips == len(chain):
            raise QuotaExhausted("every model in the chain is out of quota for today (resets midnight Pacific)")
        raise JobFailed(last_problem, attempts=self.ledger.job(job_id)["attempts"])

    # ------------------------------------------------------------------ one model
    def _run_on_model(self, job, job_id, profile, limits, schema_model, json_schema, est, notes) -> Result | str:
        prompt = job.prompt
        thinking = self._thinking(profile, job.thinking_level)
        max_out = job.max_output_tokens
        attempt = repairs = overloads = recitations = 0
        while attempt < self.cfg.max_attempts_per_model:
            attempt += 1
            self._check_budget()
            if not self.limiter.acquire(profile.name, limits, est):
                self.ledger.mark_exhausted(profile.name)
                notes.append(f"{profile.name}: daily quota used up")
                return "quota: daily allowance used up"
            started = time.time()
            req = Request(
                model=profile.name, prompt=prompt, system=job.system, max_output_tokens=max_out,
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
                if thought > out and lower:
                    log("retry", f"truncated: thinking used {thought} tokens; thinking {thinking}->{lower}")
                    thinking = lower
                elif (max_out or 0) < profile.max_output:
                    new = min(profile.max_output, max(2 * (max_out or 8192), 8192))
                    log("retry", f"truncated at {max_out}; raising output cap to {new}")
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
            parsed = chk.parsed.model_dump() if chk.parsed else None
            result_body = {"text": resp.text, "parsed": parsed, "grounding": resp.grounding,
                           "url_context": resp.url_context, "notes": notes, "model_version": resp.model_version}
            self.ledger.finish_job(job_id, "done", model=profile.name, result=result_body)
            row = self.ledger.job(job_id)
            return Result(job_id, True, resp.text, parsed, profile.name, row["attempts"], row["cost_usd"],
                          resp.grounding, notes)
        return f"{profile.name}: gave up after {self.cfg.max_attempts_per_model} attempts"
