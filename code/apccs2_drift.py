# Source: someonee12345678-hue/Opencode- research/prototypes/certification/suite/tools/drift.py @ 94d7c77 (Owner's own code; copied for apccs canaries #361)
"""Inputs: Probe observations and baselines. Outputs: Bernoulli drift statistics. Errors: Invalid inputs raise."""

from collections.abc import Iterable

import hashlib
import math

# p_chart_limits comes from the companion stats.py at the same revision.

def p_chart_limits(baseline: float, sample_size: int) -> dict:
    """Return the 3-sigma control limits for a proportion.

    Inputs: Baseline proportion and sample size. Outputs: Three-sigma limits.
    Errors: Nonpositive sample size.
    """
    p = float(baseline)
    n = int(sample_size)
    if n <= 0:
        raise ValueError("the sample size must be positive")
    spread = math.sqrt(max(p * (1.0 - p), 0.0) / n)
    lower = max(0.0, p - 3.0 * spread)
    upper = min(1.0, p + 3.0 * spread)
    return {
        "baseline": p,
        "sample_size": n,
        "lower": round(lower, 6),
        "upper": round(upper, 6),
        "sigma": round(spread, 6),
    }


class BernoulliCusum:
    """One-sided Bernoulli CUSUM for a failure rate moving from p0 to p1."""

    def __init__(self, p0=0.10, p1=0.30, watch=3.0, alarm=5.0):
        if not (0 < p0 < p1 < 1):
            raise ValueError("require 0 < p0 < p1 < 1")
        if not (0 < watch <= alarm):
            raise ValueError("require 0 < watch <= alarm")
        self.p0 = p0
        self.p1 = p1
        self.watch = watch
        self.alarm = alarm
        self._fail_weight = math.log(p1 / p0)
        self._ok_weight = math.log((1 - p1) / (1 - p0))
        self.reset()

    def reset(self) -> None:
        """Inputs: Current detector. Outputs: Cleared score and latch.
        Errors: None.
        """
        self.score = 0.0
        self.answers = 0
        self.alarmed_at = None
        self.state = "ok"

    def update(self, failed: bool) -> str:
        """Inputs: Observed failure flag. Outputs: Current detector state.
        Errors: None.
        """
        self.answers += 1
        weight = self._fail_weight if failed else self._ok_weight
        self.score = max(0.0, self.score + weight)
        if self.score >= self.alarm or self.alarmed_at is not None:
            # An alarm stays on until reset() (after recertification), so a few
            # good answers can't hide a drift that was already caught.
            if self.alarmed_at is None:
                self.alarmed_at = self.answers
            self.state = "alarm"
        elif self.score >= self.watch:
            self.state = "watch"
        else:
            self.state = "ok"
        return self.state


