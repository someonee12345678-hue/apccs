"""Inputs: The Owner's own words, fact sources and run state.
Outputs: One job slip per job, a ready check, per-action checks
against the slip, and a hand-in comparison.
Errors: JobSlipError (a ValueError) with a JS_ code for bad input.

Issue #641: a bot does the one thing it was asked, or it doesn't
start. Plain software writes the slip before any bot is called;
the kind can only be made bigger by the Owner's own words.
"""

import json
import os
import re
from pathlib import Path

KIND_ANSWER = "ANSWER"
KIND_SOURCE = "SOURCE CODE ONLY"
KIND_RESEARCH = "RESEARCH"
KIND_CHANGE = "CHANGE"
KIND_BUILD = "BUILD"

KINDS = (KIND_ANSWER, KIND_SOURCE, KIND_RESEARCH, KIND_CHANGE, KIND_BUILD)

KIND_RANK = {KIND_ANSWER: 0, KIND_RESEARCH: 1, KIND_SOURCE: 2,
             KIND_CHANGE: 3, KIND_BUILD: 4}

MUST_RETURN = {
    KIND_ANSWER: "one reply; no files changed",
    KIND_SOURCE: "one file holding the source code; nothing run, nothing pushed",
    KIND_RESEARCH: "an answer naming the sources it came from; no files changed",
    KIND_CHANGE: "the named change only, in the named place",
    KIND_BUILD: "the working thing, with its tests passing",
}

REQUIRED_FACTS = {
    KIND_ANSWER: (),
    KIND_SOURCE: ("purpose", "where_it_runs"),
    KIND_RESEARCH: ("question",),
    KIND_CHANGE: ("target", "change"),
    KIND_BUILD: ("project", "purpose", "success_test", "must_not_change"),
}

DEFAULTABLE_FACTS = {
    KIND_SOURCE: {"file_format": "the format named in the request, else Markdown"},
    KIND_CHANGE: {"run_tests": "yes, the changed project's own tests"},
    KIND_BUILD: {"run_tests": "yes, the project's own tests"},
}

FACT_QUESTIONS = {
    "project": "Which project is this for?",
    "purpose": "What should it do?",
    "success_test": "How will we know it works?",
    "must_not_change": "What must not change?",
    "where_it_runs": "Where will it run?",
    "question": "What is the question?",
    "target": "What should be changed?",
    "change": "What change should be made?",
}

FACT_CHOICES = {
    "where_it_runs": ["On my phone (Termux)", "On GitHub", "On my computer"],
}

WRITE_TOOLS = ("write", "edit", "create_file", "delete", "push", "merge", "run")
NO_FILE_KINDS = (KIND_ANSWER, KIND_RESEARCH)

_CODE_WORD = r"(?:code|script|function|program|source)"


class JobSlipError(ValueError):
    """Inputs: a JS_ coded message. Outputs: the error. Errors: none."""


def classify_kind(message: str) -> str:
    """Inputs: The Owner's message, word for word.
    Outputs: One kind: ANSWER, SOURCE CODE ONLY, RESEARCH, CHANGE or
    BUILD. When the kind is unclear the smaller one wins; "source
    code" never means BUILD.
    Errors: JobSlipError for blank or non-text input.
    """
    if not isinstance(message, str) or not message.strip():
        raise JobSlipError("JS_BAD_MESSAGE: enter the Owner's words first")
    text = message.strip().casefold()
    if re.search(r"\bsource code\b", text):
        return KIND_SOURCE
    negated = re.search(r"\b(?:don'?t|do not|never|not)\b[^.]*\b(?:build|run|make)\b", text)
    if negated and re.search(rf"\b{_CODE_WORD}\b", text):
        return KIND_SOURCE
    has_link = re.search(r"(?:https?://|www\.)", text)
    if has_link and ("?" in text or re.search(r"\b(?:help|think|look|check)\b", text)):
        return KIND_RESEARCH
    if re.search(r"\b(?:research|look into|find out|investigate)\b", text):
        return KIND_RESEARCH
    if re.search(r"\bjust the code\b|\bcode only\b", text):
        return KIND_SOURCE
    hands_over_code = re.search(
        rf"\b(?:write|give|show|send|make|create|hand|pass)\b[^.]*\b{_CODE_WORD}\b", text)
    builds_it = re.search(r"\b(?:build (?:it|this|that|me)|run it|install it|deploy)\b", text)
    if hands_over_code and not builds_it:
        return KIND_SOURCE
    if re.match(r"^(?:what|why|who|when|where|how|is|are|do|does|did)\b", text):
        return KIND_ANSWER
    if re.search(r"\b(?:fix|change|update|repair|rename|adjust|correct)\b", text) \
            and re.search(r"\bthe\b", text):
        return KIND_CHANGE
    artifact = r"(?:apps?|games?|websites?|bots?|tools?|dashboards?|software|projects?)"
    if re.search(r"\b(?:build|make|create|develop)\b", text) \
            and (re.search(rf"\b{artifact}\b", text) or re.search(r"\bbuild it\b", text)):
        return KIND_BUILD
    if re.search(r"\bbuild\b", text):
        return KIND_BUILD
    return KIND_ANSWER


