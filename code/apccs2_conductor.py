"""Advance the APCCS milestone queue by one decision.

Inputs: Milestone plan, GitHub state, worker configuration and time.
Outputs: A ledger update and at most one build dispatch.
Errors: Invalid plan or unavailable GitHub operations produce a failed tick.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
from collections.abc import Callable
from typing import TypeVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apccs2_fixit import GitHub, GitHubError, HOME_REPO, OWNER, new_ledger, registry, profile_settings
from apccs2_mission_bots import route_task, workers_for_profile

_OBSERVATION = TypeVar("_OBSERVATION")

HOME = f"repos/{HOME_REPO}"
WORKFLOWS = f"{OWNER}/workflows"
OPENCODE = f"{OWNER}/Opencode-"
TITLE = "Conductor ledger (auto)"
TELEMETRY_MARKER = "<!-- phone-runner:omniroute-telemetry -->"
TELEMETRY = "OmniRoute telemetry (auto)"
MARKER = "<!-- apccs-conductor-v1 -->\n"
STOP = "STOP — Conductor paused"
BUSY = {"queued", "in_progress", "waiting", "pending", "requested"}
ACTIVE = {"codex-taken", "codex-pr-opened", "oc-taken", "taken", "in-progress", "pr-opened"}
HELD = {"hold", "held", "blocked", "codex-failed"}
RELEASE = re.compile(r"^USAGE:\s*Codex OUT\s*·\s*resets\s+(.+)$", re.I | re.M)
ISO = r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)"
CAPACITY = re.compile(r"\b(429|413)\b|timed.out|time.?out", re.I)
PLAN = Path(__file__).resolve().parents[1] / "plan" / "MILESTONES.md"


def parse_milestones(markdown: str) -> list[dict]:
    """Inputs: Markdown with ordered milestone rows.
    Outputs: Latest row per milestone in its original order.
    Errors: Invalid rows raise ValueError."""
    milestones = {}
    for line in markdown.splitlines():
        if not line.strip().startswith("|"):
            continue
        fields = [field.strip() for field in line.strip().strip("|").split("|")]
        if fields[0].casefold() == "milestone id" or all(re.fullmatch(r":?-+:?", field) for field in fields):
            continue
        if len(fields) != 5:
            raise ValueError("Expected five milestone columns")
        key, goal, tasks, stop, status = fields
        if (not re.fullmatch(r"[a-zA-Z0-9_-]+", key) or not goal
                or stop not in {"yes", "no"} or status not in {"planned", "active", "done"}):
            raise ValueError("Invalid milestone row")
        if tasks == "planned":
            numbers = []
        else:
            if not re.fullmatch(r"#?[1-9]\d*(?:\s*,\s*#?[1-9]\d*)*", tasks):
                raise ValueError("Invalid milestone task list")
            numbers = [int(item.strip().lstrip("#")) for item in tasks.split(",")]
            if len(numbers) != len(set(numbers)):
                raise ValueError("Repeated milestone task")
        milestones[key] = {"id": key, "goal": goal, "tasks": numbers,
                           "stop_after": stop == "yes", "status": status}
    if not milestones:
        raise ValueError("No milestone rows")
    return list(milestones.values())


def instant(value: object) -> datetime | None:
    """Inputs: A possible ISO timestamp.
    Outputs: An aware timestamp if the input contains one.
    Errors: Unknown or invalid timestamps return None."""
    if not isinstance(value, str):
        return None
    match = re.search(ISO, value)
    if match is None:
        return None
    try:
        return datetime.fromisoformat(match[0].replace("Z", "+00:00"))
    except ValueError:
        return None


def lane(state: str, reset: datetime | None=None, **details: object) -> dict:
    """Inputs: A lane state, optional reset and details.
    Outputs: A serializable lane observation.
    Errors: None."""
    return dict(state=state, reset=reset.isoformat() if reset else None, **details)


def codex_state(comments: list[dict], runs: list[dict], now: datetime, held: bool=False) -> dict:
    """Inputs: Usage comments, runs, time and hold state.
    Outputs: Latest effective Codex lane state.
    Errors: Invalid timestamps are ignored."""
    success = max((instant(run.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc)
                   for run in runs if run.get("conclusion") == "success"),
                  default=datetime.min.replace(tzinfo=timezone.utc))
    for comment in sorted(comments, key=lambda item: item.get("created_at") or "", reverse=True):
        match = RELEASE.search(comment.get("body") or "")
        if match and (instant(comment.get("created_at")) or success) >= success:
            reset = instant(match[1])
            if not reset:
                return lane("unknown")
            if reset > now:
                return lane("out", reset)
            break
    if any(run.get("status") in BUSY for run in runs):
        return lane("busy")
    return lane("blocked" if held else "ready")


def parse_telemetry(markdown: str, now: datetime) -> dict:
    """Inputs: The phone runner's fenced JSON quota snapshot and the time.
    Outputs: Provider observations with reset times.
    Errors: Invalid snapshots return an empty observation."""
    match = re.search(r"```json\s*(.*?)\s*```", markdown, re.S)
    if not match:
        return {}
    try:
        rows = json.loads(match[1])
    except ValueError:
        return {}
    if not isinstance(rows, list):
        return {}
    providers = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        provider = row.get("provider_id")
        status = row.get("state")
        if not isinstance(provider, str) or not re.fullmatch(r"[a-z0-9-]{1,80}", provider):
            continue
        reset = instant(row.get("reset_at"))
        if status in ("healthy", "approaching", "approaching_limit"):
            state = "ready"
        elif status == "exhausted" and reset and reset > now:
            state = "out"
        else:
            state = "unknown"
        providers[provider] = lane(state, reset, telemetry=status if isinstance(status, str) else "unknown")
    return providers


def opencode_state(runs: list[dict], providers: dict, now: datetime, failure_log: str="") -> dict:
    """Inputs: OpenCode runs, quota observations, time and failure evidence.
    Outputs: The effective OpenCode lane state.
    Errors: Missing observations leave the state unknown."""
    if any(run.get("status") in BUSY for run in runs):
        return lane("busy", providers=providers)
    # These are the providers enabled for the OpenCode author job.
    states = [providers.get("nvidia", lane("unknown")),
              providers.get("opencode-zen", providers.get("opencode", lane("unknown")))]
    if states and all(item["state"] == "out" for item in states):
        reset = min(instant(item["reset"]) for item in states)
        return lane("out", reset, providers=providers)
    latest = next((run for run in runs if run.get("status") == "completed"), {})
    if latest.get("conclusion") in {"failure", "timed_out", "startup_failure"}:
        evidence = " ".join((latest.get("name") or "", latest["conclusion"], failure_log))
        if CAPACITY.search(evidence):
            reset = instant(next((line for line in evidence.splitlines()
                                  if CAPACITY.search(line) and re.search(r"reset|retry", line, re.I)), ""))
            if reset and reset > now:
                return lane("out", reset, providers=providers)
            at = instant(latest.get("updated_at"))
            if not at or now - at < timedelta(minutes=15):
                return lane("blocked", providers=providers)
    return lane("ready" if any(item["state"] == "ready" for item in states)
                or latest.get("conclusion") == "success" else "unknown", providers=providers)


def phone_state(switch: bool | None, runner: bool | None, busy: bool=False) -> dict:
    """Inputs: The Termux switch, runner status and pending work.
    Outputs: The effective phone lane state.
    Errors: Missing observations leave the state unknown."""
    if switch is False or runner is False:
        return lane("blocked")
    if switch is True and runner is True:
        return lane("busy" if busy else "ready")
    return lane("unknown")


def trusted(item: dict) -> bool:
    """Inputs: A GitHub issue, pull request or comment.
    Outputs: Whether the author can supply build-control evidence.
    Errors: Absent author information returns false."""
    return (item.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}
            or item.get("user", {}).get("login") == "github-actions[bot]")


def tags(issue: dict) -> set[str]:
    """Inputs: A GitHub issue.
    Outputs: Case-insensitive label names.
    Errors: Invalid GitHub label records raise KeyError."""
    return {label["name"].casefold() for label in issue.get("labels", [])}


def issue_rows(github: GitHub, repo: str, query: str, **kwargs: object) -> list[dict]:
    """Inputs: GitHub access, repository and issue query.
    Outputs: Matching issues with pull requests omitted.
    Errors: GitHub failures propagate."""
    return [row for row in github.pages(f"repos/{repo}/issues?{query}", **kwargs)
            if "pull_request" not in row]


def checkpoint_title(milestone: dict) -> str:
    """Inputs: A milestone row.
    Outputs: The title of its Owner stop issue.
    Errors: A missing ID raises KeyError."""
    return f"STOP — Conductor milestone {milestone['id']}"


def is_stop(issue: dict) -> bool:
    """Inputs: A GitHub issue.
    Outputs: Whether its title starts with STOP.
    Errors: A missing title returns false."""
    return bool(re.match(r"^STOP\b", issue.get("title", ""), re.I))


class ConductorLedger:
    def __init__(self, github):
        self.github = github
        self.issue = None
        self.comment = None
        self.data = {"ticks": 0, "dispatches": {}}

    def load(self, create: bool=False) -> ConductorLedger:
        """Inputs: Whether to initialize a missing ledger issue.
        Outputs: The current ledger and comment ID.
        Errors: Invalid or ambiguous ledgers raise."""
        matches = [row for row in issue_rows(self.github, HOME_REPO, "state=all") if row["title"] == TITLE]
        if len(matches) > 1 or (matches and not trusted(matches[0])):
            raise GitHubError("Conductor ledger issue is ambiguous or untrusted")
        if not matches and not create:
            return self
        issue = matches[0] if matches else self.github.api(
            f"{HOME}/issues", method="POST",
            data={"title": TITLE, "body": "The conductor updates one comment with its current decision."})
        self.issue = issue["number"]
        comments = [row for row in self.github.pages(f"{HOME}/issues/{self.issue}/comments")
                    if trusted(row) and MARKER in (row.get("body") or "")]
        if len(comments) > 1:
            raise GitHubError("Multiple conductor ledger comments")
        if comments:
            self.comment = comments[0]["id"]
            payload = comments[0]["body"].partition(MARKER)[2].removeprefix("```json\n").removesuffix("\n```")
            self.data = json.loads(payload)
        return self

    def publish(self) -> None:
        """Inputs: The current ledger state.
        Outputs: A created or edited ledger comment.
        Errors: GitHub errors propagate."""
        payload = json.dumps(self.data, ensure_ascii=True, separators=(",", ":")).replace("`", "\\u0060")
        summary = self.data.get("message", "Conductor dispatch checkpoint")
        body = f"{summary}\n\n{MARKER}```json\n{payload}\n```"
        if self.comment is None:
            reply = self.github.api(f"{HOME}/issues/{self.issue}/comments", method="POST", data={"body": body})
            self.comment = reply["id"]
        else:
            self.github.api(f"{HOME}/issues/comments/{self.comment}", method="PATCH", data={"body": body})


def optional(read: Callable[[], _OBSERVATION], fallback: _OBSERVATION) -> _OBSERVATION:
    """Inputs: An independent source query and fallback value.
    Outputs: Source data or the fallback.
    Errors: GitHub and I/O errors use the fallback."""
    try:
        return read()
    except (GitHubError, OSError):
        return fallback


def phone_model() -> str | None:
    """Inputs: The configured local OpenCode model.
    Outputs: A validated provider/model selector.
    Errors: Missing or invalid selectors return None."""
    model = os.environ.get("CONDUCTOR_PHONE_MODEL", "")
    return model if re.fullmatch(r"[A-Za-z0-9_.:-]+/[A-Za-z0-9_.:-]+", model) else None


def phone_job(number: int) -> str:
    """Inputs: An issue number and the configured model.
    Outputs: A phone-runner shell job with fixed commands.
    Errors: Invalid inputs raise ValueError."""
    if type(number) is not int or number < 1 or not phone_model():
        raise ValueError("A build issue and configured local phone model are required")
    ref = f"https://github.com/{HOME_REPO}/issues/{number}"
    prompt = (f"Read and implement the approved build task {ref} in this checkout. "
              f"Work on branch conductor/{number}. Run the tests and open a draft pull request "
              f"with Closes {ref} in the body. Leave merging to the Owner.")
    return (
        f"JOB: shell\nWHY: Build approved APCCS issue #{number}\n"
        "TIMEOUT: 3600\n"
        "```sh\nset -eu\n"
        'work=$(mktemp -d)\n'
        "trap 'rm -rf -- \"$work\"' EXIT\n"
        f'gh repo clone {HOME_REPO} "$work/repo" -- --branch main\n'
        'cd "$work/repo"\n'
        f"git switch -c conductor/{number}\n"
        f"opencode run --model {shlex.quote(phone_model())} {shlex.quote(prompt)}\n"
        "```"
    )


class ConductorGitHub(GitHub):
    def __init__(self, scheduled=False):
        super().__init__(scheduled)
        self.cross_token = self.base_env.pop("CONDUCTOR_TOKEN", None)
        self.read_token = self.base_env.pop("APCCS_GITHUB_READ_TOKEN", None) or self.private_token
        self.codex_repo = HOME_REPO

    def cross(self, repo: str) -> dict:
        """Inputs: The target repository.
        Outputs: GitHub read options for the target.
        Errors: None."""
        return {"token": self.cross_token or self.read_token} if repo != HOME_REPO else {}

    def destination(self, repo: str) -> str | None:
        """Inputs: The target repository.
        Outputs: A missing authorization message, if applicable.
        Errors: None."""
        if self.scheduled and repo != HOME_REPO and not self.cross_token:
            return f"needs CONDUCTOR_TOKEN for {repo}"
        return None

    def stop_file(self) -> bool:
        """Inputs: The main branch of APCCS.
        Outputs: Whether the STOP file exists.
        Errors: GitHub errors other than 404 propagate."""
        try:
            self.api(f"{HOME}/contents/STOP?ref=main")
        except GitHubError as error:
            if str(error) != "404":
                raise
            return False
        return True

    def stops(self) -> list[dict]:
        """Inputs: Open APCCS issues.
        Outputs: Open STOP issues.
        Errors: GitHub errors propagate."""
        return [issue for issue in issue_rows(self, HOME_REPO, "state=open") if is_stop(issue)]

    def pause(self, title: str=STOP, body: str="Paused from Mission Control.") -> dict:
        """Inputs: A STOP issue title and message.
        Outputs: The newly opened issue.
        Errors: GitHub errors propagate."""
        return self.api(f"{HOME}/issues", method="POST", data={"title": title, "body": body})

    def resume(self) -> None:
        """Inputs: Open STOP issues.
        Outputs: STOP issues closed.
        Errors: GitHub errors propagate."""
        for issue in self.stops():
            self.api(f"{HOME}/issues/{issue['number']}", method="PATCH", data={"state": "closed"})

    def issue(self, number: int) -> dict:
        """Inputs: An APCCS issue number.
        Outputs: The corresponding issue.
        Errors: GitHub errors propagate."""
        return self.api(f"{HOME}/issues/{number}")

    def comments(self, repo: str, number: int) -> list[dict]:
        """Inputs: A repository and issue number.
        Outputs: The issue's comments.
        Errors: GitHub errors propagate."""
        return list(self.pages(f"repos/{repo}/issues/{number}/comments", **self.cross(repo)))

    def pull_state(self, issue: dict) -> str | None:
        """Inputs: A task issue and its linked pull requests.
        Outputs: The verified merged or open state if present.
        Errors: GitHub errors propagate."""
        active = False
        number = issue["number"]
        for event in self.pages(f"{HOME}/issues/{number}/timeline"):
            pull = (event.get("source") or {}).get("issue") or {}
            details = pull.get("pull_request") or {}
            url = details.get("url", "")
            match = re.fullmatch(rf"https://api\.github\.com/repos/{re.escape(OWNER)}/([\w.-]+)/pulls/(\d+)", url)
            if not match:
                continue
            repo = f"{OWNER}/{match[1]}"
            if repo not in {HOME_REPO, f"{OWNER}/uclrcde", OPENCODE, WORKFLOWS}:
                continue
            result = self.api(url.removeprefix("https://api.github.com/"), **self.cross(repo))
            head = (result.get("head") or {}).get("ref", "")
            reference = rf"https://github\.com/{re.escape(HOME_REPO)}/issues/{number}(?!\d)"
            closing = rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|implements)\s+(?:{reference}|{re.escape(HOME_REPO)}#{number}(?!\d))"
            if head in {f"codex-ci/{number}", f"conductor/{number}"} or re.search(
                    closing, result.get("body") or "", re.I):
                if result.get("merged"):
                    return "merged"
                active |= result.get("state") == "open"
        return "open" if active else None

    def runs(self, repo: str, workflow: str | None=None) -> list[dict]:
        """Inputs: A repository and optional workflow filename.
        Outputs: Recent Actions runs.
        Errors: GitHub errors propagate."""
        path = f"repos/{repo}/actions"
        if workflow:
            path += f"/workflows/{workflow}"
        return self.api(f"{path}/runs?per_page=10", **self.cross(repo))["workflow_runs"]

    def read_codex(self, now: datetime) -> dict:
        """Inputs: Time, Codex runs and queued or failed issues.
        Outputs: The Codex lane observation.
        Errors: GitHub errors propagate."""
        try:
            runs = self.runs(HOME_REPO, "codex-ci.yml")
        except GitHubError as error:
            if str(error) != "404":
                raise
            self.codex_repo = WORKFLOWS
            runs = optional(lambda: self.runs(WORKFLOWS, "codex-ci.yml"), None)
        queued = issue_rows(self, HOME_REPO, "state=open&labels=codex-ci&sort=created&direction=asc")
        held = issue_rows(self, HOME_REPO, "state=open&labels=codex-failed")
        comments = [row for issue in {item["number"]: item for item in queued + held}.values()
                    if issue.get("comments") for row in self.comments(HOME_REPO, issue["number"]) if trusted(row)]
        observed = codex_state(comments, runs or [], now, bool(held))
        if runs is None and observed["state"] == "ready":
            return lane("unknown")
        return observed

    def telemetry(self, now: datetime) -> tuple[dict, bool]:
        """Inputs: Time and the phone runner's current telemetry comment.
        Outputs: Provider observations and freshness evidence.
        Errors: GitHub errors propagate."""
        rows = issue_rows(self, OPENCODE, "state=open", **self.cross(OPENCODE))
        for issue in rows:
            if issue["title"] == TELEMETRY and trusted(issue):
                comments = [row for row in self.comments(OPENCODE, issue["number"])
                            if trusted(row) and (row.get("body") or "").startswith(TELEMETRY_MARKER)]
                if comments:
                    newest = max(comments, key=lambda row: row.get("updated_at") or row.get("created_at") or "")
                    at = instant(newest.get("updated_at") or newest.get("created_at"))
                    if at and timedelta(0) <= now - at <= timedelta(minutes=35):
                        return parse_telemetry(newest.get("body") or "", now), True
        return {}, False

    def read_opencode(self, now: datetime, providers: dict) -> dict:
        """Inputs: Time and provider observations.
        Outputs: The OpenCode lane observation.
        Errors: Inaccessible logs leave capacity unconfirmed."""
        runs = optional(lambda: self.runs(OPENCODE), [])
        runs = [run for run in runs if "opencode" in " ".join(
            [run.get("name") or "", run.get("path") or ""]).casefold()]
        evidence = ""
        latest = next((run for run in runs if run.get("status") == "completed"), {})
        if latest.get("conclusion") in {"failure", "timed_out", "startup_failure"}:
            evidence = optional(lambda: self.gh("run", "view", str(latest["id"]), "--repo",
                                              OPENCODE, "--log-failed", **self.cross(OPENCODE)), "")[-65536:]
        return opencode_state(runs, providers, now, evidence)

    def read_phone(self, runner_reported: bool) -> dict:
        """Inputs: Runner heartbeat evidence and environment settings.
        Outputs: The phone lane observation.
        Errors: GitHub errors propagate."""
        def flag(key: str) -> bool | None:
            """Inputs: A setting name.
            Outputs: The reported on or off value if set.
            Errors: Unknown values return None."""
            return {"on": True, "off": False}.get(os.environ.get(key, "").casefold())

        switch = flag("CONDUCTOR_TERMUX_SWITCH")
        runner = flag("CONDUCTOR_PHONE_RUNNER")
        if runner is None and runner_reported:
            runner = True
        state = phone_state(switch, runner)
        if state["state"] != "ready":
            return state
        jobs = issue_rows(self, WORKFLOWS, "state=open&labels=phone-job", **self.cross(WORKFLOWS))
        return phone_state(True, True, busy=bool(jobs))

    def lanes(self, now: datetime) -> dict:
        """Inputs: Current time and available lane sources.
        Outputs: One independent observation per lane.
        Errors: Unavailable sources are recorded as unknown."""
        providers, runner_reported = optional(lambda: self.telemetry(now), ({}, False))
        codex = optional(lambda: self.read_codex(now), lane("unknown"))
        phone = optional(lambda: self.read_phone(runner_reported), lane("unknown"))
        if codex["state"] in ("unknown", "ready") and providers.get("codex", {}).get("state") == "out":
            codex = providers["codex"]
        if phone["state"] == "ready" and providers.get("phone-local", {}).get("state") == "out":
            phone = providers["phone-local"]
        return {"codex": codex,
                "opencode": optional(lambda: self.read_opencode(now, providers), lane("unknown", providers=providers)),
                "phone": phone,
                "muse": lane("ready", manual=True)}

    def preflight(self, worker: str, issue: dict) -> str | None:
        """Inputs: A proposed worker and approved task.
        Outputs: An explanation if dispatch cannot proceed.
        Errors: GitHub errors propagate."""
        repo = {"codex": self.codex_repo, "opencode": OPENCODE, "qwen-phone": WORKFLOWS}[worker]
        need = self.destination(repo)
        if need:
            return need
        if worker == "qwen-phone" and not phone_model():
            return "needs CONDUCTOR_PHONE_MODEL for the phone"
        if worker != "codex":
            if "codex-ci" in tags(issue) and optional(
                    lambda: self.read_codex(datetime.now(timezone.utc)), lane("unknown"))["state"] == "busy":
                return "Codex may already be taking this issue"
            return None
        queue = issue_rows(self, HOME_REPO, "state=open&labels=codex-ci&sort=created&direction=asc")
        eligible = [item for item in queue if "codex-taken" not in tags(item)]
        oldest = min(eligible + [issue], key=lambda item: (item["created_at"], item["number"]))
        if oldest["number"] != issue["number"]:
            return "Codex queue has an earlier issue"
        targets = re.findall(r"^Repository:\s*([^\r\n]+)", (issue.get("body") or "").split("\n---\n")[0], re.M)
        if len(targets) != 1 or targets[0].strip() not in {HOME_REPO, f"{OWNER}/uclrcde", OPENCODE}:
            return "Codex requires one approved Repository line"
        return None

    def dispatch(self, worker: str, issue: dict, claim: dict, publish: Callable[[], None]) -> None:
        """Inputs: Worker, task, dispatch reservation and ledger publisher.
        Outputs: A workflow run or job issue submission.
        Errors: GitHub errors propagate for reconciliation."""
        number = issue["number"]
        if worker == "codex":
            self.api(f"{HOME}/issues/{number}/labels", method="POST", data={"labels": ["codex-ci"]})
            self.gh("workflow", "run", "codex-ci.yml", "--repo", self.codex_repo, "-f", "dry_run=false",
                    token=self.cross_token if self.codex_repo != HOME_REPO else None)
            return
        if "codex-ci" in tags(issue):
            # The separate scheduled Codex workflow also polls this label.
            # Keep the milestone task eligible even if the next mutation fails.
            if "build-task" not in tags(issue):
                self.api(f"{HOME}/issues/{number}/labels", method="POST", data={"labels": ["build-task"]})
            self.api(f"{HOME}/issues/{number}/labels/codex-ci", method="DELETE")
        repo, label = (OPENCODE, "oc-queue") if worker == "opencode" else (WORKFLOWS, "phone-job")
        ref = f"https://github.com/{HOME_REPO}/issues/{number}"
        marker = f"<!-- apccs-conductor-task:{number} -->"
        instruction = f"Build {ref}. Open a draft pull request that closes {ref}."
        body = (f"{marker}\n\n{instruction}\n\n{issue.get('body') or ''}"
                if worker == "opencode" else phone_job(number))
        job = self.api(f"repos/{repo}/issues", method="POST", token=self.cross_token,
                       data={"title": f"APCCS #{number}: {issue['title']}"[:240], "body": body, "labels": [label]})
        claim["job"] = job["number"]
        publish()
        if worker == "opencode":
            self.api(f"repos/{repo}/issues/{job['number']}/comments", method="POST",
                     token=self.cross_token, data={"body": f"/oc {instruction}"})

    def failed_attempt(self, number: int, claim: dict, issue: dict) -> bool:
        """Inputs: A task issue and its previous dispatch reservation.
        Outputs: Whether the worker confirmed terminal failure.
        Errors: Unavailable evidence raises a GitHub error."""
        worker = claim["worker"]
        if worker == "codex":
            if tags(issue) & ACTIVE:
                return False
            comments = self.comments(HOME_REPO, number)
            started = instant(claim["at"])
            return any(trusted(row) and instant(row.get("created_at"))
                       and instant(row["created_at"]) >= started
                       and (RELEASE.search(row.get("body") or "")
                            or re.match(r"^Codex CI .*released for retry", row.get("body") or ""))
                       for row in comments)
        job = claim.get("job")
        if not job:
            return False
        repo = OPENCODE if worker == "opencode" else WORKFLOWS
        result = self.api(f"repos/{repo}/issues/{job}", **self.cross(repo))
        if worker == "opencode" and result.get("state") == "open":
            runs = self.runs(OPENCODE, "opencode.yml")
            related = [run for run in runs if run.get("display_title") == result.get("title")
                       and instant(run.get("created_at")) and instant(run["created_at"]) >= instant(claim["at"])]
            return bool(related and related[0].get("status") == "completed"
                        and related[0].get("conclusion") in {"failure", "timed_out", "cancelled"})
        if result.get("state") != "closed":
            return False
        if result.get("state_reason") == "not_planned":
            return True
        return worker == "qwen-phone" and any(
            trusted(row) and re.match(r"^(?:refused:|Job failed:|Shell job (?:could not start|timed out|finished: exit [1-9]))",
                                      row.get("body") or "", re.I)
            for row in self.comments(repo, job))


def choose_route(github: ConductorGitHub, issue: dict, lanes: dict, now: datetime, profile: str, settings: dict, excluded: set[str] | tuple=()) -> tuple[str | None, str | None, str | None]:
    """Inputs: A task, lane observations, profile and recent failures.
    Outputs: A lane or waiting reason with optional wake time.
    Errors: Invalid profiles or unavailable preflight evidence raise."""
    ids = {"qwen-phone": "phone", "codex": "codex", "opencode": "opencode"}
    workers = workers_for_profile(
        [dict(worker, status=lanes[ids[worker["id"]]]["state"])
         for worker in settings["workers"] if worker["id"] in ids], profile, settings, new_ledger(), now)
    suitable = [worker for worker in workers if worker["auto_route"] and "code" in worker["kinds"] and worker["id"] not in excluded]
    reasons = []
    while (selected := route_task(suitable, "code", now)["worker"]):
        reason = github.preflight(selected, issue)
        if reason is None:
            return selected, None, None
        reasons.append(reason)
        suitable = [worker for worker in suitable if worker["id"] != selected]
    if suitable and not reasons and all(worker["status"] == "out" and
                                        instant(lanes[ids[worker["id"]]]["reset"]) for worker in suitable):
        wake, name = min((instant(lanes[ids[worker["id"]]]["reset"]), ids[worker["id"]])
                         for worker in suitable)
        return None, f"waiting for {name} until {wake.isoformat()}", wake.isoformat()
    return None, "; ".join(dict.fromkeys(reasons)) or "waiting for an available build lane", None


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict], now: datetime, profile: str="owner", settings: dict | None=None) -> dict:
    """Inputs: GitHub state, ledger, ordered milestones, time and profile.
    Outputs: The next decision with a durable dispatch reservation.
    Errors: Invalid inputs and failed ledger writes propagate."""
    settings = registry() if settings is None else settings
    profile_settings(profile, settings)
    data = ledger.data
    data.update(ticks=data["ticks"] + 1, at=now.isoformat(), profile=profile, wake=None)
    stops = github.stops()
    stop_file = github.stop_file()
    data["lanes"] = github.lanes(now)
    data["paused"] = bool(stops or stop_file)
    data["stop_file"] = stop_file

    def finish(message: str) -> dict:
        """Inputs: The latest decision text.
        Outputs: Published ledger state.
        Errors: GitHub write errors propagate."""
        data["message"] = message
        ledger.publish()
        return data

    if data["paused"]:
        return finish("Paused by STOP file on main" if stop_file else "Paused by STOP issue")

    data.update(milestone=None, next_task=None)
    for milestone in milestones:
        data["milestone"] = {key: milestone[key] for key in ("id", "goal", "status")}
        if not milestone["tasks"]:
            return finish("waiting for planned milestone tasks")
        pending = None
        for number in milestone["tasks"]:
            issue = github.issue(number)
            try:
                pull_state = github.pull_state(issue)
            except GitHubError:
                data["next_task"] = {"number": number, "title": issue["title"]}
                return finish(f"waiting for pull request status for #{number}")
            if pull_state != "merged":
                pending = issue
                break
        if pending is None:
            if milestone["stop_after"]:
                title = checkpoint_title(milestone)
                acknowledged = any(row["title"] == title and trusted(row) for row in
                                   issue_rows(github, HOME_REPO, "state=closed"))
                if not acknowledged:
                    github.pause(title, f"Owner review: {milestone['goal']} is complete. Resume to continue.")
                    data["paused"] = True
                    return finish(f"Owner review: {milestone['goal']} is complete. Resume to continue.")
            continue

        data["next_task"] = {"number": pending["number"], "title": pending["title"]}
        key = str(pending["number"])
        if pull_state == "open":
            return finish(f"waiting for the pull request for #{key} to merge")
        attempts = data["dispatches"].get(key, [])
        if pending.get("state") != "open" or (not attempts and not tags(pending) & {"build-task", "codex-ci"}):
            return finish("waiting for an open build-task or codex-ci issue")
        if not trusted(pending):
            return finish("waiting for an Owner-approved build issue")
        if tags(pending) & (ACTIVE | (HELD - {"codex-failed"})) or pending.get("assignees"):
            return finish("waiting for the existing claim or hold to clear")
        if attempts and attempts[-1]["status"] != "failed":
            claim = attempts[-1]
            if not optional(lambda: github.failed_attempt(pending["number"], claim, pending), False):
                return finish(f"waiting for #{key} on {claim['worker']}")
            claim["status"] = "failed"
        recent_failures = {attempt["worker"] for attempt in attempts
                           if attempt["status"] == "failed" and now - instant(attempt["at"]) < timedelta(minutes=30)
                           and data["lanes"].get("phone" if attempt["worker"] == "qwen-phone"
                                                 else attempt["worker"], {}).get("state") != "out"}
        worker, reason, wake = choose_route(github, pending, data["lanes"], now, profile, settings, recent_failures)
        if not worker:
            data["wake"] = wake
            return finish(reason)
        # Recheck immediately before reserving or mutating an issue.
        if github.stops() or github.stop_file():
            data["paused"] = True
            return finish("Paused by STOP")
        claim = {"worker": worker, "at": now.isoformat(), "status": "reserved"}
        data["dispatches"][key] = (attempts + [claim])[-6:]
        data["message"] = f"Dispatch reserved for #{key} on {worker}"
        ledger.publish()
        try:
            github.dispatch(worker, pending, claim, ledger.publish)
        except GitHubError as error:
            # A transport failure may have landed remotely. Do not repeat it blindly.
            if str(error) in {"401", "403", "404", "422", "429"} and not claim.get("job"):
                claim["status"] = "failed"
                return finish(f"Dispatch rejected for #{key} on {worker} (HTTP {error})")
            return finish(f"waiting to confirm dispatch for #{key} on {worker}")
        claim["status"] = "accepted"
        return finish(f"Dispatched #{key} on {worker}")

    data["milestone"] = None
    return finish("finished")


def main() -> int:
    """Inputs: CLI arguments and configured environment.
    Outputs: Process status and the latest tick result.
    Errors: Unavailable data or invalid configuration returns one."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scheduled", action="store_true")
    args = parser.parse_args()
    profile = os.environ.get("APCCS_PROFILE", "owner")
    try:
        milestones = parse_milestones(PLAN.read_text(encoding="utf-8"))
        github = ConductorGitHub(args.scheduled)
        ledger = ConductorLedger(github).load(create=True)
        data = tick(github, ledger, milestones, datetime.now(timezone.utc), profile)
    except (GitHubError, OSError, ValueError) as error:
        print(f"Conductor tick unavailable ({type(error).__name__}).")
        return 1
    print(data["message"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


REVERT_MARKER = "<!-- apccs-conductor-revert -->"
REVERT_CARD = "<!-- apccs-conductor-revert-card -->"
TEST_WORKFLOW = "actions/workflows/apccs-tests.yml"
REVERT_MUTATION = """
mutation($input: RevertPullRequestInput!) {
  revertPullRequest(input: $input) { revertPullRequest { number } }
}
"""
ENABLE_REVERT_MERGE = """
mutation($input: EnablePullRequestAutoMergeInput!) {
  enablePullRequestAutoMerge(input: $input) { pullRequest { number } }
}
"""


def regression_run(pull: dict, run: dict, completed_at: object, repo: str) -> bool:
    """Inputs: A merged PR, a main test receipt and the test job completion time.
    Outputs: Whether the job failed on that builder merge within 30 minutes.
    Errors: Missing required GitHub metadata raises KeyError.
    """
    from apccs2_automerge_rules import same_repo_builder

    merged, failed = instant(pull.get("merged_at")), instant(completed_at)
    return (
        merged is not None and failed is not None
        and merged.tzinfo is not None and failed.tzinfo is not None
        and timedelta(0) <= failed - merged <= timedelta(minutes=30)
        and pull["base"]["ref"] == "main" and same_repo_builder(pull, repo)
        and run["head_sha"] == pull["merge_commit_sha"] and run["head_branch"] == "main"
        and run["event"] in {"push", "workflow_dispatch"}
        and run["status"] == "completed" and run["conclusion"] == "failure"
    )


def owner_revert_card(github: object, number: int, message: str) -> None:
    """Inputs: GitHub client, original PR number and recovery message.
    Outputs: A new or updated Owner card on the original PR.
    Errors: Unavailable comments or rejected requests raise GitHubError.
    """
    from apccs2_automerge_rules import BOT

    body = f"{REVERT_CARD}\n### Owner card — main tests failed\n\n{message}"
    for comment in github.pages(f"issues/{number}/comments?per_page=100"):
        if comment["user"]["login"] == BOT and comment["body"].startswith(REVERT_CARD):
            if comment["body"] != body:
                github.request("PATCH", f"issues/comments/{comment['id']}", {"body": body})
            return
    github.request("POST", f"issues/{number}/comments", {"body": body})


def request_revert(github: object, graphql: Callable[..., dict], pull: dict, run: dict, repo: str, allow_arm: bool) -> None:
    """Inputs: GitHub clients, original PR, failure receipt and merge controls.
    Outputs: A bot-owned revert, test dispatch and Owner card.
    Errors: Unavailable GitHub operations are recorded and raised.
    """
    from apccs2_automerge_rules import BOT, GitHubError, HOLD_LABELS

    number = pull["number"]
    marker = f"{REVERT_MARKER}\nOriginal PR #{number}, commit {pull['merge_commit_sha']}."
    title = f"APCCS safety revert of PR #{number}"
    report = f"APCCS tests run #{run['id']} failed on main after PR #{number}."
    recent_pulls = github.request("GET", "pulls?state=all&base=main&sort=created&direction=desc&per_page=100")
    revert_number = next((item["number"] for item in recent_pulls
                          if item["user"]["login"] == BOT and (item.get("body") or "").startswith(marker)), None)
    try:
        if revert_number is None:
            result = graphql("graphql", method="POST", data={
                "query": REVERT_MUTATION, "variables": {"input": {
                    "pullRequestId": pull["node_id"], "title": title,
                    "body": f"{marker}\n\n{report}", "draft": False,
                }},
            })
            revert_number = result["data"]["revertPullRequest"]["revertPullRequest"]["number"]
        revert = github.request("GET", f"pulls/{revert_number}")
        report += f" Revert PR #{revert_number}."
        if revert["state"] != "open":
            owner_revert_card(github, number, report + " The revert PR is closed.")
            return
        if (revert["user"]["login"] != BOT or revert["base"]["ref"] != "main"
                or (revert["head"].get("repo") or {}).get("full_name") != repo
                or not (revert.get("body") or "").startswith(marker)):
            raise GitHubError("unexpected identity for the revert PR")
        if revert.get("auto_merge"):
            owner_revert_card(github, number, report + " Auto-merge is enabled.")
            return
        if not allow_arm or revert["draft"] or any(
                label["name"].casefold() in HOLD_LABELS for label in revert["labels"]):
            owner_revert_card(github, number, report + " Auto-merge is paused.")
            return
        sha = revert["head"]["sha"]
        runs = github.request("GET", f"{TEST_WORKFLOW}/runs?head_sha={sha}&event=workflow_dispatch")
        receipts = runs["workflow_runs"]
        if not receipts:
            github.request("POST", f"{TEST_WORKFLOW}/dispatches", {"ref": revert["head"]["ref"]})
        settings = graphql(f"repos/{repo}")
        if settings["allow_auto_merge"]:
            graphql("graphql", method="POST", data={
                "query": ENABLE_REVERT_MERGE, "variables": {"input": {
                    "pullRequestId": revert["node_id"], "expectedHeadOid": sha, "mergeMethod": "SQUASH",
                }},
            })
            outcome = "Auto-merge is enabled."
        elif receipts and receipts[0]["conclusion"] == "success":
            outcome = merge_tested_revert(github, revert, pull)
        else:
            outcome = "Queued for Conductor auto-merge after the revert tests pass."
    except (GitHubError, OSError, KeyError, ValueError) as error:
        owner_revert_card(github, number, report + f" Recovery needs attention ({type(error).__name__}).")
        raise
    owner_revert_card(github, number, report + " " + outcome)


def merge_tested_revert(github: object, revert: dict, original: dict) -> str:
    """Inputs: GitHub client, tested revert PR and original PR.
    Outputs: A confirmed rollback or reason it is waiting.
    Errors: Rejected GitHub operations raise GitHubError.
    """
    from apccs2_automerge_rules import stop_reason

    main = github.request("GET", "commits/main")["sha"]
    if stop_reason(github) or main != original["merge_commit_sha"]:
        return "Conductor auto-merge is paused because STOP is active or main moved."
    sha, number = revert["head"]["sha"], revert["number"]
    bad = github.request("GET", f"git/commits/{main}")
    rollback = github.request("GET", f"git/commits/{sha}")
    if [parent["sha"] for parent in rollback["parents"]] != [main]:
        return "Conductor auto-merge is paused because the revert was based on a different commit."
    parent = github.request("GET", f"git/commits/{bad['parents'][0]['sha']}")
    if rollback["tree"]["sha"] != parent["tree"]["sha"]:
        return "Conductor auto-merge is paused because the revert tree differs from pre-merge main."
    if revert["mergeable"] is not True or revert["mergeable_state"] not in {"clean", "has_hooks"}:
        return f"Conductor auto-merge is waiting for GitHub mergeability ({revert['mergeable_state']})."
    result = github.request("PUT", f"pulls/{number}/merge", {"sha": sha, "merge_method": "squash"})
    if not result.get("merged"):
        return "GitHub did not confirm the revert merge."
    github.request("POST", f"{TEST_WORKFLOW}/dispatches", {"ref": "main"})
    return f"Conductor merged the tested revert at {result['sha']}."


def main_test_state(github: object, graphql: Callable[..., dict], repo: str, profile: str) -> str | None:
    """Inputs: GitHub clients, repository name and active profile.
    Outputs: A verified main SHA, or None while tests or recovery are pending.
    Errors: API rejections raise GitHubError.
    """
    from apccs2_automerge_rules import TEST_CHECK, stop_reason

    main = github.request("GET", "commits/main")["sha"]
    runs = github.request("GET", f"{TEST_WORKFLOW}/runs?branch=main&head_sha={main}")
    receipts = [run for run in runs["workflow_runs"] if run["event"] in {"push", "workflow_dispatch"}]
    if not receipts:
        github.request("POST", f"{TEST_WORKFLOW}/dispatches", {"ref": "main"})
        return None
    run = max(receipts, key=lambda item: (item["id"], item.get("run_attempt", 1)))
    if run["status"] != "completed":
        return None
    if run["conclusion"] == "success":
        return main
    if run["conclusion"] != "failure":
        return None
    jobs = github.pages(f"actions/runs/{run['id']}/attempts/{run.get('run_attempt', 1)}/jobs?per_page=100", "jobs")
    failures = [job["completed_at"] for job in jobs if job["name"] == TEST_CHECK
                and job["conclusion"] == "failure"]
    if failures:
        for item in github.pages(f"commits/{main}/pulls?per_page=100"):
            pull = github.request("GET", f"pulls/{item['number']}")
            if any(regression_run(pull, run, failed, repo) for failed in failures):
                request_revert(github, graphql, pull, run, repo,
                               profile.strip().casefold() != "kid" and not stop_reason(github))
                break
    return None


def automerge_tick(*, legacy_gate: bool = False, dry_run: bool = False) -> None:
    """Inputs: The workflow environment and gate mode.
    Outputs: The Conductor guard, merge and recovery decisions for this tick.
    Errors: Invalid configuration or GitHub unavailability aborts the tick.
    """
    import apccs2_automerge_rules

    repo = os.environ["GITHUB_REPOSITORY"]
    github = apccs2_automerge_rules.GitHub(repo)
    profile = os.environ.get("APCCS_PROFILE", "owner")
    # The old gate shares the merge lock but leaves recovery to the Conductor.
    if legacy_gate or dry_run:
        sha = github.request("GET", "commits/main")["sha"]
        runs = github.request("GET", f"{TEST_WORKFLOW}/runs?branch=main&head_sha={sha}")["workflow_runs"]
        main_ready = sha if runs and runs[0]["conclusion"] == "success" else None
    else:
        main_ready = main_test_state(github, ConductorGitHub(scheduled=True).api, repo, profile)
    apccs2_automerge_rules.run_builder_merges(github, repo, legacy_gate=legacy_gate, dry_run=dry_run, verified_main=main_ready)


class MonitoredConductor(ConductorGitHub):
    """Conductor adapter for deployments with individual probe and task runners.

    The runner inventory declares available provider and model IDs and maps the
    existing build worker IDs to their exact health lane. Provider adapters own
    authentication and enforce fresh sessions and output limits.
    """

    def __init__(self, monitor, context, probe_inventory, build_lanes, run_probe,
                 run_task, task_context, accept_split, scheduled=False):
        super().__init__(scheduled)
        self.monitor = monitor
        self.context = context
        self.probe_inventory = probe_inventory
        self.build_lanes = build_lanes
        self.run_probe = run_probe
        self.run_task = run_task
        self.task_context = task_context
        self.accept_split = accept_split
        self.health = {}

    def refresh_health(self, now: datetime, observed: dict) -> str|None:
        """Inputs: Current time and lane observations. Outputs: Refreshed health and next canary wake.
        Errors: Runner or ledger errors.
        """
        self.split_tasks = set()
        active = tuple(self.probe_inventory(observed))
        self.health = self.monitor.tick(active, now, self.run_probe)
        return self.monitor.next_wake(active, now)

    def preflight(self, worker: str, issue: dict) -> str|None:
        """Inputs: Worker and approved issue. Outputs: Prepared dispatch or waiting reason.
        Errors: Invalid task inputs.
        """
        from apccs2_context import NeedsSplit, Split, prepare

        health_lane = self.build_lanes[worker]
        if self.monitor.status(health_lane)["state"] == "alarm":
            return f"{health_lane} is in canary cooldown or recertification"
        task = self.task_context(worker, issue)
        number = str(issue["number"])
        if number in self.split_tasks:
            return "Task split before dispatch"
        try:
            decision = prepare(task["work"], task["file_map"], task["rules"],
                               task["handoff"], task["context_limit"], task.get("max_files", 8))
        except NeedsSplit as error:
            self.context.split(number, health_lane, 0)
            return str(error)
        if isinstance(decision, Split):
            self.context.split(number, health_lane, len(decision.parts))
            # The planner owns the resulting task dependencies and dispatch order.
            self.accept_split(issue, decision.parts)
            self.split_tasks.add(number)
            return "Task split before dispatch"
        self.prepared = (decision, task)
        return None

    def dispatch(self, worker: str, issue: dict, claim: dict, publish: Callable[[],None]) -> None:
        """Inputs: Worker, issue, claim and ledger publisher. Outputs: Reserved fresh session and task submission.
        Errors: Runner or ledger errors.
        """
        decision, task = self.prepared
        claim["session"] = decision.session
        publish()
        self.run_task(worker, issue, decision, task)
        # The runner returns completion asynchronously through record_builder_output.

    def record_builder_output(self, task: int|str, worker: str, dispatch: Dispatch, outputs: Iterable[str], tokens: int, baseline: int, handoff: Handoff, folder: str|Path) -> str:
        """Inputs: Builder output and usage for a dispatched session. Outputs: Recorded context result.
        Errors: Invalid usage or persistence errors.
        """
        return self.context.finish(str(task), self.build_lanes[worker], dispatch, outputs,
                                   tokens, baseline, handoff, folder)


_base_tick = tick


from collections.abc import Iterable
from apccs2_context import Dispatch, Handoff


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict], now: datetime, profile: str="owner", settings: dict|None=None) -> dict:
    """Run the Conductor with optional monitored runner adapters.

    Inputs: Conductor client, ledger, milestones, time and profile. Outputs: Current decision and monitored data if available.
    Errors: Runner or GitHub errors.
    """
    if isinstance(github, MonitoredConductor) and not (github.stops() or github.stop_file()):
        ledger.data["canary_wake"] = github.refresh_health(now, github.lanes(now))
        ledger.data["health"] = github.health
        ledger.data["canary_tokens"] = github.monitor.tokens(now)
        ledger.data["canary_cards"] = github.monitor.cards()[-20:]
        context = github.context.snapshot()
        ledger.data["context"] = {key: rows[-40:] for key, rows in context.items()}
    return _base_tick(github, ledger, milestones, now, profile, settings)


