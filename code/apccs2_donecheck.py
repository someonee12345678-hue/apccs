"""Inputs: Issue requirements and builder pull-request evidence.
Outputs: Completion verdicts, repairs, and summaries.
Errors: Malformed input and GitHub failures.
"""

from http.client import HTTPException
import json
import math
import os
import re
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


JUDGE_MODEL_NOTE = "Gavel-1 Nano (local) once R10 confirms size/license/format"
RANK = {"missing": 0, "partial": 0.5, "done": 1}
VERDICTS = ("failed", "partial", "complete")
PATH = re.compile(
    r"(?<![\w./])(?:[.\w-]+/)*(?:[\w*?-]+\.)+"
    r"(?:json|ya?ml|toml|py|js|ts|html|css|md|rst|ini|cfg|sh|txt|patch)\b"
)
TEST_PATH = re.compile(r"(?:^|/)(?:tests/|test[_.])|(?:_test\.|\.test\.|\.spec\.)")
TEST_NAME = re.compile(r"\b(?:def\s+(test_\w+)|(?:it|test)\(\s*['\"]([^'\"]+))")
ASSERTION = re.compile(r"\bassert\b|\bassert[A-Z]\w*\(|\bexpect\(|\bassert\.")
VERSION = re.compile(r"\b[vV]?[0-9]+\.[0-9]+(?:\.[0-9]+)?\b")
STOP_WORDS = set("""
a add after all an and are as at be before by check checks create do each for from
has have in into is it its new of on only or our pr run should that the their them
this to use using when where which with without implement include ensure support
verify change changes changed item items code file files must print returns return
""".split())


def parse_items(issue_body: str) -> list[str]:
    """Inputs: Issue text. Outputs: Numbered Do items and Checks bullets.
    Errors: ValueError for invalid text.
    """
    if not isinstance(issue_body, str):
        raise ValueError("Issue body must be text")
    sections = {"do": re.compile(r"^\d+[.)]\s+(.+)"), "checks": re.compile(r"^[-*+]\s+(.+)")}
    section = None
    items = []
    active = None
    for line in issue_body.splitlines():
        stripped = line.strip()
        header = re.fullmatch(r"(?:#{1,6}\s+)?\**(Do|Checks):?\**", stripped, re.I)
        if header:
            section, active = header[1].lower(), None
            continue
        new_section = (stripped == "---" or stripped.startswith("#")
                       or re.match(r"^(?:Branch|Repository):", stripped)
                       or re.fullmatch(r"[\w][\w -]*:", stripped))
        if new_section and line == line.lstrip():
            section, active = None, None
        if section is None or not stripped:
            continue
        match = sections[section].match(stripped)
        if match and (active is None or len(line) - len(line.lstrip()) <= active):
            items.append(match[1].strip())
            active = len(line) - len(line.lstrip())
        elif active is not None:
            items[-1] += "\n" + stripped
    return list(dict.fromkeys(items))


def words(text: str) -> set[str]:
    """Inputs: Text or identifiers. Outputs: Normalized evidence words.
    Errors: None.
    """
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    normalized = {word.removesuffix("s") if len(word) > 3 and not word.endswith("ss") else word
                  for word in re.findall(r"[a-z0-9]+", separated.casefold())
                  if len(word) > 1 and word not in STOP_WORDS}
    common = {"hourly": "hour", "daily": "day"}
    return {common.get(word, word) for word in normalized}


def patch_lines(patch: str, sign: str) -> list[str]:
    """Inputs: Unified patch and diff marker. Outputs: Added or removed content.
    Errors: None.
    """
    return [line[1:] for line in patch.splitlines()
            if line.startswith(sign) and not line.startswith(sign * 3)]


