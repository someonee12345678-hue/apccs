"""Inputs: GitHub run logs, issues and a lane registry.

Outputs: Failure cards and a durable record of one-shot repair actions.
Errors: Invalid telemetry and unavailable GitHub writes fail closed.
"""

from __future__ import annotations

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

OWNER = "someonee12345678-hue"
HOME_REPO = f"{OWNER}/apccs"
REPOS = ("apccs", "uclrcde", "Opencode-", "workflows", "deepseek-phone-bridge")
FAILED = {"failure", "startup_failure", "timed_out"}
BUILDERS = ("codex-ci/", "opencode/", "muse/")
LEDGER_TITLE = "Fix-it ledger (auto)"
MARKER = "<!-- apccs-fixit-ledger-v1 -->\n"
LOCK_REF = "heads/apccs-fixit-lock"
USAGE = re.compile(r"USAGE:\s*Codex OUT\s*·\s*resets\s+([^\r\n]+)", re.I)
TEST = re.compile(
    r"^\s*(?:FAIL(?:ED)?|ERROR):?\s+((?:[\w./-]+\.py::[\w.\[\]/-]+(?:::[\w.\[\]/-]+)*"
    r"|test_\w+(?:\s+\([\w.]+\))?))", re.I
)
VOLATILE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s?[AP]M)?\b"
    r"|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|seconds?|minutes?|hours?)\b"
    r"|\b(?:run|job|request|trace|build|correlation)?[ _-]*id[ :=#]+[\w-]+"
    r"|\b(?:run|job|attempt)\s+#?\d+\b"
    r"|\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b"
    r"|\b[\da-f]{7,64}\b", re.I
)
SECRET = re.compile(
    r"\b(?:gh[pousr]_[\w]+|github_pat_[\w]+|sk-[\w-]{10,}|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:token|password|authorization|api[_-]?key)"
    r"\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+)\b", re.I
)
CLASSES = (
    ("usage", USAGE.pattern, "Wait for the Codex usage reset"),
    ("sign-in", r"sign[- ]in (?:has )?expired|rerun(?:s)? Codex sign-in", "rerun Codex sign-in"),
    ("termux-off", r"termux.*(?:switch|access|can use|toggle).*(?:off|disabled)|"
     r"bots can use termux.*(?:off|disabled)|termux switch off", "Turn on Bots can use Termux"),
    ("phone-refused", r"phone (?:runner|job).*refus|refus.*phone (?:runner|job)", "Check the phone runner refusal"),
    ("review-timeout", r"(?:AI |Codex )?review.*(?:timed?[_ -]?out|deadline exceeded)|"
     r"timed?[_ -]?out.*(?:AI |Codex )review", "Phone runner handles the review"),
    ("transient", r"\bHTTP(?:/\d(?:\.\d)?)?\s*[:=]?\s*5\d{2}\b|"
     r"\bserver error\b|\bconnection reset\b", "Check the rerun"),
)


def timestamp(value: str | None) -> datetime | None:
    """Inputs: ISO timestamp. Outputs: Aware time or None.
    Errors: none.
    """
    try:
        moment = datetime.fromisoformat(value)
        return moment if moment.tzinfo else None
    except (TypeError, ValueError):
        return None


def log_lines(log: str) -> list[str]:
    """Inputs: GitHub job log. Outputs: Redacted lines without GitHub prefixes.
    Errors: none.
    """
    lines = []
    for raw in log.splitlines():
        # gh run view prefixes each record with the job and step.
        line = raw.split("\t", 2)[-1]
        line = re.sub(r"^\d{4}-\d\d-\d\dT\S+\s*", "", line).strip()
        if line:
            line = SECRET.sub("[redacted]", line)
            lines.append(re.sub(r"(?<![\w/])@[A-Za-z0-9_-]+", "[mention]", line))
    return lines