# Job fit wraps the existing dispatch and monitor adapters.
from contextvars import ContextVar
import apccs2_fit_scan as fit_scan
from apccs2_context import NeedsSplit, Split, Work, prepare

_fit_client = ConductorGitHub
_before_fit_tick = tick
_before_fit_phone = phone_job
_phone_steps = ContextVar("phone_steps", default="")


def phone_job(number: int) -> str:
    """Inputs: number. Outputs: Shell job with steps quoted inside the model prompt.
    Errors: Invalid inputs or unavailable GitHub data."""
    body = _before_fit_phone(number)
    if _phone_steps.get():
        body = body.removesuffix("\n```") + shlex.quote("\n" + _phone_steps.get()) + "\n```"
    return body


def fit_setup(client: object, worker: str, issue: dict, needs: dict, result: dict) -> None:
    """Inputs: client, worker, issue, needs, result. Outputs: Setup attempt or split guidance.
    Errors: Invalid inputs or unavailable GitHub data."""
    for finding in result["missing"]:
        if finding["kind"] == "harness":
            from apccs2_harness import refresh
            folder = needs["project"]
            acceptance = vars(client).get("acceptance_commands", {}).get(folder)
            if acceptance:
                state = refresh(folder, folder.name, acceptance)
                if state == "rejected":
                    result["line"] = "The project failed its staged harness acceptance check."
            else:
                result["line"] = "Harness setup needs a trusted project acceptance command."
        elif finding["kind"] == "tool" and finding["fix"]:
            if hasattr(client, "install_tool"):
                client.install_tool(worker, finding["fix"])
            else:
                result["line"] = f"The runner needs to install {finding['need']} before dispatch."
        elif finding["kind"] == "context":
            if isinstance(client, MonitoredConductor):
                _monitor_preflight(client, worker, issue)
                continue
            units = [Work(part, (), ()) for part in issue["body"].split("\n\n") if part.strip()]
            limit = fit_scan.fit.lane_supply(worker)["max_context"]
            try:
                decision = prepare(units, {}, "", None, limit)
            except NeedsSplit as error:
                result["line"] = str(error)
                continue
            if isinstance(decision, Split):
                result["line"] = f"Split this job into {len(decision.parts)} smaller tasks before dispatch."
                if hasattr(client, "accept_split"):
                    client.accept_split(issue, decision.parts)