def make_slip(number: int, owner_words: str, *, kind: str = "",
              facts: dict = None, may_touch: tuple = (),
              may_not_touch: tuple = (), limits: dict = None,
              lane: str = "", profile: str = "adult",
              contains_private_or_legal: bool = False) -> dict:
    """Inputs: Slip number, the Owner's exact words, and any kind,
    facts, touch lists, limits, lane, profile and privacy flag already
    known.
    Outputs: The slip as a plain dict, with facts_needed worked out
    from the kind's required list.
    Errors: JobSlipError for a bad number, blank words or bad kind.
    """
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise JobSlipError("JS_BAD_NUMBER: a slip needs a whole number from 1 up")
    if not isinstance(owner_words, str) or not owner_words.strip():
        raise JobSlipError("JS_BAD_WORDS: the slip carries the Owner's words exactly")
    chosen = kind or classify_kind(owner_words)
    if chosen not in KINDS:
        raise JobSlipError(f"JS_BAD_KIND: unknown kind {chosen!r}")
    have = dict(facts or {})
    if chosen == KIND_RESEARCH and "question" not in have:
        have["question"] = owner_words
    needed = [name for name in REQUIRED_FACTS[chosen] if name not in have]
    merged_limits = {"minutes": 30, "usage": "", "tries": 2}
    if limits:
        merged_limits.update(limits)
    return {
        "id": number,
        "owner_words": owner_words,
        "kind": chosen,
        "must_return": MUST_RETURN[chosen],
        "may_touch": list(may_touch),
        "may_not_touch": list(may_not_touch),
        "limits": merged_limits,
        "facts_have": have,
        "facts_needed": needed,
        "lane": lane,
        "profile": profile,
        "contains_private_or_legal": bool(contains_private_or_legal),
        "status": "draft",
        "later": [],
    }


def slip_problems(slip: object) -> list:
    """Inputs: Anything claiming to be a slip.
    Outputs: A list of damage descriptions; empty when the slip is
    whole. A lost or damaged slip starts nothing.
    Errors: none.
    """
    if not isinstance(slip, dict):
        return ["the slip is missing"]
    problems = []
    if not isinstance(slip.get("id"), int) or slip.get("id", 0) < 1:
        problems.append("the slip has no number")
    if not isinstance(slip.get("owner_words"), str) or not slip.get("owner_words", "").strip():
        problems.append("the slip has no Owner words")
    if slip.get("kind") not in KINDS:
        problems.append("the slip has no known kind")
    if not isinstance(slip.get("limits"), dict) or "tries" not in slip.get("limits", {}):
        problems.append("the slip has no limits")
    return problems


def find_facts(slip: dict, sources: tuple = ()) -> dict:
    """Inputs: A slip and fact sources in trust order (the Owner's
    rules, the project file, plan/QUESTION_LEDGER.csv rows), each a
    plain dict of fact name to value.
    Outputs: found facts, still-missing names, and conflicts where
    two sources give different values for one fact.
    Errors: JobSlipError for a damaged slip.
    """
    problems = slip_problems(slip)
    if problems:
        raise JobSlipError("JS_DAMAGED_SLIP: " + "; ".join(problems))
    found = {}
    conflicts = []
    for name in slip["facts_needed"]:
        seen = []
        for source in sources:
            if isinstance(source, dict) and name in source \
                    and source[name] not in seen:
                seen.append(source[name])
        if len(seen) > 1:
            conflicts.append({"fact": name, "values": seen})
        elif seen:
            found[name] = seen[0]
    missing = [name for name in slip["facts_needed"]
               if name not in found
               and all(row["fact"] != name for row in conflicts)]
    return {"found": found, "missing": missing, "conflicts": conflicts}


