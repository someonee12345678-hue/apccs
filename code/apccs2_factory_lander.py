"""Plan how stalled agent work is landed, and how a failed check is handed back.

Inputs: pull request, workflow run and history records as plain dictionaries.
Outputs: landing and retry plans as plain dictionaries; nothing is executed.
Errors: ValueError whose message starts with an LF_ code.

No network call is made anywhere in this module. It reads records it is handed and
prints a plan; the workflow that holds credentials is what acts on that plan.
"""
from collections.abc import Iterable
import json
import re
import sys

REQUIRED_CHECK = "Frozen files and all tests"
AGENT_PREFIXES = ("copilot/",)
FROZEN_PREFIXES = (".github/", "tools/", "scripts/", "plan/")
FROZEN_FILES = ("AGENTS.md", "CLAUDE.md", "BUILDER_RUNBOOK.md", "PROJECTS.md")
WAITING = ("action_required", "waiting", "queued")
MAX_HANDBACKS = 2


def _error(code: str, detail: str) -> ValueError:
    """Inputs: an LF_ code and a plain-English detail.
    Outputs: a ValueError whose message starts with the code.
    Errors: none."""
    return ValueError(code + ": " + detail)


def _checked_list(value: object, label: str) -> list:
    """Inputs: a value that must be a list, and its name for the message.
    Outputs: the same value as a list.
    Errors: ValueError LF_BAD_INPUT when it is not a list."""
    if not isinstance(value, list):
        raise _error("LF_BAD_INPUT", label + " must be a list")
    return value


def _checked_mapping(value: object, label: str) -> dict:
    """Inputs: a value that must be a dictionary, and its name for the message.
    Outputs: the same value as a dictionary.
    Errors: ValueError LF_BAD_INPUT when it is not a dictionary."""
    if not isinstance(value, dict):
        raise _error("LF_BAD_INPUT", label + " must be a dictionary")
    return value


def _branch_of(pull: dict) -> str:
    """Inputs: a pull request record.
    Outputs: its head branch name, or an empty string when absent.
    Errors: ValueError LF_BAD_INPUT when the record is not a dictionary."""
    head = _checked_mapping(pull, "a pull request").get("head") or {}
    return str(head.get("ref") or "")


def _required_state(branch: str, runs: list, check: str) -> str:
    """Inputs: a branch name, workflow run records, and the required check name.
    Outputs: "missing" when no run exists, else the run's status or conclusion.
    Errors: ValueError LF_BAD_INPUT on bad records."""
    for run in _checked_list(runs, "runs"):
        record = _checked_mapping(run, "a run")
        if record.get("head_branch") != branch or check not in str(record.get("name") or ""):
            continue
        if record.get("conclusion"):
            return str(record["conclusion"])
        return str(record.get("status") or "missing")
    return "missing"


def find_stalled_agent_prs(pulls: list, runs: list, prefixes: Iterable = AGENT_PREFIXES,
                           check: str = REQUIRED_CHECK) -> list:
    """Inputs: open pull request records, workflow run records, the agent branch
    prefixes, and the name of the required check.
    Outputs: the agent pull requests whose required check is waiting or absent, in
    the order given; drafts, closed ones and ones already running are left out.
    Errors: ValueError LF_BAD_INPUT on records of the wrong shape."""
    names = tuple(prefixes)
    stalled = []
    for pull in _checked_list(pulls, "pulls"):
        record = _checked_mapping(pull, "a pull request")
        if record.get("draft") or str(record.get("state") or "open") != "open":
            continue
        branch = _branch_of(record)
        if not branch.startswith(names):
            continue
        if _required_state(branch, runs, check) in WAITING + ("missing",):
            stalled.append(record)
    return stalled


def safe_to_land(files: list) -> dict:
    """Inputs: the changed file paths of a pull request.
    Outputs: {"safe": bool, "reason": str}; a frozen path is never landed by a bot.
    Errors: ValueError LF_BAD_INPUT when files is not a list of strings."""
    for name in _checked_list(files, "files"):
        if not isinstance(name, str):
            raise _error("LF_BAD_INPUT", "every changed file must be a path string")
        if name.startswith(FROZEN_PREFIXES) or name in FROZEN_FILES:
            return {"safe": False, "reason": "LF_FROZEN_PATH: " + name + " is the Owner's to merge"}
    return {"safe": True, "reason": ""}


def _issue_of(pull: dict) -> str:
    """Inputs: a pull request record.
    Outputs: the issue number it closes as a string, or an empty string.
    Errors: ValueError LF_BAD_INPUT when the record is not a dictionary."""
    body = str(_checked_mapping(pull, "a pull request").get("body") or "")
    found = re.search(r"(?i)\b(?:fixes|closes|resolves)\s+#(\d+)", body)
    return found[1] if found else ""


def land_plan(pull: dict, existing_branches: list) -> dict:
    """Inputs: a pull request record and the branch names the repository already has.
    Outputs: the plan to copy that work to an owner-owned branch, as
    {"source_ref", "target_branch", "title", "body", "commands"}; when the target
    name is taken the plan carries "skip": "LF_BRANCH_EXISTS" instead of guessing.
    Errors: ValueError LF_BAD_INPUT on bad records, LF_NO_BRANCH with no head branch."""
    record = _checked_mapping(pull, "a pull request")
    source = _branch_of(record)
    if not source:
        raise _error("LF_NO_BRANCH", "the pull request has no head branch")
    number = str(record.get("number") or "")
    issue = _issue_of(record)
    target = "fix/" + (issue + "-" if issue else "") + "pr" + number
    plan = {"source_ref": source, "target_branch": target,
            "title": str(record.get("title") or "").removeprefix("[WIP] ").strip(),
            "body": "Same commits as #" + number + ", pushed from the owner account so the "
                    "required check can run." + (" Fixes #" + issue + "." if issue else ""),
            "commands": []}
    if target in _checked_list(existing_branches, "existing_branches"):
        plan["skip"] = "LF_BRANCH_EXISTS"
        return plan
    plan["commands"] = ["git fetch origin " + source,
                        "git checkout -B " + target + " origin/" + source,
                        "git push -u origin " + target,
                        "gh pr create --base main --head " + target]
    return plan