_monitor_preflight = MonitoredConductor.preflight
_before_fit_telemetry = ConductorGitHub.telemetry
_before_fit_comments = ConductorGitHub.comments


def _fit_comments(self, repo: str, number: int) -> list:
    """Inputs: repo, number. Outputs: Comments and the latest reported tool names.
    Errors: Invalid inputs or unavailable GitHub data."""
    rows = _before_fit_comments(self, repo, number)
    if repo == OPENCODE:
        snapshots = [r for r in rows if trusted(r) and (r.get("body") or "").startswith(TELEMETRY_MARKER)]
        if snapshots:
            newest = max(snapshots, key=lambda r: r.get("updated_at") or r.get("created_at") or "")
            match = re.search(r"(?im)^tools:[ \t]*(.*)$", newest["body"])
            self.reported_tools = set(re.findall(fit_scan.fit.TOOL, match[1])) if match else None
    return rows


def _fit_telemetry(self, now: datetime) -> tuple:
    """Inputs: now. Outputs: Provider status and fresh phone inventory.
    Errors: Invalid inputs or unavailable GitHub data."""
    self.reported_tools = None
    providers, fresh = _before_fit_telemetry(self, now)
    self.phone_tools = self.reported_tools if fresh else None
    return providers, fresh


ConductorGitHub.comments = _fit_comments
ConductorGitHub.telemetry = _fit_telemetry