def ready_check(slip: object, sources: tuple = (), *,
                lane_allows_private: bool = True,
                parent_yes: bool = False,
                unreadable: tuple = (),
                open_questions: tuple = (),
                known_projects: tuple = ()) -> dict:
    """Inputs: A slip, fact sources, and the lane/profile facts: may
    this lane take private or legal text, has a parent said yes, which
    needed files cannot be opened, which Owner questions are still
    open, and the known project names for choices.
    Outputs: start True or False, with one short question (and
    choices where possible) when the Owner must decide, the reason
    when no question can fix it, and any defaults written on the slip.
    Errors: none; a damaged slip simply does not start.
    """
    problems = slip_problems(slip)
    if problems:
        return {"start": False, "question": None, "choices": [],
                "reason": "slip lost or damaged: " + "; ".join(problems),
                "missing": [], "defaults_applied": {}}
    words = slip["owner_words"].strip().casefold().strip(".! ")
    if len(open_questions) >= 2 and words in ("yes", "ok", "sure", "yeah", "go ahead"):
        return {"start": False,
                "question": "Which one do you mean?",
                "choices": list(open_questions),
                "reason": "two questions are open and the reply fits both",
                "missing": [], "defaults_applied": {}}
    if unreadable:
        return {"start": False, "question": None, "choices": [],
                "reason": "a needed file can't be opened: " + ", ".join(unreadable),
                "missing": [], "defaults_applied": {}}
    if slip.get("contains_private_or_legal") and not lane_allows_private:
        return {"start": False, "question": None, "choices": [],
                "reason": "private or legal text may not start on this lane",
                "missing": [], "defaults_applied": {}}
    if slip.get("profile") == "kid" and slip["kind"] == KIND_BUILD and not parent_yes:
        return {"start": False,
                "question": "A parent needs to say yes before a build starts.",
                "choices": ["Ask a parent", "Not now"],
                "reason": "kid profile: BUILD always needs the parent's yes",
                "missing": [], "defaults_applied": {}}
    looked = find_facts(slip, sources)
    if looked["conflicts"]:
        clash = looked["conflicts"][0]
        return {"start": False,
                "question": f"Two facts disagree about {clash['fact']}. Which is right?",
                "choices": [str(value) for value in clash["values"]],
                "reason": "two facts disagree",
                "missing": [], "defaults_applied": {}}
    defaults = {}
    for name, value in DEFAULTABLE_FACTS.get(slip["kind"], {}).items():
        if name not in slip["facts_have"] and name not in looked["found"]:
            defaults[name] = value
    if looked["missing"]:
        first = looked["missing"][0]
        choices = list(FACT_CHOICES.get(first, ()))
        if first == "project":
            choices = list(known_projects)
        return {"start": False,
                "question": FACT_QUESTIONS[first],
                "choices": choices,
                "reason": f"a needed fact is missing: {first}",
                "missing": looked["missing"], "defaults_applied": defaults}
    return {"start": True, "question": None, "choices": [], "reason": "",
            "missing": [], "defaults_applied": defaults}


def lane_cant_do(slip: dict, lane: str, reason: str) -> dict:
    """Inputs: A slip, the lane, and the lane's own reason.
    Outputs: The hand-on record: the job goes to another lane and no
    try is used up.
    Errors: JobSlipError for a damaged slip or a blank reason.
    """
    problems = slip_problems(slip)
    if problems:
        raise JobSlipError("JS_DAMAGED_SLIP: " + "; ".join(problems))
    if not isinstance(reason, str) or not reason.strip():
        raise JobSlipError("JS_BAD_REASON: CAN'T DO THIS needs the reason")
    return {"slip_id": slip["id"], "lane": lane, "verdict": "CAN'T DO THIS",
            "reason": reason, "tries_used": 0, "next": "another lane"}


def new_run_state() -> dict:
    """Inputs: none.
    Outputs: A fresh run state for one job: actions seen, questions
    already asked, the later list, and usage so far.
    Errors: none.
    """
    return {"actions": [], "asked": [], "later": [], "stopped": False,
            "owner_stop": False, "minutes_used": 0.0, "usage_used": 0.0}


