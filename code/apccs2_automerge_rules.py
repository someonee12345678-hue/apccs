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


from collections import Counter
from collections.abc import Callable


EDITABLE_DIRS = ("code/", "web/", "scripts/", "plan/", "projects/")
CONDUCTOR_GUARD = "Conductor guard"
# The privileged Conductor and its local imports must require owner review.
CONDUCTOR_POLICY_FILES = {
    "code/apccs2_conductor.py", "code/apccs2_fixit.py", "code/apccs2_mission_bots.py",
}
LEGACY_PROTECTED = {
    "AGENTS.md", "CLAUDE.md", "BUILDER_RUNBOOK.md", "PROJECTS.md",
    "code/apccs_core.py", "code/test_apccs_core.py",
}
LEGACY_TEST = re.compile(rb"^\s*def (test_\w+)\s*\(", re.M)


def same_repo_builder(pull: dict, repo: str) -> bool:
    """Inputs: PR metadata and repository name.
    Outputs: Whether the branch belongs to a supported builder in this repository.
    Errors: Incomplete metadata raises KeyError.
    """
    head = pull["head"]
    return (head["ref"].startswith(BUILDERS)
            and (head.get("repo") or {}).get("full_name") == repo)


def test_file(path: str) -> bool:
    """Inputs: A repository path.
    Outputs: Whether its filename or directory marks it as a test.
    Errors: None.
    """
    name = path.rsplit("/", 1)[-1].casefold()
    folders = path.casefold().split("/")[:-1]
    return (name.startswith(("test_", "test.")) or "_test." in name
            or ".test." in name or ".spec." in name or "tests" in folders)


def python_tests(contents: bytes) -> Counter[tuple[str, ...]]:
    """Inputs: Python source bytes.
    Outputs: Counts of test functions by their enclosing names.
    Errors: Invalid Python raises SyntaxError.
    """
    import ast

    tests = Counter()

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        """Inputs: An AST node and enclosing names.
        Outputs: Adds function identities to the running count.
        Errors: None.
        """
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*scope, node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                tests[scope] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(ast.parse(contents), ())
    return tests


def guard_problems(pull: dict, repo: str, files: list[dict], read: Callable[[str, bool], bytes]) -> tuple[str, list[str]]:
    """Inputs: PR metadata, repo, changed-file list and immutable blob reader.
    Outputs: The policy name and any violations.
    Errors: Unavailable blobs propagate the reader's error.
    """
    builder = same_repo_builder(pull, repo)
    rule = "Builder change rule" if builder else "Legacy append-only rule"
    if len(files) != pull["changed_files"]:
        return rule, ["GitHub did not return the complete changed-file list"]
    problems = []
    for item in files:
        path = item["filename"]
        status = item["status"]
        if status == "renamed":
            old = item["previous_filename"]
            changes = [("removed", old), ("added", path)]
        else:
            changes = [(status, path)]
        for change, name in changes:
            if builder:
                protected = protected_path(name) or name in CONDUCTOR_POLICY_FILES
            else:
                protected = name.startswith((".github/", "tools/")) or name in LEGACY_PROTECTED
            if protected:
                problems.append(f"{name}: protected path")
                continue
            if change == "added":
                continue
            flexible = builder and name.startswith(EDITABLE_DIRS)
            if builder and test_file(name) and change != "modified":
                problems.append(f"{name}: test file removed or replaced")
                continue
            if flexible or (builder and name.endswith(".py")):
                if name.endswith(".py"):
                    try:
                        old_tests = python_tests(read(name, False))
                        new_tests = python_tests(read(name, True)) if change == "modified" else {}
                        missing = old_tests - new_tests if change == "modified" else old_tests
                    except (SyntaxError, ValueError) as error:
                        problems.append(f"{name}: cannot verify Python tests ({type(error).__name__})")
                        continue
                    if missing:
                        problems.append(f"{name}: existing tests removed: "
                                        + ", ".join(".".join(test) for test in sorted(missing)[:5]))
                        continue
                if flexible:
                    continue
            if not name.startswith(("code/", "plan/")):
                continue
            if change != "modified":
                problems.append(f"{name}: existing file removed or replaced ({change})")
                continue
            old, new = read(name, False), read(name, True)
            if name.startswith("code/") and name.rsplit("/", 1)[-1].startswith("test_"):
                if set(LEGACY_TEST.findall(old)) - set(LEGACY_TEST.findall(new)):
                    problems.append(f"{name}: existing tests removed")
            elif not new.startswith(old):
                problems.append(f"{name}: existing text changed; this file may only grow at the end")
    return rule, problems