def fit_preflight(previous: Callable) -> Callable:
    """Inputs: previous. Outputs: Worker eligibility wrapper.
    Errors: None."""
    def preflight(self: ConductorGitHub, worker: str, issue: dict) -> str | None:
        """Inputs: worker, issue. Outputs: Blocking reason or prepared worker.
        Errors: Invalid inputs or unavailable GitHub data."""
        if "codex-taken" in tags(issue):
            return "Codex has taken this job."
        rows = vars(self).get("fit_comments", {}).get(issue["number"], [])
        needs, result = fit_scan.verdict(self, issue, worker, rows)
        if result["verdict"] == "SETUP":
            fit_setup(self, worker, issue, needs, result)
        if result["verdict"] != "READY":
            fit_scan.record_gap(self, issue["number"], result)
            return result["line"]
        reason = previous(self, worker, issue)
        if reason is None:
            self.fit_ready = (issue["number"], worker, result)
        return reason
    return preflight


def fit_dispatch(previous: Callable) -> Callable:
    """Inputs: previous. Outputs: Dispatch wrapper with playbook support.
    Errors: None."""
    def dispatch(self: ConductorGitHub, worker: str, issue: dict, claim: dict, publish: Callable) -> None:
        """Inputs: worker, issue, claim, publish. Outputs: Published job with fit instructions.
        Errors: Invalid inputs or unavailable GitHub data."""
        ready = vars(self).get("fit_ready", None)
        if not ready or ready[:2] != (issue["number"], worker):
            return previous(self, worker, issue, claim, publish)
        result = ready[2]
        steps = result["playbook"]
        if worker == "codex":
            if "codex-taken" in tags(self.issue(issue["number"])):
                raise GitHubError("Codex has already taken this issue")
            fit_scan.comment(self, issue["number"], self.comments(HOME_REPO, issue["number"]),
                             (result["line"] + "\n" + steps).strip())
        elif steps:
            issue = dict(issue, body=steps + "\n\n" + (issue.get("body") or ""))
        token = _phone_steps.set(steps)
        try:
            return previous(self, worker, issue, claim, publish)
        finally:
            _phone_steps.reset(token)
    return dispatch


