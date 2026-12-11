# Source: someonee12345678-hue/Opencode- research/prototypes/certification/suite/tools/stats.py @ 94d7c77 (Owner's own code; needed by drift.py)
"""Statistical process control for live metrics.

Certification sets a floor. Monitoring defends it. Each live metric for a
model at a step gets a baseline from certification and control limits from the
size of the traffic.

Two methods:

* p-chart, 3 sigma, for a rate that jumps. A point outside the limits is a
  statistically significant change, not noise.
* CUSUM, for a slow drift. The p-chart is blind to a small drop that never
  crosses a limit; the CUSUM accumulates it.

Sample size for a 5-point drop uses the two-proportion z formula:

    n = (z(alpha/2) * sqrt(2 * pbar * qbar) + z(beta) * sqrt(p0*q0 + p1*q1))^2
        / (p0 - p1)^2

with p0 the baseline, p1 = p0 - drop, pbar = (p0 + p1) / 2, alpha = 0.05 and
power = 0.80. The z values are the standard ones: 1.96 and 0.8416.
"""

import math

Z_ALPHA = 1.96
Z_BETA = 0.8416


def p_chart_limits(baseline, sample_size):
    """Return the 3-sigma control limits for a proportion."""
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


def crossed_control_limit(value, limits):
    """Return True when a measured rate sits outside the control limits."""
    if value is None or limits is None:
        return False
    if value < limits["lower"]:
        return True
    if value > limits["upper"]:
        return True
    return False


def sample_size_for_drop(baseline, drop, alpha=0.05, power=0.80):
    """Return how many requests are needed to catch a drop of `drop` points.

    Uses the two-proportion z formula. The result is rounded up.
    """
    p0 = float(baseline)
    delta = float(drop)
    if delta <= 0:
        raise ValueError("the drop must be positive")
    if p0 - delta <= 0:
        raise ValueError("the drop cannot reach zero")
    p1 = p0 - delta
    pbar = (p0 + p1) / 2.0
    qbar = 1.0 - pbar
    numerator = (
        Z_ALPHA * math.sqrt(2.0 * pbar * qbar)
        + Z_BETA * math.sqrt(p0 * (1.0 - p0) + p1 * (1.0 - p1))
    ) ** 2
    denominator = (p0 - p1) ** 2
    return int(math.ceil(numerator / denominator))


def sample_size_epsilon_rule(baseline, drop, z=Z_ALPHA):
    """Return the simpler rule-of-three style sample size for a drop.

    n = z^2 * p * (1 - p) / drop^2. It is the same idea with one proportion
    and no power term, so it understates what is really needed. It is kept
    because it is the number most people quote, and the standard shows both.
    """
    p = float(baseline)
    delta = float(drop)
    if delta <= 0:
        raise ValueError("the drop must be positive")
    return int(math.ceil((z ** 2) * p * (1.0 - p) / (delta ** 2)))


def sample_size_explanation(baseline, drop, alpha=0.05, power=0.80):
    """Return the sample size with the formula written out."""
    n = sample_size_for_drop(baseline, drop, alpha=alpha, power=power)
    p0 = float(baseline)
    p1 = p0 - float(drop)
    pbar = (p0 + p1) / 2.0
    qbar = 1.0 - pbar
    return {
        "n": n,
        "baseline": p0,
        "drop": float(drop),
        "alpha": alpha,
        "power": power,
        "z_alpha": Z_ALPHA,
        "z_beta": Z_BETA,
        "formula": (
            "n = (z(alpha/2)*sqrt(2*pbar*qbar) + z(beta)*sqrt(p0*q0+p1*q1))^2"
            " / (p0-p1)^2"
        ),
        "worked": (
            "p0=%.4f p1=%.4f pbar=%.4f -> n=%.4f -> %d requests"
            % (p0, p1, pbar, (p0 - p1) and n, n)
        ),
    }


def cusum(series, baseline, threshold=0.05, slack=0.5):
    """Run a one-sided CUSUM for a slow downward drift.

    Returns whether the series signalled and the index at which it fired.
    """
    values = [float(value) for value in series or ()]
    target = float(baseline)
    allowance = float(slack) * float(threshold)
    accumulated = 0.0
    signalled = False
    index = -1
    for position, value in enumerate(values):
        accumulated = max(0.0, accumulated + (target - value) - allowance)
        if accumulated > float(threshold):
            signalled = True
            index = position
            break
    return {
        "signalled": signalled,
        "index": index,
        "accumulated": round(accumulated, 6),
        "threshold": float(threshold),
    }


def _two_consecutive_crossings(values, limits):
    """Return True when two adjacent points both sit outside the limits."""
    previous = False
    for value in values:
        current = crossed_control_limit(value, limits)
        if previous and current:
            return True
        previous = current
    return False


def monitor_metric(
    observations, baseline, sample_size, method="p_chart", canary_failed=False
):
    """Check a live metric against its control limits.

    ``observations`` is the recent series of measured rates for one metric of
    one model at one step. Returns the drift verdict and the error code.

    A single control-limit crossing is watched, not acted on. Drift is
    confirmed only by a canary failure or two consecutive crossings; this is
    the rule in §14.1 and §14.3.
    """
    values = [float(value) for value in observations or ()]
    limits = p_chart_limits(baseline, sample_size)
    if method == "cusum":
        result = cusum(values, baseline=baseline)
        drift = bool(result["signalled"] or canary_failed)
        detail = {
            "method": "cusum",
            "cusum": result,
            "canary_failed": bool(canary_failed),
            "watched": False,
            "limits": limits,
        }
    else:
        recent = values[-int(sample_size):] if values else []
        crossings = [
            value for value in recent if crossed_control_limit(value, limits)
        ]
        consecutive = _two_consecutive_crossings(recent, limits)
        rate = sum(recent) / len(recent) if recent else None
        drift = bool(consecutive or canary_failed)
        detail = {
            "method": "p_chart",
            "rate": round(rate, 6) if rate is not None else None,
            "crossings": len(crossings),
            "consecutive_crossings": consecutive,
            "canary_failed": bool(canary_failed),
            "watched": bool(crossings) and not drift,
            "limits": limits,
        }
    return {
        "drift": drift,
        "error_code": "UC-D1" if drift else None,
        "baseline": float(baseline),
        "sample_size": int(sample_size),
        "observations": len(values),
        **detail,
    }