def pull_files(github: GitHub, pull: dict) -> list[dict]:
    """Inputs: GitHub client and PR metadata.
    Outputs: Paginated list of changed files.
    Errors: Unavailable data raises GitHubError.
    """
    return github.pages(f"pulls/{pull['number']}/files?per_page=100")


def blob_reader(github: GitHub, pull: dict) -> Callable[[str, bool], bytes]:
    """Inputs: GitHub client and PR metadata.
    Outputs: A reader for regular files from the merge base and head.
    Errors: The reader raises GitHubError for unavailable files.
    """
    import base64
    from functools import cache

    head = pull["head"]["sha"]

    @cache
    def root(new: bool) -> str:
        """Inputs: Whether to use the head commit.
        Outputs: The selected commit's root tree SHA.
        Errors: Unavailable commits raise GitHubError.
        """
        sha = head
        if not new:
            base = pull["base"]["sha"]
            comparison = github.request("GET", f"compare/{base}...{head}?per_page=1")
            sha = comparison["merge_base_commit"]["sha"]
        return github.request("GET", f"git/commits/{sha}")["tree"]["sha"]

    @cache
    def tree(sha: str) -> dict[str, dict]:
        """Inputs: A Git tree SHA.
        Outputs: Tree members by path.
        Errors: Missing or truncated trees raise GitHubError.
        """
        result = github.request("GET", f"git/trees/{sha}")
        if result["truncated"]:
            raise GitHubError("GitHub returned a truncated tree")
        return {entry["path"]: entry for entry in result["tree"]}

    def read(path: str, new: bool) -> bytes:
        """Inputs: A path and whether to read from the head.
        Outputs: Raw file content.
        Errors: Missing or unsupported files raise GitHubError.
        """
        sha = root(new)
        entry = None
        for part in path.split("/"):
            entry = tree(sha).get(part)
            if entry is None:
                raise GitHubError(f"missing changed file {path}")
            sha = entry["sha"]
        if entry["mode"] not in {"100644", "100755"}:
            raise GitHubError(f"{path} is not a regular file")
        blob = github.request("GET", f"git/blobs/{sha}")
        if blob["encoding"] != "base64":
            raise GitHubError(f"unsupported GitHub blob encoding for {path}")
        return base64.b64decode(blob["content"])

    return read


def guard_report(rule: str, problems: list[str]) -> str:
    """Inputs: The rule name and violations.
    Outputs: Text for the check log and status.
    Errors: None.
    """
    outcome = "BLOCKED" if problems else "SAFE TO MERGE"
    return "\n".join([f"{rule}: {outcome}", *(" ".join(problem.splitlines()) for problem in problems)])


def run_guard_event() -> int:
    """Inputs: The pull request webhook and GitHub environment.
    Outputs: The check summary and a shell exit code.
    Errors: Unavailable GitHub data or invalid configuration raises.
    """
    repo = os.environ["GITHUB_REPOSITORY"]
    github = GitHub(repo)
    pull = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]
    # Use the event snapshots, and reject a PR whose file list has since moved.
    current = github.request("GET", f"pulls/{pull['number']}")
    if pull_revision(current)[:2] != pull_revision(pull)[:2]:
        print("PR revision changed before guard evaluation")
        return 1
    files = pull_files(github, current)
    if pull_revision(github.request("GET", f"pulls/{pull['number']}"))[:2] != pull_revision(current)[:2]:
        print("PR revision changed during guard evaluation")
        return 1
    rule, problems = guard_problems(current, repo, files, blob_reader(github, current))
    report = guard_report(rule, problems)
    print(report)
    return int(bool(problems))


def pull_revision(pull: dict) -> tuple:
    """Inputs: PR metadata.
    Outputs: Head, base and proposed merge commit SHAs.
    Errors: Missing head or base raises KeyError.
    """
    return (pull["head"]["sha"], pull["base"]["sha"], pull.get("merge_commit_sha"))