for _adapter in (ConductorGitHub, MonitoredConductor):
    _adapter.preflight = fit_preflight(_adapter.preflight)
    _adapter.dispatch = fit_dispatch(_adapter.dispatch)


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict], now: datetime,
         profile: str = "owner", settings: dict | None = None) -> dict:
    """Inputs: github, ledger, milestones, now, profile, settings. Outputs: Conductor decision after queue reconciliation.
    Errors: Invalid inputs or unavailable GitHub data."""
    if isinstance(github, _fit_client) and not (github.stops() or github.stop_file()):
        github.phone_tools = None
        optional(lambda: github.telemetry(now), None)
        github.defer_fit_log = True
        fit_scan.scan(github, now, trusted, fit_setup)
        outcome = _before_fit_tick(github, ledger, milestones, now, profile, settings)
        if not outcome.get("paused"):
            fit_scan.publish_gaps(github)
        return outcome
    return _before_fit_tick(github, ledger, milestones, now, profile, settings)



# --- Security daily pass (apccs #421, appended block only) ---
# Once a day the Conductor tick runs the security pass: findings from
# the alert APIs and the factory scan, exploitability triage before any
# fix, false alarms dismissed with reasons, leaked keys rested with an
# Owner card, and the "Security (auto)" report edited in place. The
# import is lazy and every failure is recorded as NOT CHECKED, so this
# hook can never crash the tick (for example when a sparse checkout
# does not carry code/apccs2_security.py yet).

_before_security_tick = tick


def security_daily_pass(github: ConductorGitHub, ledger: ConductorLedger,
                        now: datetime) -> dict:
    """Inputs: The Conductor GitHub client, ledger and time.
    Outputs: The security pass record, or a NOT CHECKED record.
    Errors: None; failures are recorded, never raised into the tick."""
    try:
        import apccs2_security as security
    except Exception as error:
        return {"not_checked": [
            f"NOT CHECKED: security module import ({type(error).__name__})"]}
    try:
        client = security.GitHubApiClient(
            github.api, github.pages if hasattr(github, "pages") else None,
            github.cross if hasattr(github, "cross") else None)
        workflows, texts = [], []
        for repo in security.REPOS:
            workflows.extend(client.workflow_texts(repo))
            texts.extend(client.open_pr_texts(repo))
        state = ledger.data.get("security")
        if not isinstance(state, dict):
            state = {}
            ledger.data["security"] = state
        outcome = security.daily_pass(
            client=client, texts=texts, workflows=workflows,
            resting=state.setdefault("resting", {}),
            cards=state.setdefault("cards", {}),
            previous=state.get("previous", {}),
            ledger=lambda line: state.setdefault("lines", []).append(line))
        state["previous"] = outcome["state"]
        state["last_not_checked"] = outcome["not_checked"]
        return {"findings": len(outcome["findings"]),
                "dismissed": len(outcome["dismissed"]),
                "fix_jobs": outcome["fix_jobs"],
                "resting": sorted(outcome["resting"]),
                "not_checked": outcome["not_checked"],
                "published": outcome["published"]}
    except Exception as error:
        return {"not_checked": [
            f"NOT CHECKED: security daily pass ({type(error).__name__})"]}


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict],
         now: datetime, profile: str = "owner",
         settings: dict | None = None) -> dict:
    """Inputs: GitHub state, ledger, ordered milestones, time and profile.
    Outputs: The previous tick outcome, plus the once-a-day security
    pass record under "security" on the first tick of each UTC day.
    Errors: Invalid inputs and failed ledger writes propagate from the
    previous tick; the security pass itself never raises."""
    outcome = _before_security_tick(github, ledger, milestones, now,
                                    profile, settings)
    if outcome.get("paused"):
        return outcome
    # Only a real Conductor client and ledger run the pass: test
    # fixtures (no api callable, or a Mock ledger) must see the tick
    # exactly as before, with no extra ledger publish or mutation.
    if not (hasattr(github, "api") and callable(github.api)):
        return outcome
    if not (hasattr(ledger, "data") and isinstance(ledger.data, dict)):
        return outcome
    day = now.astimezone(timezone.utc).date().isoformat()
    state = ledger.data.get("security")
    if not isinstance(state, dict):
        state = {}
        ledger.data["security"] = state
    if state.get("last_day") == day:
        return outcome
    state["last_day"] = day
    outcome["security"] = security_daily_pass(github, ledger, now)
    ledger.publish()
    return outcome