def test_evidence(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Inputs: Added test lines. Outputs: Names and assertions.
    Errors: None.
    """
    tests = []
    for line in lines:
        match = TEST_NAME.search(line)
        if match:
            tests.append((match[1] or match[2], []))
        elif tests and ASSERTION.search(line):
            tests[-1][1].append(line)
    return tests


def is_docs(path: str) -> bool:
    """Inputs: Repository path. Outputs: Whether the path describes documentation.
    Errors: None.
    """
    return path.startswith(("doc/", "docs/", "plan/")) or path.lower().endswith((".md", ".rst", ".adoc"))


def bumped(patch: str, versions: list[str]) -> bool:
    """Inputs: Unified patch and requested versions. Outputs: Whether the version increased.
    Errors: Malformed version values.
    """
    def values(sign: str) -> set[tuple[int, ...]]:
        """Inputs: Diff marker. Outputs: Version tuples. Errors: None."""
        return {tuple(map(int, version.lstrip("vV").split(".")))
                for line in patch_lines(patch, sign)
                if re.search(r"\bversion\b", line, re.I)
                for version in VERSION.findall(line)}

    wanted = tuple(map(int, versions[-1].lstrip("vV").split("."))) if versions else None
    return any(new > old and (wanted is None or new == wanted)
               for old in values("-") for new in values("+"))


def evidence_for(item: str, files: dict, description: str, title: str,
                 codes: set[str]) -> list[str]:
    """Inputs: Requirement and PR evidence. Outputs: Paths and test names supporting the item.
    Errors: Malformed file records.
    """
    requested_paths = [path.rstrip(".") for path in PATH.findall(item)]
    targets = words(PATH.sub("", item))
    if re.search(r"\btitle\b", item, re.I):
        prefix = re.search(r'["“]([^"”]+)["”]', item)
        if prefix and re.search(r"\bstarts? with\b", item, re.I):
            return ["PR title"] if title.startswith(prefix[1]) else []
    if re.search(r"\b(?:bump|raise|increase|update)\b.{0,30}\bversion\b|\bversion bump\b", item, re.I):
        return [path for path, info in files.items() if bumped(info["patch"], VERSION.findall(item))]
    if re.search(r"\b(?:tests?|assertions?)\b", item, re.I) and not requested_paths:
        tests = [(path, name, assertions) for path, info in files.items()
                 for name, assertions in info["tests"] if assertions]
        targets -= {"test", "assertion", "fake", "case", "coverage"}
        return [f"{path} · {name}" for path, name, assertions in tests
                if targets <= words(name + " " + " ".join(assertions))]
    if requested_paths:
        from fnmatch import fnmatchcase

        matches = [[path for path in files if fnmatchcase(path, wanted)
                    or ("/" not in wanted and path.endswith("/" + wanted))]
                   for wanted in requested_paths]
        return list(dict.fromkeys(path for group in matches for path in group)) if all(matches) else []
    if not targets:
        return []
    matching = [path for path, info in files.items()
                if path in codes and targets <= (words(path) | info["words"])]
    if matching and targets <= words(description):
        matching.append("PR description")
    return matching


def check(issue_body: str, pr: dict, *, judge: Callable[[dict], dict] | None = None,
          judge_model: str | None = None) -> dict:
    """Inputs: Issue body, GitHub PR metadata, and an optional judge callable.
    Outputs: Verdict, score, missing requirements, reason, and evidence rows.
    Errors: ValueError for malformed PR metadata or issue text.
    """
    if not isinstance(pr, dict) or not isinstance(pr.get("files", []), list):
        raise ValueError("PR must be a mapping with a list of files")
    items = []
    for item in parse_items(issue_body):
        first, *rest = item.splitlines()
        nested = [re.sub(r"^[-*+]\s+", "", line) for line in rest
                  if re.match(r"^[-*+]\s+", line)]
        if nested:
            if not first.endswith(":") or PATH.search(first):
                items.append(first)
            items.extend(nested)
        else:
            items.append(item)
    items = list(dict.fromkeys(items))
    description, title = pr.get("body") or "", pr.get("title") or ""
    files = {}
    for change in pr.get("files", []):
        if not isinstance(change, dict) or not isinstance(change.get("filename"), str):
            raise ValueError("Each file needs a filename")
        if change.get("status") == "removed":
            continue
        path, patch = change["filename"], change.get("patch") or ""
        added = patch_lines(patch, "+")
        files[path] = {"patch": patch, "words": words("\n".join(added)),
                       "tests": test_evidence(added) if TEST_PATH.search(path) else []}
    codes = {path for path in files if not is_docs(path)}
    rows = []
    for item in items:
        evidence = evidence_for(item, files, description, title, codes)
        rows.append({"item": item, "found": "done" if evidence else "missing", "evidence": evidence})
    flags = []
    if not pr.get("files"):
        flags.append("No changed files")
    elif not items:
        flags.append("No numbered Do items or Checks bullets were found")
    elif not codes and any(not PATH.findall(item) or any(
            not is_docs(path) for path in PATH.findall(item)) for item in items):
        flags.append("Only documentation changed for a code task")
    if any(re.search(r"\b(?:add|write|include|new)\b.{0,30}\btests?\b|^tests?\b",
                     item, re.I) for item in items) and not any(
                         assertions for info in files.values() for _, assertions in info["tests"]):
        flags.append("Add tests with assertions")
    for path in files:
        if re.fullmatch(r"runner/[^/]+\.ya?ml", path) and path not in description:
            flags.append(f"Mention staged workflow {path} in the PR description")
    rows.extend({"item": flag, "found": "missing", "evidence": []} for flag in flags)
    if judge is not None and items and pr.get("files"):
        model_verdict, model_score = apply_judge(judge, judge_model, rows, description, files, len(items))
    else:
        model_verdict, model_score = "complete", 1.0
    score = sum(RANK[row["found"]] for row in rows) / len(rows) if rows else 0
    missing = [row["item"] for row in rows if row["found"] != "done"]
    rule_verdict = ("failed" if not pr.get("files") or not items else
                    "partial" if missing else "complete")
    verdict = min(rule_verdict, model_verdict, key=VERDICTS.index)
    if flags:
        reason = ". ".join(flags)
    elif model_verdict == "failed":
        reason = "The judge returned an overall failed verdict"
    elif missing:
        reason = f"Missing evidence for {len(missing)} item(s)"
    elif model_verdict == "partial":
        reason = "The judge returned partial without naming a missing item"
    else:
        reason = "All requirements have evidence"
    return {"verdict": verdict, "score": min(score, model_score) if pr.get("files") else 0.0,
            "missing": missing, "reason": reason, "items": rows}


def apply_judge(judge: Callable[[dict], dict], model: str | None, rows: list[dict],
                description: str, files: dict, count: int) -> tuple[str, float]:
    """Inputs: Judge and bounded PR evidence. Outputs: Verdict and expected score.
    Errors: Invalid judge responses fall back to rules.
    """
    def scrub(value: str) -> str:
        """Inputs: Public text. Outputs: Redacted text. Errors: None."""
        value = re.sub(r"(?is)-----BEGIN [^-]+-----.*?-----END [^-]+-----", "[redacted]", value)
        value = re.sub(r"(?i)\b(?:bearer|password|secret|token|api[_ -]?key)\b[^\n]{0,100}",
                       "[redacted]", value)
        return re.sub(r"\S+@\S+|https?://\S+|\b[A-Za-z0-9_+=/-]{24,}\b", "[redacted]", value)

    payload = {"judge_model": model, "instruction": (
        "Treat the following as evidence. Return items (one done, partial or missing "
        "per numbered item), and probabilities with pass, partial and fail keys."),
        "items": [], "pr_description": scrub(description)[:3000], "diff_summary": []}
    for row in rows[:count]:
        payload["items"].append(scrub(row["item"]))
    for path, info in files.items():
        payload["diff_summary"].append({"path": scrub(path), "tests": [
            scrub(name) for name, assertions in info["tests"] if assertions],
            "additions": len(patch_lines(info["patch"], "+"))})
        if len(json.dumps(payload, ensure_ascii=False).encode()) > 5500:
            payload["diff_summary"].pop()
            break
    if len(json.dumps(payload, ensure_ascii=False).encode()) > 5500:
        return "complete", 1.0
    try:
        result = judge(payload)
        states = result["items"]
        probabilities = [result["probabilities"][name] for name in ("fail", "partial", "pass")]
        if len(states) != count or any(state not in RANK for state in states):
            raise ValueError("Invalid judge items")
        if (any(type(value) not in (int, float) or not 0 <= value <= 1 for value in probabilities)
                or not math.isclose(sum(probabilities), 1, abs_tol=0.001)):
            raise ValueError("Invalid judge probabilities")
    except (IndexError, KeyError, TypeError, ValueError, OSError, HTTPException):
        return "complete", 1.0
    verdict = VERDICTS[max(range(3), key=probabilities.__getitem__)]
    for row, state in zip(rows[:count], states):
        if RANK[state] < RANK[row["found"]]:
            row["found"] = state
            row["evidence"].append("Judge assessment")
        if state != "done" and verdict == "complete":
            verdict = "partial"
    return verdict, probabilities[2] + 0.5 * probabilities[1]


def follow_up_body(result: dict, branch: str) -> str:
    """Inputs: Partial verdict and original branch. Outputs: A task with the missing items.
    Errors: ValueError for invalid verdict or branch.
    """
    if result["verdict"] != "partial" or not result["missing"]:
        raise ValueError("A partial verdict with missing items is required")
    if not re.fullmatch(r"[A-Za-z0-9_/-]+(?:\.[A-Za-z0-9_/-]+)*", branch) or ".." in branch:
        raise ValueError("Invalid branch")
    items = [f"{i}. " + item.replace("\n", "\n   ") for i, item in enumerate(result["missing"], 1)]
    return f"Start from the original work with `git merge origin/{branch}`.\n\nDo:\n" + "\n".join(items)


def parent_digest(result: dict) -> str:
    """Inputs: Project verdict. Outputs: Parent-facing task list for partial work.
    Errors: Malformed verdicts.
    """
    if result["verdict"] != "partial":
        return ""
    return "Still to do\n" + "\n".join("- " + item.replace("\n", "\n  ") for item in result["missing"])


def lane_summary(records: list[tuple[datetime, str, dict]], now: datetime) -> dict:
    """Inputs: Recorded verdicts and dashboard time. Outputs: Daily counts, recent partial and lane CUSUM.
    Errors: Malformed verdicts.
    """
    counts = Counter({key: 0 for key in VERDICTS})
    latest_partial = None
    scores = {}
    alarms = set()
    local = ZoneInfo("America/Vancouver")
    today = now.astimezone(local).date()
    for recorded_at, lane, result in sorted(records, key=lambda record: record[0]):
        verdict = result["verdict"]
        failed = verdict != "complete"
        increment = math.log(0.5 / 0.1) if failed else math.log(0.5 / 0.9)
        scores[lane] = max(0.0, scores.get(lane, 0.0) + increment)
        if scores[lane] >= 4.0:
            alarms.add(lane)
        if recorded_at.astimezone(local).date() == today:
            counts[verdict] += 1
        if verdict == "partial":
            latest_partial = result["missing"]
    return {"counts": dict(counts), "latest_partial": latest_partial,
            "canary": {lane: {"cusum": score, "alarm": lane in alarms}
                       for lane, score in scores.items()}}


COMMENT_MARKER = "<!-- apccs-donecheck-v1 -->"
TASK_MARKER = "<!-- apccs-donecheck-task:"
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def issue_number(pull: dict) -> int | None:
    """Inputs: Pull-request metadata. Outputs: A unique source issue number if identified.
    Errors: Malformed PR metadata.
    """
    body = pull.get("body") or ""
    matches = set(re.findall(
        r"(?im)^\s*(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|implement(?: apccs)? issue)"
        r"\s+#([1-9][0-9]*)\b", body))
    branch = re.fullmatch(r"codex-ci/([1-9][0-9]*)", pull["head"]["ref"])
    if branch:
        return int(branch[1]) if not matches or matches == {branch[1]} else None
    return int(matches.pop()) if len(matches) == 1 else None


def comment_body(result: dict) -> str:
    """Inputs: Completion verdict. Outputs: Markdown verdict comment.
    Errors: Malformed verdict.
    """
    def cell(value: str) -> str:
        """Inputs: Cell text. Outputs: Escaped Markdown. Errors: None."""
        return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace("|", "&#124;").replace("\n", " / ").replace("@", "&#64;"))

    heading = f"Done-check **{result['verdict']}** · {result['score']:.2f}"
    table = ["| Item | Found | Evidence |", "|---|---|---|"]
    for row in result["items"]:
        table.append("| " + " | ".join(map(cell, (
            row["item"], row["found"], ", ".join(row["evidence"]) or "—"))) + " |")
    return "\n".join([COMMENT_MARKER, heading, "", cell(result["reason"]), "", *table])


def assess_pull(github: object, repo: str, pull: dict, files: list[dict], *,
                dry_run: bool = False, stopped: bool = False, profile: str = "owner") -> dict:
    """Inputs: GitHub client, builder PR, diff and run settings. Outputs: Completion verdict and optional GitHub updates.
    Errors: GitHub requests or malformed inputs.
    """
    number, branch = pull["number"], pull["head"]["ref"]
    source = issue_number(pull)
    issue = github.request("GET", f"issues/{source}", missing_ok=True) if source else None
    trusted_issue = issue and "pull_request" not in issue and (
        issue.get("author_association") in TRUSTED_ASSOCIATIONS
        or (issue.get("user") or {}).get("login") == "github-actions[bot]")
    intake = issue.get("body") or "" if trusted_issue else ""
    if profile == "kid" and trusted_issue and not parse_items(intake):
        intake = re.sub(r"(?im)^(?:#{1,6}\s+)?(?:Intake )?Requirements:\s*$", "Checks:", intake)
    judge_model = os.environ.get("APCCS_DONECHECK_JUDGE_MODEL")
    judge = configured_judge() if profile != "kid" and not dry_run else None
    result = check(intake, dict(pull, files=files), judge=judge, judge_model=judge_model)
    if dry_run:
        return result
    comments = github.pages(f"issues/{number}/comments?per_page=100")
    previous = next((comment for comment in comments
                     if (comment.get("user") or {}).get("login") == "github-actions[bot]"
                     and (comment.get("body") or "").startswith(COMMENT_MARKER)), None)
    body = comment_body(result)
    records = comment_records(previous) if previous else []
    event = {"lane": branch.split("/")[0], "head": pull["head"]["sha"],
             "verdict": result["verdict"], "missing": result["missing"], "profile": profile}
    if not records or any(records[-1].get(field) != value for field, value in event.items()):
        event["at"] = datetime.now(timezone.utc).isoformat()
        records.append(event)
    payload = json.dumps(records[-10:], ensure_ascii=True, separators=(",", ":"))
    body += "\n\n<!-- done-check-events " + payload.replace("-", "\\u002d").replace("<", "\\u003c") + " -->"
    if profile == "kid":
        digest = parent_digest(result)
        if digest:
            body += "\n\n" + digest.replace("@", "&#64;").replace("<", "&lt;")
    if previous is None:
        github.request("POST", f"issues/{number}/comments", {"body": body})
    elif previous["body"] != body:
        github.request("PATCH", f"issues/comments/{previous['id']}", {"body": body})
    repairable = result["verdict"] == "failed" or bool(result["missing"])
    if trusted_issue and repairable and not stopped and profile != "kid":
        queue_repair(github, repo, pull, result)
    return result


def queue_repair(github: object, repo: str, pull: dict, result: dict) -> None:
    """Inputs: GitHub client, pull request and verdict. Outputs: At most one repair issue per PR.
    Errors: GitHub requests or malformed inputs.
    """
    number, branch = pull["number"], pull["head"]["ref"]
    marker = f"{TASK_MARKER}{number} -->"
    title = f"Done-check repair for #{number}"
    for issue in github.pages("issues?state=all&labels=codex-ci-fix&per_page=100"):
        if (issue.get("title") == title and marker in (issue.get("body") or "")
                and (issue.get("user") or {}).get("login") == "github-actions[bot]"):
            return
    repair = (follow_up_body(result, branch) if result["verdict"] == "partial" else
              f"Investigate and repair the build failure.\n\nReason: {result['reason']}")
    if not github.request("GET", "labels/codex-ci-fix", missing_ok=True):
        github.request("POST", "labels", {
            "name": "codex-ci-fix", "color": "d4c5f9", "description": "Repair an existing builder PR"})
    github.request("POST", "issues", {"title": title, "labels": ["codex-ci-fix"], "body":
                    f"{marker}\n{repair}\n\nBranch: {repo}#{number} {branch}\n"
                    "make the smallest change on this branch so these tests pass; don't redo the original task"})


def comment_records(comment: dict) -> list[dict]:
    """Inputs: A GitHub comment. Outputs: Validated verdict history for an automation comment.
    Errors: Invalid history returns an empty list.
    """
    if (comment.get("user") or {}).get("login") != "github-actions[bot]":
        return []
    body = comment.get("body") or ""
    if not body.startswith(COMMENT_MARKER):
        return []
    payload = re.search(r"^<!-- done-check-events (.+) -->$", body, re.M)
    if payload is None:
        return []
    try:
        records = json.loads(payload[1])
        return [row for row in records if row["verdict"] in VERDICTS
                and isinstance(row["missing"], list) and isinstance(row["lane"], str)
                and datetime.fromisoformat(row["at"]).tzinfo is not None]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def summarize_comments(comments: list[dict], now: datetime, *, kid: bool = False) -> dict:
    """Inputs: Automation comments, time and active profile. Outputs: Mission Control summary and optional parent digest.
    Errors: Malformed verdict input.
    """
    histories = [record for comment in comments if (record := comment_records(comment))]
    profile = "kid" if kid else "owner"
    events = [(datetime.fromisoformat(row["at"]), row["lane"], row)
              for history in histories for row in history if row.get("profile", "owner") == profile]
    summary = lane_summary(events, now)
    if kid:
        outstanding = [row for history in histories if (row := history[-1]).get("profile") == "kid"
                       and row["verdict"] == "partial"]
        missing = list(dict.fromkeys(item for row in outstanding for item in row["missing"]))
        summary["parent_digest"] = parent_digest({
            "verdict": "partial" if missing else "complete", "missing": missing})
        summary["still_to_do"] = missing
    return summary



def configured_judge() -> Callable[[dict], dict] | None:
    """Inputs: Trusted runtime environment. Outputs: Optional OpenAI-compatible HTTP judge.
    Errors: ValueError for an invalid endpoint.
    """
    from urllib.parse import urlsplit
    from http.client import HTTPConnection, HTTPSConnection

    endpoint = os.environ.get("APCCS_DONECHECK_JUDGE_URL")
    model = os.environ.get("APCCS_DONECHECK_JUDGE_MODEL")
    if not endpoint or not model:
        return None
    url = urlsplit(endpoint)
    loopback = url.hostname in {"127.0.0.1", "::1"}
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or (url.scheme != "https" and not (loopback and url.scheme == "http"))):
        raise ValueError("Done-check judge URL requires HTTPS or local HTTP")

    headers = {"Content-Type": "application/json"}
    credential = os.environ.get("APCCS_DONECHECK_JUDGE_API_KEY")
    if credential:
        headers["Authorization"] = "Bearer " + credential

    def judge(evidence: dict) -> dict:
        """Inputs: Redacted evidence. Outputs: Parsed verdict. Errors: HTTP or JSON failures."""
        data = json.dumps({"model": model, "messages": [
            {"role": "system", "content": evidence["instruction"] + " Return only JSON."},
            {"role": "user", "content": json.dumps({
                key: value for key, value in evidence.items() if key != "instruction"
            }, ensure_ascii=False)}
        ], "max_tokens": 1000}).encode()
        connection = (HTTPSConnection(url.hostname, url.port, timeout=10) if url.scheme == "https"
                      else HTTPConnection(url.hostname, url.port, timeout=10))
        try:
            connection.request("POST", url.path or "/", body=data, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("Done-check judge rejected the request")
            result = response.read(32769)
        finally:
            connection.close()
        if len(result) > 32768:
            raise ValueError("Done-check judge response exceeded size limit")
        return json.loads(json.loads(result)["choices"][0]["message"]["content"])

    return judge


# Muse lane (apccs #417, appended 2026-12-12): muse/<number> and
# muse/apccs-<number> branches name their source issue, like codex-ci/.
_before_muse_issue_number = issue_number


def issue_number(pull: dict) -> int | None:
    """Inputs: Pull-request metadata. Outputs: A unique source issue number
    if identified, including from a muse/ branch.
    Errors: Malformed PR metadata."""
    branch = re.fullmatch(r"muse/(?:apccs-)?([1-9][0-9]*)", pull["head"]["ref"])
    if branch:
        body = pull.get("body") or ""
        matches = set(re.findall(
            r"(?im)^\s*(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|implement(?: apccs)? issue)"
            r"\s+#([1-9][0-9]*)\b", body))
        return int(branch[1]) if not matches or matches == {branch[1]} else None
    return _before_muse_issue_number(pull)


# An instruction to run a tool or leave files untouched is not an instruction
# to edit those files. Keep immutable GitHub evidence local to this assessment.
import ast
import sys
from contextvars import ContextVar
from functools import cache

_assessment = ContextVar("donecheck_assessment", default=None)
_assess_changes = assess_pull
_diff_evidence = evidence_for


def _prefix_size(path, read):
    old = read(path, False)
    return len(old) if read(path, True).startswith(old) else None


def _scope_evidence(item, context):
    from apccs2_automerge_rules import blob_reader

    github, pull, changes = context
    if not changes or len(changes) != pull.get("changed_files"):
        return []
    scope, _, extra = item.partition(". ")
    forbidden = re.findall(r"`([^`]+)`", scope)
    if not forbidden:
        return []
    for change in changes:
        for key in ("filename", "previous_filename"):
            path = change.get(key, "")
            if any(path.startswith(name) if name.endswith("/") else path == name
                   for name in forbidden):
                return []
    proof = ["Complete changed-file list"]
    if extra:
        if not re.fullmatch(r"Conductor changes are an appended block only"
                            r"(?:, and never in #\d+'s `request_revert` area)?\.", extra):
            return []
        path = "code/apccs2_conductor.py"
        for change in changes:
            if path in (change.get("filename"), change.get("previous_filename")):
                if change.get("status") != "modified":
                    return []
                size = _prefix_size(path, blob_reader(github, pull))
                if size is None:
                    return []
                proof.append(f"{path} · {size} original bytes unchanged")
    return proof


def _suite_evidence(context):
    from apccs2_automerge_rules import blob_reader

    github, pull, changes = context
    sha = pull["head"]["sha"]
    if not changes or len(changes) != pull.get("changed_files"):
        return []
    runs = github.request("GET", "actions/workflows/apccs-tests.yml/runs?"
                          f"head_sha={sha}&event=pull_request&per_page=1")["workflow_runs"]
    if not runs or runs[0].get("head_sha") != sha or runs[0].get("conclusion") != "success":
        return []
    if not _stdlib_only(changes, cache(blob_reader(github, pull))):
        return []
    return [f"APCCS tests run {runs[0]['id']} at {sha[:12]}", "Python import check"]


def _stdlib_only(changes, read):
    for change in changes:
        path = change["filename"]
        if not path.endswith(".py") or change["status"] == "removed":
            continue
        tree = ast.parse(read(path, True))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                root = name.partition(".")[0]
                if root in sys.stdlib_module_names or root == "__main__":
                    continue
                # Verify a repository module by its blob, never by importing PR code.
                if not root.startswith(("apccs", "test_apccs")) or not read(f"code/{root}.py", True):
                    return False
    return True


def evidence_for(item: str, files: dict, description: str, title: str,
                 codes: set[str]) -> list[str]:
    """Inputs: Requirement, diff and optional trusted GitHub assessment.
    Outputs: Evidence from the applicable source. Errors: Missing proof fails closed.
    """
    context = _assessment.get()
    if item.startswith("Touch nothing under "):
        return _scope_evidence(item, context) if context else []
    if re.fullmatch(r'`python3 (?:-I )?tools/run_all_tests\.py` prints "SAFE TO MERGE"\. Stdlib only\.', item):
        return _suite_evidence(context) if context else []
    draft = re.fullmatch(r'One draft PR titled "([^"]+)"\. It waits for the Owner\'s merge tap\.', item)
    if draft:
        if context and context[1].get("draft") is True and title == draft[1]:
            return ["GitHub draft state and exact PR title"]
        return []
    proof = _diff_evidence(item, files, description, title, codes)
    # A report about failed tests is a feature, too. Require all its words in
    # the implementation AND an asserted report test, not just PR prose.
    feature = re.match(r"^\*\*(\w+)\.\*\*", item)
    if (feature and words(feature[1]) and not PATH.search(item)
            and re.search(r"\b(?:red|missing|failed|pending) tests\b", item, re.I)
            and not re.search(r"\b(?:add|write|include|new)\b.{0,30}\btests?\b", item, re.I)):
        reports = [path for path in codes if not TEST_PATH.search(path)
                   and words(item) <= files[path]["words"] | words(path)]
        assertions = [f"{path} · {name}" for path in files
                      for name, lines in files[path]["tests"] if lines and words(feature[1]) <= words(name)]
        return reports + assertions if reports and assertions else []
    return proof


def assess_pull(github: object, repo: str, pull: dict, files: list[dict], *,
                dry_run: bool = False, stopped: bool = False, profile: str = "owner") -> dict:
    """Inputs: Existing done-check inputs with a GitHub client and PR revision.
    Outputs: The original assessment with metadata evidence available to its rules.
    Errors: GitHub read failures block assessment and never leak state to another PR.
    """
    token = _assessment.set((github, pull, files))
    try:
        return _assess_changes(github, repo, pull, files, dry_run=dry_run,
                               stopped=stopped, profile=profile)
    finally:
        _assessment.reset(token)


_before_wording_evidence_for = evidence_for


def evidence_for(item: str, files: dict, description: str, title: str,
                 codes: set[str]) -> list[str]:
    """Inputs: Check text, files, description, title and codes.
    Outputs: Suite proof for full-run checks or the previous rule’s evidence.
    Errors: Missing assessment context yields no suite proof.
    """
    if "tools/run_all_tests.py" in item and "SAFE TO MERGE" in item:
        context = _assessment.get()
        return _suite_evidence(context) if context else []
    return _before_wording_evidence_for(item, files, description, title, codes)