def retry_decision(pull: dict, failed_tests: list, history: dict) -> dict:
    """Inputs: a pull request record, the names of the tests that failed, and the
    history of earlier hand-backs keyed by pull request number.
    Outputs: {"action": "hand_back"|"escalate", "reason": str} and, when handing
    back, a "prompt". Two hand-backs is the cap; a frozen-path failure and a test
    that has already failed twice both escalate at once.
    Errors: ValueError LF_BAD_INPUT on records of the wrong shape."""
    record = _checked_mapping(pull, "a pull request")
    seen = _checked_mapping(history, "history").get(str(record.get("number") or ""), {})
    done = int(_checked_mapping(seen, "a history entry").get("handbacks") or 0)
    before = _checked_list(seen.get("failed_tests") or [], "failed_tests")
    names = _checked_list(failed_tests, "failed_tests")
    for name in names:
        if str(name).startswith("LF_FROZEN_PATH"):
            return {"action": "escalate", "reason": "LF_FROZEN_PATH: the Owner merges frozen paths"}
        if before.count(name) >= 2:
            return {"action": "escalate", "reason": "LF_LOOP: " + str(name) + " has failed twice already"}
    if done >= MAX_HANDBACKS:
        return {"action": "escalate",
                "reason": "LF_CYCLE_CAP: " + str(MAX_HANDBACKS) + " hand-backs is the cap"}
    return {"action": "hand_back",
            "reason": "LF_RETRY: attempt " + str(done + 1) + " of " + str(MAX_HANDBACKS),
            "prompt": "The required check failed on these tests: " + ", ".join(str(n) for n in names)
                      + ". Fix only those, change nothing else, and do not touch frozen paths."}


def plan_cycle(pulls: list, runs: list, history: dict, settings: dict) -> list:
    """Inputs: pull request records, workflow run records, the hand-back history and
    the settings (max_open_landings, agent_prefixes, required_check).
    Outputs: one receipt per pull request considered, sorted by number, as
    {"pr", "action", "reason", "commands"}; at most max_open_landings are landed.
    Errors: ValueError LF_BAD_INPUT on records of the wrong shape."""
    chosen = _checked_mapping(settings, "settings")
    limit = chosen.get("max_open_landings", 1)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise _error("LF_BAD_INPUT", "max_open_landings must be a whole number of 0 or more")
    prefixes = tuple(chosen.get("agent_prefixes") or AGENT_PREFIXES)
    check = str(chosen.get("required_check") or REQUIRED_CHECK)
    branches = _checked_list(chosen.get("existing_branches") or [], "existing_branches")
    receipts = []
    landed = 0
    for pull in sorted(find_stalled_agent_prs(pulls, runs, prefixes, check),
                       key=lambda p: int(p.get("number") or 0)):
        number = int(pull.get("number") or 0)
        verdict = safe_to_land(_checked_list(pull.get("files") or [], "files"))
        if not verdict["safe"]:
            receipts.append({"pr": number, "action": "escalate",
                             "reason": verdict["reason"], "commands": []})
            continue
        if landed >= limit:
            receipts.append({"pr": number, "action": "wait",
                             "reason": "LF_ONE_AT_A_TIME: a landing is already in flight",
                             "commands": []})
            continue
        plan = land_plan(pull, branches)
        if plan.get("skip"):
            receipts.append({"pr": number, "action": "skip",
                             "reason": plan["skip"], "commands": []})
            continue
        landed += 1
        receipts.append({"pr": number, "action": "land",
                         "reason": "LF_LAND: " + plan["target_branch"],
                         "commands": plan["commands"]})
    return sorted(receipts, key=lambda r: r["pr"])


def plan_from_text(text: str) -> list:
    """Inputs: the JSON text of a records file holding pulls, runs, history and settings.
    Outputs: the same receipts plan_cycle returns.
    Errors: ValueError LF_BAD_INPUT when the text is not a JSON object."""
    if not isinstance(text, str):
        raise _error("LF_BAD_INPUT", "the records text must be a string")
    try:
        records = json.loads(text)
    except json.JSONDecodeError as problem:
        raise _error("LF_BAD_INPUT", "the records file is not valid JSON") from problem
    records = _checked_mapping(records, "the records file")
    return plan_cycle(records.get("pulls") or [], records.get("runs") or [],
                      records.get("history") or {}, records.get("settings") or {})


def main(argv: list | None = None) -> int:
    """Inputs: the command line, whose single argument is the path of a JSON file
    holding pulls, runs, history and settings.
    Outputs: the plan printed to standard output as JSON; the process changes nothing.
    Errors: ValueError LF_BAD_ARGS when the argument is missing."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        raise _error("LF_BAD_ARGS", "give exactly one path to a JSON records file")
    with open(args[0], encoding="utf-8") as handle:
        text = handle.read()
    print(json.dumps(plan_from_text(text), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
