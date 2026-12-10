"""Inputs: checkout, heartbeat and GitHub reports. Outputs: version status. Errors: missing data is reported."""

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock
from typing import Callable

VERSIONS_PATH = "/api/mission/versions"
CHECK_INTERVAL = timedelta(minutes=5)
BRIDGE_HEARTBEAT_AGE = timedelta(minutes=7)


def revision(value: object, *, full: bool = False) -> str | None:
    """Inputs: SHA and full-length requirement. Outputs: normalized SHA. Errors: invalid input returns None."""
    pattern = r"(?:[a-f0-9]{40}|[a-f0-9]{64})" if full else r"[a-f0-9]{7,64}"
    return value.lower() if isinstance(value, str) and re.fullmatch(pattern, value, re.I) else None


def _phone_git(checkout: Path, *args: str) -> subprocess.CompletedProcess | None:
    if not (checkout / ".git").exists():
        return None
    try:
        return subprocess.run(["git", "-C", str(checkout), *args], capture_output=True,
                              text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def git_commit(checkout: Path) -> str | None:
    """Inputs: a checkout path. Outputs: its HEAD. Errors: unavailable checkout returns None."""
    result = _phone_git(checkout, "rev-parse", "--verify", "HEAD")
    return revision(result.stdout.strip(), full=True) if result and result.returncode == 0 else None


def merged_pull_state(checkout: Path, head: str | None, merge: str) -> str:
    """Inputs: checkout and revisions. Outputs: the pull status. Errors: unavailable checkout is reported."""
    if not head:
        return "merged · pull status unavailable"
    result = _phone_git(checkout, "merge-base", "--is-ancestor", merge, head)
    if result is None:
        return "merged · pull status unavailable"
    return "merged ✓ (pulled)" if result.returncode == 0 else "merged, not pulled yet"


def _main_revision(github, owner, repo):
    data = github.get(f"/repos/{owner}/{repo}/git/ref/heads/main")
    obj = data.get("object") if isinstance(data, dict) else None
    return revision(obj.get("sha"), full=True) if isinstance(obj, dict) else None


def _bridge_revision(path, now):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        reported = datetime.fromtimestamp(data["updated_at"], timezone.utc)
        age = now - reported
        offline = not timedelta() <= age <= BRIDGE_HEARTBEAT_AGE or data["failure_streak"] >= 2
        return revision(data.get("commit")), reported.isoformat(), offline
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None, None, False


def _runner_revision(github, owner):
    base = f"/repos/{owner}/workflows"
    issues = github.get(f"{base}/issues?state=closed&labels=phone-job&sort=updated&direction=desc&per_page=50")
    if not isinstance(issues, list):
        return None, None
    for issue in issues:
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        body, number = issue.get("body"), issue.get("number")
        if (not isinstance(body, str) or not re.search(r"(?im)^JOB:[ \t]*status[ \t]*\r?$", body)
                or type(number) is not int or number < 1):
            continue
        comments = github.get(f"{base}/issues/{number}/comments?per_page=100")
        if not isinstance(comments, list):
            continue
        for comment in reversed(comments):
            if not isinstance(comment, dict):
                continue
            report = comment.get("body")
            if not isinstance(report, str):
                continue
            match = re.search(r"(?im)^Running runner code:[ \t]*([a-f0-9]{7,64})[ \t]*\r?$", report)
            author = comment.get("user")
            if match and isinstance(author, dict) and author.get("login") == owner:
                return revision(match[1]), comment.get("created_at")
    return None, None


class MissionVersions:
    def __init__(self, root: Path, heartbeat: Callable, factory: Callable,
                 unavailable: type[Exception], owner: str) -> None:
        self.running = git_commit(root)
        self.heartbeat = heartbeat
        self.factory = factory
        self.unavailable = unavailable
        self.owner = owner
        self.lock = Lock()
        self.attempt = None
        self.rows = {}

    def get(self, now: datetime, force: bool = False) -> dict:
        """Inputs: time and refresh flag. Outputs: cached or fresh status. Errors: GitHub failures are reported."""
        with self.lock:
            if self.attempt is not None and not force and now - self.attempt < CHECK_INTERVAL:
                return dict(self.rows)
            try:
                github = self.factory()
            except self.unavailable:
                github = None

            def _check(key, repo, local, reported=None, offline=False):
                try:
                    remote = _main_revision(github, self.owner, repo) if github else None
                except self.unavailable:
                    remote = None
                previous = self.rows.get(key, {})
                if remote and local and not offline:
                    state = "current" if remote.startswith(local) else "behind"
                    checked = now.isoformat()
                else:
                    state = "offline" if offline or not remote else "unavailable"
                    checked = previous.get("checked_at")
                    if state == "offline" and local is None:
                        local, reported = previous.get("running"), previous.get("reported_at")
                return {"state": state, "running": local, "main": remote,
                        "checked_at": checked, "reported_at": reported}

            def _phone():
                try:
                    local, reported = _runner_revision(github, self.owner) if github else (None, None)
                except self.unavailable:
                    local, reported = None, None
                return _check("runner", "Opencode-", local, reported)

            local, reported, offline = _bridge_revision(self.heartbeat(), now)
            with ThreadPoolExecutor(max_workers=3) as pool:
                mission = pool.submit(_check, "mission", "apccs", self.running)
                runner = pool.submit(_phone)
                bridge = pool.submit(_check, "bridge", "deepseek-phone-bridge", local, reported, offline)
                self.rows = {"mission": mission.result(), "runner": runner.result(), "bridge": bridge.result()}
            self.attempt = now
            return dict(self.rows)

    def monitor(self, stopped: Event) -> None:
        """Inputs: shutdown event. Outputs: periodic checks. Errors: source failures appear in status rows."""
        while not stopped.is_set():
            self.get(datetime.now(timezone.utc))
            stopped.wait(CHECK_INTERVAL.total_seconds())