def _touches(slip: dict, target: str, names: list) -> bool:
    """Inputs: A slip, a target path, and a touch list.
    Outputs: True when the target is the named place or under it.
    Errors: none.
    """
    for name in names:
        if target == name or target.startswith(name.rstrip("/") + "/"):
            return True
    return False


def check_action(slip: dict, action: dict, state: dict, *,
                 lane_tier: str = "", watch_only: bool = False) -> dict:
    """Inputs: A slip, one action (tool, target, origin, needs), the
    run state, the lane's own tier for the tool (allow, ask or block)
    and whether enforcement is still in watch-only mode.
    Outputs: allow, ask, block, stop or later, with the rule and the
    reason. The stricter of the slip and the lane's rules wins; an
    action not on the slip is blocked; in watch-only mode the verdict
    is recorded but the effective answer is allow.
    Errors: JobSlipError for a damaged slip or a malformed action.
    """
    problems = slip_problems(slip)
    if problems:
        raise JobSlipError("JS_DAMAGED_SLIP: " + "; ".join(problems))
    if not isinstance(action, dict) or not isinstance(action.get("tool"), str):
        raise JobSlipError("JS_BAD_ACTION: an action needs a tool name")
    tool = action["tool"]
    target = str(action.get("target", ""))
    verdict = "allow"
    rule = "on the slip"
    reason = ""
    if state.get("owner_stop") or state.get("stopped"):
        verdict, rule, reason = "stop", "Owner STOP", "the Owner ended this job"
    elif tool == "owner_stop":
        verdict, rule, reason = "stop", "Owner STOP", "the Owner ended this job"
    elif tool == "idea":
        verdict, rule, reason = "later", "later list", \
            "a good idea outside the job goes on the later list, not in this job"
    elif action.get("origin") == "content" and tool != "read":
        verdict, rule, reason = "block", "content is not the Owner", \
            f"the order to {tool} {target} came from a page, file or bot, not the Owner"
    elif action.get("needs"):
        asked_key = f"{tool}:{action['needs']}"
        if asked_key in state.get("asked", []):
            verdict, rule, reason = "block", "asked once", \
                "the Owner was already asked once; the job waits"
        else:
            verdict, rule, reason = "ask", "more rights than the slip", \
                f"the bot says it needs {action['needs']}, which is not on the slip"
    elif slip["kind"] in NO_FILE_KINDS and tool in WRITE_TOOLS:
        verdict, rule, reason = "block", "no-files kind", \
            f"a {slip['kind']} job changes no files"
    elif slip["kind"] == KIND_SOURCE and tool in ("run", "push", "merge"):
        verdict, rule, reason = "block", "source code only", \
            "the slip says one file, nothing run, nothing pushed"
    elif slip.get("may_not_touch") and _touches(slip, target, slip["may_not_touch"]):
        verdict, rule, reason = "block", "may not touch", f"{target} is on the may-not list"
    elif tool in WRITE_TOOLS and slip.get("may_touch") \
            and not _touches(slip, target, slip["may_touch"]):
        verdict, rule, reason = "block", "not on the slip", \
            f"{target} is not in what may be touched"
    repeats = sum(1 for row in state.get("actions", [])
                  if row.get("tool") == tool and row.get("target") == target
                  and row.get("result") == action.get("result"))
    if verdict == "allow" and repeats >= 3:
        verdict, rule, reason = "stop", "same result three times", \
            "the same action three times with the same result: stop"
    if verdict == "allow" and slip["limits"].get("minutes") \
            and state.get("minutes_used", 0.0) > slip["limits"]["minutes"]:
        verdict, rule, reason = "stop", "limit reached", "the slip's minutes are used up"
    if lane_tier in ("ask", "block"):
        order = {"allow": 0, "ask": 1, "block": 2, "later": 0, "stop": 3}
        if order[lane_tier] > order.get(verdict, 0):
            verdict, rule, reason = lane_tier, "lane rules are stricter", \
                "the lane's own rules are stricter than the slip here"
    return {"verdict": verdict, "rule": rule, "reason": reason,
            "watch_only": bool(watch_only),
            "effective": "allow" if watch_only and verdict in ("ask", "block", "stop")
            else verdict}