def change_summary(pull: dict, files: list[dict]) -> str:
    """Inputs: A PR title and changed-file list.
    Outputs: A one-line description for the undo comment.
    Errors: Missing required GitHub metadata raises KeyError.
    """
    title = " ".join(pull["title"].split())
    paths = [json.dumps(item["filename"], ensure_ascii=False) for item in files[:12]]
    if len(files) > 12:
        paths.append(f"and {len(files) - 12} more")
    return f"What changed: {title} ({', '.join(paths)})"


def publish_guard(github: GitHub, pull: dict, rule: str, problems: list[str]) -> None:
    """Inputs: GitHub client, reviewed PR and guard result.
    Outputs: A current commit status linked to the PR.
    Errors: API rejections raise GitHubError.
    """
    payload = {
        "state": "failure" if problems else "success", "context": CONDUCTOR_GUARD,
        "description": guard_report(rule, problems).replace("\n", " | ")[:140],
        "target_url": pull["html_url"],
    }
    sha = pull["head"]["sha"]
    statuses = github.pages(f"commits/{sha}/statuses?per_page=100")
    newest = next((status for status in statuses if status["context"] == CONDUCTOR_GUARD), {})
    if any(newest.get(key) != value for key, value in payload.items()):
        github.request("POST", f"statuses/{sha}", payload)


def batch_held(pull: dict) -> bool:
    """Inputs: The PR title and checked-out queue.
    Outputs: Whether the queue holds the batch.
    Errors: An unreadable queue raises OSError.
    """
    if not BATCH_HOLD.search(pull["title"]):
        return False
    queue = Path(__file__).resolve().parents[1] / "plan" / "QUEUE.md"
    headings = re.findall(r"^## Batch 41 hold (lifted|restored)\b",
                          queue.read_text(encoding="utf-8"), re.M)
    return not headings or headings[-1] != "lifted"


def run_builder_merges(github: GitHub, repo: str, *, legacy_gate: bool = False,
                       dry_run: bool = False, verified_main: str | None = None) -> None:
    """Inputs: GitHub client, repository, gate mode and verified main commit.
    Outputs: Guard statuses and at most one squash merge per tick.
    Errors: Invalid configuration or missing PR listing aborts the tick.
    """
    profile = os.environ.get("APCCS_PROFILE", "owner")
    cap = int(os.environ.get("APCCS_AUTO_MERGE_CAP", "15"))
    allowed_merge_states = {"clean", "has_hooks"}
    if not legacy_gate:
        # The optional pull_request_target guard can leave GitHub reporting "unstable".
        # We check the diff ourselves and the merge API still enforces required checks.
        allowed_merge_states.add("unstable")
    for item in github.pages("pulls?state=open&base=main&per_page=100"):
        number = item["number"]
        try:
            pull = github.request("GET", f"pulls/{number}")
            if pull["state"] != "open" or pull["base"]["ref"] != "main" or not same_repo_builder(pull, repo):
                continue
            files = pull_files(github, pull)
            try:
                rule, problems = guard_problems(pull, repo, files, blob_reader(github, pull))
            except GitHubError as error:
                rule, problems = "Builder change rule", [str(error)]
            fresh = github.request("GET", f"pulls/{number}")
            if pull_revision(fresh) != pull_revision(pull):
                continue
            print(f"#{number} — {guard_report(rule, problems)}")
            if not legacy_gate and not dry_run:
                publish_guard(github, pull, rule, problems)
            problem = problems[0] if problems else pull_problem(
                pull, repo, stop_reason(github), profile, 0, cap, batch_held(pull))
            if not problem:
                checks = [check for check in latest_checks(github, pull) if check["name"] != CONDUCTOR_GUARD]
                guard = guard_check(github, pull) if legacy_gate else {
                    "name": GUARD_CHECK, "status": "completed", "conclusion": "success",
                }
                problem = check_problem(checks, guard)
            if not problem and pull["base"]["sha"] != verified_main:
                problem = "main needs a passing APCCS tests run or a pending revert needs attention"
            if not problem:
                fresh = github.request("GET", f"pulls/{number}")
                if fresh["state"] != "open" or fresh["base"]["ref"] != "main":
                    continue
                if pull_revision(fresh) != pull_revision(pull):
                    continue
                problem = pull_problem(fresh, repo, stop_reason(github), profile,
                                       merge_count(github), cap, batch_held(fresh))
                if fresh["mergeable"] is not True or fresh["mergeable_state"] not in allowed_merge_states:
                    problem = problem or f"GitHub reports mergeability as {fresh['mergeable_state']}"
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
            continue

        print(f"#{number} — squash merged at {result['sha']}")
        body = ("Squash merged by APCCS automation.\n\n"
                f"{change_summary(fresh, files)}\n\n"
                f"UNDO: run `git revert {result['sha']}` on a new branch from main "
                "and open a revert pull request.")
        for follow_up in (
            lambda: github.request("POST", f"issues/{number}/comments", {"body": body}),
            lambda: close_replaced(fresh, github),
            lambda: github.request("POST", "actions/workflows/apccs-tests.yml/dispatches", {"ref": "main"}),
        ):
            try:
                follow_up()
            except (GitHubError, subprocess.TimeoutExpired) as error:
                print(f"#{number} — post-merge operation failed: {error}")
        return