# Instant pickup (apccs #417, appended 2026-12-12): event-driven Codex
# dispatch, stall cards with one notification each, and Muse as an automatic
# lane when the Codex lane reads out. Existing behaviour above is unchanged;
# this block wraps it. The workflow triggers are staged in
# runner/conductor.yml for the Owner/Claude to move into .github/workflows/.
import time as _time

INSTANT_LABEL_WAIT_SECONDS = 20
STALL_AFTER = timedelta(minutes=10)
MUSE_TAKE_AFTER = timedelta(minutes=15)
RUN_TIMEOUT = timedelta(minutes=60)
MUSE_HANDOFF_MARKER = "<!-- apccs-conductor-muse-handoff:{number} -->"


def eligible_codex_issue(issues: list[dict]) -> dict | None:
    """Inputs: Open issues. Outputs: Oldest codex-ci issue not yet taken.
    Errors: Malformed label records raise KeyError."""
    eligible = [issue for issue in issues
                if "codex-ci" in tags(issue) and "codex-taken" not in tags(issue)]
    if not eligible:
        return None
    return min(eligible, key=lambda issue: (issue.get("created_at") or "", issue["number"]))


def codex_run_busy(runs: list[dict]) -> bool:
    """Inputs: Workflow runs. Outputs: Whether one is queued or running.
    Errors: None."""
    return any(run.get("status") in BUSY for run in runs)


def instant_codex_dispatch(github: ConductorGitHub, event_name: str = "",
                           event_action: str = "", sleep: Callable = _time.sleep) -> int | None:
    """Inputs: GitHub client, triggering event and a sleep function.
    Outputs: The issue number dispatched for, or None if no dispatch was due.
    Errors: GitHub errors propagate."""
    if event_name == "issues" and event_action == "opened":
        # GitHub's label index lags behind a just-opened issue.
        sleep(INSTANT_LABEL_WAIT_SECONDS)
    issues = issue_rows(github, HOME_REPO,
                        "state=open&labels=codex-ci&sort=created&direction=asc")
    target = eligible_codex_issue(issues)
    if target is None:
        return None
    if codex_run_busy(github.runs(WORKFLOWS, "codex-ci.yml")):
        return None
    github.api(f"repos/{WORKFLOWS}/actions/workflows/codex-ci.yml/dispatches",
               method="POST", token=github.cross_token,
               data={"ref": "main", "inputs": {"dry_run": "false"}})
    return target["number"]


def muse_trigger(github: ConductorGitHub, issue: dict) -> dict:
    """Inputs: GitHub client and a task issue.
    Outputs: The Muse card for the task, with the task text.
    Errors: GitHub errors propagate. This hook only sets labels: Muse's own
    check picks the issue up from the muse label."""
    number = issue["number"]
    github.api(f"{HOME}/issues/{number}/labels", method="POST",
               data={"labels": ["muse"]})
    if "codex-ci" in tags(issue):
        # One lane at a time: never muse and codex-ci together.
        github.api(f"{HOME}/issues/{number}/labels/codex-ci", method="DELETE")
    return {"lane": "muse", "issue": number,
            "title": f"Muse: #{number} {issue.get('title', '')}"[:240],
            "body": issue.get("body") or ""}


def muse_handoff(github: ConductorGitHub, issue: dict, data: dict) -> dict | None:
    """Inputs: GitHub client, a task issue and durable ledger/claim data.
    Outputs: The one Opencode- for-muse issue created, or None if it already
    exists (recorded in data, or found by its marker after a restart).
    Errors: GitHub errors propagate."""
    number = issue["number"]
    card = muse_trigger(github, issue)
    github.api(f"{HOME}/issues/{number}/labels", method="POST",
               data={"labels": ["muse-lane"]})
    handoffs = data.setdefault("muse_handoffs", {})
    if str(number) in handoffs:
        return None
    marker = MUSE_HANDOFF_MARKER.format(number=number)
    existing = optional(
        lambda: issue_rows(github, OPENCODE, "state=open&labels=for-muse",
                           **github.cross(OPENCODE)), [])
    for row in existing:
        if marker in (row.get("body") or ""):
            handoffs[str(number)] = row["number"]
            return None
    ref = f"https://github.com/{HOME_REPO}/issues/{number}"
    body = (f"{marker}\n\nMuse build job (Codex lane out; routed by the "
            f"Conductor, apccs #417).\n\n**Job:** apccs #{number}, "
            f"{issue.get('title', '')}\n**Full text:** {ref} (objective, "
            f"files, steps and checks are all there; do it exactly as "
            f"written).\n**Target repository:** {HOME_REPO}\n\n"
            f"Work on a branch named `muse/apccs-{number}` in apccs and open "
            f"a draft pull request there. Reply here and on apccs #{number} "
            f"with the pull request link.\n\n---\n{card['body']}")
    job = github.api(f"repos/{OPENCODE}/issues", method="POST",
                     token=github.cross_token,
                     data={"title": f"Muse build: apccs #{number}, "
                                    f"{issue.get('title', '')}"[:240],
                           "body": body, "labels": ["for-muse"]})
    handoffs[str(number)] = job["number"]
    return job


def stall_cards(work: list[dict], now: datetime) -> list[dict]:
    """Inputs: Eligible-work observations and the time. Each observation has
    lane, since, running and optionally issue, reason, backup and after.
    Outputs: One Stalled card per lane whose work has waited too long, or
    whose run is past its timeout.
    Errors: Observations without a readable start time are skipped."""
    cards = []
    for item in work:
        since = instant(item.get("since"))
        if since is None or item.get("running"):
            continue
        if now - since <= item.get("after", STALL_AFTER):
            continue
        reason = item.get("reason") or "eligible work is waiting with nothing running"
        cards.append({
            "key": f"{item['lane']}:{item.get('issue', '')}:{reason}",
            "title": f"Stalled: {item['lane']} — {reason}",
            "lane": item["lane"], "issue": item.get("issue"),
            "backup": item.get("backup") or "no backup lane recorded",
            "since": since.isoformat()})
    return cards


def publish_stall_cards(github: ConductorGitHub, ledger: ConductorLedger,
                        cards: list[dict], now: datetime) -> list[dict]:
    """Inputs: GitHub client, ledger, current stall cards and the time.
    Outputs: The newly alerted cards. Cards sit at the top of the ledger's
    waiting_cards (Mission Control's Waiting for you source) and on the
    ledger issue; the Owner is notified once per card through the same
    owner-mention comment path daily-status uses, never repeatedly.
    Errors: GitHub errors propagate."""
    data = ledger.data
    alerted = data.setdefault("stall_alerts", {})
    data["waiting_cards"] = cards
    fresh = [card for card in cards if card["key"] not in alerted]
    for card in fresh:
        alerted[card["key"]] = now.isoformat()
        issue = ledger.issue
        if issue and hasattr(github, "api"):
            github.api(f"{HOME}/issues/{issue}/comments", method="POST",
                       data={"body": f"@{OWNER} {card['title']}\n"
                                     f"Backup lane: {card['backup']}."})
    return fresh


def _stall_work(github: ConductorGitHub, now: datetime) -> list[dict]:
    """Inputs: GitHub client and the time.
    Outputs: Eligible-work observations for the codex and muse lanes.
    Errors: Unavailable sources are skipped, never guessed."""
    work = []
    runs = optional(lambda: github.runs(WORKFLOWS, "codex-ci.yml"), [])
    busy = codex_run_busy(runs)
    queued = optional(lambda: issue_rows(
        github, HOME_REPO, "state=open&labels=codex-ci&sort=created&direction=asc"), [])
    target = eligible_codex_issue(queued)
    if target is not None:
        work.append({"lane": "codex", "issue": target["number"],
                     "since": target.get("created_at"), "running": busy,
                     "reason": "codex-ci work is waiting with no run started",
                     "backup": "muse (for-muse handoff) when Codex reads out"})
    for run in runs:
        if run.get("status") in BUSY:
            work.append({"lane": "codex", "issue": run.get("id"),
                         "since": run.get("run_started_at") or run.get("created_at"),
                         "running": False, "after": RUN_TIMEOUT,
                         "reason": "a codex-ci run is stuck past its timeout",
                         "backup": "muse (for-muse handoff) when Codex reads out"})
    muse_issues = optional(lambda: issue_rows(
        github, HOME_REPO, "state=open&labels=muse&sort=created&direction=asc"), [])
    for issue in muse_issues:
        if "muse-taken" not in tags(issue):
            work.append({"lane": "muse", "issue": issue["number"],
                         "since": issue.get("updated_at") or issue.get("created_at"),
                         "running": False, "after": MUSE_TAKE_AFTER,
                         "reason": "Muse has not added muse-taken within 15 minutes",
                         "backup": "Owner notified; the job waits for Muse or Codex"})
    return work


_before_instant_choose_route = choose_route


def choose_route(github: ConductorGitHub, issue: dict, lanes: dict, now: datetime,
                 profile: str, settings: dict,
                 excluded: set[str] | tuple = ()) -> tuple[str | None, str | None, str | None]:
    """Inputs: A task, lane observations, profile and recent failures.
    Outputs: A lane or waiting reason. When the Codex lane reads out (owner
    profile), the job routes to Muse instead of opencode, whose workflow is
    disabled; the opencode worker entry stays in apccs_workers.json as is.
    Errors: Invalid profiles or unavailable preflight evidence raise."""
    if profile == "owner" and lanes.get("codex", {}).get("state") == "out" \
            and "muse" not in excluded:
        reason = github.preflight("muse", issue)
        if reason is None:
            return "muse", None, None
        return None, reason, None
    return _before_instant_choose_route(github, issue, lanes, now, profile,
                                        settings, excluded)


def _instant_preflight(previous: Callable) -> Callable:
    """Inputs: The previous preflight. Outputs: A preflight that lets the
    muse lane through on the cross-repository token check alone.
    Errors: GitHub errors propagate."""
    def preflight(self: ConductorGitHub, worker: str, issue: dict) -> str | None:
        """Inputs: Worker and task. Outputs: A blocking reason or None.
        Errors: GitHub errors propagate."""
        if worker == "muse":
            return self.destination(OPENCODE)
        return previous(self, worker, issue)
    return preflight


def _instant_dispatch(previous: Callable) -> Callable:
    """Inputs: The previous dispatch. Outputs: A dispatch that hands muse
    work over with muse_handoff and leaves every other lane unchanged.
    Errors: GitHub errors propagate for reconciliation."""
    def dispatch(self: ConductorGitHub, worker: str, issue: dict, claim: dict,
                 publish: Callable[[], None]) -> None:
        """Inputs: Worker, task, reservation and ledger publisher.
        Outputs: A Muse handoff, or the previous lane's dispatch.
        Errors: GitHub errors propagate."""
        if worker != "muse":
            return previous(self, worker, issue, claim, publish)
        job = muse_handoff(self, issue, claim)
        claim["job"] = job["number"] if job else claim.get(
            "muse_handoffs", {}).get(str(issue["number"]))
        publish()
    return dispatch