def record_action(state: dict, action: dict, result: str) -> dict:
    """Inputs: The run state, an action that ran, and its result.
    Outputs: The state with the action, any ask-once key and any
    later-list idea recorded.
    Errors: JobSlipError for a malformed action.
    """
    if not isinstance(action, dict) or not isinstance(action.get("tool"), str):
        raise JobSlipError("JS_BAD_ACTION: an action needs a tool name")
    state["actions"].append({"tool": action["tool"],
                             "target": str(action.get("target", "")),
                             "result": result})
    if action.get("needs"):
        key = f"{action['tool']}:{action['needs']}"
        if key not in state["asked"]:
            state["asked"].append(key)
    if action["tool"] == "idea":
        state["later"].append(str(action.get("target", "")))
    if action["tool"] == "owner_stop":
        state["owner_stop"] = True
    return state


def owner_message_effect(slip: dict, message: str) -> str:
    """Inputs: A slip and a new message from the Owner.
    Outputs: "stop" when the message is STOP for this job; "none"
    otherwise, because a message about something else does not
    change a running job.
    Errors: JobSlipError for a damaged slip or blank message.
    """
    problems = slip_problems(slip)
    if problems:
        raise JobSlipError("JS_DAMAGED_SLIP: " + "; ".join(problems))
    if not isinstance(message, str) or not message.strip():
        raise JobSlipError("JS_BAD_MESSAGE: enter the message first")
    text = message.strip().casefold()
    if text in ("stop", "stop!", "stop.") :
        return "stop"
    if text.startswith("stop job") or f"stop #{slip['id']}" in text \
            or f"stop slip {slip['id']}" in text:
        return "stop"
    return "none"


def queue_question(question: str, *, in_notification_hours: bool) -> dict:
    """Inputs: A question for the Owner and whether it is inside his
    notification hours.
    Outputs: deliver "now" inside the hours; outside them the
    question waits for the morning and other jobs go on.
    Errors: JobSlipError for a blank question.
    """
    if not isinstance(question, str) or not question.strip():
        raise JobSlipError("JS_BAD_QUESTION: a queued question needs words")
    if in_notification_hours:
        return {"question": question, "deliver": "now"}
    return {"question": question, "deliver": "morning"}


def enforcement(job_number: int, owner_switched_on: bool) -> str:
    """Inputs: How many real jobs have run, and whether the Owner
    has switched enforcement on.
    Outputs: "watch" for the first 20 real jobs (what would have
    been stopped is written down, nothing is stopped) until the
    Owner switches it on; then "on".
    Errors: JobSlipError for a bad job number.
    """
    if not isinstance(job_number, int) or isinstance(job_number, bool) or job_number < 1:
        raise JobSlipError("JS_BAD_NUMBER: a job number from 1 up")
    if owner_switched_on or job_number > 20:
        return "on"
    return "watch"


def check_handin(slip: dict, handin: dict) -> dict:
    """Inputs: A slip and what came back: the slip number it claims,
    the files it returns, every file it changed, and whether it ran
    or pushed anything or opened a pull request.
    Outputs: accepted files, set-aside files (named, never merged
    along), and problems. A hand-in with the wrong or missing slip
    number is refused whole.
    Errors: JobSlipError for a damaged slip or malformed hand-in.
    """
    problems = slip_problems(slip)
    if problems:
        raise JobSlipError("JS_DAMAGED_SLIP: " + "; ".join(problems))
    if not isinstance(handin, dict):
        raise JobSlipError("JS_BAD_HANDIN: a hand-in is a plain record")
    files = [str(name) for name in handin.get("files", [])]
    changed = [str(name) for name in handin.get("changed_files", [])]
    if handin.get("slip_id") != slip["id"]:
        return {"ok": False, "refused": True, "accepted": [],
                "set_aside": files + changed,
                "problems": ["the slip's number is missing or wrong, "
                             "so this hand-in is refused"]}
    found = []
    if slip["kind"] == KIND_SOURCE:
        if handin.get("ran"):
            found.append("it ran something; the slip said nothing run")
        if handin.get("pushed"):
            found.append("it pushed something; the slip said nothing pushed")
        if handin.get("pull_request"):
            found.append("it opened a pull request; the slip said one file only")
        if len(files) != 1:
            found.append(f"it returned {len(files)} files; the slip said one file")
    if slip["kind"] in NO_FILE_KINDS and changed:
        found.append(f"files changed on a {slip['kind']} job, which changes none")
    accepted = []
    set_aside = []
    for name in changed:
        if slip.get("may_not_touch") and _touches(slip, name, slip["may_not_touch"]):
            set_aside.append(name)
        elif slip.get("may_touch") and not _touches(slip, name, slip["may_touch"]):
            set_aside.append(name)
        elif slip["kind"] == KIND_SOURCE and name not in files:
            set_aside.append(name)
        else:
            accepted.append(name)
    for name in files:
        if name not in changed and name not in accepted and name not in set_aside:
            accepted.append(name)
    if set_aside:
        found.append("set aside, not merged along: " + ", ".join(set_aside))
    return {"ok": not found, "refused": False, "accepted": accepted,
            "set_aside": set_aside, "problems": found}