_RUN_BUILDER_MERGES = run_builder_merges


class _DoneCheckMergeClient:
    """Keep the existing merge policy and filter its candidates by completion evidence."""

    def __init__(self, github, repo, assess, dry_run):
        self.github = github
        self.repo = repo
        self.assess = assess
        self.dry_run = dry_run
        self.assessed = {}

    def pages(self, path: str, key: str | None = None) -> list[dict]:
        """Inputs: GitHub listing path and optional key. Outputs: Eligible records.
        Errors: GitHub listing failures propagate.
        """
        rows = self.github.pages(path, key)
        if path != "pulls?state=open&base=main&per_page=100":
            return rows
        return [row for row in rows if self.complete(row["number"])]

    def complete(self, number: int) -> bool:
        """Inputs: Open PR number. Outputs: Whether the assessed revision can proceed.
        Errors: Unavailable evidence blocks the PR.
        """
        try:
            pull = self.github.request("GET", f"pulls/{number}")
            if pull["state"] != "open" or pull["base"]["ref"] != "main" or not same_repo_builder(pull, self.repo):
                return False
            files = pull_files(self.github, pull)
            fresh = self.github.request("GET", f"pulls/{number}")
            if self.snapshot(fresh) != self.snapshot(pull):
                return False
            result = self.assess(
                self.github, self.repo, fresh, files, dry_run=self.dry_run,
                stopped=bool(stop_reason(self.github)) or batch_held(fresh) or fresh.get("draft", False),
                profile=os.environ.get("APCCS_PROFILE", "owner").strip().casefold())
            print(f"#{number} — Done-check {result['verdict']}: {result['reason']}")
            if result["verdict"] == "complete":
                self.assessed[number] = self.snapshot(fresh)
                return True
        except (GitHubError, subprocess.TimeoutExpired, ValueError) as error:
            print(f"#{number} — Done-check blocked: {error}")
        return False

    @staticmethod
    def snapshot(pull: dict) -> tuple:
        """Inputs: PR metadata. Outputs: Evidence-bearing fields. Errors: Missing metadata."""
        return (pull_revision(pull), pull["state"], pull.get("title"), pull.get("body"))

    def request(self, method: str, path: str, *args: object, **kwargs: object) -> dict | list | None:
        """Inputs: A GitHub request. Outputs: API response.
        Errors: Stale evidence and request failures propagate.
        """
        match = re.fullmatch(r"pulls/([0-9]+)(/merge)?", path)
        if match and int(match[1]) in self.assessed:
            snapshot = self.assessed[int(match[1])]
            if method == "PUT" and match[2]:
                fresh = self.github.request("GET", f"pulls/{match[1]}")
                if self.snapshot(fresh) != snapshot:
                    raise GitHubError("Done-check evidence changed before merge")
            if method == "GET" and not match[2]:
                pull = self.github.request(method, path, *args, **kwargs)
                if self.snapshot(pull) != snapshot:
                    raise GitHubError("Done-check evidence changed during merge evaluation")
                return pull
        return self.github.request(method, path, *args, **kwargs)


