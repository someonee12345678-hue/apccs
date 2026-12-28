"""PB-2 independent review selection, request previews and route history.

Inputs: reviewers, PR data and SQLite connection. Outputs: decisions and history. Errors: RR_ validation errors.
"""

import sqlite3

from apccs2_bridge_route import TARGETS, request_text

DEFAULT_REVIEWERS = [
    {"id": "codex", "provider": "OpenAI", "stage": "before merge",
     "how": "a pull request comment: @codex review", "enabled": True, "reachable": "unknown"},
    {"id": "deepseek", "provider": "DeepSeek", "stage": "before merge",
     "how": "a [DeepSeek] text request in the phone bridge queue with the pull request link "
            "(the four repositories are public)", "enabled": True, "reachable": "unknown"},
    {"id": "muse", "provider": "Meta", "stage": "after merge",
     "how": "Muse's standing post-merge audit", "enabled": True, "reachable": "unknown"},
    {"id": "claude", "provider": "Anthropic", "stage": "either",
     "how": "an apccs issue labelled needs-claude", "enabled": False, "reachable": "unknown"},
]
_BUILDERS = {
    "deepseek": "DeepSeek", "deepseek-bridge": "DeepSeek", "codex": "OpenAI",
    "chatgpt": "OpenAI", "jules": "Google", "claude": "Anthropic", "muse": "Meta",
}


def reviewer_table(overrides: dict | None = None) -> list:
    """Inputs: optional settings by id. Outputs: fresh rows. Errors: RR_BAD_REVIEWER or RR_BAD_OVERRIDE."""
    rows = {row["id"]: row.copy() for row in DEFAULT_REVIEWERS}
    if overrides is None:
        return list(rows.values())
    if not isinstance(overrides, dict):
        raise ValueError("RR_BAD_OVERRIDE: expected a dictionary")
    for name, changes in overrides.items():
        if name not in rows:
            raise ValueError("RR_BAD_REVIEWER: unknown reviewer")
        if (not isinstance(changes, dict) or changes.keys() - {"enabled", "reachable", "note"}
                or not isinstance(changes.get("enabled", True), bool)
                or changes.get("reachable", "unknown") not in ("yes", "no", "unknown")
                or not isinstance(changes.get("note", ""), str)):
            raise ValueError("RR_BAD_OVERRIDE: invalid reviewer settings")
        rows[name].update(changes)
    return list(rows.values())


def builder_provider(builder: str) -> str:
    """Inputs: builder id. Outputs: provider for independence checks. Errors: RR_BAD_BUILDER."""
    if not isinstance(builder, str) or builder not in _BUILDERS:
        raise ValueError("RR_BAD_BUILDER: unknown builder")
    return _BUILDERS[builder]


def choose_reviewer(builder: str, reviewers: list, stage: str) -> dict:
    """Inputs: builder, ordered rows and stage. Outputs: routing decision. Errors: bad stage or builder."""
    if stage not in ("before merge", "after merge"):
        raise ValueError("RR_BAD_STAGE: expected before merge or after merge")
    provider = builder_provider(builder)
    skipped = []
    chosen = None
    for row in reviewers:
        if row["enabled"] is not True:
            why = "disabled"
        elif row["provider"] == provider:
            why = "with the same provider as the builder"
        elif row["stage"] not in (stage, "either"):
            why = "only available " + row["stage"]
        elif row["reachable"] == "no":
            why = "unreachable"
        else:
            if chosen is None or (chosen["reachable"] == "unknown" and row["reachable"] == "yes"):
                chosen = row
            continue
        skipped.append({"id": row["id"], "why": why})
    if chosen:
        return {"status": "ROUTED", "reviewer": chosen["id"], "provider": chosen["provider"],
                "confirmed": chosen["reachable"] == "yes", "skipped": skipped}
    details = ", ".join(f"{item['id']} is {item['why']}" for item in skipped)
    reason = "Review is pending because " + (details or "no reviewers are listed") + "."
    return {"status": "AUDIT PENDING", "reason": reason, "skipped": skipped}


def _check_pr(repo: str, pr_number: int) -> None:
    """Inputs: target and number. Outputs: none. Errors: RR_BAD_REPO or RR_BAD_PR."""
    if repo not in TARGETS:
        raise ValueError("RR_BAD_REPO: unsupported repository")
    if type(pr_number) is not int or pr_number < 1:
        raise ValueError("RR_BAD_PR: expected a positive integer")