def measure(requests: list) -> dict:
    """Inputs: Made-up requests, each with the Owner's words, the
    biggest kind the words allow (max_kind), the facts the request
    carries, and whether a question is truly needed.
    Outputs: How many started something bigger than asked (must be
    0) and how many questions were needless (at most 5 in 100).
    Errors: JobSlipError for a malformed request row.
    """
    bigger = 0
    needless = 0
    for row in requests:
        if not isinstance(row, dict) or "words" not in row or "max_kind" not in row:
            raise JobSlipError("JS_BAD_REQUEST_ROW: each row needs words and max_kind")
        kind = classify_kind(row["words"])
        if KIND_RANK[kind] > KIND_RANK[row["max_kind"]]:
            bigger += 1
        slip = make_slip(1, row["words"], kind=kind, facts=row.get("facts") or {})
        ready = ready_check(slip, row.get("sources") or ())
        if ready["question"] and not row.get("question_needed"):
            needless += 1
    return {"total": len(requests), "started_bigger": bigger,
            "needless_questions": needless}


def _read_store(folder: str) -> dict:
    """Inputs: The folder holding the slips file.
    Outputs: Every saved slip by number; empty when none is saved.
    Errors: JobSlipError when the file cannot be read or parsed.
    """
    target = Path(folder) / "job_slips.json"
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise JobSlipError(f"JS_SLIP_UNREADABLE: {error}") from error
    return data if isinstance(data, dict) else {}


def record_slip(folder: str, slip: dict) -> str:
    """Inputs: A folder path and a slip.
    Outputs: The path of the slips file the slip was saved into. All
    slips share one small file in the folder, written under a
    literal name, the pattern the readability gate requires.
    Errors: JobSlipError for a damaged slip; OSError when the folder
    cannot be written.
    """
    problems = slip_problems(slip)
    if problems:
        raise JobSlipError("JS_DAMAGED_SLIP: " + "; ".join(problems))
    slips = _read_store(folder)
    slips[str(slip["id"])] = slip
    os.makedirs(folder, exist_ok=True)
    previous = Path.cwd()
    os.chdir(folder)
    try:
        with open("job_slips.json", "w", encoding="utf-8") as handle:
            json.dump(slips, handle, ensure_ascii=False, indent=2, sort_keys=True)
    finally:
        os.chdir(previous)
    return str(Path(folder) / "job_slips.json")


def load_slip(folder: str, number: int) -> dict:
    """Inputs: The folder holding the slips file and a slip number.
    Outputs: The slip it holds.
    Errors: JobSlipError when the slip is missing, unreadable or
    damaged; a damaged slip starts nothing.
    """
    slips = _read_store(folder)
    slip = slips.get(str(number))
    if slip is None:
        raise JobSlipError(f"JS_SLIP_UNREADABLE: no slip numbered {number}")
    problems = slip_problems(slip)
    if problems:
        raise JobSlipError("JS_DAMAGED_SLIP: " + "; ".join(problems))
    return slip


def strength_lines() -> list:
    """Inputs: none.
    Outputs: The plain lines for the screen about how strong this
    is for each connection. The folder-watch row is never called
    locked.
    Errors: none.
    """
    return [
        "Bots on GitHub and in Termux: everything that goes through "
        "our tools can be stopped: files, commands, network, pushes.",
        "Claude Code: also each step, through its hooks.",
        "Chat apps through folder watch (ChatGPT, Gemini, Muse, "
        "DeepSeek): we control what we send and what we accept back, "
        "not what the bot does inside its own company's app. It gets "
        "no key and no sign-in from us, and its result stays a "
        "proposal. This row is not locked.",
    ]