for _adapter in (ConductorGitHub, MonitoredConductor):
    _adapter.preflight = _instant_preflight(_adapter.preflight)
    _adapter.dispatch = _instant_dispatch(_adapter.dispatch)


_before_instant_pull_state = ConductorGitHub.pull_state


def _instant_pull_state(self: ConductorGitHub, issue: dict) -> str | None:
    """Inputs: A task issue and its linked pull requests.
    Outputs: The verified merged or open state, treating muse/ and
    muse/apccs-<number> branches like codex-ci/ branches.
    Errors: GitHub errors propagate."""
    state = _before_instant_pull_state(self, issue)
    if state is not None:
        return state
    number = issue["number"]
    active = False
    for event in self.pages(f"{HOME}/issues/{number}/timeline"):
        pull = (event.get("source") or {}).get("issue") or {}
        details = pull.get("pull_request") or {}
        url = details.get("url", "")
        match = re.fullmatch(
            rf"https://api\.github\.com/repos/{re.escape(OWNER)}/([\w.-]+)/pulls/(\d+)", url)
        if not match:
            continue
        repo = f"{OWNER}/{match[1]}"
        if repo not in {HOME_REPO, f"{OWNER}/uclrcde", OPENCODE, WORKFLOWS}:
            continue
        result = self.api(url.removeprefix("https://api.github.com/"),
                          **self.cross(repo))
        if (result.get("head") or {}).get("ref", "") in {
                f"muse/{number}", f"muse/apccs-{number}"}:
            if result.get("merged"):
                return "merged"
            active |= result.get("state") == "open"
    return "open" if active else None


ConductorGitHub.pull_state = _instant_pull_state
_before_instant_tick = tick


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict],
         now: datetime, profile: str = "owner",
         settings: dict | None = None) -> dict:
    """Inputs: GitHub state, ledger, ordered milestones, time and profile.
    Outputs: The Conductor decision, plus instant Codex dispatch for queued
    codex-ci work the milestone tick did not dispatch, and stall cards.
    Errors: Invalid inputs and failed ledger writes propagate; unavailable
    instant/stall sources are recorded as unknown, never guessed."""
    outcome = _before_instant_tick(github, ledger, milestones, now, profile, settings)
    if outcome.get("paused") or not hasattr(github, "api") \
            or not hasattr(github, "runs"):
        return outcome
    if github.stops() or github.stop_file():
        # A STOP that appeared during the tick (or that the wrapped tick
        # did not report) must not read or queue instant work.
        outcome["paused"] = True
        return outcome
    changed = False
    if not str(outcome.get("message", "")).endswith("on codex"):
        dispatched = optional(lambda: instant_codex_dispatch(
            github, os.environ.get("GITHUB_EVENT_NAME", ""),
            os.environ.get("GITHUB_EVENT_ACTION", "")), None)
        if dispatched is not None:
            outcome["instant_dispatch"] = dispatched
            changed = True
    cards = stall_cards(_stall_work(github, now), now)
    if cards or outcome.get("waiting_cards"):
        publish_stall_cards(github, ledger, cards, now)
        changed = True
    if changed:
        ledger.publish()
    return outcome


# --- Tool permissions daily drift check (apccs #422, appended block) ---
# Once a day the Conductor tick runs apccs2_tool_rules.drift(): each
# lane's live config (Opencode- opencode.json, Workflows codex-ci.yml,
# the phone bot-access.json when readable) is read through the contents
# API with the read token this client already has, and every tool whose
# live setting is looser than factory/tool_rules.json becomes one row in
# the "Failure log (auto)" issue (#398), or one Conductor ledger line
# when that issue is not there. The import is lazy and every failure is
# recorded as NOT CHECKED, so this hook can never crash the tick (for
# example when a sparse checkout does not carry the new files yet).
import base64 as _tool_rules_b64

_before_tool_rules_tick = tick


def _tool_rules_fetch(github: ConductorGitHub) -> Callable:
    """Inputs: the Conductor GitHub client. Outputs: fetch(repo, path)
    returning file text or None, through the contents API with this
    client's existing read/cross token. Errors: none; unreadable files
    fetch as None and drift() records them NOT CHECKED."""
    def fetch(repo: str, path: str) -> str | None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        try:
            options = github.cross(repo) if hasattr(github, "cross") else {}
            payload = github.api(f"repos/{repo}/contents/{path}", **options)
            return _tool_rules_b64.b64decode(
                payload["content"]).decode("utf-8")
        except Exception:
            return None
    return fetch


def _tool_rules_publish(github: ConductorGitHub, ledger: ConductorLedger,
                        rows: list[dict], day: str) -> list[str]:
    """Inputs: client, ledger, drift rows, the UTC day. Outputs: the
    lines published. Each looser live setting is one row in the
    "Failure log (auto)" issue naming lane, tool, live value and rule
    value; without that issue it is one Conductor ledger line. A row
    already reported today is never repeated.
    Errors: none; a failed comment falls back to the ledger line."""
    state = ledger.data.get("tool_rules")
    if not isinstance(state, dict):
        state = {}
        ledger.data["tool_rules"] = state
    reported = state.get("reported")
    if not isinstance(reported, dict):
        reported = {}
        state["reported"] = reported
    fresh = [row for row in rows
             if reported.get(f"{row['lane']}:{row['tool']}") != day]
    if not fresh:
        return []
    failure_log = None
    try:
        for row in issue_rows(github, HOME_REPO, "state=open"):
            if str(row.get("title", "")).startswith("Failure log (auto)"):
                failure_log = row["number"]
                break
    except Exception:
        failure_log = None
    lines = []
    for row in fresh:
        line = row["line"]
        published = False
        if failure_log is not None:
            try:
                github.api(f"{HOME}/issues/{failure_log}/comments",
                           method="POST", data={"body": line})
                published = True
            except Exception:
                published = False
        if not published:
            state.setdefault("lines", []).append(line)
        reported[f"{row['lane']}:{row['tool']}"] = day
        lines.append(line)
    return lines


def tool_rules_daily_pass(github: ConductorGitHub,
                          ledger: ConductorLedger,
                          now: datetime) -> dict:
    """Inputs: the Conductor GitHub client, ledger and time.
    Outputs: the drift pass record, or a NOT CHECKED record.
    Errors: none; failures are recorded, never raised into the tick."""
    try:
        import apccs2_tool_rules as tool_rules
    except Exception as error:
        return {"not_checked": [
            f"NOT CHECKED: tool rules module import "
            f"({type(error).__name__})"]}
    try:
        rows = tool_rules.drift(fetch=_tool_rules_fetch(github))
        day = now.astimezone(timezone.utc).date().isoformat()
        drift_rows = [row for row in rows if row["kind"] == "drift"]
        lines = _tool_rules_publish(github, ledger, drift_rows, day)
        state = ledger.data.get("tool_rules")
        if not isinstance(state, dict):
            state = {}
            ledger.data["tool_rules"] = state
        state["last_not_checked"] = [row["line"] for row in rows
                                     if row["kind"] == "not_checked"]
        return {"drift": len(drift_rows), "published": lines,
                "not_checked": state["last_not_checked"]}
    except Exception as error:
        return {"not_checked": [
            f"NOT CHECKED: tool rules drift pass "
            f"({type(error).__name__})"]}


def tick(github: ConductorGitHub, ledger: ConductorLedger,
         milestones: list[dict], now: datetime,
         profile: str = "owner",
         settings: dict | None = None) -> dict:
    """Inputs: GitHub state, ledger, ordered milestones, time and
    profile. Outputs: the previous tick outcome, plus the once-a-day
    tool-rules drift record under "tool_rules" on the first tick of
    each UTC day. Errors: invalid inputs and failed ledger writes
    propagate from the previous tick; the drift pass itself never
    raises."""
    outcome = _before_tool_rules_tick(github, ledger, milestones, now,
                                      profile, settings)
    if outcome.get("paused"):
        return outcome
    # Only a real Conductor client and ledger run the pass: test
    # fixtures (no api callable, or a Mock ledger) must see the tick
    # exactly as before, with no extra ledger publish or mutation.
    if not (hasattr(github, "api") and callable(github.api)):
        return outcome
    if not (hasattr(ledger, "data") and isinstance(ledger.data, dict)):
        return outcome
    day = now.astimezone(timezone.utc).date().isoformat()
    state = ledger.data.get("tool_rules")
    if not isinstance(state, dict):
        state = {}
        ledger.data["tool_rules"] = state
    if state.get("last_day") == day:
        return outcome
    state["last_day"] = day
    outcome["tool_rules"] = tool_rules_daily_pass(github, ledger, now)
    ledger.publish()
    return outcome


# --- Audit trail (apccs #423, appended block only) ---------------------------
# The Conductor stamps its own comments/issues with the bot marker and,
# after each hourly tick, collects the audit trail and edits the single
# "Audit trail (auto)" report issue in place. Collection runs only inside
# GitHub Actions (or when APCCS_AUDIT_FILE names the audit file, which the
# workflow keeps between runs with actions/cache or as a run artifact;
# never committed to main). An audit failure is recorded in the tick
# outcome and never crashes the tick. Nothing here touches request_revert.

def _audit_run_url() -> str:
    """Inputs: the Actions environment. Outputs: this run's URL or ""."""
    try:
        import apccs2_audit
        return apccs2_audit.run_url_from_env()
    except Exception:
        return ""


def audit_comment_body(body: object, lane: str = "conductor") -> object:
    """Inputs: a comment/issue body about to be written.
    Outputs: the body with the bot marker appended. Ledger bodies (parsed
    back by ConductorLedger), bare trigger comments like "/oc" and
    non-text bodies are returned unchanged. Errors: none; failures return the body unchanged."""
    if os.environ.get("GITHUB_ACTIONS") != "true" \
            and not os.environ.get("APCCS_AUDIT_FILE"):
        return body
    if not isinstance(body, str) or not body.strip() or body.strip().startswith("/"):
        return body
    if MARKER.strip() in body:
        return body
    try:
        import apccs2_audit
        return apccs2_audit.with_marker(body, lane, _audit_run_url())
    except Exception:
        return body


_before_audit_api = ConductorGitHub.api


def _audit_api(self, path, *args, **kwargs):
    """Inputs: a Conductor GitHub API call.
    Outputs: the call's result, with the bot marker stamped into any
    comment or issue body it writes. Errors: the call's own errors."""
    method = str(kwargs.get("method") or (args[0] if args else "GET")).upper()
    data = kwargs.get("data")
    if method in ("POST", "PATCH") and isinstance(data, dict) \
            and isinstance(data.get("body"), str) \
            and ("/comments" in str(path) or str(path).rstrip("/").endswith("/issues")
                 or "/issues/" in str(path)):
        kwargs = {**kwargs, "data": {**data, "body": audit_comment_body(data["body"])}}
    return _before_audit_api(self, path, *args, **kwargs)


ConductorGitHub.api = _audit_api


