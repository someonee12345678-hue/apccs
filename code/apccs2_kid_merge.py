"""Inputs: Trusted PR metadata, changed files, ownership and check receipts.
Outputs: A kid project merge decision.
Errors: Malformed required PR metadata raises.
"""

from pathlib import PurePosixPath
import re

from apccs2_automerge_rules import FIX_CHECK, pull_problem

REQUIRED = {"project acceptance", FIX_CHECK, "content safety"}


def kid_merge_problem(pull: dict, repo: str, stop: str | None, files: list[dict],
                      owned_projects: set[str], checks: list[dict],
                      merged_today: int = 0, cap: int = 15) -> str | None:
    """Inputs: Current PR, STOP, base ownership snapshot and verified check receipts.
    Outputs: First reason to wait, or approval to continue to the merge gate.
    Errors: Malformed PR metadata raises KeyError.
    """
    reason = pull_problem(pull, repo, stop, "owner", merged_today, cap)
    if reason:
        return reason
    if not files or len(files) != pull.get("changed_files"):
        return "Owner review required: incomplete project file list"
    projects = set()
    for item in files:
        for filename in (item["filename"], item.get("previous_filename")):
            if filename is None:
                continue
            parts = PurePosixPath(filename).parts
            if (len(parts) < 3 or parts[0] != "projects" or parts[1] not in owned_projects
                    or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", parts[1])
                    or any(part in {".", "..", ""} for part in filename.split("/"))
                    or "\\" in filename):
                return "Owner review required: a file is outside the kid project"
            projects.add(parts[1])
    if len(projects) != 1:
        return "Owner review required: a pull request must stay within one kid project"
    head = pull["head"]["sha"]
    for name in sorted(REQUIRED):
        matching = [check for check in checks
                    if check["name"].casefold() == name and check.get("head_sha") == head
                    and (check.get("app") or {}).get("slug") == "github-actions"]
        if not matching or any(check.get("status") != "completed" or check.get("conclusion") != "success"
                               for check in matching):
            return f"Waiting for {name} on the current commit"
        if name == FIX_CHECK and any(
            ((check.get("output") or {}).get("title") or "").strip().casefold()
            not in {"fixed", "nothing to fix"} for check in matching
        ):
            return "Waiting for a passing fix-it verdict"
    return None