def run_builder_merges(github: GitHub, repo: str, *, legacy_gate: bool = False,
                       dry_run: bool = False, verified_main: str | None = None) -> None:
    """Inputs: Repository client, gate mode and verified main revision.
    Outputs: Existing merge policy runs against eligible, assessed pull requests.
    Errors: Missing checker code blocks the legacy gate.
    """
    try:
        from apccs2_donecheck import assess_pull
    except ModuleNotFoundError as error:
        if not legacy_gate or error.name != "apccs2_donecheck":
            raise
        print("Done-check requires the full checkout. The Conductor merge job handles builder PRs.")
        return
    checked = _DoneCheckMergeClient(github, repo, assess_pull, dry_run)
    _RUN_BUILDER_MERGES(checked, repo, legacy_gate=legacy_gate, dry_run=dry_run, verified_main=verified_main)


def guard_check(github: GitHub, pull: dict) -> dict | None:
    """Inputs: Client and PR. Outputs: Latest matching guard. Errors: API failures propagate."""
    title = f"APCCS guard for PR #{pull['number']} at {pull['head']['sha']}"
    filters = {"event": "pull_request", "per_page": "100"}
    if pull.get("created_at"):
        filters["created"] = ">=" + pull["created_at"]
    runs = github.pages(f"actions/workflows/apccs-guard.yml/runs?{urlencode(filters)}", "workflow_runs")
    latest = max((run for run in runs if run["display_title"] == title),
                 key=lambda run: run["id"], default=None)
    return {**latest, "name": GUARD_CHECK} if latest else None


# Claude's own branches are builder branches too. Appended rather than edited
# into the tuple above because AGENTS.md rule 4 keeps every existing byte of a
# code file exactly as it is; the gate reads BUILDERS when it runs, so this
# gives the same behaviour as listing "claude/" in the original assignment.
BUILDERS = BUILDERS + ("claude/",)


_before_latest_checks = latest_checks
_before_check_problem = check_problem
_before_waiting_card = waiting_card


def latest_checks(github: GitHub, pull: dict) -> list[dict]:
    """Inputs: Client and PR. Outputs: Checks with newest test ancestry. Errors: GitHubError."""
    checks = _before_latest_checks(github, pull)
    tests = [run for run in checks if run["name"] == TEST_CHECK
             and (run.get("app") or {}).get("slug") == "github-actions"]
    newest = max(tests, key=lambda run: run.get("id", 0), default={})
    head = newest.get("head_sha")
    if not head:
        return checks
    main_sha = github.request("GET", "commits/main")["sha"]
    comparison = github.request("GET", f"compare/{main_sha}...{head}?per_page=1")
    status = comparison.get("status")
    if status not in {"ahead", "identical", "behind", "diverged"}:
        raise GitHubError("Cannot verify test ancestry")
    return [dict(run, behind_main=status in {"behind", "diverged"}) if run is newest else run
            for run in checks]


def check_problem(checks: list[dict], guard: dict | None) -> str | None:
    """Inputs: Checks and guard. Outputs: Merge blocker if any. Errors: Invalid check data."""
    problem = _before_check_problem(checks, guard)
    if not problem and any(run.get("behind_main") for run in checks):
        return "behind main"
    return problem


def waiting_card(github: GitHub, number: int, reason: str, dry_run: bool) -> None:
    """Inputs: Client, PR, verdict and mode. Outputs: Update or comment. Errors: GitHubError."""
    if reason != "behind main":
        return _before_waiting_card(github, number, reason, dry_run)
    print(f"#{number} — behind main, waiting for new tests")
    if not dry_run:
        github.request("PUT", f"pulls/{number}/update-branch", {})


# Owner, 25 Dec 2026: "I don't want that rule" (only the owner merges). Bots mark
# their own pull requests ready and this gate merges them. The approved bot list
# below adds the lanes in use today. opencode/ stays listed for the recovery code,
# but its lane is off (Owner, 17 Dec 2026), so no pull requests come from it.
# Appended, not edited, because code files only grow (AGENTS.md).
BUILDERS = BUILDERS + ("codex/", "chatgpt/", "copilot/", "hermes/", "factory/")
