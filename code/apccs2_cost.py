"""Collect job-fit costs from trusted work records without invoking a worker.

Inputs: GitHub client, trusted issue comments, PR and workflow metadata.
Outputs: One terminal receipt per attributed PR or failed job.
Errors: Missing usage stays unknown. A failed discovery read propagates to the
scan so a partial sample cannot clear the last weekly routing decision.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
import re

import apccs2_job_fit as fit
from apccs2_capability import UNKNOWN, job_receipt, parse_usage
from apccs2_fixit import GitHubError, HOME_REPO, OWNER, timestamp

WORKFLOWS = OWNER + "/workflows"
REPOS = (HOME_REPO, OWNER + "/uclrcde", OWNER + "/Opencode-", WORKFLOWS)
_PR = re.compile(r"^(?:Draft|Fix) PR:.*?(?:github\.com/([\w.-]+/[\w.-]+)/pull/|#)(\d+)", re.M)
_RUN = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/actions/runs/(\d+)\b")
_BRANCH = re.compile(r"^(codex-ci|opencode|pi|muse|gemini|claude|conductor|qwen-phone)/")
_FAILED = {"failure", "timed_out", "cancelled", "startup_failure", "action_required"}
_WEEKLY = "Failure modes (weekly)"
_START, _END = "<!-- job-costs -->", "<!-- /job-costs -->"


def _repo(name):
    return next((repo for repo in REPOS if repo.casefold() == name.casefold()), None)


def _labels(item):
    return {tag if isinstance(tag, str) else tag["name"] for tag in item.get("labels", [])}


def _recent_pulls(client, repo, since):
    page = 1
    while True:
        path = f"repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=100&page={page}"
        batch = client.api(path, **client.cross(repo))
        for pull in batch:
            updated = timestamp(pull.get("updated_at"))
            if updated and updated < since:
                return
            yield pull
        if len(batch) < 100:
            return
        page += 1


def _red(client, repo, pull):
    sha = (pull.get("head") or {}).get("sha")
    if not sha or not re.fullmatch(r"[a-f0-9]{40}", sha):
        return False
    checks = client.pages(f"repos/{repo}/commits/{sha}/check-runs", "check_runs",
                          **client.cross(repo))
    return any(check.get("conclusion") in _FAILED for check in checks)


def _run_usage(client, text):
    # Only fetch the identified job's run. Do not infer job costs from a
    # lane/day total or send GitHub credentials to a URL from a comment.
    link = _RUN.search(text)
    minutes = UNKNOWN
    log = ""
    repo = _repo(link[1]) if link else None
    if repo:
        run_id = link[2]
        try:
            run = client.api(f"repos/{repo}/actions/runs/{run_id}", **client.cross(repo))
            start = timestamp(run.get("run_started_at"))
            end = timestamp(run.get("updated_at"))
            if start and end and end >= start and run.get("status") == "completed":
                minutes = (end - start).total_seconds() / 60
            if parse_usage(text)["tokens"] == UNKNOWN:
                log = client.gh("run", "view", run_id, "--repo", repo, "--log",
                                **client.cross(repo))
        except GitHubError:
            # Expired logs are common. Keep the outcome and any other evidence.
            pass
    if minutes == UNKNOWN:
        duration = re.search(r"(?im)^(?:usage|duration):\s*([0-9]+(?:\.[0-9]+)?)\s+minutes?\b", text)
        if duration:
            minutes = float(duration[1])
    return minutes, log


def _receipt(client, issue, pull, run_id, note, at, outcome):
    body = pull.get("body") or ""
    branch = (pull.get("head") or {}).get("ref", "")
    text = note + "\n" + body
    prefix = branch.partition("/")[0]
    lane = "codex" if prefix in ("", "codex-ci") else prefix
    if prefix in ("conductor", "qwen-phone"):
        # phone_job() builds on conductor/<n> with OpenCode on the phone worker,
        # which choose_route() knows as the qwen-phone lane.
        lane = "qwen-phone"
    marker = re.search(r"<!--\s*bot:\s*([a-z0-9-]+)\b", body)
    if marker:
        lane = marker[1]
    if lane == "codex-ci":
        lane = "codex"
    harness = lane if lane in ("codex", "opencode", "pi") else UNKNOWN
    if lane == "qwen-phone":
        harness = "opencode"
    author = re.search(r"(?im)^Author lane:\s*([\w-]+)", body)
    if author and prefix == "opencode":
        lane, harness = author[1].lower(), "opencode"
    explicit = re.search(r"(?im)^Harness:[ \t]*(codex|opencode|pi)\s*$", text)
    if explicit:
        harness = explicit[1].lower()
    minutes, log = _run_usage(client, text)
    model = re.search(r"(?im)^(?:.*\t)?Model:[ \t]*([\w./:+-]{1,100})[ \t]*$", text + "\n" + log)
    if not model:
        model = re.search(r'"(?:modelID|model)"\s*:\s*"([\w./:+-]{1,100})"', log)
    return job_receipt(lane, run_id, fit.job_needs(issue), outcome, at,
                       model=model[1] if model else UNKNOWN, harness=harness,
                       minutes=minutes, usage=text + "\n" + log)


def collect_jobs(client: object, issues: list[dict], comments: dict,
                 now: datetime, trusted: Callable[[dict], bool]) -> list[dict]:
    """Inputs: Trusted issue and comment inventory, observation time and trust check.
    Outputs: Deduplicated terminal job receipts, including PRs without a token line.
    Errors: Incomplete GitHub discovery propagates. No raw log is retained.
    """
    since = now - timedelta(days=30)
    home = {issue["number"]: issue for issue in issues}
    jobs = {}
    for repo in REPOS:
        for pull in _recent_pulls(client, repo, since):
            head = pull.get("head") or {}
            branch = head.get("ref") or ""
            if not trusted(pull) or not (_BRANCH.match(branch) or
                    re.search(r"<!--\s*bot:\s*[a-z0-9-]+\b", pull.get("body") or "")):
                continue
            source = (head.get("repo") or {}).get("full_name")
            if source and source.casefold() != repo.casefold():
                continue
            match = re.fullmatch(r"[\w-]+/(?:apccs-)?(\d+)", branch)
            issue = home.get(int(match[1])) if match and repo == HOME_REPO else None
            jobs[repo, pull["number"]] = (issue or pull, pull, "")
    receipts = []
    # When each issue's codex-ci/<n> PR was opened. A failure is that PR's
    # outcome only if the PR came from the latest Codex attempt; a failed
    # retry after an older PR is its own failed job.
    codex_opened = {}
    for issue, pull, _ in jobs.values():
        if ((pull.get("head") or {}).get("ref") == f"codex-ci/{issue['number']}"
                and home.get(issue["number"]) is issue):
            opened = timestamp(pull.get("created_at"))
            earlier = codex_opened.get(issue["number"], False)
            if earlier is False or (opened and (earlier is None or opened > earlier)):
                codex_opened[issue["number"]] = opened
    for number, issue in home.items():
        taken = ""
        taken_at = None
        linked = False
        last_note = ""
        for comment in comments.get(number, []):
            if not trusted(comment):
                continue
            body = comment.get("body") or ""
            if body.startswith("Taken by Codex CI"):
                taken, linked, last_note = body, False, ""
                taken_at = timestamp(comment.get("created_at"))
            if "Tokens:" in body:
                last_note = body
            match = _PR.search(body)
            if not match:
                continue
            repo = _repo(match[1] or HOME_REPO)
            if not repo:
                continue
            key = repo, int(match[2])
            linked = True
            if key in jobs:
                _, pull, previous = jobs[key]
                if "Tokens:" not in body and "Tokens:" in previous:
                    continue
            else:
                at = timestamp(comment.get("created_at"))
                if at and at < since:
                    continue
                pull = client.api(f"repos/{repo}/pulls/{key[1]}", **client.cross(repo))
            jobs[key] = (issue, pull, body + "\n" + taken)
        opened = codex_opened.get(number, False)
        from_latest = opened is not False and (taken_at is None or opened is None
                                                or opened >= taken_at)
        if "codex-failed" in _labels(issue) and not linked and not from_latest:
            at = issue.get("updated_at") or issue.get("created_at")
            if timestamp(at) and timestamp(at) >= since:
                receipts.append(_receipt(client, issue, {}, f"failed-{number}",
                                         last_note + "\n" + taken, at, "FAILED"))
    for (repo, number), (issue, pull, note) in jobs.items():
        merged = pull.get("merged_at") or pull.get("merged")
        at = pull.get("merged_at") or pull.get("closed_at") or pull.get("updated_at")
        if not timestamp(at) or timestamp(at) < since:
            continue
        if not merged and pull.get("state") != "closed":
            if "codex-failed" not in (_labels(issue) | _labels(pull)) and not _red(client, repo, pull):
                continue
        receipts.append(_receipt(client, issue, pull, f"{repo}/{number}", note, at,
                                 "OK" if merged else "FAILED"))
    return receipts


def update_weekly(client: object, home: list[dict], section: str, trusted: Callable[[dict], bool]) -> None:
    """Inputs: Client, home issues, costs and trust check.
    Outputs: Only an existing weekly page's cost section changes.
    Errors: GitHub read/write failures propagate. No page is created.
    """
    for repo in (WORKFLOWS, HOME_REPO):
        if repo == WORKFLOWS and not client.cross_token:
            continue
        issues = home if repo == HOME_REPO else client.pages(
            f"repos/{repo}/issues?state=open", **client.cross(repo))
        page = next((row for row in issues if row.get("title") == _WEEKLY
                     and row.get("state") == "open" and "pull_request" not in row
                     and trusted(row)), None)
        if page:
            old = page.get("body") or ""
            block = _START + "\n" + section + "\n" + _END
            start, mark, rest = old.partition(_START)
            if mark and _END not in rest:
                raise ValueError("Incomplete weekly cost section")
            new = start + block + rest.partition(_END)[2] if mark else old.rstrip() + "\n\n" + block
            if new != old:
                client.api(f"repos/{repo}/issues/{page['number']}", method="PATCH",
                           data={"body": new}, **client.cross(repo))
            return
