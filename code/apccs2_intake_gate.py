"""Inputs: Chat messages and an optional free opinion.
Outputs: Deterministic intent scores and decisions.
Errors: ValueError for invalid chat.
"""

import re
from collections.abc import Callable

CONFIRM = "Want me to turn this into a project so I remember it and build it step by step?"
ARTIFACT = r"apps?|games?|web\s?sites?|bots?|programs?|scripts?|tools?|dashboards?|calculators?|software"
VERB = r"make|build|create|code|program|develop|write"
REQUEST = rf"(?:(?:can|could|would|will) you\s+(?:help me\s+)?|(?:i want|i need) you to\s+)?(?:please\s+)?(?:{VERB})\b"


def score_intent(message: str, *, follow_up: bool = False) -> int:
    """Inputs: A chat message and follow-up flag.
    Outputs: Integer intent score.
    Errors: ValueError for blank or non-text input.
    """
    if not isinstance(message, str) or not message.strip():
        raise ValueError("Enter a message first.")
    value = message.strip().casefold()
    if re.match(r"^(?:what\b|why\b|who\b|when\b|where\b|how\b|tell me\b|explain\b|show me how\b)", value):
        return 0
    if re.search(r"\b(?:don't|do not|no need to|never)\s+(?:make|build|create|code|program|write)\b", value):
        return 0
    score = 2 * bool(re.search(rf"\b(?:{VERB})\b", value))
    score += 2 * bool(re.search(rf"\b(?:{ARTIFACT})\b", value))
    score += 3 * bool(re.match(REQUEST, value))
    score += bool(re.search(r"\bcan you make\b", value))
    if re.match(r"^(?:i|we) (?:make|build|create|code|program|develop|write)\b", value):
        score -= 2
    if follow_up and re.match(r"^(?:also\s+|please\s+|and\s+)*(?:add|include|let it|make it)\b", value):
        score += 7
    return score


def decide(message: str, *, follow_up: bool = False, second_opinion: Callable[[str], str] | None = None) -> str:
    """Inputs: A message, follow-up flag and optional free opinion.
    Outputs: Chat, confirm or intake.
    Errors: Invalid message errors propagate.
    """
    score = score_intent(message, follow_up=follow_up)
    if score >= 7:
        return "intake"
    if score < 4:
        return "chat"
    if second_opinion is not None:
        try:
            if second_opinion(message) == "intake":
                return "intake"
        except (OSError, ValueError):
            pass
    return "confirm"


def slip_kind(message: str) -> str:
    """Inputs: A chat message.
    Outputs: The job-slip kind for it (issue #641): ANSWER,
    SOURCE CODE ONLY, RESEARCH, CHANGE or BUILD. The gate's three
    answers have no room for "source code in a file, don't build";
    the slip kind is that missing answer.
    Errors: JobSlipError from apccs2_job_slip for invalid input.
    """
    import apccs2_job_slip

    return apccs2_job_slip.classify_kind(message)