def signature(workflow: str, job: str, lines: list[str]) -> str:
    """Inputs: Workflow, job and log. Outputs: SHA-256 signature with variable details removed.
    Errors: none.
    """
    errors = [line for line in lines if re.search(
        r"fail|error|refus|expired|timed?[_ -]?out|reset|\bHTTP\b|Termux", line, re.I)]
    cleaned = [" ".join(VOLATILE.sub("", line).casefold().split())
               for line in (errors or lines)[:5]]
    payload = json.dumps([workflow, job, cleaned], separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def classify(conclusion: str, lines: list[str]) -> tuple[str, str, list[str]]:
    """Inputs: Run conclusion and evidence. Outputs: Failure class, next step and names.
    Errors: none.
    """
    if conclusion == "startup_failure":
        return "startup_failure", "Open the failed startup run", []
    evidence = "\n".join(lines)
    tests = sorted({match[1] for line in lines if (match := TEST.match(line))})
    for kind, pattern, step in CLASSES:
        if re.search(pattern, evidence, re.I):
            return kind, step, []
    if tests:
        return "test-failure", "Review the failing tests", tests
    return "unknown", "Review the first 30 log lines", []


def registry(path: str | Path | None=None) -> dict | list:
    """Inputs: Optional registry path. Outputs: Worker configuration.
    Errors: File or JSON errors propagate.
    """
    source = Path(path) if path is not None else Path(__file__).with_name("apccs_workers.json")
    return json.loads(source.read_text(encoding="utf-8"))


def profile_settings(profile: str, settings: dict) -> dict:
    """Inputs: Profile and worker configuration. Outputs: Profile restrictions.
    Errors: Unknown profile raises ValueError.
    """
    profiles = settings["profiles"]
    if profile not in profiles:
        raise ValueError("Unknown Mission Control profile")
    return profiles[profile]


def lane_allowed(profile: str, lane: str, settings: dict) -> bool:
    """Inputs: Profile, lane and worker configuration. Outputs: Whether the repair lane is allowed.
    Errors: Invalid configuration raises.
    """
    allowed = profile_settings(profile, settings)["lanes"]
    return allowed == "all" or lane in allowed


def lane_of(repo: str, workflow: str, branch: str) -> str:
    """Inputs: Repository, workflow and branch. Outputs: Lane that incurred the usage.
    Errors: none.
    """
    if "codex-ci" in workflow.casefold() or branch.startswith("codex-ci/"):
        return "codex"
    if repo.casefold() == "opencode-" or "opencode" in workflow.casefold() or branch.startswith("opencode/"):
        return "opencode"
    if branch.startswith("muse/"):
        return "muse"
    if repo == "deepseek-phone-bridge":
        return "deepseek"
    return "github"


def new_ledger() -> dict:
    """Inputs: none. Outputs: Empty ledger.
    Errors: none.
    """
    return {"failures": {}, "claims": {}, "totals": {}, "pauses": {}, "sources": {}}


class GitHubError(RuntimeError):
    """A failed GitHub command. Its raw output may contain private data."""


class GitHub:
    def __init__(self, scheduled=False):
        self.scheduled = scheduled
        self.private_token = os.environ.get("FIXIT_READ_TOKEN") if scheduled else None
        self.base_env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1")
        for key in ("FIXIT_READ_TOKEN", "GH_DEBUG", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            self.base_env.pop(key, None)

    def gh(self, *args: str, token: str | None=None, body: str | None=None) -> str:
        """Inputs: GitHub CLI arguments and optional request data. Outputs: Command output.
        Errors: GitHubError on rejection or timeout.
        """
        env = dict(self.base_env)
        if token:
            env["GH_TOKEN"] = token
        try:
            result = subprocess.run(["gh", *args], input=body or "", capture_output=True,
                                    text=True, errors="replace", timeout=60, env=env, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GitHubError("GitHub CLI unavailable or timed out") from error
        if result.returncode:
            match = re.search(r"\bHTTP (\d{3})\b", result.stderr)
            raise GitHubError(match[1] if match else "GitHub command rejected")
        return result.stdout

    def api(self, path: str, *, paged: bool=False, method: str="GET", data: dict | None=None, token: str | None=None) -> dict | list | None:
        """Inputs: REST path, method and optional payload. Outputs: Decoded response.
        Errors: GitHubError or invalid JSON.
        """
        args = ["api", path, "--method", method]
        if paged:
            args += ["--paginate", "--slurp"]
        if data is not None:
            args += ["--input", "-"]
        output = self.gh(*args, token=token, body=json.dumps(data) if data is not None else None)
        return json.loads(output) if output.strip() else None

    def can_mutate(self, repo: str) -> bool:
        # An Actions installation token is scoped to its own repository.
        """Inputs: Repository name. Outputs: Whether this client can attempt a mutation.
        Errors: none.
        """
        return not self.scheduled or repo.casefold() == "apccs"

    def pages(self, path: str, key: str | None=None, *, token: str | None=None) -> Iterator[dict]:
        """Inputs: REST path and optional array key. Outputs: Items from all response pages.
        Errors: API or JSON errors propagate.
        """
        path += ("&" if "?" in path else "?") + "per_page=100"
        for page in self.api(path, paged=True, token=token):
            yield from page[key] if key else page

    def access(self, repo: str) -> tuple[dict | None, str | None]:
        """Inputs: Repository name. Outputs: Metadata and read credential for private repos.
        Errors: API errors propagate.
        """
        path = f"repos/{OWNER}/{repo}"
        if not self.scheduled:
            return self.api(path), None
        try:
            metadata = self.api(path)
        except GitHubError as error:
            if str(error) not in {"403", "404"}:
                raise
            metadata = None
        if metadata and not metadata["private"]:
            return metadata, None
        if not self.private_token:
            return None, None
        return self.api(path, token=self.private_token), self.private_token


class Ledger:
    def __init__(self, github):
        self.github = github
        self.comment = None
        self.data = new_ledger()

    def load(self, create: bool=False) -> Ledger:
        """Inputs: Whether to initialize a missing ledger issue. Outputs: Ledger and current comment data.
        Errors: Duplicate or invalid ledger raises.
        """
        base = f"repos/{HOME_REPO}"
        issues = [item for item in self.github.pages(f"{base}/issues?state=all")
                  if item["title"] == LEDGER_TITLE and "pull_request" not in item]
        if len(issues) > 1:
            raise GitHubError("Multiple Fix-it ledger issues")
        if not issues and not create:
            return self
        issue = issues[0] if issues else self.github.api(
            f"{base}/issues", method="POST", data={
                "title": LEDGER_TITLE, "body": "Mission Control keeps its repair history in one comment."
            })
        self.issue_path = f"{base}/issues/{issue['number']}"
        comments = [comment for comment in self.github.pages(f"{self.issue_path}/comments")
                    if (comment.get("body") or "").startswith(MARKER)]
        if len(comments) > 1:
            raise GitHubError("Multiple Fix-it ledger comments")
        if comments:
            self.comment = comments[0]["id"]
            self.data = json.loads(comments[0]["body"][len(MARKER):])
        return self

    def update_comment(self) -> None:
        """Inputs: Current ledger state. Outputs: Updated GitHub comment.
        Errors: GitHubError if full or unavailable.
        """
        body = MARKER + json.dumps(self.data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
        if len(body) > 65000:
            raise GitHubError("Fix-it ledger comment full")
        if self.comment:
            self.github.api(f"repos/{HOME_REPO}/issues/comments/{self.comment}",
                            method="PATCH", data={"body": body})
        else:
            result = self.github.api(f"{self.issue_path}/comments", method="POST", data={"body": body})
            self.comment = result["id"]


def repair_excerpt(evidence: list[str]) -> list[str]:
    """Inputs: Failed job log. Outputs: At most 150 lines near the first failing test.
    Errors: none.
    """
    if len(evidence) <= 150:
        return [line[:240] for line in evidence]
    matches = [index for index, line in enumerate(evidence) if TEST.match(line)]
    start = max(0, matches[0] - 100) if matches else 0
    return [line[:240] for line in evidence[start:start + 150]]


def entry(repo: str, run: dict, job: str, evidence: list[str], *, branch: str="", pull: int | None=None, issue: int | None=None) -> dict:
    """Inputs: Run, job and failure evidence. Outputs: Classified occurrence.
    Errors: Malformed run fields raise.
    """
    conclusion = run.get("conclusion", "failure")
    context = f"{run['name']} {job} {conclusion}"
    kind, step, names = classify(conclusion, [*evidence, context])
    if issue:
        kind, step = "codex-failed", "Check for the existing builder branch"
    workflow = SECRET.sub("[redacted]", run["name"])
    job = SECRET.sub("[redacted]", job)
    return {
        "signature": signature(workflow, job, evidence), "repo": repo, "workflow": workflow[:120],
        "job": job[:120], "class": kind, "next": step, "tests": names,
        "lines": repair_excerpt(evidence) if kind == "test-failure" else evidence[:150],
        "branch": branch, "pr": pull, "issue": issue,
        "run": run.get("id"), "head": run.get("head_sha"), "attempt": run.get("run_attempt", 1), "url": run.get("html_url", ""),
        "at": run["updated_at"], "lane": lane_of(repo, workflow, branch),
    }


def jobs_evidence(github: GitHub, path: str, run: dict, token: str | None) -> Iterator[tuple[str, list[str]]]:
    """Inputs: Run and repository API context. Outputs: Failed jobs and available logs.
    Errors: Job listing errors propagate.
    """
    if run["conclusion"] == "startup_failure":
        yield "Startup", ["startup_failure"]
        return
    attempt = run.get("run_attempt", 1)
    jobs = list(github.pages(f"{path}/actions/runs/{run['id']}/attempts/{attempt}/jobs",
                             "jobs", token=token))
    for job in jobs:
        if job.get("conclusion") not in FAILED:
            continue
        try:
            evidence = log_lines(github.gh("api", f"{path}/actions/jobs/{job['id']}/logs", token=token))
        except GitHubError:
            evidence = []
        yield job["name"], evidence or ["Failed job log unavailable"]
    if not any(job.get("conclusion") in FAILED for job in jobs):
        yield "Run", ["Failed job log unavailable"]


def builder_pull(github: GitHub, path: str, run: dict, token: str | None) -> int | None:
    """Inputs: Run and repository API context. Outputs: Open same-repository builder PR number.
    Errors: API failures propagate.
    """
    branch = run.get("head_branch") or ""
    if not branch.startswith(BUILDERS):
        return None
    candidates = [item["number"] for item in run.get("pull_requests") or []]
    if not candidates:
        candidates = [item["number"] for item in github.pages(
            f"{path}/pulls?state=open&head={quote(OWNER + ':' + branch, safe='')}", token=token)]
    for number in candidates:
        pull = github.api(f"{path}/pulls/{number}", token=token)
        head = pull.get("head") or {}
        repo = head.get("repo") or {}
        if (pull["state"] == "open" and head.get("ref") == branch
                and repo.get("full_name", "").casefold() == path.removeprefix("repos/").casefold()):
            return number
    return None


def run_failures(github: GitHub, repo: str, path: str, run: dict, token: str | None) -> Iterator[dict]:
    """Inputs: Failed run and repository API context. Outputs: Classified job failures.
    Errors: API failures propagate.
    """
    evidence = list(jobs_evidence(github, path, run, token))
    branch = run.get("head_branch") or ""
    pull = None
    if any(classify(run["conclusion"], lines)[0] == "test-failure" for _, lines in evidence):
        pull = builder_pull(github, path, run, token)
    for job, lines in evidence:
        yield entry(repo, run, job, lines, branch=branch, pull=pull)


def tokens(body: str) -> int | None:
    """Inputs: Issue comment text. Outputs: Reported Codex token count when available.
    Errors: none.
    """
    if not re.search(r"(?m)^(?:Draft|Fix) PR:", body):
        return None
    match = re.search(r"(?im)^\s*Tokens:\s*([\d,]+)\s*(?:tokens)?\s*$", body)
    if match:
        return int(match[1].replace(",", ""))
    match = re.search(r"(?im)^\s*Tokens:\s*(.+)$", body)
    if not match:
        return None
    total = re.search(r"\btotal\s*[:=]?\s*([\d,]+)\b", match[1], re.I)
    if not total:
        total = re.search(r"\b([\d,]+)\s+total\b(?!\s*[:=])", match[1], re.I)
    if total:
        return int((total[1] or total[2]).replace(",", ""))
    parts = {}
    for leading, prefix, suffix, trailing in re.findall(
        r"\b(?:(input|output|in|out)\s*[:=]?\s*([\d,]+)|([\d,]+)\s+(input|output|in|out))\b",
        match[1], re.I
    ):
        parts[(leading or trailing).casefold()[:2]] = int((prefix or suffix).replace(",", ""))
    return sum(parts.values()) if parts else None


def collect(github: GitHub, now: datetime) -> tuple[list[dict], dict, dict, list[dict]]:
    """Inputs: GitHub client and UTC time. Outputs: Failures, source status, daily totals and usage notices.
    Errors: Issue stream failures propagate.
    """
    failures, sources, costs, totals, usage = [], {}, {}, {}, []
    pull_costs = {}
    cutoff = now - timedelta(hours=24)
    day = now.date().isoformat()
    apccs_token = None
    for repo in REPOS:
        try:
            metadata, token = github.access(repo)
            if metadata is None:
                sources[repo] = "not checked"
                continue
            if repo == "apccs":
                apccs_token = token
            path = f"repos/{OWNER}/{repo}"
            sources[repo] = "checked"
            if metadata["private"]:
                # The ledger is in a public repository. Store no private names, logs, URLs or tasks.
                sources[repo] = "checked (private details withheld)"
            for run in github.pages(f"{path}/actions/runs?status=completed&"
                                    f"created={quote('>=' + (cutoff.date() - timedelta(days=35)).isoformat())}",
                                    "workflow_runs", token=token):
                ended = timestamp(run.get("updated_at"))
                lane = lane_of(repo, run["name"], run.get("head_branch") or "")
                if lane == "opencode" and ended and ended.date().isoformat() == day:
                    attempts = range(1, run.get("run_attempt", 1) + 1)
                    for attempt in attempts:
                        detail = run if len(attempts) == 1 else github.api(
                            f"{path}/actions/runs/{run['id']}/attempts/{attempt}", token=token)
                        start = timestamp(detail.get("run_started_at"))
                        end = timestamp(detail.get("updated_at"))
                        if start and end and end.date().isoformat() == day:
                            cost = max(0, math.ceil((end - start).total_seconds() / 60))
                            totals["opencode"] = totals.get("opencode", 0) + cost
                            costs[repo, run["id"], attempt] = cost
                if ended and cutoff <= ended <= now and run.get("conclusion") in FAILED:
                    try:
                        if metadata["private"]:
                            for job, lines in jobs_evidence(github, path, run, token):
                                item = entry(repo, dict(run, html_url=""), job, lines)
                                item.update(workflow="Private workflow", job="Private job",
                                            tests=[], lines=[], next="Review the failure in its private repository",
                                            run=None, private_event=sha256(str(run["id"]).encode()).hexdigest())
                                failures.append(item)
                        else:
                            failures.extend(run_failures(github, repo, path, run, token))
                    except GitHubError:
                        safe_run = dict(run, name="Private workflow", html_url="") if metadata["private"] else run
                        failures.append(entry(repo, safe_run, "Run", ["Failed job details unavailable"]))
        except GitHubError:
            sources[repo] = "not checked"
    for item in failures:
        item["cost"] = costs.get((item["repo"], item["run"], item["attempt"]))
    if sources.get("apccs") != "checked":
        return failures, sources, totals, usage

    path = f"repos/{HOME_REPO}"
    since = quote(cutoff.isoformat(), safe="")
    for comment in github.pages(f"{path}/issues/comments?since={since}", token=apccs_token):
        at = timestamp(comment.get("created_at"))
        body = comment.get("body") or ""
        actor = comment.get("user") or {}
        if actor.get("type") != "Bot" and comment.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}:
            continue
        if not at or at > now:
            continue
        amount = tokens(body)
        if amount is not None and at.date().isoformat() == day:
            totals["codex"] = totals.get("codex", 0) + amount
            target = re.search(
                rf"(?m)^(?:Draft|Fix) PR:\s+https://github\.com/{OWNER}/([\w.-]+)/pull/(\d+)\b", body
            )
            if target:
                key = target[1].casefold(), int(target[2])
                pull_costs[key] = pull_costs.get(key, 0) + amount
        if at >= cutoff and USAGE.search(body):
            run = {"name": "codex-ci", "updated_at": at.isoformat(), "html_url": comment["html_url"]}
            usage.append(entry("apccs", run, "Usage", log_lines(body), issue=None))
    for issue in github.pages(f"{path}/issues?state=open&labels=codex-failed", token=apccs_token):
        if "pull_request" not in issue:
            item = entry("apccs", dict(issue, name="codex-ci"), "Draft PR",
                         [f"Failed intake for issue #{issue['number']}"], issue=issue["number"])
            failures.append(item)
    for item in failures:
        if item["lane"] == "codex" and item["pr"]:
            item["cost"] = pull_costs.get((item["repo"].casefold(), item["pr"]))
    return failures, sources, totals, usage


def reset_time(text: str, now: datetime) -> datetime | None:
    """Inputs: Usage notice and time it appeared. Outputs: Recognized usage reset time.
    Errors: none.
    """
    match = USAGE.search(text)
    if not match:
        return None
    value = match[1].strip()
    absolute = timestamp(value)
    if absolute:
        return absolute
    for pattern in ("%H:%M UTC", "%I:%M %p UTC"):
        try:
            clock = datetime.strptime(value.upper(), pattern).time()
        except ValueError:
            continue
        reset = datetime.combine(now.date(), clock, timezone.utc)
        return reset if reset > now else reset + timedelta(days=1)
    return None


def repair_block(data: dict, profile: str, settings: dict, lane: str, now: datetime) -> str | None:
    """Inputs: Ledger, profile, lane and time. Outputs: Reason to suspend automatic actions.
    Errors: Invalid settings raise.
    """
    if not lane_allowed(profile, lane, settings):
        return "Owner card: lane unavailable in this profile"
    pause = data["pauses"].get(lane)
    if pause and (pause == "unknown" or now < timestamp(pause)):
        return "Owner card: lane paused until usage resets"
    caps = profile_settings(profile, settings).get("daily_caps", {})
    cap = caps.get(lane, settings["daily_caps"].get(lane))
    spent = data["totals"].get(now.date().isoformat(), {}).get(lane, 0)
    if cap is not None and spent >= cap:
        return "Owner card: daily cap reached"
    return None


def queue_fix(github: GitHub, item: dict) -> str:
    """Inputs: GitHub client and PR test failure. Outputs: Targeted task URL.
    Errors: GitHub API failures propagate.
    """
    path = f"repos/{HOME_REPO}"
    try:
        github.api(f"{path}/labels/codex-ci-fix")
    except GitHubError as error:
        if str(error) != "404":
            raise
        github.api(f"{path}/labels", method="POST", data={
            "name": "codex-ci-fix", "description": "One repair on an existing builder PR", "color": "d4c5f9",
        })
    # The intake metadata is carried on the branch line. The runner treats the
    # bounded log as evidence and does not take instructions from it.
    body = "\n".join([
        *item["tests"], "", *item["lines"], "",
        f"Branch: {OWNER}/{item['repo']}#{item['pr']} {item['branch']}",
        "make the smallest change on this branch so these tests pass; don't redo the original task",
    ])
    result = github.api(f"{path}/issues", method="POST", data={
        "title": f"Fix: {item['repo']}#{item['pr']} {' '.join(item['tests'])}"[:256],
        "body": body, "labels": ["codex-ci-fix"],
    })
    return result["html_url"]


def recover_draft(github: GitHub, item: dict, target: str, base: str) -> str:
    """Inputs: Failed issue and verified target branch. Outputs: Draft pull request URL.
    Errors: GitHub API failures propagate.
    """
    branch = f"codex-ci/{item['issue']}"
    path = f"repos/{target}"
    prs = list(github.pages(f"{path}/pulls?state=all&head={quote(OWNER + ':' + branch, safe='')}"))
    if prs:
        url = prs[0]["html_url"]
    else:
        draft = github.api(f"{path}/pulls", method="POST", data={
            "title": f"Codex CI: apccs issue #{item['issue']}", "head": branch,
            "base": base, "draft": True,
            "body": f"Implements https://github.com/{HOME_REPO}/issues/{item['issue']}",
        })
        url = draft["html_url"]
    github.api(f"repos/{HOME_REPO}/issues/{item['issue']}/comments",
               method="POST", data={"body": f"Draft PR: {url}"})
    return url


def remember(data: dict, item: dict, now: datetime) -> tuple[str, dict, bool]:
    """Inputs: Ledger and observation. Outputs: Failure key, record and whether it is new.
    Errors: Invalid fields raise.
    """
    scope = item["signature"]
    if item["issue"]:
        scope += f":issue:{item['issue']}"
    elif item["pr"] and item["class"] == "test-failure":
        scope += f":{item['repo']}:{item['pr']}"
    record = data["failures"].setdefault(scope, {
        "first_seen": now.isoformat(), "count": 0, "occurrences": [], "action": "card", "result": "",
    })
    event = item.get("private_event") or item["run"] or item["issue"] or item["url"]
    occurrence = [item["repo"], event, item["attempt"]]
    if occurrence in record["occurrences"]:
        if item.get("cost") is not None:
            record["cost"] = item["cost"]
        return scope, record, False
    record.update({key: item[key] for key in (
        "repo", "workflow", "job", "class", "next", "lane", "url", "at", "signature",
    )})
    record["occurrences"].append(occurrence)
    record["count"] += 1
    record["cost"] = item.get("cost")
    if item["class"] == "unknown":
        record["logs"] = "\n".join(item["lines"][:30])[:3000]
    return scope, record, True


def claim_action(github: GitHub, ledger: Ledger, item: dict, record: dict, key: str, action: str, operation: Callable[[], str]) -> None:
    """Inputs: Ledger, record and action callback. Outputs: Durable reservation and observed result.
    Errors: Ledger update errors propagate.
    """
    data = ledger.data
    if key in data["claims"]:
        record.update(action="card", result=f"Owner card: {action} already attempted",
                      next="Review the previous action and the repeated failure")
        return
    data["claims"][key] = {"at": item["at"], "result": "Reserved"}
    record.update(action=action, result="Reserved", next="Check the previous attempt before taking action")
    ledger.update_comment()
    try:
        result = operation()
    except GitHubError:
        result = "Owner card: GitHub did not confirm the action"
    data["claims"][key]["result"] = result
    record.update(result=result, next=result if result.startswith("Owner card:") else
                  ("Review the queued fix" if action == "fix task" else
                   "Review the draft PR" if action == "draft PR" else "Check the rerun"))
    if result.startswith("Owner card:"):
        record["action"] = "card"
    ledger.update_comment()


def handle_failure(github: GitHub, ledger: Ledger, item: dict, now: datetime, profile: str, settings: dict, no_rerun: set[tuple[str, int | None]]) -> None:
    """Inputs: Classified observation and sweep context. Outputs: Updated record and any reserved repair.
    Errors: Ledger and intake errors propagate.
    """
    data = ledger.data
    scope, record, fresh = remember(data, item, now)
    kind = item["class"]
    if kind == "usage" and fresh and item["lines"]:
        reset = reset_time("\n".join(item["lines"]), timestamp(item["at"]) or now)
        if reset is None or now < reset:
            data["pauses"]["codex"] = reset.isoformat() if reset else "unknown"
        record.update(action="pause", result=data["pauses"].get("codex", "Usage reset elapsed"))
    pending = ("Owner card: daily cap reached", "Owner card: lane paused", "Owner card: lane unavailable",
               "Waiting for a writer with repository access", "Waiting for the builder branch")
    if (not fresh and not record["result"].startswith(pending)
            and record["next"] != "Awaiting the previous fix on this branch"):
        return
    if kind == "review-timeout":
        record.update(action="no retry", result="Handled by the phone runner")
    elif kind == "transient" and item["run"] and item["url"]:
        if not github.can_mutate(item["repo"]):
            if not record["result"]:
                record["result"] = "Waiting for a writer with repository access"
            return
        if (item["repo"], item["run"]) in no_rerun:
            record["result"] = "Owner card: the run also contains a non-retryable failure"
            return
        key = "rerun:" + item["signature"]
        run_key = f"run:{item['repo']}:{item['run']}"
        if run_key in data["claims"] and key not in data["claims"]:
            data["claims"][key] = data["claims"][run_key]
            record.update(action="rerun", result="Included in the same failed-jobs rerun")
            return
        blocked = repair_block(data, profile, settings, item["lane"], now)
        if blocked:
            record["result"] = blocked
            return

        if settings["units"][item["lane"]] == "reruns" and key not in data["claims"]:
            daily = data["totals"].setdefault(now.date().isoformat(), {})
            daily[item["lane"]] = daily.get(item["lane"], 0) + 1

        def _rerun():
            github.gh("run", "rerun", str(item["run"]), "--failed", "--repo", f"{OWNER}/{item['repo']}")
            return "Failed-jobs rerun requested"

        if key not in data["claims"]:
            data["claims"][run_key] = {"at": item["at"], "result": "Reserved"}
        claim_action(github, ledger, item, record, key, "rerun", _rerun)
    elif kind == "test-failure" and item["pr"] and item["branch"].startswith(BUILDERS):
        key = "fix:" + scope
        if key in data["claims"]:
            prior = data["claims"][key]["result"]
            if not prior.startswith(f"https://github.com/{HOME_REPO}/issues/"):
                record.update(action="card", result="Owner card: check the previous fix task",
                              next="Check whether the previous fix ran")
                return
            number = int(prior.rsplit("/", 1)[1])
            comments = github.pages(f"repos/{HOME_REPO}/issues/{number}/comments")
            completed = any(
                re.fullmatch(r"Fix complete: [a-f0-9]{40}", comment.get("body") or "")
                and (comment.get("user", {}).get("type") == "Bot"
                     or comment.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"})
                and (ended := timestamp(comment.get("created_at")))
                and ended <= now
                and comment["body"].endswith(item.get("head") or "missing")
                for comment in comments
            )
            if completed:
                record.update(action="card", result="Owner card: the same tests failed again",
                              next="Review the previous fix and " + ", ".join(item["tests"]))
            else:
                record.update(action="fix task", result=prior,
                              next="Awaiting the previous fix on this branch")
            return
        blocked = repair_block(data, profile, settings, "codex", now)
        if blocked:
            record["result"] = blocked
            return
        claim_action(github, ledger, item, record, key, "fix task", lambda: queue_fix(github, item))
    elif kind == "codex-failed":
        blocked = repair_block(data, profile, settings, "codex", now)
        if blocked:
            record["result"] = blocked
            return
        issue = github.api(f"repos/{HOME_REPO}/issues/{item['issue']}")
        targets = re.findall(r"(?m)^Repository:\s*([^\r\n]+)", issue.get("body") or "")
        if len(targets) != 1 or targets[0].strip() not in {f"{OWNER}/{repo}" for repo in REPOS}:
            record["result"] = "Owner card: verify the failed issue's target repository"
            return
        target = targets[0].strip()
        repo = target.split("/", 1)[1]
        metadata, _ = github.access(repo)
        if not metadata or metadata["private"]:
            record["result"] = "Owner card: review the branch in its repository"
            return
        if not github.can_mutate(repo):
            record["result"] = "Waiting for a writer with repository access"
            return
        try:
            github.api(f"repos/{target}/git/ref/heads/codex-ci/{item['issue']}")
        except GitHubError as error:
            if str(error) == "404":
                record["result"] = "Waiting for the builder branch"
                return
            raise
        claim_action(github, ledger, item, record, "draft:" + scope, "draft PR",
                     lambda: recover_draft(github, item, target, metadata["default_branch"]))
    elif not record["result"]:
        record["result"] = "Owner card"


def apply_sweep(github: GitHub, ledger: Ledger, now: datetime, profile: str, settings: dict, collected: tuple[list[dict], dict, dict, list[dict]]) -> dict:
    """Inputs: Collected failures and usage, ledger and policy. Outputs: Updated ledger.
    Errors: Ledger and intake errors propagate.
    """
    failures, sources, totals, usage = collected
    data = ledger.data
    day = now.date().isoformat()
    daily = data["totals"].setdefault(day, {})
    for lane, amount in totals.items():
        daily[lane] = max(daily.get(lane, 0), amount)
    data["sources"] = sources
    data["profile"] = profile
    data["as_of"] = now.isoformat()
    data["totals"] = {key: amount for key, amount in data["totals"].items()
                      if key >= (now.date() - timedelta(days=30)).isoformat()}
    for record in data["failures"].values():
        age = now - timestamp(record["at"])
        if age > timedelta(days=2):
            record.pop("logs", None)
            del record["occurrences"][:-1]
        if age > timedelta(days=7):
            for field in ("workflow", "job", "repo", "url", "lane", "cost", "signature"):
                record.pop(field, None)
    no_rerun = {(item["repo"], item["run"]) for item in failures if item["class"] != "transient"}
    for item in sorted(usage, key=lambda row: row["at"]):
        handle_failure(github, ledger, item, now, profile, settings, no_rerun)
    for item in sorted(failures, key=lambda row: (row["class"] != "usage", row["at"])):
        handle_failure(github, ledger, item, now, profile, settings, no_rerun)
    ledger.update_comment()
    return data


def sweep(github: GitHub, now: datetime, profile: str, settings: dict) -> dict:
    """Inputs: GitHub client, time and active profile. Outputs: Ledger after a serialized sweep.
    Errors: API and ledger errors propagate.
    """
    profile_settings(profile, settings)
    base = f"repos/{HOME_REPO}"
    default = github.api(base)["default_branch"]
    sha = github.api(f"{base}/git/ref/heads/{quote(default, safe='/')}")["object"]["sha"]
    # Atomic ref creation serializes the phone and the hosted runner. No commit
    # is created. An interrupted writer leaves the lock in place for inspection.
    try:
        github.api(f"{base}/git/refs", method="POST", data={"ref": "refs/" + LOCK_REF, "sha": sha})
    except GitHubError as error:
        if str(error) == "422":
            github.api(f"{base}/git/ref/{LOCK_REF}")
            return Ledger(github).load().data
        raise
    try:
        ledger = Ledger(github).load(create=True)
        return apply_sweep(github, ledger, now, profile, settings, collect(github, now))
    finally:
        github.api(f"{base}/git/refs/{LOCK_REF}", method="DELETE")


def snapshot(data: dict, now: datetime, profile: str, settings: dict) -> dict:
    """Inputs: Ledger, time and profile. Outputs: Fix-it cards, totals and source statuses.
    Errors: Invalid configuration raises.
    """
    day = now.date().isoformat()
    lanes = settings["daily_caps"]
    caps = profile_settings(profile, settings).get("daily_caps", {})
    totals = data["totals"].get(day, {})
    cards = [dict(record) for record in data["failures"].values()
             if (at := timestamp(record.get("at"))) and now - at <= timedelta(hours=24)]
    for lane in lanes:
        blocked = repair_block(data, profile, settings, lane, now)
        if blocked == "Owner card: daily cap reached":
            cards.append({"repo": "apccs", "workflow": lane, "class": "daily-cap",
                          "at": now.isoformat(), "action": "card", "result": blocked,
                          "lane": lane, "cost": totals.get(lane, 0), "next": "Review the lane budget"})
    return {"failures": sorted(cards, key=lambda card: card["at"], reverse=True),
            "totals": {lane: {"used": totals.get(lane, 0), "cap": caps.get(lane, limit),
                              "unit": settings["units"][lane]} for lane, limit in lanes.items()
                       if lane_allowed(profile, lane, settings)},
            "sources": data["sources"], "as_of": data.get("as_of"), "day": day}


def main() -> None:
    """Inputs: Command-line options. Outputs: Scheduled or manual sweep.
    Errors: Failed sweep exits nonzero.
    """
    parser = argparse.ArgumentParser(description="Run the Mission Control Fix-it sweep")
    parser.add_argument("--scheduled", action="store_true")
    parser.add_argument("--profile", default=os.environ.get("APCCS_PROFILE", "owner"))
    args = parser.parse_args()
    try:
        sweep(GitHub(args.scheduled), datetime.now(timezone.utc), args.profile, registry())
    except (GitHubError, OSError, ValueError) as error:
        parser.exit(1, f"Fix-it sweep stopped: {error}\n")


if __name__ == "__main__":
    main()


# The two script entry points import this client before their original main
# guards. Load the complete, append-only module once before running either
# CLI. A normal import, including from a test or the merge gate, does nothing.
def _run_script_entrypoint() -> None:
    import __main__

    script = vars(__main__).get("__file__")
    if not script:
        return
    path = Path(script).resolve()
    if path == Path(__file__).with_name("apccs2_conductor.py").resolve():
        import apccs2_conductor
        raise SystemExit(apccs2_conductor.main())
    if path == Path(__file__).with_name("apccs2_fixit_loop.py").resolve():
        import apccs2_fixit_loop
        raise SystemExit(apccs2_fixit_loop.main())


if __name__ == "apccs2_fixit":
    _run_script_entrypoint()


class GitHub(GitHub):
    """Keep CLI diagnostics while preserving the REST status contract for callers."""

    def gh(self, *args: str, token: str | None = None, body: str | None = None) -> str:
        """Inputs: CLI arguments and body. Outputs: Command text. Errors: Bounded GitHubError."""
        env = dict(self.base_env)
        if token:
            env["GH_TOKEN"] = token
        try:
            result = subprocess.run(["gh", *args], input=body or "", capture_output=True,
                                    text=True, errors="replace", timeout=60, env=env, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GitHubError("GitHub CLI unavailable or timed out") from error
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or "GitHub command rejected"
            raise GitHubError(detail[:300])
        return result.stdout

    def api(self, path: str, **kwargs: object) -> dict | list | None:
        """Inputs: API path and options. Outputs: Decoded JSON. Errors: REST status or GraphQL detail."""
        try:
            return super().api(path, **kwargs)
        except GitHubError as error:
            status = re.search(r"\bHTTP (\d{3})\b", str(error))
            if status and path != "graphql":
                raise GitHubError(status[1]) from error
            raise
