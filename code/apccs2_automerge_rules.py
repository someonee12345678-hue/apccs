"""Inputs: Open GitHub PRs, check results and repository controls.
Outputs: Merge decisions, waiting cards and post-merge records.
Errors: Unconfirmed GitHub operations leave the PR waiting or are reported.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode


BUILDERS = ("codex-ci/", "opencode/", "muse/")
PROTECTED_DIRS = (".github/", "runner/", "tools/")
PROTECTED_FILES = {
    "AGENTS.md", "CLAUDE.md", "BUILDER_RUNBOOK.md", "PROJECTS.md",
    "code/apccs_core.py", "code/test_apccs_core.py",
    "code/apccs_q1_part2.py", "code/apccs_q1_part3.py",
    "code/apccs2_automerge_rules.py",
}
TEST_CHECK = "Frozen files and all tests"
GUARD_CHECK = "Protected files untouched"
FIX_CHECK = "fix-it verification"
HOLD_LABELS = {"hold", "do-not-merge", "do not merge"}
BATCH_HOLD = re.compile(r"\b(?:batch\s*4[1-9]|inst-0204)\b", re.I)
REPLACES = re.compile(r"\breplaces[ \t]+(#\d+(?:[ \t]*,[ \t]*#\d+)*)", re.I)
MERGE_TITLE = "APCCS auto-merge PR #"
CARD_MARKER = "<!-- apccs-auto-merge-waiting -->"
BOT = "github-actions[bot]"


def protected_path(path: str) -> bool:
    """Inputs: A changed repository path.
    Outputs: Whether the path is protected.
    Errors: None.
    """
    lowered = path.casefold()
    return (lowered.startswith(PROTECTED_DIRS) or path in PROTECTED_FILES
            or any(word in lowered for word in ("secret", "token", "auth")))


def pull_problem(pull: dict, repo: str, stop: str | None, profile: str,
                 merged_today: int, cap: int = 15, batch_held: bool = False) -> str | None:
    """Inputs: PR metadata, repository identity, STOP reason, profile, cap and batch hold.
    Outputs: The first blocking reason or None.
    Errors: Malformed required PR metadata raises KeyError.
    """
    if stop:
        return stop
    if profile.strip().casefold() == "kid":
        return "the active profile is kid"
    if not pull["head"]["ref"].startswith(BUILDERS):
        return "the head branch is outside codex-ci/, opencode/ and muse/"
    if (pull["head"].get("repo") or {}).get("full_name") != repo:
        return "the head branch is in a fork"
    if pull["draft"]:
        return "the pull request is a draft"
    for label in pull["labels"]:
        if label["name"].casefold() in HOLD_LABELS:
            return f"the pull request has the {label['name']} label"
    if batch_held and BATCH_HOLD.search(pull.get("title", "")):
        return "Batches 41–49 are held in plan/QUEUE.md"
    if merged_today >= cap:
        return f"the daily auto-merge cap of {cap} has been reached ({merged_today} today)"
    return None


def check_problem(checks: list[dict], guard: dict | None) -> str | None:
    """Inputs: Current commit checks and the PR-specific guard result.
    Outputs: The first blocking check reason or None.
    Errors: Malformed check metadata raises KeyError.
    """
    tests = [item for item in checks if item["name"] == TEST_CHECK]
    if not any((item.get("app") or {}).get("slug") == "github-actions" for item in tests):
        return f"{TEST_CHECK} has not run on the latest commit"
    if guard is None:
        return f"{GUARD_CHECK} has not run on the latest commit"
    for item in [*tests, guard, *(item for item in checks if item["name"] != TEST_CHECK)]:
        name = item["name"]
        if item["status"] != "completed":
            return f"{name} is {item['status']}"
        conclusion = item["conclusion"]
        allowed = {"success"} if name in {TEST_CHECK, GUARD_CHECK} else {"success", "neutral", "skipped"}
        if conclusion not in allowed:
            return f"{name} concluded {conclusion}"
        if name.casefold() == FIX_CHECK and conclusion != "skipped":
            verdict = ((item.get("output") or {}).get("title") or "").strip().casefold()
            if verdict not in {"fixed", "nothing to fix"}:
                return f"{name} reports {verdict}" if verdict else f"{name} did not report a verdict"
    return None


def replaced_prs(pull: dict) -> list[int]:
    """Inputs: The merged PR's number, title and body.
    Outputs: Distinct replaced PR numbers in declaration order.
    Errors: None for GitHub PR metadata.
    """
    declaration = (pull.get("title") or "") + "\n" + (pull.get("body") or "")
    numbers = (int(number) for match in REPLACES.finditer(declaration)
               for number in re.findall(r"#([0-9]+)", match[1]))
    return list(dict.fromkeys(number for number in numbers if 0 < number != pull["number"]))


def close_replaced(pull: dict, github: GitHub) -> None:
    """Inputs: A confirmed merged PR and the GitHub client.
    Outputs: A comment and closure for each referenced open PR.
    Errors: GitHubError reports failed closures.
    """
    errors = []
    for number in replaced_prs(pull):
        try:
            issue = github.request("GET", f"issues/{number}", missing_ok=True)
            if not issue or "pull_request" not in issue or issue["state"] != "open":
                continue
            github.request("POST", f"issues/{number}/comments", {
                "body": f"Closing this PR because merged PR #{pull['number']} replaces it.",
            })
            github.request("PATCH", f"pulls/{number}", {"state": "closed"})
        except GitHubError as error:
            errors.append(f"#{number}: {error}")
    if errors:
        raise GitHubError("could not close replaced PRs: " + ", ".join(errors))


class GitHubError(RuntimeError):
    """GitHub did not confirm a requested read or write."""


class GitHub:
    """Use the runner's GitHub CLI with pagination and structured request bodies."""

    def __init__(self, repo: str):
        self.prefix = f"repos/{repo}/"

    def request(self, method: str, path: str, body: dict | None = None, *,
                 paginate: bool = False, missing_ok: bool = False) -> dict | list | None:
        """Inputs: HTTP method, repository API path and optional JSON body.
        Outputs: Decoded response, or None on an empty response or allowed 404.
        Errors: GitHubError on API rejection. TimeoutExpired on CLI timeout.
        """
        command = ["gh", "api", "--method", method, self.prefix + path]
        if paginate:
            command += ["--paginate", "--slurp"]
        if body is not None:
            command += ["--input", "-"]
        result = subprocess.run(command, input=None if body is None else json.dumps(body),
                                capture_output=True, text=True, timeout=45, check=False)
        if result.returncode:
            if missing_ok and "(HTTP 404)" in result.stderr:
                return None
            raise GitHubError(f"{method} {path}: {result.stderr.strip()}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def pages(self, path: str, key: str | None = None) -> list[dict]:
        """Inputs: A listing path and optional key for the array in each page.
        Outputs: The concatenated list of records.
        Errors: GitHubError on a rejected listing.
        """
        return [item for page in self.request("GET", path, paginate=True)
                for item in (page[key] if key else page)]


def latest_checks(github: GitHub, pull: dict) -> list[dict]:
    """Inputs: The GitHub client and PR metadata.
    Outputs: Check runs and latest commit statuses for both PR commits.
    Errors: GitHubError on a rejected listing.
    """
    checks = []
    for sha in dict.fromkeys((pull["head"]["sha"], pull.get("merge_commit_sha"))):
        if not sha:
            continue
        runs = github.pages(f"commits/{sha}/check-runs?per_page=100", "check_runs")
        # The guard has a separate, PR-specific workflow receipt.
        checks.extend(run for run in runs if run["name"] != GUARD_CHECK)
        statuses = github.pages(f"commits/{sha}/statuses?per_page=100")
        newest = {}
        for status in statuses:
            newest.setdefault(status["context"], status)
        for name, status in newest.items():
            checks.append({
                "name": name, "status": "queued" if status["state"] == "pending" else "completed",
                "conclusion": status["state"], "output": {"title": status.get("description")},
            })
    return checks


def guard_check(github: GitHub, pull: dict) -> dict | None:
    """Inputs: The GitHub client and current PR metadata.
    Outputs: The newest matching guard run, or None.
    Errors: GitHubError on a rejected listing.
    """
    title = f"APCCS guard for PR #{pull['number']} at {pull['head']['sha']}"
    filters = {"event": "pull_request_target", "per_page": "100"}
    if pull.get("created_at"):
        filters["created"] = ">=" + pull["created_at"]
    query = urlencode(filters)
    runs = github.pages(f"actions/workflows/apccs-guard.yml/runs?{query}", "workflow_runs")
    matching = [run for run in runs if run["display_title"] == title]
    if not matching:
        return None
    return {**max(matching, key=lambda run: run["id"]), "name": GUARD_CHECK}


def stop_reason(github: GitHub) -> str | None:
    """Inputs: The GitHub client for the target repository.
    Outputs: The STOP reason or None.
    Errors: GitHubError if GitHub rejects a read.
    """
    for issue in github.pages("issues?state=open&per_page=100"):
        if "pull_request" not in issue and issue["title"].strip().upper().startswith("STOP"):
            return f"STOP issue #{issue['number']} is open"
    if github.request("GET", "contents/STOP?ref=main", missing_ok=True) is not None:
        return "a STOP file is on main"
    return None


def merge_count(github: GitHub) -> int:
    """Inputs: The GitHub client for the target repository.
    Outputs: The number of today's marked squash commits on main.
    Errors: GitHubError on a rejected listing.
    """
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    query = urlencode({"sha": "main", "since": midnight.isoformat(), "per_page": 100})
    return sum(bool(re.fullmatch(r"APCCS auto-merge PR #\d+", commit["commit"]["message"].split("\n", 1)[0]))
               for commit in github.pages(f"commits?{query}"))


def waiting_card(github: GitHub, number: int, reason: str, dry_run: bool) -> None:
    """Inputs: GitHub client, PR number, blocking reason and dry-run flag.
    Outputs: A printed reason and, outside dry-run, a current comment.
    Errors: GitHubError on a rejected API request.
    """
    print(f"#{number} — Waiting for you: {reason}")
    if dry_run:
        return
    body = f"{CARD_MARKER}\n### Waiting for you\n\n{reason}"
    for comment in github.pages(f"issues/{number}/comments?per_page=100"):
        if comment["user"]["login"] == BOT and comment["body"].startswith(CARD_MARKER):
            if comment["body"] != body:
                github.request("PATCH", f"issues/comments/{comment['id']}", {"body": body})
            return
    github.request("POST", f"issues/{number}/comments", {"body": body})


def merge_problem(github: GitHub, pull: dict) -> str | None:
    """Inputs: The GitHub client and current PR metadata.
    Outputs: A blocking reason for the diff, checks or merge state, or None.
    Errors: GitHubError on a rejected API request.
    """
    number = pull["number"]
    files = github.pages(f"pulls/{number}/files?per_page=100")
    if len(files) != pull["changed_files"]:
        return "GitHub did not return the complete changed-file list"
    for item in files:
        for path in (item["filename"], item.get("previous_filename", "")):
            if protected_path(path):
                return f"protected path `{path}`"
    problem = check_problem(latest_checks(github, pull), guard_check(github, pull))
    if problem:
        return problem
    if pull["mergeable"] is not True or pull["mergeable_state"] not in {"clean", "has_hooks"}:
        return f"GitHub reports mergeability as {pull['mergeable_state']}"
    return None


def main() -> None:
    """Inputs: Gate environment and current GitHub state.
    Outputs: Waiting cards, eligible squash merges and their follow-ups.
    Errors: Invalid configuration or failure to list open PRs stops the run.
    """
    repo = os.environ["GITHUB_REPOSITORY"]
    github = GitHub(repo)
    dry_run = os.environ.get("DRY_RUN", "no").casefold() in {"yes", "y", "true", "1"}
    profile = os.environ.get("APCCS_PROFILE", "owner")
    cap = int(os.environ.get("APCCS_AUTO_MERGE_CAP", "15"))
    for item in github.pages("pulls?state=open&base=main&per_page=100"):
        number = item["number"]
        try:
            pull = github.request("GET", f"pulls/{number}")
            if pull["state"] != "open" or pull["base"]["ref"] != "main":
                continue
            problem = pull_problem(pull, repo, stop_reason(github), profile, 0, cap)
            if not problem and BATCH_HOLD.search(pull["title"]):
                queue = Path(__file__).resolve().parents[1] / "plan" / "QUEUE.md"
                headings = re.findall(r"^## Batch 41 hold (lifted|restored)\b",
                                      queue.read_text(encoding="utf-8"), re.M)
                if not headings or headings[-1] != "lifted":
                    problem = "Batches 41–49 are held in plan/QUEUE.md"
            if not problem:
                problem = merge_problem(github, pull)
            if not problem:
                # Re-read STOP, labels and draft just before the SHA-conditional merge.
                fresh = github.request("GET", f"pulls/{number}")
                if fresh["state"] != "open" or fresh["base"]["ref"] != "main":
                    continue
                if (fresh["head"]["sha"] != pull["head"]["sha"] or fresh["title"] != pull["title"]
                        or fresh.get("merge_commit_sha") != pull.get("merge_commit_sha")):
                    problem = "the pull request changed while the gate was checking it"
                else:
                    problem = pull_problem(fresh, repo, stop_reason(github), profile, merge_count(github), cap)
            if problem:
                waiting_card(github, number, problem, dry_run)
                continue
            if dry_run:
                print(f"#{number} — would squash merge")
                continue
            result = github.request("PUT", f"pulls/{number}/merge", {
                "merge_method": "squash", "sha": fresh["head"]["sha"],
                "commit_title": MERGE_TITLE + str(number), "commit_message": fresh["title"],
            })
            if not result.get("merged"):
                waiting_card(github, number, "GitHub did not confirm the squash merge", dry_run)
                continue
        except (GitHubError, subprocess.TimeoutExpired) as error:
            print(f"#{number} — GitHub request failed: {error}")
            try:
                waiting_card(github, number, f"GitHub request failed: {error}", dry_run)
            except (GitHubError, subprocess.TimeoutExpired) as card_error:
                print(f"#{number} — waiting card could not be posted: {card_error}")
            continue
        print(f"#{number} — squash merged at {result['sha']}")
        try:
            github.request("POST", f"issues/{number}/comments", {
                "body": "Squash merged by the auto-merge gate.\n\n"
                        f"UNDO: run `git revert {result['sha']}` on a new branch from main "
                        "and open a revert pull request.",
            })
        except (GitHubError, subprocess.TimeoutExpired) as error:
            print(f"#{number} — undo comment failed: {error}")
        try:
            close_replaced(fresh, github)
        except (GitHubError, subprocess.TimeoutExpired) as error:
            print(f"#{number} — replaced-PR closure failed: {error}")
        try:
            github.request("POST", "actions/workflows/apccs-tests.yml/dispatches", {"ref": "main"})
        except (GitHubError, subprocess.TimeoutExpired) as error:
            print(f"#{number} — restarting tests on main failed: {error}")


if __name__ == "__main__":
    main()
