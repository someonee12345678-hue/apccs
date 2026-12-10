"""Inputs: Short project conversations and a profile.
Outputs: Project briefs and interview choices.
Errors: Invalid inputs or unsafe kid goals raise.
"""

import re
from dataclasses import dataclass, replace

from apccs2_intake_gate import ARTIFACT, REQUEST, score_intent

# Question themes adapted from Spec Kitty's specify and plan interviews (MIT):
# problem, success, scope, approach, risks and dependencies.
QUESTIONS = (
    ("audience", "Who will use it?", ("Me", "Me and my friends", "Anyone")),
    ("device", "Where should it work first?", ("In a web browser", "On my phone", "On my computer")),
)
UNSAFE = re.compile(
    r"\b(?:malware|ransomware|keyloggers?|phishing|doxx?ing|porn|sexual content|nudes?|swatting|"
    r"steal\w* (?:\w+ )?(?:passwords?|accounts?)|hack\w* (?:into |someone'?s? )?(?:accounts?|computers?|school)|"
    r"(?:build|make|assemble|design) (?:a |an )?(?:bomb|gun|weapon)|"
    r"(?:hurt|kill|poison) (?:myself|someone|people|animals)|self[- ]harm|suicide|suicidal|"
    r"bypass (?:parental controls|safety filters))\b", re.I
)
REFUSAL = "I can help with a safe project. That idea could hurt someone or put their privacy at risk. Want to try a different idea?"


@dataclass(frozen=True)
class Brief:
    name: str
    goal: str
    audience: str
    device: str
    must: tuple[str, ...]
    nice: tuple[str, ...]
    checks: tuple[str, ...]
    problems: tuple[tuple[str, str], ...]
    milestones: tuple[str, ...]


def interview(messages: list[str], profile: str) -> tuple[Brief, list[dict]]:
    """Inputs: Chat messages and the active profile.
    Outputs: Inferred brief and remaining choices.
    Errors: Invalid input or unsafe kid goals raise.
    """
    if (profile not in {"kid", "owner"} or not isinstance(messages, list)
            or not 1 <= len(messages) <= 12
            or any(not isinstance(item, str) or not item.strip() or len(item) > 2000 for item in messages)):
        raise ValueError("Enter a short project idea.")
    conversation = " ".join(" ".join(message.split()) for message in messages)
    if profile == "kid" and UNSAFE.search(conversation):
        raise PermissionError(REFUSAL)
    first = " ".join(max(messages, key=score_intent).split())
    name_match = re.search(r'\b(?:called|named)\s+["“]([^"”]{1,60})["”]|\b(?:called|named)\s+([\w -]{1,60}?)(?=\s+(?:for|with|that)\b|[,.!?;]|$)', conversation, re.I)
    artifact = re.search(rf"\b(?:[\w-]+ )?{ARTIFACT}\b", first, re.I)
    idea = artifact.group() if artifact else "My Project"
    idea = re.sub(r"^(?:a|an|the|me|my|this|make|build|create|code|program) ", "", idea, flags=re.I)
    name = (next(group for group in name_match.groups() if group) if name_match else idea.title()).strip()
    audience_match = re.search(r"\bfor (my friends|my family|my class|kids|me|everyone)\b", conversation, re.I)
    device_match = re.search(r"\b(browser|phone|computer|tablet)\b", conversation, re.I)
    must_haves = []
    nice_haves = []
    for clause in re.split(r"[.!?;]+", conversation):
        optional = re.search(r"\b(?:maybe|nice to have|if there is time)[:, ]+(.+)", clause, re.I)
        if optional:
            nice_haves.append(optional[1].strip())
            clause = clause[:optional.start()]
        feature = re.search(r"\b(?:with|add|include|must have|needs) (.+)", clause, re.I)
        if feature:
            must_haves.extend(item.strip() for item in re.split(r",\s*|\s+and\s+", feature[1]) if item.strip())
    must = tuple(dict.fromkeys(must_haves))[:5] or (f"Make the first working version of {name}.",)
    checks = (tuple(f"Open {name} and try this feature: {feature.rstrip('.')}." for feature in must)
              if must_haves else (f"Open {name} on the first device and try its main activity from start to finish.",))
    problems = [
        ("The idea gets too big", "Build the smallest version first, then add extras."),
        ("A device is too slow or small", "Check it on the first device before adding more."),
    ]
    if re.search(r"\b(internet|online|api|paid|accounts?|cloud)\b", conversation, re.I):
        problems.append(("A service needs internet or money", "Use a free local option or leave that feature for later."))
    goal = re.sub(rf"^{REQUEST}\s+(?:me )?", "", first, flags=re.I)
    brief = Brief(name, f"Build {goal.rstrip(' .!?')}.",
                  audience_match[1] if audience_match else "Me",
                  f"On a {device_match[1].lower()}" if device_match else "In a web browser",
                  must, tuple(dict.fromkeys(nice_haves)), checks, tuple(problems),
                  ("Make a small working version", "Try every must-have and fix problems"))
    inferred = {"audience": audience_match, "device": device_match}
    return brief, [{"id": key, "question": label, "choices": choices, "default": choices[0]}
                   for key, label, choices in QUESTIONS if not inferred[key]]


def answer(brief: Brief, questions: list[dict], choices: dict) -> Brief:
    """Inputs: A brief, visible questions and supplied choices.
    Outputs: Brief with selected answers.
    Errors: ValueError for invalid choices.
    """
    allowed = {question["id"]: question for question in questions}
    if not isinstance(choices, dict) or choices.keys() - allowed.keys():
        raise ValueError("Choose an answer from the list.")
    for key, value in choices.items():
        if value not in allowed[key]["choices"]:
            raise ValueError("Choose an answer from the list.")
    return replace(brief, **choices)