class _AuditClient:
    """Adapter: apccs2_audit's get/post/patch over the Conductor's own
    authenticated api(), with cross-repository reads on the cross token."""

    def __init__(self, github: ConductorGitHub):
        self.github = github

    def _options(self, path: str) -> dict:
        match = re.match(r"repos/([\w.-]+/[\w.-]+)(?:/|$)", path)
        return self.github.cross(match[1]) if match else {}

    def get(self, path: str) -> object:
        """Inputs: get arguments. Outputs: the get result. Errors: AuditError/client failures propagate."""
        return self.github.api(path, **self._options(path))

    def post(self, path: str, data: dict) -> object:
        """Inputs: post arguments. Outputs: the post result. Errors: AuditError/client failures propagate."""
        return self.github.api(path, method="POST", data=data, **self._options(path))

    def patch(self, path: str, data: dict) -> object:
        """Inputs: patch arguments. Outputs: the patch result. Errors: AuditError/client failures propagate."""
        return self.github.api(path, method="PATCH", data=data, **self._options(path))


def audit_pass(github: ConductorGitHub) -> dict:
    """Inputs: the Conductor's GitHub client.
    Outputs: {"added", "total", "report"} for one collect + report pass
    over apccs, Opencode- and Workflows, or {"skipped": reason} outside
    Actions with no APCCS_AUDIT_FILE. Errors: recorded by the caller."""
    audit_file = os.environ.get("APCCS_AUDIT_FILE", "")
    if not audit_file:
        if os.environ.get("GITHUB_ACTIONS") != "true":
            return {"skipped": "not in GitHub Actions and APCCS_AUDIT_FILE unset"}
        audit_file = str(Path(os.environ.get("RUNNER_TEMP", ".")) / "apccs-audit.jsonl")
    import apccs2_audit
    client = _AuditClient(github)
    result = apccs2_audit.collect_and_append(client, audit_file)
    events = apccs2_audit.load_events(audit_file)
    traces = {}
    for row in reversed(events):
        if len(traces) >= 20:
            break
        if row.get("kind") == "merge" and str(row.get("tests") or "").startswith(
                ("red", "missing", "pending")):
            try:
                traces[row["id"]] = apccs2_audit.render_trace(
                    apccs2_audit.fetch_trace(client, row["repo"], row["number"]))
            except Exception:
                pass  # the report falls back to the trace command line
    report = apccs2_audit.upsert_report_issue(
        client, HOME_REPO, apccs2_audit.render_report(events, traces),
        lane="conductor", run_url=_audit_run_url())
    return {**result, "report": report}


_before_audit_tick = tick


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict],
         now: datetime, profile: str = "owner",
         settings: dict | None = None) -> dict:
    """Inputs: GitHub state, ledger, ordered milestones, time and profile.
    Outputs: the Conductor decision, plus the audit pass outcome under
    "audit" when the tick was not paused. Audit failures are recorded,
    never raised into the tick. Errors: wrapped tick errors propagate; audit failures are recorded."""
    outcome = _before_audit_tick(github, ledger, milestones, now, profile, settings)
    if outcome.get("paused"):
        return outcome
    if profile != "owner" or not isinstance(github, _fit_client) \
            or not isinstance(ledger, ConductorLedger):
        return outcome
    # An explicit file opts in locally. The live workflow passes --scheduled
    # with a runner temp directory but does not set APCCS_AUDIT_FILE.
    if not os.environ.get("APCCS_AUDIT_FILE") and not (
            github.scheduled and os.environ.get("GITHUB_ACTIONS") == "true"):
        return outcome
    hour = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
    if ledger.data.get("audit_hour") == hour:
        return outcome
    try:
        report = audit_pass(github)
        ledger.data.update(audit_hour=hour, audit=report)
        ledger.publish()
        outcome["audit"] = report
    except Exception as error:  # audit must never break the tick
        outcome["audit"] = {"error": type(error).__name__}
        print(f"Audit unavailable ({type(error).__name__}).")
    return outcome


# Weekly failure modes (apccs #420, appended 2026-12-12): once a week on
# Monday after 06:00 America/Vancouver, guarded by the marker in the page,
# code the week's failed runs into named modes and publish the counts page.
# Failures here never crash the Conductor tick.
_before_failure_modes_tick = tick


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict],
         now: datetime, profile: str = "owner",
         settings: dict | None = None) -> dict:
    """Inputs: GitHub state, ledger, ordered milestones, time and profile.
    Outputs: The wrapped Conductor decision; on the weekly due tick the
    failure-modes page is also refreshed.
    Errors: Wrapped tick errors propagate; failure-modes errors are caught
    inside apccs2_failure_modes.conductor_hook and never crash the tick."""
    outcome = _before_failure_modes_tick(github, ledger, milestones, now,
                                         profile, settings)
    try:
        import apccs2_failure_modes as _failure_modes
        _failure_modes.conductor_hook(github, now)
    except Exception:
        pass
    return outcome

# Cost (#424) uses the existing STOP-aware fit scan and ledger publication.
_before_cost_tick = tick
_before_cost_route = choose_route


def tick(github: ConductorGitHub, ledger: ConductorLedger, milestones: list[dict],
         now: datetime, profile: str = "owner", settings: dict | None = None) -> dict:
    """Inputs: Tick arguments and existing Conductor ledger.
    Outputs: Normal tick with a weekly cost review in the same ledger.
    Errors: The underlying tick's errors propagate.
    """
    if profile != "owner" or not isinstance(github, _fit_client) or not isinstance(ledger.data, dict):
        return _before_cost_tick(github, ledger, milestones, now, profile, settings)
    github.cost_context = now, ledger.data, trusted
    github.cost_section = None
    github.cost_flags = ledger.data.get("cost_review", {}).get("flags", [])
    try:
        return _before_cost_tick(github, ledger, milestones, now, profile, settings)
    finally:
        github.cost_context = None


def choose_route(github: ConductorGitHub, issue: dict, lanes: dict, now: datetime,
                 profile: str, settings: dict,
                 excluded: set[str] | tuple = ()) -> tuple[str | None, str | None, str | None]:
    """Inputs: Existing route constraints and weekly flags on the scan client.
    Outputs: Try unflagged lanes of the same kind first, then the original fallbacks.
    Errors: Underlying eligibility and preflight failures propagate.
    """
    flags = vars(github).get("cost_flags") if profile == "owner" else None
    if flags is None:
        return _before_cost_route(github, issue, lanes, now, profile, settings, excluded)
    # The disabled OpenCode runner can supply historical usage only.
    unavailable = set(excluded) | {"opencode"}
    if flags:
        kind = fit_scan.fit.job_needs(issue)["task_kind"]
        costly = {flag["lane"] for flag in flags if flag["kind"] == kind}
        if costly:
            preferred = unavailable | costly
            choice = _before_cost_route(github, issue, lanes, now, profile, settings, preferred)
            if choice[0]:
                return choice
            if ("muse" not in preferred and lanes.get("muse", {}).get("state") == "ready"
                    and github.preflight("muse", issue) is None):
                return "muse", None, None
    return _before_cost_route(github, issue, lanes, now, profile, settings, unavailable)


def _red_main_issue(github, repo, number, run, refusal):
    """Report a refused revert once while the matching repair issue is open."""
    from apccs2_automerge_rules import TEST_CHECK
    from apccs2_fixit import TEST, jobs_evidence, log_lines

    title = f"Main is red after #{number}"
    if any("pull_request" not in item and item["title"] == title
           for item in github.pages("issues?state=open&per_page=100")):
        return
    try:
        logs = jobs_evidence(GitHub(scheduled=True), f"repos/{repo}", run, None)
        lines = next((lines for name, lines in logs if name == TEST_CHECK), [])
    except Exception as error:
        print(f"Main job logs unavailable ({type(error).__name__})")
        lines = []
    names = dict.fromkeys(match[1] for line in lines if (match := TEST.match(line)))
    start = next((i for i, line in enumerate(lines)
                  if TEST.match(line) or line.startswith(("Traceback", "##[error]", "AssertionError"))), None)
    evidence = lines[start:start + 20] if start is not None else lines[:20]
    body = (f"STOP auto-merges until {TEST_CHECK} passes on main.\n"
            f"https://github.com/{repo}/actions/runs/{run['id']}\n"
            f"Revert refused: {' '.join(log_lines(str(refusal)))[:300]}\n\n"
            f"Failing tests: {', '.join(names)[:12000] or 'unavailable'}\n\n"
            "First 20 error lines\n\n" +
            "\n".join("    " + line[:2000] for line in evidence or ["Job log unavailable"]))
    github.request("POST", "issues", {"title": title, "labels": ["codex-ci-fix"], "body": body})


_request_revert_with_card = request_revert


class _RevertRefused(Exception):
    """Only a failed creation mutation needs a repair issue."""


def request_revert(github: object, graphql: Callable[..., dict], pull: dict, run: dict,
                   repo: str, allow_arm: bool) -> None:
    """Inputs: Clients, PR, run and merge controls. Outputs: Revert or repair issue.
    Errors: Recovery failures leave merging paused.
    """
    def _checked_graphql(path, **kwargs):
        if kwargs.get("data", {}).get("query") != REVERT_MUTATION:
            return graphql(path, **kwargs)
        try:
            result = graphql(path, **kwargs)
            if result.get("errors"):
                raise GitHubError(str(result["errors"])[:300])
            if not result["data"]["revertPullRequest"]["revertPullRequest"]["number"]:
                raise GitHubError("No revert PR returned")
            return result
        except Exception as error:
            raise _RevertRefused(str(error)) from error

    try:
        _request_revert_with_card(github, _checked_graphql, pull, run, repo, allow_arm)
    except _RevertRefused as refusal:
        try:
            _red_main_issue(github, repo, pull["number"], run, refusal)
        except Exception as error:
            print(f"STOP — repair issue unavailable ({type(error).__name__})")
    except Exception as error:
        print(f"STOP — revert recovery unavailable ({type(error).__name__})")


def automerge_tick(*, legacy_gate: bool = False, dry_run: bool = False) -> None:
    """Inputs: Gate mode and GitHub environment. Outputs: STOP reason or merge evaluation.
    Errors: Failed verification reads abort merging.
    """
    import apccs2_automerge_rules as rules

    repo = os.environ["GITHUB_REPOSITORY"]
    github = rules.GitHub(repo)
    sha = github.request("GET", "commits/main")["sha"]
    runs = github.request("GET", f"{TEST_WORKFLOW}/runs?branch=main&head_sha={sha}")["workflow_runs"]
    latest = max((run for run in runs if run["event"] in {"push", "workflow_dispatch"}),
                 key=lambda run: (run["id"], run.get("run_attempt", 1)), default=None)
    if not latest or latest["status"] != "completed" or latest["conclusion"] != "success":
        print(f"STOP — waiting for {rules.TEST_CHECK} to pass on main")
        if not legacy_gate and not dry_run:
            main_test_state(github, ConductorGitHub(scheduled=True).api, repo,
                            os.environ.get("APCCS_PROFILE", "owner"))
        return
    jobs = github.pages(f"actions/runs/{latest['id']}/attempts/{latest.get('run_attempt', 1)}/jobs?per_page=100",
                        "jobs")
    if not any(job["name"] == rules.TEST_CHECK and job["conclusion"] == "success" for job in jobs):
        print(f"STOP — no passing {rules.TEST_CHECK} job on main")
        return
    rules.run_builder_merges(github, repo, legacy_gate=legacy_gate, dry_run=dry_run, verified_main=sha)
