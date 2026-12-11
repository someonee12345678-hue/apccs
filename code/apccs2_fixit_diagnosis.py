"""Inputs: Runner logs and baseline probes.
Outputs: Failure identities, incident dispositions and confidence estimates.
Errors: Invalid probe counts raise ValueError.
"""

from dataclasses import dataclass
from hashlib import sha256
from math import log, sqrt
import re

# Sutura: core/diagnose/classify.ts and core/engine/failure-identity.ts.
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\S+\s+")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
HEADER = re.compile(r"(?:Run|\$)\s+(\S.*)")
ACTION = re.compile(r"[\w.-]+(?:/[\w.-]+)+@\S+")
TEST = re.compile(r"(?m)^\s*(?:FAIL(?:ED)?|ERROR):?\s+([\w./-]+\.py::\S+|test_\w+(?: \([\w.]+\))?)")
SIGNATURES = {
    "test": (TEST, re.compile(r"AssertionError|\b\d+ failed\b")),
    "build": (re.compile(r"SyntaxError|IndentationError"), re.compile(r"Cannot find module ['\"]\.")),
    "typecheck": (re.compile(r"\berror TS\d+:|\berror: .+\[[\w-]+\]"),),
    "lint": (re.compile(r"\b(?:ruff|eslint)\b.*\berror\b", re.I),),
    "infra": (re.compile(r"HTTP\s+5\d\d|ECONNRESET|connection reset|rate limit", re.I),),
}


def trim_log(log_text: str) -> str:
    """Inputs: Raw runner log.
    Outputs: Bounded evidence with the latest run header.
    Errors: None for text input.
    """
    tail = log_text[-1_000_000:]
    lines = tail.splitlines()
    recent = lines[-150:]
    for line in reversed(lines[:-150]):
        if command_header(line):
            recent.insert(0, line)
            break
    return "\n".join(line[:480] for line in recent)


def payload(line: str) -> str:
    """Inputs: Runner log row.
    Outputs: Log message with metadata and color removed.
    Errors: None for text input.
    """
    last = line.rsplit("\t", 1)[-1].strip()
    return ANSI.sub("", STAMP.sub("", last)).strip()


def command_header(line: str) -> str | None:
    """Inputs: Runner log row.
    Outputs: Shell run header if present.
    Errors: None for text input.
    """
    field = line.rsplit("\t", 1)[-1].strip()
    value = payload(line)
    if STAMP.match(field) and not value.startswith("##[group]Run "):
        return None
    match = HEADER.fullmatch(value.removeprefix("##[group]"))
    if match and not ACTION.fullmatch(match[1]) and not match[1].startswith("#"):
        return match[1]
    return None


@dataclass(frozen=True)
class Diagnosis:
    kind: str
    confidence: float
    command: str | None
    identity: str | None
    excerpt: str


def diagnose(log_text: str) -> Diagnosis:
    """Inputs: Runner log or fixture text.
    Outputs: Mechanical classification, identity, and bounded evidence.
    Errors: None for text input.
    """
    excerpt = trim_log(log_text)
    lines = excerpt.splitlines()
    command = None
    for index, line in enumerate(lines):
        header = command_header(line)
        if header is None:
            continue
        command = header
        script = []
        for raw in lines[index + 1:]:
            value = payload(raw)
            if value.startswith(("##[endgroup]", "env:", "with:")) or command_header(raw):
                break
            if value.startswith("shell:"):
                if script:
                    command = "\n".join(script)
                break
            if value and not value.startswith("#"):
                script.append(value)
    evidence = "\n".join(payload(line) for line in lines)
    scores = {kind: sum(bool(pattern.search(evidence)) for pattern in patterns)
              for kind, patterns in SIGNATURES.items()}
    kind = max(scores, key=scores.__getitem__)
    score = scores[kind]
    tests = sorted(set(TEST.findall(evidence)))
    identity = sha256("\n".join(tests).encode()).hexdigest() if tests and kind == "test" else None
    return Diagnosis(kind if score else "unknown", min(.95, .65 + .1 * score) if score else 0,
                     command, identity, excerpt)


def reproduces(native: Diagnosis, command: str, log_text: str, exit_code: int,
               *, complete: bool) -> bool:
    """Inputs: Native diagnosis, executed command and probe details.
    Outputs: Whether complete test identities agree.
    Errors: None for valid probes.
    """
    if not complete or not 0 < exit_code <= 255 or native.command != command:
        return False
    return bool(native.identity and native.identity == diagnose(log_text).identity)


# Sutura: core/incidents/classify.ts. Descriptive evidence grants no permission.
def incident_disposition(*, authenticated: bool, complete: bool, scope_matches: bool,
                         cause: str, confidence: str, support: str,
                         excluded: bool = False) -> str:
    """Inputs: Controller-supplied incident evidence and exclusion state.
    Outputs: Descriptive repair disposition.
    Errors: None for valid inputs.
    """
    if excluded:
        return "intentionally-excluded"
    evidenced = authenticated and complete and scope_matches and confidence == "confirmed"
    if evidenced and cause == "source-defect" and support == "candidate-supported":
        return "repair-supported"
    if cause == "sutura-internal" and evidenced:
        return "escalation"
    environmental = {"live-probe", "provider-resource", "network", "installation", "credential-boundary"}
    if support == "unsupported" or (evidenced and cause in environmental):
        return "observe-only"
    return "escalation"


# Sutura: core/engine/flake-confidence.ts.
@dataclass(frozen=True)
class FlakeConfidence:
    decision: str
    stop_reason: str
    reproduced: int
    probability: float
    interval: tuple[float, float]
    log_likelihood_ratio: float


def flake_confidence(exit_codes: list[int], maximum_attempts: int) -> FlakeConfidence:
    """Inputs: Bounded ordered probe exit codes.
    Outputs: Sequential decision and Wilson interval.
    Errors: Invalid probe evidence raises ValueError.
    """
    count = len(exit_codes)
    if (type(maximum_attempts) is not int or not 0 < count <= maximum_attempts
            or any(type(code) is not int or not 0 <= code <= 255 for code in exit_codes)):
        raise ValueError("Invalid reproduction evidence")
    failures = sum(code != 0 for code in exit_codes)
    mixed = 0 < failures < count
    ratio = (2 * failures - count) * log(4)
    decision, reason = "continue", "continue"
    if count == maximum_attempts:
        decision = "intermittent" if mixed else "real" if failures else "flaky"
        reason = "maximum-attempts"
    elif not mixed and abs(ratio) > log(19):
        decision, reason = ("real", "failure-boundary") if failures else ("flaky", "pass-boundary")
    probability = failures / count
    z = 1.959963984540054
    denominator = 1 + z * z / count
    center = (probability + z * z / (2 * count)) / denominator
    margin = z * sqrt((probability * (1 - probability) + z * z / (4 * count)) / count) / denominator
    return FlakeConfidence(decision, reason, failures, probability,
                           (max(0, center - margin), min(1, center + margin)), ratio)