def baseline_key(template_text: str, question_order: object, context_length: int) -> str:
    """Return a stable 16-character key for one drift/position baseline.

    Inputs: Probe template, question order and context size. Outputs: Stable baseline identifier.
    Errors: None.
    """
    payload = "\n".join(
        (str(template_text), str(question_order), str(context_length))
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class DriftMonitor:
    """Track CUSUMs overall, by tag, and by day for several models."""

    def __init__(self, p0=0.10, p1=0.30, watch=3.0, alarm=5.0):
        self.p0 = p0
        self.p1 = p1
        self.watch = watch
        self.alarm = alarm
        self._models = {}
        self.rebaseline_needed = set()

    def _new_cusum(self):
        return BernoulliCusum(self.p0, self.p1, self.watch, self.alarm)

    def record(self, model: str, key: str, failed: bool, tags: tuple|None=(), day: str|None=None) -> None:
        """Record one answer.

        Inputs: Model, baseline key, failure flag and optional tags and day. Outputs: Updated model accumulators.
        Errors: Invalid detector settings.
        """
        if tags is None:
            tags = ()

        if model in self._models and self._models[model]["key"] != key:
            del self._models[model]
            self.rebaseline_needed.add(model)

        if model not in self._models:
            self._models[model] = {
                "key": key,
                "cusum": self._new_cusum(),
                "tags": {},
                "days": {},
                "latest_day": None,
            }

        state = self._models[model]
        state["cusum"].update(failed)

        for tag in tags:
            if tag not in state["tags"]:
                state["tags"][tag] = self._new_cusum()
            state["tags"][tag].update(failed)

        if day is not None:
            counts = state["days"].setdefault(day, [0, 0])
            if failed:
                counts[0] += 1
            counts[1] += 1
            state["latest_day"] = day

    def day_backstop(self, failures: int, answers: int) -> bool:
        """Return True when one day's accuracy is below the p-chart limit.

        Inputs: Daily failure and answer counts. Outputs: Whether accuracy crossed the lower limit.
        Errors: None.
        """
        if answers <= 0:
            return False
        limits = p_chart_limits(1 - self.p0, answers)
        accuracy = (answers - failures) / answers
        return accuracy < limits["lower"]

    def status(self, model: str) -> dict:
        """Inputs: Tracked model name. Outputs: Detector and baseline status.
        Errors: Unknown model.
        """
        state = self._models[model]
        overall_state = state["cusum"].state
        latest_day = state["latest_day"]
        if latest_day is not None:
            failures, answers = state["days"][latest_day]
            if self.day_backstop(failures, answers):
                overall_state = "alarm"

        return {
            "model": model,
            "key": state["key"],
            "state": overall_state,
            "score": round(state["cusum"].score, 4),
            "answers": state["cusum"].answers,
            "tags": {
                tag: cusum.state for tag, cusum in state["tags"].items()
            },
            "code": "UC-D1" if overall_state == "alarm" else None,
            "rebaseline_needed": model in self.rebaseline_needed,
        }

    def models(self) -> list[str]:
        """Inputs: Recorded models. Outputs: Sorted model names.
        Errors: None.
        """
        return sorted(self._models)


def ewma(values: Iterable[float], lam: float=0.2, start: float|None=None) -> list[float]:
    """Exponentially weighted moving average for the dashboard chart only.

    Inputs: Observations, smoothing factor and optional initial value. Outputs: Smoothed observations.
    Errors: None.
    """
    values = list(values)
    if not values:
        return []

    out = []
    smooth = values[0] if start is None else start
    for index, value in enumerate(values):
        if index == 0 and start is None:
            smooth = value
        else:
            smooth = lam * value + (1 - lam) * smooth
        out.append(smooth)
    return out


def pooled_certification(
    daily: Iterable[tuple[int,int]], best_rate: float, bar: float=0.05, min_days: int=7, min_answers: int=100
) -> dict:
    """Pool recent days and decide whether a within-bar claim is allowed.

    Inputs: Daily results and certification thresholds. Outputs: Eligibility and Wilson interval.
    Errors: Invalid observation counts.
    """
    daily = list(daily)
    window = daily[-min_days:] if min_days > 0 else []
    days = len(window)
    correct = sum(correct for correct, _ in window)
    answers = sum(answers for _, answers in window)
    rate = (correct / answers) if answers else None

    if answers:
        z = 1.96
        phat = rate
        denominator = 1 + z * z / answers
        center = (phat + z * z / (2 * answers)) / denominator
        margin = (
            z
            * math.sqrt(
                phat * (1 - phat) / answers
                + z * z / (4 * answers * answers)
            )
            / denominator
        )
        wilson_low = max(0.0, center - margin)
        wilson_high = min(1.0, center + margin)
    else:
        wilson_low = None
        wilson_high = None

    reasons = []
    if days < min_days:
        reasons.append("fewer than %d days" % min_days)
    if answers < min_answers:
        reasons.append("fewer than %d answers" % min_answers)

    return {
        "eligible": not reasons,
        "rate": rate,
        "answers": answers,
        "days": days,
        "wilson_low": wilson_low,
        "wilson_high": wilson_high,
        "within_bar": rate is not None and rate >= best_rate - bar,
        "reason": "; ".join(reasons) if reasons else None,
    }
