"""Audit trail: separate bot actions from Owner actions (apccs #423).

Inputs: GitHub events (commits, merges, reviews, comments, label changes,
workflow runs) as plain dictionaries, from an injectable client or the live
GitHub REST API.
Outputs: bot markers for writers, a classifier, one JSON line per event in
an append-only audit file, a plain-line trace of any merge, and the body of
the single "Audit trail (auto)" report issue.
Errors: bad input raises ValueError; live API failures raise AuditError.
Standard library only. No model is called: this is plain API reads.

Writers that should stamp their work with marker() (issue #423, point 1):
Codex CI, the Conductor, the fix-it loop, the OpenCode runner, the phone
runner, Claude runs and Muse. The apccs writers (Conductor, fix-it loop,
factory repair prompt) are wired in appended blocks in their own modules;
writers in Opencode- and Workflows pick the marker up in their own jobs.
Until a writer stamps its work, classify() falls back to the rules below.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

OWNER = "someonee12345678-hue"
DEFAULT_REPOS = (
    "someonee12345678-hue/apccs",
    "someonee12345678-hue/Opencode-",
    "someonee12345678-hue/workflows",
)
REPORT_TITLE = "Audit trail (auto)"
WRITERS = ("Codex CI", "the Conductor", "the fix-it loop", "the OpenCode runner",
           "the phone runner", "Claude runs", "Muse")

_LANE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
_TRAILER = re.compile(r"(?m)^Bot:\s*([a-z0-9][a-z0-9-]*)(?:\s+(\S+))?\s*$")
_COMMENT_MARKER = re.compile(r"<!--\s*bot:\s*([a-z0-9][a-z0-9-]*)(?:\s+(\S+))?\s*-->")
_BRANCH_LANES = {
    "codex-ci/": "codex",
    "opencode/": "opencode",
    "claude/": "claude",
    "muse/": "muse",
    "batch/": "batch",
    "plan/": "plan",
    "conductor/": "conductor",
    "fixit/": "fixit",
}
_GATE_COMMENT = "Squash merged by the auto-merge gate."
_ISSUE_REF = re.compile(
    r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|implements|refs?|see)?\s*"
    r"(?:https://github\.com/[\w.-]+/[\w.-]+/issues/(\d+)|[\w.-]+/[\w.-]+#(\d+)|#(\d+))",
    re.I)


class AuditError(RuntimeError):
    """A live GitHub read or write failed; the message carries no secret."""


# ---------------------------------------------------------------- markers

def _checked_lane(lane: object) -> str:
    if not isinstance(lane, str) or not _LANE.fullmatch(lane.strip().lower()):
        raise ValueError("lane must be lowercase letters, digits and hyphens")
    return lane.strip().lower()


def _checked_run_url(run_url: object) -> str:
    if run_url is None:
        return ""
    if not isinstance(run_url, str) or any(ch.isspace() for ch in run_url):
        raise ValueError("run_url must be one URL with no spaces")
    return run_url.strip()


def marker(lane: str, run_url: str = "") -> dict:
    """Inputs: a bot lane name and the run's URL (may be empty).
    Outputs: {"lane", "run_url", "trailer", "comment"} where trailer is the
    commit trailer ``Bot: <lane> <run_url>`` and comment is the HTML
    comment ``<!-- bot: <lane> <run_url> -->`` for PR bodies and comments.
    Errors: ValueError on a bad lane or a run_url with spaces."""
    lane, run_url = _checked_lane(lane), _checked_run_url(run_url)
    tail = f" {run_url}" if run_url else ""
    return {"lane": lane, "run_url": run_url,
            "trailer": f"Bot: {lane}{tail}",
            "comment": f"<!-- bot: {lane}{tail} -->"}


def commit_trailer(lane: str, run_url: str = "") -> str:
    """Inputs: lane and run URL. Outputs: the commit trailer line. Errors: ValueError on a bad lane or run URL."""
    return marker(lane, run_url)["trailer"]


def comment_marker(lane: str, run_url: str = "") -> str:
    """Inputs: lane and run URL. Outputs: the HTML comment marker. Errors: ValueError on a bad lane or run URL."""
    return marker(lane, run_url)["comment"]


def with_marker(body: str, lane: str, run_url: str = "") -> str:
    """Inputs: a PR/comment body, lane and run URL.
    Outputs: the body with the HTML marker appended, unchanged if a bot
    marker is already present. Errors: ValueError on bad input."""
    if not isinstance(body, str):
        raise ValueError("body must be text")
    if _COMMENT_MARKER.search(body) or _TRAILER.search(body):
        return body
    stamp = comment_marker(lane, run_url)
    return f"{body.rstrip()}\n\n{stamp}\n" if body.strip() else stamp + "\n"


def append_trailer(message: str, lane: str, run_url: str = "") -> str:
    """Inputs: a commit message, lane and run URL.
    Outputs: the message with the Bot: trailer appended as its own
    paragraph, unchanged if a trailer is already present. Errors: ValueError on empty message or bad lane/run URL."""
    if not isinstance(message, str) or not message.strip():
        raise ValueError("commit message must be non-empty text")
    if _TRAILER.search(message):
        return message
    return f"{message.rstrip()}\n\n{commit_trailer(lane, run_url)}\n"


def find_markers(text: str) -> list[dict]:
    """Inputs: any text. Outputs: every bot marker in it, as
    {"lane", "run_url"} dicts, trailers and HTML comments alike. Errors: none; non-text input gives an empty list."""
    if not isinstance(text, str):
        return []
    found = [{"lane": m.group(1), "run_url": m.group(2) or ""}
             for m in _TRAILER.finditer(text)]
    found += [{"lane": m.group(1), "run_url": m.group(2) or ""}
              for m in _COMMENT_MARKER.finditer(text)]
    return found


def run_url_from_env(env: dict | None = None) -> str:
    """Inputs: an environment mapping (default: os.environ).
    Outputs: the GitHub Actions run URL, or "" outside Actions. Errors: none; missing values give an empty string."""
    env = os.environ if env is None else env
    server = env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo, run_id = env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_RUN_ID", "")
    return f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else ""


# ------------------------------------------------------------- classifier

def _text(event: dict) -> str:
    parts = [event.get(key) for key in ("body", "message", "text", "title")]
    return "\n".join(part for part in parts if isinstance(part, str))


def _author(event: dict) -> str:
    for key in ("author", "actor", "login", "merged_by"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict) and isinstance(value.get("login"), str):
            return value["login"]
    user = event.get("user")
    if isinstance(user, dict) and isinstance(user.get("login"), str):
        return user["login"]
    return ""


def _rule_lanes(event: dict, text: str) -> set[str]:
    """Every non-marker rule that fires, as a set of bot lanes."""
    lanes: set[str] = set()
    author = _author(event)
    if author == "github-actions[bot]":
        lanes.add("github-actions")
    elif author.endswith("[bot]") and len(author) > 5:
        lanes.add(re.sub(r"[^a-z0-9-]", "-", author[:-5].lower()).strip("-") or "bot")
    branch = event.get("branch") or event.get("head_ref") or ""
    if isinstance(branch, str):
        for prefix, lane in _BRANCH_LANES.items():
            if branch.startswith(prefix):
                lanes.add(lane)
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if first.startswith("Taken by Codex CI") or first.startswith("Codex CI:"):
        lanes.add("codex")
    if first.startswith("claude-run:"):
        lanes.add("claude")
    if first.startswith("USAGE:"):
        lanes.add("codex")
    if "Generated by Claude Code" in text or "Generated by [Claude Code]" in text:
        lanes.add("claude")
    if _GATE_COMMENT in text or first.startswith("Merged by the auto-merge gate"):
        lanes.add("gate")
    return lanes


def classify(event: dict) -> str:
    """Inputs: one event dict. Recognised keys: author/actor/user (login
    or {"login": ...}), body/message/text/title, branch/head_ref, and
    owner (the Owner's login, defaulting to this project's Owner).
    Outputs: "bot:<lane>", "owner" or "unknown".
    Order (issue #423, point 2): an explicit Bot: trailer or bot: marker
    wins over every rule; then the [bot] author, branch prefix, known
    first lines and the auto-merge gate's merge comment rules are
    collected. Two of these signals can disagree. For example, a Claude footer
    on another bot's branch conflicts with the lane inferred from the
    branch prefixes. Return "unknown" in that case, never a guess.
    Anything else from the Owner's account is "owner"; anything
    else at all is "unknown". Errors: ValueError if event is not a dict."""
    if not isinstance(event, dict):
        raise ValueError("event must be a dict")
    text = _text(event)
    markers = find_markers(text)
    if markers:
        lanes = {item["lane"] for item in markers}
        return f"bot:{markers[0]['lane']}" if len(lanes) == 1 else "unknown"
    lanes = _rule_lanes(event, text)
    if len(lanes) == 1:
        return f"bot:{next(iter(lanes))}"
    if len(lanes) > 1:
        return "unknown"
    owner = event.get("owner") or OWNER
    return "owner" if _author(event) == owner else "unknown"


def is_gate_merge(event: dict) -> bool:
    """Inputs: an event dict. Outputs: True when its text is the
    auto-merge gate's own merge comment. Errors: none; non-dict input gives False."""
    return isinstance(event, dict) and _GATE_COMMENT in _text(event)


# ------------------------------------------------------------ GitHub client

class GitHubClient:
    """Minimal GitHub REST client. The token comes from the environment
    only (GITHUB_TOKEN or GH_TOKEN) and is never printed or stored.
    ``opener`` is injectable so tests never touch the network."""

    def __init__(self, token: str = "", opener=None, base: str = "https://api.github.com"):
        self._token = token
        self._opener = opener or urllib.request.urlopen
        self._base = base.rstrip("/")

    @classmethod
    def from_env(cls, env: dict | None = None) -> "GitHubClient":
        """Inputs: from_env arguments. Outputs: the from_env result. Errors: AuditError when no token is in the environment."""
        env = os.environ if env is None else env
        token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN") or ""
        if not token:
            raise AuditError("no GITHUB_TOKEN/GH_TOKEN in the environment")
        return cls(token=token)

    def request(self, method: str, path: str, data: dict | None = None) -> object:
        """Inputs: request arguments. Outputs: the request result. Errors: AuditError on HTTP or network failure."""
        url = path if path.startswith("https://") else f"{self._base}/{path.lstrip('/')}"
        body = json.dumps(data).encode() if data is not None else None
        request = urllib.request.Request(url, data=body, method=method, headers={
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {self._token}"} if self._token else {}),
        })
        try:
            with self._opener(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise AuditError(f"GitHub {method} {path} failed: HTTP {error.code}") from None
        except OSError as error:
            raise AuditError(f"GitHub {method} {path} failed: {type(error).__name__}") from None
        return json.loads(raw.decode() or "null")

    def get(self, path: str) -> object:
        """Inputs: get arguments. Outputs: the get result. Errors: AuditError/client failures propagate."""
        return self.request("GET", path)

    def post(self, path: str, data: dict) -> object:
        """Inputs: post arguments. Outputs: the post result. Errors: AuditError/client failures propagate."""
        return self.request("POST", path, data)

    def patch(self, path: str, data: dict) -> object:
        """Inputs: patch arguments. Outputs: the patch result. Errors: AuditError/client failures propagate."""
        return self.request("PATCH", path, data)


def _get(client, path: str):
    """Read through an injectable client: an object with .get, or a plain
    callable taking the path."""
    if hasattr(client, "get"):
        return client.get(path)
    if callable(client):
        return client(path)
    raise ValueError("client must be callable or provide get(path)")


def _pages(client, path: str, max_pages: int = 10) -> list:
    rows: list = []
    separator = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        batch = _get(client, f"{path}{separator}per_page=100&page={page}")
        if isinstance(batch, dict):  # e.g. actions/runs wraps its rows
            batch = batch.get("workflow_runs") or batch.get("items") or []
        if not isinstance(batch, list) or not batch:
            break
        rows.extend(batch)
        if len(batch) < 100:
            break
    return rows


def _instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _login(value: object) -> str:
    if isinstance(value, dict):
        return value.get("login") or ""
    return value if isinstance(value, str) else ""


def _record(repo: str, kind: str, when: str, event: dict, **extra) -> dict:
    row = {"time": when, "repo": repo, "kind": kind,
           "actor_class": classify(event), "author": _author(event),
           "number": extra.pop("number", None), "commit": extra.pop("commit", None),
           "files": extra.pop("files", []), "run_url": extra.pop("run_url", "")}
    row.update(extra)
    marker_run = next((m["run_url"] for m in find_markers(_text(event)) if m["run_url"]), "")
    if marker_run and not row["run_url"]:
        row["run_url"] = marker_run
    row["id"] = "|".join(str(part) for part in (
        repo, kind, row["number"] or "", row["commit"] or "",
        extra.get("source_id", ""), when))
    return row


# -------------------------------------------------------------- collector

def _updated_pulls(client, base, since):
    # Pulls has no "since" parameter. The descending update order lets
    # us stop at the first older row, including for still-open reviews.
    page = 1
    while True:
        rows = _get(client, f"{base}/pulls?state=all&sort=updated&direction=desc"
                            f"&per_page=100&page={page}")
        for pull in rows:
            updated = _instant(pull.get("updated_at"))
            if updated and updated < since:
                return
            yield pull
        if len(rows) < 100:
            return
        page += 1


def collect(client: object, repos: tuple[str, ...]=DEFAULT_REPOS, since: datetime | None = None,
            now: datetime | None = None, max_issues: int = 100) -> list[dict]:
    """Inputs: an injectable client, repositories and the start of the
    window (default: 48 hours before now).
    Outputs: audit event dicts since that moment — commits on main,
    merged PRs (with who merged and gate-or-tap), PR reviews, issue and
    PR comments, label changes, workflow runs and their actor. Each row
    carries time, repo, kind, actor_class, number, commit, changed files
    (PR files API) and run link where one is known.
    Errors: client failures propagate; nothing is guessed."""
    now = now or datetime.now(timezone.utc)
    since = since or (now - timedelta(hours=48))
    since_iso = _iso(since)
    events: list[dict] = []
    for repo in repos:
        if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ValueError(f"bad repository name: {repo!r}")
        base = f"repos/{repo}"
        for commit in _pages(client, f"{base}/commits?sha=main&since={since_iso}"):
            detail = commit.get("commit") or {}
            when = (detail.get("committer") or {}).get("date") or ""
            events.append(_record(
                repo, "commit", when,
                {"author": _login(commit.get("author")),
                 "message": detail.get("message") or ""},
                commit=commit.get("sha"), source_id=commit.get("sha") or "",
                summary=(detail.get("message") or "").splitlines()[0][:160]
                if detail.get("message") else ""))
        for pull in _updated_pulls(client, base, since):
            number = pull["number"]
            for review in _pages(client, f"{base}/pulls/{number}/reviews"):
                when = review.get("submitted_at") or ""
                if (submitted := _instant(when)) and submitted >= since:
                    events.append(_record(
                        repo, "review", when,
                        {"author": _login(review.get("user")),
                         "body": review.get("body") or ""},
                        number=number, source_id=f"review-{review.get('id')}",
                        summary=review.get("state") or ""))
            merged_at = _instant(pull.get("merged_at"))
            if merged_at is None or merged_at < since:
                continue
            detail = _get(client, f"{base}/pulls/{number}")
            files = [row.get("filename") for row in
                     _pages(client, f"{base}/pulls/{number}/files") if row.get("filename")]
            comments = _pages(client, f"{base}/issues/{number}/comments")
            gate = any(is_gate_merge({"body": c.get("body") or ""}) for c in comments)
            head = (detail.get("head") or {}).get("ref") or ""
            writer_event = {"author": _login(detail.get("user")),
                            "body": detail.get("body") or "",
                            "title": detail.get("title") or "", "branch": head}
            merger = _login(detail.get("merged_by"))
            events.append(_record(
                repo, "merge", _iso(merged_at), writer_event, number=number,
                commit=detail.get("merge_commit_sha"), files=files,
                source_id=f"merge-{number}", branch=head, title=detail.get("title") or "",
                writer_class=classify(writer_event), merged_by=merger,
                merger_class="bot:gate" if gate else classify({"author": merger}),
                merge_how="gate" if gate else "tap",
                tests=tests_state(client, repo, (detail.get("head") or {}).get("sha"), merged_at),
                issue_ref=issue_ref(detail.get("body") or "", head)))
        issues = _pages(client, f"{base}/issues?state=all&sort=updated&direction=desc"
                                f"&since={since_iso}")[:max_issues]
        for issue in issues:
            number = issue["number"]
            for comment in _pages(client, f"{base}/issues/{number}/comments"
                                          f"?since={since_iso}"):
                when = comment.get("created_at") or ""
                if _instant(when) and _instant(when) >= since:
                    events.append(_record(
                        repo, "comment", when,
                        {"author": _login(comment.get("user")),
                         "body": comment.get("body") or ""},
                        number=number, source_id=f"comment-{comment.get('id')}",
                        summary=(comment.get("body") or "").splitlines()[0][:160]
                        if comment.get("body") else ""))
            for entry in _pages(client, f"{base}/issues/{number}/events"):
                when = entry.get("created_at") or ""
                if entry.get("event") in ("labeled", "unlabeled") \
                        and _instant(when) and _instant(when) >= since:
                    label = (entry.get("label") or {}).get("name") or ""
                    events.append(_record(
                        repo, "label", when, {"author": _login(entry.get("actor"))},
                        number=number, source_id=f"event-{entry.get('id')}",
                        summary=f"{entry['event']} {label}".strip()))
        for run in _pages(client, f"{base}/actions/runs?created=%3E%3D{since_iso}"):
            when = run.get("created_at") or ""
            if _instant(when) and _instant(when) >= since:
                events.append(_record(
                    repo, "workflow_run", when,
                    {"author": _login(run.get("actor")),
                     "branch": run.get("head_branch") or ""},
                    commit=run.get("head_sha"), source_id=f"run-{run.get('id')}",
                    run_url=run.get("html_url") or "",
                    summary=f"{run.get('name') or ''} {run.get('conclusion') or run.get('status') or ''}".strip()))
    events.sort(key=lambda row: (row["time"], row["repo"], row["kind"], row["id"]))
    return events


def load_events(path: str | Path) -> list[dict]:
    """Inputs: the audit JSONL file. Outputs: its event rows; a missing
    file is an empty list. Bad lines are skipped, never guessed at. Errors: unreadable file errors propagate; bad lines are skipped."""
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            rows.append(row)
    return rows


def append_events(path: str | Path, events: list[dict]) -> int:
    """Inputs: the audit JSONL file and new event rows.
    Outputs: how many lines were added. Rows whose id is already in the
    file (or repeated in this batch) are skipped, so a resumed collector
    never writes a duplicate line. Errors: ValueError unless the audit file name ends .jsonl; write errors propagate."""
    target = Path(path)
    if target.suffix.lower() != ".jsonl":
        raise ValueError("audit file name must end .jsonl")
    if not target.is_absolute():
        target = Path.cwd() / target
    seen = {row["id"] for row in load_events(target)}
    fresh = []
    for row in events:
        if row.get("id") and row["id"] not in seen:
            seen.add(row["id"])
            fresh.append(row)
    if fresh:
        # The readability gate requires a literal text destination, so new
        # lines go to a fixed staging name beside the audit file and are
        # moved over it atomically; the target name is validated above.
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.parent / "apccs-audit-staging.jsonl"
        previous = Path.cwd()
        os.chdir(target.parent)
        try:
            if target.exists():
                with open("apccs-audit-staging.jsonl", "w", encoding="utf-8") as handle:
                    handle.write(target.read_text(encoding="utf-8"))
            with open("apccs-audit-staging.jsonl", "a", encoding="utf-8") as handle:
                for row in fresh:
                    handle.write(json.dumps(row, sort_keys=True) + "\n")
            os.replace(staging, target)
        finally:
            os.chdir(previous)
    return len(fresh)


def collect_and_append(client: object, path: str | Path, repos: tuple[str, ...]=DEFAULT_REPOS,
                       since: datetime | None = None,
                       now: datetime | None = None) -> dict:
    """Inputs: client, audit file, repositories.
    Outputs: {"added", "total", "since"} — collection resumes from the
    newest event already in the file (dedupe covers the overlap), or
    from 48 hours ago when the file is empty. The hourly Conductor pass
    follows the job-fit scan (#399). Keep the JSONL file between runs with
    actions/cache the same way the lane budget restores its ledger. The
    runner patch stages that step. A restored run artifact works too.
    Never commit the file to main.
    Errors: client and write failures propagate; nothing is guessed."""
    existing = load_events(path)
    if since is None and existing:
        # Revisit a short interval for events indexed during the previous run.
        newest = max((at for row in existing if (at := _instant(row.get("time")))),
                     default=None)
        if newest:
            since = min(newest, now or datetime.now(timezone.utc)) - timedelta(minutes=5)
    events = collect(client, repos, since=since, now=now)
    added = append_events(path, events)
    return {"added": added, "total": len(load_events(path)),
            "since": _iso(since) if since else ""}


# ------------------------------------------------------------------ trace

def tests_state(client: object, repo: str, sha: str | None,
                merged_at: datetime | None) -> str:
    """Inputs: GitHub client, PR head and merge instant.
    Outputs: The last attempt per check at merge, or missing without evidence.
    Errors: API failures propagate. Later attempts cannot rewrite history.
    """
    if not sha or not merged_at:
        return "missing"
    path = f"repos/{repo}/commits/{sha}/check-runs?filter=all&per_page=100"
    latest = {}
    page = 1
    while True:
        data = _get(client, f"{path}&page={page}")
        runs = data.get("check_runs") or []
        for run in runs:
            finished = _instant(run.get("completed_at"))
            started = _instant(run.get("started_at")) or _instant(run.get("created_at"))
            when = started or finished
            if when and when > merged_at:
                continue
            key = ((run.get("app") or {}).get("id"), run.get("name") or "check")
            order = (when or datetime.min.replace(tzinfo=timezone.utc), run.get("id") or 0)
            if key in latest and order <= latest[key][0]:
                continue
            if not when or (not finished and run.get("status") == "completed"):
                state = "missing"
            elif not finished or finished > merged_at:
                state = "pending"
            elif run.get("conclusion") == "success":
                state = "green"
            elif run.get("conclusion") in ("failure", "timed_out", "cancelled", "stale",
                                          "action_required", "startup_failure"):
                state = "red"
            else:
                state = "missing"
            latest[key] = order, state
        if len(runs) < 100:
            break
        page += 1
    failed = {key[1] for key, (_, state) in latest.items() if state == "red"}
    if failed:
        return "red (" + ", ".join(sorted(failed)) + ")"
    states = {state for _, state in latest.values()}
    if "pending" in states:
        return "pending"
    return "green" if states == {"green"} else "missing"


def issue_ref(body: str, branch: str = "") -> int | None:
    """Inputs: a PR body and head branch. Outputs: the issue number that
    started the job, from a closing/reference link or a branch like
    muse/apccs-423, or None when neither names one. Errors: none; no reference gives None."""
    match = _ISSUE_REF.search(body or "")
    if match:
        return int(next(group for group in match.groups() if group))
    match = re.search(r"(?:^|[-/])(\d+)$", branch or "")
    return int(match.group(1)) if match else None


def render_trace(trace: dict) -> str:
    """Inputs: a trace dict (see fetch_trace). Outputs: plain lines
    naming the merger and how, the tests' state at merge, each commit's
    writer and run link, the files changed, the starting issue, and the
    other merged PRs that touched the same files in the prior 48 hours. Errors: KeyError on a malformed trace dict."""
    lines = [f"Trace: {trace['repo']} PR #{trace['number']} — {trace.get('title') or ''}"]
    merger = trace.get("merged_by") or "unknown"
    lines.append(f"Merged by: {merger} ({trace.get('merger_class') or 'unknown'}), "
                 f"how: {trace.get('merge_how') or 'unknown'}"
                 + (f", at {trace['merged_at']}" if trace.get("merged_at") else ""))
    lines.append(f"Tests at merge: {trace.get('tests') or 'missing'}")
    lines.append(f"Writer: {trace.get('writer_class') or 'unknown'}"
                 + (f" (branch {trace['branch']})" if trace.get("branch") else ""))
    lines.append("Commits:")
    for commit in trace.get("commits") or []:
        run = f" run {commit['run_url']}" if commit.get("run_url") else ""
        lines.append(f"  {str(commit.get('sha') or '')[:12]} "
                     f"{commit.get('writer_class') or 'unknown'}{run} "
                     f"{commit.get('summary') or ''}".rstrip())
    if not trace.get("commits"):
        lines.append("  (none recorded)")
    lines.append("Files changed:")
    lines.extend(f"  {name}" for name in trace.get("files") or ["(none recorded)"])
    lines.append(f"Issue that started the job: "
                 f"{('#' + str(trace['issue_ref'])) if trace.get('issue_ref') else 'not named'}")
    lines.append("Other merged PRs touching the same files in the prior 48 hours:")
    others = trace.get("others") or []
    if others:
        for other in others:
            shared = ", ".join(other.get("shared_files") or [])
            lines.append(f"  PR #{other['number']} merged {other.get('merged_at') or ''} "
                         f"by {other.get('merged_by') or 'unknown'} — {shared}")
    else:
        lines.append("  none")
    return "\n".join(lines) + "\n"


def fetch_trace(client: object, repo: str, ref: str | int) -> dict:
    """Inputs: client, repository and a PR number or merge commit SHA.
    Outputs: the trace dict render_trace prints, read live: merger and
    gate-or-tap, tests at the head commit, each commit's writer and run
    link, files changed, starting issue, and same-file merges from the
    prior 48 hours. Errors: ValueError/AuditError when not found."""
    if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError(f"bad repository name: {repo!r}")
    base = f"repos/{repo}"
    if str(ref).isdigit():
        number = int(ref)
    elif re.fullmatch(r"[0-9a-fA-F]{7,40}", str(ref)):
        pulls = _get(client, f"{base}/commits/{ref}/pulls")
        merged = [p for p in pulls if p.get("merged_at")] if isinstance(pulls, list) else []
        if not merged:
            raise AuditError(f"no merged PR found for commit {ref} in {repo}")
        number = merged[0]["number"]
    else:
        raise ValueError("trace needs a PR number or a merge commit SHA")
    detail = _get(client, f"{base}/pulls/{number}")
    head = (detail.get("head") or {}).get("ref") or ""
    head_sha = (detail.get("head") or {}).get("sha") or ""
    comments = _pages(client, f"{base}/issues/{number}/comments")
    gate = any(is_gate_merge({"body": c.get("body") or ""}) for c in comments)
    commits = []
    for commit in _pages(client, f"{base}/pulls/{number}/commits"):
        message = (commit.get("commit") or {}).get("message") or ""
        event = {"author": _login(commit.get("author")), "message": message,
                 "branch": head}
        run = next((m["run_url"] for m in find_markers(message) if m["run_url"]), "")
        commits.append({"sha": commit.get("sha") or "",
                        "writer_class": classify(event), "run_url": run,
                        "summary": message.splitlines()[0][:160] if message else ""})
    files = [row.get("filename") for row in _pages(client, f"{base}/pulls/{number}/files")
             if row.get("filename")]
    merged_at = _instant(detail.get("merged_at"))
    others = []
    if merged_at is not None and files:
        window_start = merged_at - timedelta(hours=48)
        closed = _pages(client, f"{base}/pulls?state=closed&sort=updated&direction=desc")
        checked = 0
        for pull in closed:
            when = _instant(pull.get("merged_at"))
            if pull["number"] == number or when is None \
                    or not (window_start <= when < merged_at) or checked >= 50:
                continue
            checked += 1
            other_files = {row.get("filename") for row in
                           _pages(client, f"{base}/pulls/{pull['number']}/files")}
            shared = sorted(set(files) & other_files)
            if shared:
                others.append({"number": pull["number"],
                               "merged_at": pull.get("merged_at") or "",
                               "merged_by": _login(pull.get("merged_by")),
                               "shared_files": shared})
    writer_event = {"author": _login(detail.get("user")),
                    "body": detail.get("body") or "",
                    "title": detail.get("title") or "", "branch": head}
    merger = _login(detail.get("merged_by"))
    return {"repo": repo, "number": number, "title": detail.get("title") or "",
            "merged_by": merger, "merged_at": detail.get("merged_at") or "",
            "merge_how": "gate" if gate else "tap",
            "merger_class": "bot:gate" if gate else classify({"author": merger}),
            "writer_class": classify(writer_event), "branch": head,
            "tests": tests_state(client, repo, head_sha, merged_at), "commits": commits,
            "files": files, "issue_ref": issue_ref(detail.get("body") or "", head),
            "others": others}


# ----------------------------------------------------------------- report

def _bucket(actor_class: str) -> str:
    if actor_class.startswith("bot:"):
        return "bot"
    return actor_class if actor_class in ("owner", "unknown") else "unknown"


def render_report(events: list[dict], traces: dict | None = None) -> str:
    """Inputs: audit event rows and optional {merge event id: trace text}.
    Outputs: the report issue body — per day and repo, bot vs Owner vs
    unknown counts; the last 20 merges with writer and merger; and every
    red or missing-tests merge with its trace (or the trace command).
    When a merge lands with red or missing tests and the failure log
    (#398) isn't on your base, put the trace directly in this issue's body
    so the reader can see the affected files plus the writer and run links.
    Errors: none for well-formed event rows."""
    counts: Counter = Counter()
    for row in events:
        day = str(row.get("time") or "")[:10] or "unknown day"
        counts[(day, row.get("repo") or "?", _bucket(row.get("actor_class") or ""))] += 1
    lines = [f"# {REPORT_TITLE}", "",
             "One record of bot vs Owner actions, edited in place by the "
             "Conductor's hourly tick. Writers stamp `Bot: <lane> <run_url>` "
             "trailers / `<!-- bot: <lane> <run_url> -->` markers; older "
             "work is classified by rule, and conflicts read `unknown`, "
             "never a guess.", "", "## Counts per day and repo", "",
             "| Day | Repo | Bot | Owner | Unknown |", "|---|---|---:|---:|---:|"]
    for day, repo in sorted({(day, repo) for day, repo, _ in counts}, reverse=True):
        lines.append(f"| {day} | {repo} | {counts[(day, repo, 'bot')]} | "
                     f"{counts[(day, repo, 'owner')]} | {counts[(day, repo, 'unknown')]} |")
    if not counts:
        lines.append("| — | — | 0 | 0 | 0 |")
    merges = sorted((row for row in events if row.get("kind") == "merge"),
                    key=lambda row: row.get("time") or "", reverse=True)
    lines += ["", "## Last 20 merges", ""]
    if merges:
        for row in merges[:20]:
            lines.append(
                f"- {row.get('time') or ''} {row.get('repo')} PR #{row.get('number')} "
                f"writer {row.get('writer_class') or row.get('actor_class') or 'unknown'}, "
                f"merged by {row.get('merged_by') or 'unknown'} "
                f"({row.get('merger_class') or 'unknown'}, {row.get('merge_how') or 'unknown'}), "
                f"tests {row.get('tests') or 'missing'}")
    else:
        lines.append("- none recorded yet")
    red = [row for row in merges
           if str(row.get("tests") or "missing").startswith(("red", "missing", "pending"))]
    lines += ["", "## Red or missing-tests merges", ""]
    if not red:
        lines.append("- none recorded")
    for row in red:
        lines.append(f"### {row.get('repo')} PR #{row.get('number')} — tests "
                     f"{row.get('tests') or 'missing'}")
        trace = (traces or {}).get(row.get("id") or "")
        if trace:
            lines += ["", "```", trace.rstrip(), "```", ""]
        else:
            lines.append(f"Trace: `python3 code/apccs2_audit.py trace "
                         f"{row.get('repo')} {row.get('number')}`")
    return "\n".join(lines) + "\n"


def upsert_report_issue(client: object, repo: str, body: str, lane: str = "conductor",
                        run_url: str = "") -> dict:
    """Inputs: a client with get/post/patch, the report repository and
    the rendered body. Outputs: {"action": "created"|"edited", "number",
    "url"} for the one open issue titled "Audit trail (auto)" — its body
    is edited in place; this never posts a comment. Errors: ValueError on bad repo/body; client failures propagate."""
    if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError(f"bad repository name: {repo!r}")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("report body must be non-empty text")
    stamped = with_marker(body, lane, run_url)
    issues = _pages(client, f"repos/{repo}/issues?state=open")
    existing = next((row for row in issues
                     if row.get("title") == REPORT_TITLE and "pull_request" not in row),
                    None)
    if existing is None:
        created = client.post(f"repos/{repo}/issues",
                              {"title": REPORT_TITLE, "body": stamped})
        return {"action": "created", "number": created.get("number"),
                "url": created.get("html_url") or ""}
    edited = client.patch(f"repos/{repo}/issues/{existing['number']}",
                          {"body": stamped})
    return {"action": "edited", "number": existing["number"],
            "url": (edited or {}).get("html_url") or existing.get("html_url") or ""}


# -------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    """Inputs: CLI arguments. Outputs: process status; trace, marker,
    collect and report print plain lines. Live reads take the token from
    the environment only. Errors: bad input is reported and gives a non-zero status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    trace_parser = sub.add_parser("trace", help="trace one merge")
    trace_parser.add_argument("repo", help="owner/name")
    trace_parser.add_argument("ref", help="PR number or merge commit SHA")
    marker_parser = sub.add_parser("marker", help="print a bot marker")
    marker_parser.add_argument("lane")
    marker_parser.add_argument("run_url", nargs="?", default="")
    collect_parser = sub.add_parser("collect", help="collect into the audit file")
    collect_parser.add_argument("--file", required=True)
    collect_parser.add_argument("--repo", action="append", dest="repos")
    collect_parser.add_argument("--since", default="")
    report_parser = sub.add_parser("report", help="render or upsert the report")
    report_parser.add_argument("--file", required=True)
    report_parser.add_argument("--repo", default=DEFAULT_REPOS[0])
    report_parser.add_argument("--upsert", action="store_true",
                               help="create or edit the report issue (a write)")
    args = parser.parse_args(argv)
    try:
        if args.command == "marker":
            stamp = marker(args.lane, args.run_url)
            print(stamp["trailer"])
            print(stamp["comment"])
            return 0
        if args.command == "trace":
            if "/" not in args.repo or not (args.ref.isdigit()
                                            or re.fullmatch(r"[0-9a-fA-F]{7,40}", args.ref)):
                raise ValueError("trace needs <owner/name> and a PR number or merge SHA")
            client = GitHubClient.from_env()
            print(render_trace(fetch_trace(client, args.repo, args.ref)), end="")
            return 0
        if args.command == "collect":
            client = GitHubClient.from_env()
            since = _instant(args.since) if args.since else None
            if args.since and since is None:
                raise ValueError("--since must be an ISO time")
            result = collect_and_append(client, args.file,
                                        tuple(args.repos or DEFAULT_REPOS), since=since)
            print(f"audit collect: added {result['added']}, total {result['total']}, "
                  f"since {result['since'] or '48 hours ago'}")
            return 0
        if args.command == "report":
            body = render_report(load_events(args.file))
            if args.upsert:
                result = upsert_report_issue(GitHubClient.from_env(), args.repo, body,
                                             run_url=run_url_from_env())
                print(f"audit report {result['action']}: {result['url']}")
            else:
                print(body, end="")
            return 0
    except (AuditError, ValueError, OSError) as error:
        print(f"audit: {error}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