def review_request(reviewer: str, repo: str, pr_number: int) -> dict:
    """Inputs: reviewer and PR. Outputs: unsent request. Errors: bad reviewer, repo or PR."""
    _check_pr(repo, pr_number)
    label = f"{repo} PR #{pr_number}"
    url = f"https://github.com/someonee12345678-hue/{repo}/pull/{pr_number}/files"
    if reviewer == "codex":
        return {"channel": "pr-comment", "title": "", "body": "@codex review"}
    if reviewer == "deepseek":
        prompt = (f"Read {url} and be a critic. Give each problem with file and line. "
                  "Report PASS or FAIL for each instruction the pull request names. "
                  "Mark anything you couldn't read NOT CHECKED.")
        issue = request_text("text", "Review " + label, repo, [], prompt, False)
        return {"channel": "bridge-queue", **issue}
    if reviewer == "muse":
        return {"channel": "standing-job", "title": "", "body": ""}
    if reviewer == "claude":
        return {"channel": "apccs-issue", "title": "Review: " + label, "body": "Please review " + url}
    raise ValueError("RR_BAD_REVIEWER: unknown reviewer")


def _cursor(db: sqlite3.Connection) -> sqlite3.Cursor:
    """Inputs: caller connection. Outputs: cursor for route history. Errors: RR_BAD_DB."""
    if not isinstance(db, sqlite3.Connection):
        raise ValueError("RR_BAD_DB: expected a SQLite connection")
    try:
        cursor = db.cursor()
        cursor.row_factory = sqlite3.Row
        cursor.execute("CREATE TABLE IF NOT EXISTS review_routes("
                       "id INTEGER PRIMARY KEY, repo, pr, builder, status, reviewer, reason, time)")
        return cursor
    except sqlite3.Error as error:
        raise ValueError("RR_BAD_DB: cannot access review routes") from error


def record_review_route(db: sqlite3.Connection, repo: str, pr_number: int, builder: str,
                        decision: dict, time: str) -> int:
    """Inputs: connection and review details. Outputs: row id. Errors: bad DB, decision, repo or PR."""
    _check_pr(repo, pr_number)
    if not isinstance(decision, dict) or decision.get("status") not in ("ROUTED", "AUDIT PENDING"):
        raise ValueError("RR_BAD_DECISION: unknown status")
    cursor = _cursor(db)
    try:
        cursor.execute("INSERT INTO review_routes(repo, pr, builder, status, reviewer, reason, time) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)", (repo, pr_number, builder, decision["status"],
                       decision.get("reviewer"), decision.get("reason"), time))
    except sqlite3.Error as error:
        raise ValueError("RR_BAD_DB: cannot record review route") from error
    return cursor.lastrowid


def pending_reviews(db: sqlite3.Connection) -> list:
    """Inputs: caller connection. Outputs: pending rows oldest first. Errors: RR_BAD_DB."""
    cursor = _cursor(db)
    try:
        cursor.execute("SELECT * FROM review_routes WHERE status = ? ORDER BY time, id", ("AUDIT PENDING",))
        return [dict(row) for row in cursor]
    except sqlite3.Error as error:
        raise ValueError("RR_BAD_DB: cannot read pending reviews") from error


def choose_critic(builder: str, reviewers: list) -> dict:
    """Inputs: builder and ordered rows. Outputs: routing decision for the ask
    check stage (#639), where a bot from a different company checks a finished
    conversation. The merge stages do not fit that job, so every row is offered
    at this stage; the independence, enabled and reachable rules are
    choose_reviewer's own. Errors: RR_BAD_BUILDER or RR_BAD_REVIEWERS.
    """
    if not isinstance(reviewers, list):
        raise ValueError("RR_BAD_REVIEWERS: expected a list of reviewer rows")
    rows = []
    for row in reviewers:
        if not isinstance(row, dict):
            raise ValueError("RR_BAD_REVIEWERS: expected reviewer row dictionaries")
        adapted = dict(row)
        adapted["stage"] = "either"
        rows.append(adapted)
    return choose_reviewer(builder, rows, "before merge")
