"""APCCS Batch MC-A3: Mission Control local server and phone start.

Inputs: a config dictionary (paths and context), request dictionaries shaped like the MCP door's
({path, method, client_ip, headers}), saved GitHub REST replies and the text of the phone script.
Outputs: response dictionaries {http_status, headers, body}, a local server on 127.0.0.1, a GitHub
cache dictionary, a cache freshness dictionary and a script check dictionary.
Errors: ValueError with a code and a plain-language detail for refused input; the request
handler never raises, it answers with an HTTP status instead.

Phase 1 is read-only: nothing here changes a file. The server only ever listens on 127.0.0.1.
Standard library only; this module makes no outgoing network calls.
"""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
from pathlib import Path
import re
import threading
from typing import Any

from apccs_events import build_mission_snapshot
from apccs_mcp import handle_apccs_mcp_request
from apccs_mission_web import WEB_FILES

SNAPSHOT_PATH = "/api/mission/snapshot"
ALLOWED_HOSTS = ("127.0.0.1", "localhost")
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 65536
CONTENT_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json; charset=utf-8",
    "sw.js": "text/javascript; charset=utf-8",
    "icon.svg": "image/svg+xml",
}
REQUIRED_CONFIG_TEXT = ("repo_root", "status_path", "chain_path", "github_cache_path")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
CACHE_STATES = ("FRESH", "STALE", "MISSING", "BAD")
PULL_STATES = ("open", "closed")
TOKEN_LOOKING = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")
TOKEN_NAME = "APCCS_GITHUB_READ_TOKEN"


def _error(code: str, detail: str) -> ValueError:
    """Inputs: error code and detail text. Outputs: ValueError to raise. Errors: none."""
    return ValueError(code + ": " + detail)


def _parse_time(value: Any, label: str) -> datetime:
    """Inputs: ISO 8601 text with an offset and a label. Outputs: UTC datetime.

    Errors: ValueError when the text is not a real time or has no time zone.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise _error("OFF_SHAPE_TIME", label + " is not an ISO 8601 time") from error
    else:
        raise _error("OFF_SHAPE_TIME", label + " must be text or a time")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _error("NAIVE_TIME", label + " has no time zone")
    return parsed.astimezone(timezone.utc)


def _response(status: int, body: Any, content_type: str = "application/json", extra: dict | None = None) -> dict:
    """Inputs: HTTP status, body, content type, extra headers. Outputs: a response dictionary. Errors: none."""
    headers = {"Content-Type": content_type, "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
    headers.update(extra or {})
    return {"http_status": status, "headers": headers, "body": body}


def _blocked(status: int, reason: str, extra: dict | None = None) -> dict:
    """Inputs: HTTP status, plain reason, extra headers. Outputs: a BLOCKED response. Errors: none."""
    return _response(status, {"status": "BLOCKED", "reason": reason}, extra=extra)


def _config_problem(config: Any) -> str | None:
    """Inputs: the config. Outputs: a plain problem line, or None when the config is usable. Errors: none."""
    if not isinstance(config, dict):
        return "config must be a dictionary"
    for key in REQUIRED_CONFIG_TEXT:
        value = config.get(key)
        if not isinstance(value, (str, Path)) or not str(value).strip():
            return "config needs " + key
    if not isinstance(config.get("agent_map", {}), dict):
        return "config agent_map must be a dictionary"
    return None


def _web_dir(config: dict) -> Path:
    """Inputs: the config. Outputs: the folder holding the six web files. Errors: none."""
    return Path(config.get("web_dir") or Path(config["repo_root"]) / "web" / "mission")


def _unsafe_path(path: str) -> bool:
    """Inputs: a request path. Outputs: True for dot-dot, absolute, backslash, encoded or control text.

    Errors: none.
    """
    lowered = path.casefold()
    return (".." in path or "\\" in path or "//" in path or "%" in path or "\x00" in path
            or any(ord(char) < 32 for char in path) or "%2e" in lowered or "%2f" in lowered
            or not path.startswith("/"))


def _serve_file(config: dict, path: str) -> dict:
    """Inputs: the config and a GET path. Outputs: the file response, or 400, 403 or 404.

    Errors: none raised. Only the six named files inside the web folder are ever served, and a
    symlink or a file that resolves outside the folder is refused.
    """
    if _unsafe_path(path):
        return _blocked(400, "unsafe path refused")
    name = "index.html" if path == "/" else path[1:]
    if name not in WEB_FILES:
        return _blocked(404, "not found")
    folder = _web_dir(config)
    target = folder / name
    try:
        if target.is_symlink() or folder.is_symlink():
            return _blocked(403, "symlinks are refused")
        if not target.is_file():
            return _blocked(404, "not found")
        if target.resolve().parent != folder.resolve():
            return _blocked(403, "file is outside the web folder")
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return _blocked(404, "not found")
    return _response(200, text, CONTENT_TYPES[name])


def _snapshot_response(config: dict, now: datetime) -> dict:
    """Inputs: the config and the current time. Outputs: the snapshot response (MC-A301 rule 3).

    Errors: none raised; a refused source becomes a 500 with the plain reason. The cache age line is
    added to the snapshot's warnings and its SHA-256 is worked out again over everything else.
    """
    lease = config.get("lease_minutes", 30)
    try:
        snapshot = build_mission_snapshot(str(config["chain_path"]), str(config["status_path"]),
                                          str(config["github_cache_path"]), config.get("agent_map", {}),
                                          now, lease)
        cache = check_github_cache(config["github_cache_path"], now, config.get("max_age_minutes", 10))
    except ValueError as error:
        return _blocked(500, "snapshot refused: " + str(error))
    age = cache["age_minutes"]
    line = "github cache " + cache["status"] + (" (" + str(age) + " minutes old)" if age is not None else "")
    snapshot["sources"]["warnings"] = list(snapshot["sources"]["warnings"]) + [line]
    snapshot["sources"]["github_cache"] = cache
    body = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    body["snapshot_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return _response(200, body)


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """MC-A301: answer one request from the Mission Control screen or an MCP client.

    Inputs: the config (repo_root, status_path, chain_path, github_cache_path, agent_map and
    optional web_dir, open_prs, commit_sha, code_version, lease_minutes, max_age_minutes), a request
    {path, method, client_ip, headers} and an optional time with a time zone.
    Outputs: {http_status, headers, body}. GET / and GET /<file> serve the six web files,
    GET /api/mission/snapshot gives the snapshot, /mcp and /api/<tool> go unchanged to
    handle_apccs_mcp_request, other paths give 404 and other methods give 405.
    Errors: none raised; bad input gives 400, 403, 404, 405 or 500. Nothing here changes a file.
    """
    problem = _config_problem(config)
    if problem:
        return _blocked(500, problem)
    if not isinstance(request_dict, dict) or not isinstance(request_dict.get("path"), str):
        return _blocked(400, "request needs a text path")
    try:
        moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    except ValueError:
        return _blocked(400, "now must be a time with a time zone")
    path = request_dict["path"]
    method = str(request_dict.get("method", "")).upper()
    if path == "/mcp" or path.startswith("/api/") and path != SNAPSHOT_PATH:
        if _unsafe_path(path):
            return _blocked(400, "unsafe path refused")
        headers = request_dict.get("headers", {})
        return handle_apccs_mcp_request(
            config["repo_root"], config["status_path"], config["chain_path"], request_dict,
            headers if isinstance(headers, dict) else {}, list(config.get("open_prs", [])),
            str(config.get("commit_sha", "unknown")), str(config.get("code_version", "mission-a3")),
            config.get("rate_state"), now=moment)
    if method != "GET":
        return _blocked(405, "this server only answers GET (and POST to /mcp)", {"Allow": "GET"})
    if path == SNAPSHOT_PATH:
        return _snapshot_response(config, moment)
    return _serve_file(config, path)


def _send_response(handler: BaseHTTPRequestHandler, response: dict) -> None:
    """Inputs: a request handler and a response dictionary. Outputs: none (the reply goes to the client).

    Errors: OSError if the client has gone away. The body may be None, bytes, text or JSON-ready.
    """
    body = response["body"]
    if body is None:
        data = b""
    elif isinstance(body, bytes):
        data = body
    elif isinstance(body, str):
        data = body.encode("utf-8")
    else:
        data = json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    handler.send_response(response["http_status"])
    for name, value in response["headers"].items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.connection.sendall(data)


def _answer_request(handler: BaseHTTPRequestHandler, config: dict) -> None:
    """Inputs: a request handler and the config. Outputs: none; the answer from MC-A301 is sent.

    Errors: OSError if the client has gone away. A body over 64 KB is refused with 413.
    """
    body = None
    length = handler.headers.get("Content-Length")
    if length and length.isdigit():
        size = int(length)
        if size > MAX_BODY_BYTES:
            _send_response(handler, _blocked(413, "request body too large"))
            return
        body = handler.rfile.read(size).decode("utf-8", "replace")
    request = {"path": handler.path, "method": handler.command, "client_ip": handler.client_address[0],
               "headers": dict(handler.headers.items())}
    if body is not None:
        request["body"] = body
    _send_response(handler, handle_mission_request(config, request))


def _stay_quiet(handler: BaseHTTPRequestHandler, message_format: str, *arguments: Any) -> None:
    """Inputs: a request handler and a log line. Outputs: none; request lines are never logged. Errors: none."""
    return None


def _make_handler(config: dict) -> type:
    """Inputs: the config. Outputs: a request handler class that passes every request to MC-A301.

    Errors: none. One method per HTTP verb is added by name, all calling the same function.
    """
    methods = {"do_" + verb: (lambda handler: _answer_request(handler, config))
               for verb in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")}
    methods["log_message"] = _stay_quiet
    return type("MissionHandler", (BaseHTTPRequestHandler,), methods)


def run_mission_server(config: dict, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                       ready_event: threading.Event | None = None) -> None:
    """MC-A302: run the Mission Control server until shutdown or keyboard interrupt.

    Inputs: the config, a host (only 127.0.0.1 or localhost), a port (0 picks a free one) and an
    optional Event. Outputs: none. Before serving, the Event gets two attributes, server_port (the
    port really used) and server (so a caller can call server.shutdown()), and is then set.
    Errors: ValueError for any other host or a bad config; the server is never opened first.
    """
    if host not in ALLOWED_HOSTS:
        raise _error("HOST_REFUSED", "the server only listens on 127.0.0.1 or localhost")
    problem = _config_problem(config)
    if problem:
        raise _error("BAD_CONFIG", problem)
    if type(port) is not int or not 0 <= port <= 65535:
        raise _error("BAD_PORT", "port must be a whole number from 0 to 65535")
    server = ThreadingHTTPServer((host, port), _make_handler(config))
    server.daemon_threads = True
    try:
        if ready_event is not None:
            ready_event.server_port = server.server_address[1]  # type: ignore[attr-defined]
            ready_event.server = server  # type: ignore[attr-defined]
            ready_event.set()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _load_pulls(pulls_json_text: Any) -> list:
    """Inputs: the saved pulls reply text. Outputs: the list of pull dictionaries. Errors: ValueError."""
    if not isinstance(pulls_json_text, str):
        raise _error("OFF_SHAPE_REPLY", "the pulls reply must be text")
    try:
        pulls = json.loads(pulls_json_text)
    except ValueError as error:
        raise _error("INVALID_JSON", "the pulls reply is not valid JSON") from error
    if not isinstance(pulls, list):
        raise _error("OFF_SHAPE_REPLY", "the pulls reply must be a list")
    for pull in pulls:
        if not isinstance(pull, dict) or type(pull.get("number")) is not int or pull["number"] < 1:
            raise _error("OFF_SHAPE_REPLY", "each pull needs a positive whole number")
    return pulls


def list_open_pr_numbers(pulls_json_text: str) -> list:
    """MC-A303: the numbers of the open pulls in a saved GitHub pulls reply, smallest first.

    Inputs: the reply text. Outputs: a list of whole numbers. Errors: ValueError for malformed JSON
    or a pull without a positive whole number.
    """
    return sorted(pull["number"] for pull in _load_pulls(pulls_json_text) if pull.get("state") == "open")


def _login(entry: Any, what: str) -> str:
    """Inputs: a GitHub user object and what it belongs to. Outputs: the login text. Errors: ValueError."""
    if not isinstance(entry, dict) or not isinstance(entry.get("login"), str) or not entry["login"].strip():
        raise _error("OFF_SHAPE_REPLY", what + " needs a user login")
    return entry["login"]


def _time_text(value: Any, label: str) -> str:
    """Inputs: a time and a label. Outputs: UTC text ending in Z. Errors: ValueError."""
    return _parse_time(value, label).strftime(TIME_FORMAT)


def _reviews_for(number: int, saved: Any) -> list:
    """Inputs: a pull number and its saved reviews reply (text or list). Outputs: cache reviews. Errors: ValueError."""
    if saved is None:
        return []
    if isinstance(saved, str):
        try:
            saved = json.loads(saved)
        except ValueError as error:
            raise _error("INVALID_JSON", "the reviews reply of pull " + str(number) + " is not valid JSON") from error
    if not isinstance(saved, list):
        raise _error("OFF_SHAPE_REPLY", "the reviews of pull " + str(number) + " must be a list")
    reviews = []
    for review in saved:
        if not isinstance(review, dict) or not isinstance(review.get("state"), str):
            raise _error("OFF_SHAPE_REPLY", "a review of pull " + str(number) + " is off shape")
        if review["state"] == "PENDING":
            continue
        reviews.append({"reviewer": _login(review.get("user"), "a review of pull " + str(number)),
                        "state": review["state"],
                        "submitted_at": _time_text(review.get("submitted_at"), "submitted_at")})
    return reviews


def build_github_cache(pulls_json_text: str, reviews_by_pr: dict, fetched_at: Any) -> dict:
    """MC-A303: turn saved GitHub REST replies into the cache format MC-A101 reads.

    Inputs: the saved pulls reply text, a dictionary from pull number to that pull's saved reviews
    reply (text or list; a pull with none gets no reviews) and a fetched_at time with a time zone.
    Outputs: {"fetched_at", "pulls": [{number, title, author, state, created_at, merged_at,
    head_ref, reviews: [{reviewer, state, submitted_at}]}]}. Only those fields are kept; headers,
    tokens and everything else in the replies are dropped.
    Errors: ValueError for malformed JSON, missing fields or a fetched_at without a time zone.
    """
    stamp = _time_text(fetched_at, "fetched_at")
    if not isinstance(reviews_by_pr, dict):
        raise _error("OFF_SHAPE_REPLY", "reviews_by_pr must be a dictionary")
    pulls = []
    for pull in _load_pulls(pulls_json_text):
        number = pull["number"]
        for key in ("title", "state", "created_at"):
            if not isinstance(pull.get(key), str):
                raise _error("OFF_SHAPE_REPLY", "pull " + str(number) + " needs " + key)
        head = pull.get("head")
        if not isinstance(head, dict) or not isinstance(head.get("ref"), str):
            raise _error("OFF_SHAPE_REPLY", "pull " + str(number) + " needs head.ref")
        merged = pull.get("merged_at")
        saved = reviews_by_pr.get(number, reviews_by_pr.get(str(number)))
        pulls.append({
            "number": number, "title": pull["title"], "author": _login(pull.get("user"), "pull " + str(number)),
            "state": pull["state"], "created_at": _time_text(pull["created_at"], "created_at"),
            "merged_at": None if merged is None else _time_text(merged, "merged_at"),
            "head_ref": head["ref"], "reviews": _reviews_for(number, saved),
        })
    return {"fetched_at": stamp, "pulls": pulls}


def check_github_cache(cache_path: Any, now: Any, max_age_minutes: float = 10) -> dict:
    """MC-A304: say how old the saved GitHub data is.

    Inputs: the cache file path, a time with a time zone and the age limit in minutes.
    Outputs: {"status": "FRESH" | "STALE" | "MISSING" | "BAD", "age_minutes": whole minutes or None}.
    A missing file is MISSING, an unreadable file or one with a bad fetched_at is BAD, and a cache
    older than the limit is STALE. Errors: ValueError for a now without a time zone or a limit below 1.
    """
    current = _parse_time(now, "now")
    if isinstance(max_age_minutes, bool) or not isinstance(max_age_minutes, (int, float)) or max_age_minutes < 1:
        raise _error("BAD_LIMIT", "max_age_minutes must be at least 1")
    try:
        path = Path(cache_path)
        if not path.is_file():
            return {"status": "MISSING", "age_minutes": None}
        cache = json.loads(path.read_text(encoding="utf-8"))
        fetched = _parse_time(cache["fetched_at"], "fetched_at")
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return {"status": "BAD", "age_minutes": None}
    age = max(0, int((current - fetched).total_seconds() // 60))
    return {"status": "FRESH" if age <= max_age_minutes else "STALE", "age_minutes": age}


def check_phone_script(script_text: str) -> dict:
    """MC-A305: check the Termux start script against the Phase 1 rules.

    Inputs: the script text. Outputs: {"status": "PASS" | "FAIL", "problems": [...]}, one plain line
    per broken rule: the token must never be printed, logged or written, set -x is never used, no
    token-looking literal may appear, and every curl must use --fail.
    Errors: none raised; text that is not a string fails.
    """
    if not isinstance(script_text, str) or not script_text.strip():
        return {"status": "FAIL", "problems": ["the script text is empty or not text"]}
    problems = []
    for number, raw in enumerate(script_text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if re.search(r"\bset\s+-[a-zA-Z]*x|\bset\s+-o\s+xtrace|sh\s+-x\b", line):
            problems.append("line " + str(number) + ": turns on command tracing (set -x)")
        if TOKEN_LOOKING.search(line):
            problems.append("line " + str(number) + ": contains a token-looking literal")
        mentions_token = TOKEN_NAME in line
        if mentions_token and re.search(r"\b(echo|printf|cat|tee|logger)\b", line) \
                and not re.search(r"\[\s+(-n|-z)\s+\"?\$\{?" + TOKEN_NAME, line):
            problems.append("line " + str(number) + ": prints or logs the token")
        if mentions_token and re.search(r">>?\s*\S", re.sub(r"2>\s*/dev/null|>\s*/dev/null|2>&1", "", line)):
            problems.append("line " + str(number) + ": writes the token to a file")
        if re.search(r"\bcurl\b", line) and not re.search(r"--fail\b", line):
            problems.append("line " + str(number) + ": curl without --fail")
    return {"status": "FAIL" if problems else "PASS", "problems": problems}


if __name__ == "__main__":
    _settings_path = Path.home() / ".apccs_mission.json"
    _settings = json.loads(_settings_path.read_text(encoding="utf-8"))
    run_mission_server(_settings, port=int(_settings.get("port", DEFAULT_PORT)))


# GitHub data and cache for the phone dashboard.
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
import subprocess
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

OWNER = "someonee12345678-hue"
REPOS = ("apccs", "uclrcde", "Opencode-", "deepseek-phone-bridge", "workflows")
REFRESH = timedelta(minutes=5)
LANES = ("waiting", "builder", "research", "phone", "folder", "models", "owner", "architect", "pulls")
FAILED = {"error", "failed", "failure", "timed_out", "action_required", "cancelled",
          "startup_failure", "stale"}
WAITING = re.compile(
    r"\b(?:waiting (?:on|for) (?:the )?owner|(?:needs?|awaiting) (?:the )?owner"
    r"(?:'s approval| approval| input| action)?|owner action required)\b", re.I)
DIAGNOSTIC = re.compile(r"\b(app_version|provider|model_pick|model_label)\b[`*]*\s*[:=]\s*([^\n]+)", re.I)
TOKEN_PATTERN = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")


class GitHubUnavailable(Exception):
    """A source failed without exposing credentials or response contents."""


class GitHubAccessDenied(GitHubUnavailable):
    """The source could be private or require different permissions."""


class GitHub:
    def __init__(self):
        self.token = os.environ.get("APCCS_GITHUB_READ_TOKEN")
        self.env = {key: value for key, value in os.environ.items()
                    if key not in {"APCCS_GITHUB_READ_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
                                   "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_DEBUG"}}
        self.env["GH_PROMPT_DISABLED"] = "1"
        try:
            self.cli("/user")
        except GitHubUnavailable:
            self.mode = "token" if self.token else "public"
        else:
            self.mode = "cli"

    def cli(self, endpoint: str) -> dict | list:
        """Inputs: A relative API endpoint.
        Outputs: decoded JSON.
        Errors: unavailable CLI or GitHub reply.
        """
        try:
            reply = subprocess.run(
                ["gh", "api", "--hostname", "github.com", endpoint],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=12, check=False,
            )
            if reply.returncode:
                if re.search(r"\bHTTP (401|403|404)\b", reply.stderr) and "rate limit" not in reply.stderr.lower():
                    raise GitHubAccessDenied
                raise GitHubUnavailable
            return json.loads(reply.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise GitHubUnavailable from None

    def get(self, endpoint: str) -> dict | list:
        """Inputs: A relative API endpoint.
        Outputs: decoded JSON.
        Errors: unavailable GitHub reply.
        """
        if self.mode == "cli":
            return self.cli(endpoint)
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "APCCS-Mission-Control"}
        request = Request("https://api.github.com" + endpoint, headers=headers)
        if self.mode == "token":
            request.add_unredirected_header("Authorization", "Bearer " + self.token)
        try:
            with urlopen(request, timeout=12) as reply:
                return json.load(reply)
        except HTTPError as error:
            if error.code in (401, 403, 404) and error.headers.get("X-RateLimit-Remaining") != "0":
                raise GitHubAccessDenied from None
            raise GitHubUnavailable from None
        except (OSError, ValueError):
            raise GitHubUnavailable from None

    def clean(self, text: str) -> str:
        """Inputs: Display text.
        Outputs: text with credential strings removed.
        Errors: none.
        """
        if self.token:
            text = text.replace(self.token, "[redacted]")
        return TOKEN_PATTERN.sub("[redacted]", text)


def pages(github: GitHub, endpoint: str, key: str | None = None, limit: int | None = None) -> list:
    """Inputs: GitHub access, endpoint, optional list key and count.
    Outputs: records.
    Errors: bad replies.
    """
    separator = "&" if "?" in endpoint else "?"
    size = min(100, limit) if limit else 100
    number = 1
    items = []
    while True:
        result = github.get(f"{endpoint}{separator}per_page={size}&page={number}")
        if key and isinstance(result, dict):
            result = result.get(key)
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise GitHubUnavailable
        items.extend(result)
        if len(result) < size or (limit and len(items) >= limit):
            return items[:limit]
        number += 1


def timestamp(value: object) -> datetime | None:
    """Inputs: An ISO time.
    Outputs: UTC time or None.
    Errors: none.
    """
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def labels(issue: dict) -> set[str]:
    """Inputs: An issue record.
    Outputs: lowercase label names.
    Errors: none for a GitHub issue.
    """
    return {label["name"].casefold() for label in issue.get("labels", [])
            if isinstance(label, dict) and isinstance(label.get("name"), str)}


def row(repo: str, item: dict, state: str, details: list | None = None) -> dict:
    """Inputs: Repository and item metadata.
    Outputs: a display row.
    Errors: invalid item ID.
    """
    number = item.get("number") or item.get("id")
    if type(number) is not int or number < 1:
        raise GitHubUnavailable
    kind = "pull" if "head" in item or "draft" in item else "issues"
    if "run_number" in item:
        kind = "actions/runs"
    return {"repo": repo, "title": str(item.get("title") or item.get("display_title") or item.get("name") or ""),
            "path": f"/{OWNER}/{repo}/{kind}/{number}", "number": number,
            "created_at": item.get("created_at"), "at": item.get("updated_at") or item.get("created_at"),
            "state": state, "details": details or []}


def checks(github: GitHub, base: str, pull: dict) -> str:
    """Inputs: GitHub access and a pull request.
    Outputs: a checks summary.
    Errors: unavailable checks are labelled.
    """
    sha = (pull.get("head") or {}).get("sha", "")
    if not re.fullmatch(r"[a-fA-F0-9]{40,64}", sha):
        return "Checks unavailable"
    try:
        runs = pages(github, f"{base}/commits/{sha}/check-runs", "check_runs")
        statuses = pages(github, f"{base}/commits/{sha}/statuses")
    except GitHubUnavailable:
        return "Checks unavailable"
    latest = {}
    for status in statuses:
        latest.setdefault(status.get("context"), status.get("state"))
    states = set(latest.values())
    states.update(run.get("conclusion") or run.get("status") for run in runs)
    if states & FAILED:
        return "Checks failed"
    if states & {"pending", "queued", "in_progress", "requested", "waiting", None}:
        return "Checks pending"
    if states & {"success", "neutral", "skipped"}:
        return "Checks passed"
    if states:
        return "Checks unavailable"
    return "No checks"


def builder_state(issue: dict, comments: list, pulls: list) -> str:
    """Inputs: An issue, its comments and pulls.
    Outputs: a builder state.
    Errors: malformed identifiers.
    """
    body = "\n".join([str(issue.get("body") or ""), *(str(comment.get("body") or "") for comment in comments)])
    linked = [pull for pull in pulls if
              re.search(rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+"
                        rf"(?:{re.escape(OWNER)}/apccs)?#{issue['number']}\b", pull.get("body") or "", re.I)
              or re.search(rf"/apccs/pull/{pull['number']}\b", body, re.I)
              or (pull.get("head") or {}).get("ref") == f"codex-ci/{issue['number']}"]
    issue_labels = labels(issue)
    if any(pull.get("merged_at") for pull in linked) or issue_labels & {"merged", "codex-merged"}:
        return "Merged"
    if any(pull.get("state") == "open" for pull in linked) or issue_labels & {"pr opened", "pr-opened", "codex-pr-opened"}:
        return "PR opened"
    if issue.get("state") == "closed":
        return "Closed"
    if issue.get("assignees") or issue_labels & {"taken", "codex-taken", "in-progress", "in progress"}:
        return "Taken"
    if re.search(r"(?im)^\s*(?:status:\s*)?(?:taken|claimed)\b", body):
        return "Taken"
    return "Queued"


def phone_result(issue: dict, comments: list) -> tuple[dict, bool, str]:
    """Inputs: An issue and its comments.
    Outputs: row, waiting flag and full result.
    Errors: malformed identifiers.
    """
    result, result_time = "", None
    closed = issue.get("state") == "closed"
    fallback = ("", None)
    waiting = bool(WAITING.search(issue.get("title", "") + "\n" + (issue.get("body") or "")))
    for comment in comments:
        body = (comment.get("body") or "").strip()
        if body:
            comment_time = comment.get("updated_at") or comment.get("created_at")
            fallback = (body, comment_time)
            if re.search(r"\b(result|completed|failed|error|bench(?:mark)?|waiting)\b", body, re.I):
                result, result_time = fallback
        if WAITING.search(body):
            waiting = True
        elif re.search(r"(?im)^\s*(?:status:\s*)?(?:completed|resumed|done|success)\b", body):
            waiting = False
    if closed and not result:
        result, result_time = fallback
    waiting = waiting and not closed
    first = result.splitlines()[0] if result else ""
    state = "Waiting for you" if waiting else ("Closed" if closed else "Open")
    if re.search(r"\b(failed|failure|error)\b", first, re.I) and not waiting:
        state = "Error"
    entry = row("workflows", issue, state, [first] if first else [])
    if result_time:
        entry["at"] = max(filter(None, [entry["at"], result_time]))
    return entry, waiting, result


def diagnostics(issue: dict, comments: list) -> dict:
    """Inputs: A Folder Agent issue and comments.
    Outputs: a diagnostic row.
    Errors: malformed identifiers.
    """
    fields = {}
    events = []
    event_time = None
    for item in [issue, *comments]:
        body = item.get("body") or ""
        fenced = re.search(r"```(?:json)?\s*(\{[\s\S]+?\})\s*```", body, re.I)
        try:
            payload = json.loads(fenced.group(1) if fenced else body)
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        for name, value in DIAGNOSTIC.findall(body):
            fields[name.casefold()] = value.strip(" `*")
        for name in ("app_version", "provider", "model_pick", "model_label"):
            if name in payload:
                fields[name] = str(payload[name])
        reported = payload.get("events", payload.get("last_events", payload.get("last_3_events")))
        if isinstance(reported, list):
            events = [event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)
                      for event in reported[-3:]]
            event_time = item.get("updated_at") or item.get("created_at")
        elif body.strip():
            lines = body.splitlines()
            for index, line in enumerate(lines):
                if re.match(r"^\s*#*\s*(?:last (?:3|three) )?events?\s*:", line, re.I):
                    events = [line.split(":", 1)[1].strip(), *lines[index + 1:]]
                    events = [event.strip(" -`") for event in events if event.strip(" -`")][-3:]
                    event_time = item.get("updated_at") or item.get("created_at")
                    break
    details = [f"{name} · {fields.get(name, 'Unavailable')}"
               for name in ("app_version", "provider", "model_pick", "model_label")]
    details.extend(events)
    state = "Error" if events and re.search(r"\b(error|failed|failure)\b", events[-1], re.I) else "Reported"
    entry = row("deepseek-phone-bridge", issue, state, details)
    if event_time:
        entry["at"] = event_time
    return entry


def collect_repo(github: GitHub, repo: str) -> dict:
    """Inputs: GitHub access and repository.
    Outputs: source-specific lanes.
    Errors: unavailable or malformed data.
    """
    base = f"/repos/{OWNER}/{repo}"
    lanes = {key: [] for key in LANES}

    def comments(issue: dict) -> list:
        """Inputs: A GitHub issue.
        Outputs: its comments.
        Errors: unavailable or malformed data.
        """
        if not issue.get("comments"):
            return []
        return pages(github, f"{base}/issues/{issue['number']}/comments")

    pulls = pages(github, f"{base}/pulls?state={'all' if repo in ('apccs', 'Opencode-') else 'open'}")
    for pull in pulls:
        open_for_review = pull.get("state") == "open" and not pull.get("draft")
        if open_for_review or repo == "Opencode-":
            state = checks(github, base, pull) if open_for_review else (
                "Merged" if pull.get("merged_at") else "Draft" if pull.get("draft") else "Closed")
            entry = row(repo, pull, state)
            if open_for_review:
                lanes["waiting"].append(entry)
            if repo == "Opencode-":
                lanes["research"].append(entry)
        if pull.get("merged_at"):
            lanes["owner"].append(dict(row(repo, pull, "Merged"), at=pull["merged_at"]))
        if open_for_review or repo in ("apccs", "Opencode-"):
            state = (state if open_for_review else "Merged" if pull.get("merged_at")
                     else "Draft" if pull.get("draft") else "Closed")
            lanes["pulls"].append(row(repo, pull, state))

    if repo == "apccs":
        issues = pages(github, base + "/issues?state=all&labels=codex-ci")
        for issue in issues:
            if "pull_request" in issue:
                continue
            lanes["builder"].append(row(repo, issue, builder_state(issue, comments(issue), pulls)))
            lanes["architect"].append(dict(row(repo, issue, "Filed"), at=issue.get("created_at")))
    elif repo == "Opencode-":
        issues = pages(github, base + "/issues?state=all")
        for issue in issues:
            if "pull_request" in issue:
                continue
            if "oc-queue" in labels(issue):
                lanes["research"].append(row(repo, issue, issue.get("state", "")))
                lanes["architect"].append(dict(row(repo, issue, "Filed"), at=issue.get("created_at")))
            if issue.get("title", "").casefold().startswith("laptop qwen4 bench"):
                saved = comments(issue)
                body = next((comment.get("body") for comment in reversed(saved) if comment.get("body")),
                            issue.get("body"))
                lanes["models"].append(row(repo, issue, issue.get("state", ""), (body or "").splitlines()))
    elif repo == "workflows":
        try:
            runs = pages(github, base + "/actions/workflows/codex-ci.yml/runs", "workflow_runs", limit=5)
        except GitHubUnavailable as error:
            lanes["run_problem"] = ("sign-in required" if github.mode == "public" else "access unavailable"
                                    ) if isinstance(error, GitHubAccessDenied) else "offline"
        else:
            lanes["builder"].extend(row(repo, run, run.get("conclusion") or run.get("status", "Unknown"))
                                    for run in runs)
        issues = pages(github, base + "/issues?state=all&labels=phone-job&sort=created&direction=desc")
        for issue in issues:
            if "pull_request" in issue:
                continue
            entry, waiting, result = phone_result(issue, comments(issue))
            lanes["phone"].append(entry)
            if waiting:
                lanes["waiting"].append(entry)
            if result and re.search(r"\bqwen[ -]?4\b", issue.get("title", "") + "\n" + result, re.I):
                lanes["models"].append(dict(entry, details=result.splitlines()))
    elif repo == "deepseek-phone-bridge":
        issue = github.get(base + "/issues/116")
        if not isinstance(issue, dict):
            raise GitHubUnavailable
        lanes["folder"].append(diagnostics(issue, comments(issue)))
    return lanes


def sort_time(item: dict, field: str) -> datetime:
    """Inputs: A row and time field.
    Outputs: sortable UTC time.
    Errors: none.
    """
    return timestamp(item.get(field)) or datetime.min.replace(tzinfo=timezone.utc)


def build_dashboard(sources: dict, mode: str) -> dict:
    """Inputs: Repository results and access mode.
    Outputs: dashboard JSON data.
    Errors: malformed rows.
    """
    lanes = {key: [] for key in LANES}
    for source in sources.values():
        for key in lanes:
            lanes[key].extend(source.get("lanes", {}).get(key, []))
    for entries in lanes.values():
        entries.sort(key=lambda item: sort_time(item, "at"), reverse=True)
    lanes["waiting"].sort(key=lambda item: sort_time(item, "created_at"), reverse=True)
    activity = {key: entries[0] for key, entries in lanes.items() if entries}
    lanes["phone"].sort(key=lambda item: sort_time(item, "created_at"), reverse=True)
    lanes["phone"] = lanes["phone"][:5]
    latest_models = [item for repo in ("workflows", "Opencode-")
                     for item in [row for row in lanes["models"] if row["repo"] == repo][:5]]
    lanes["models"] = sorted(latest_models, key=lambda item: sort_time(item, "at"), reverse=True)
    for key in ("owner", "architect", "pulls"):
        lanes[key] = lanes[key][:5]
    stamps = [source["as_of"] for source in sources.values() if source.get("as_of")]
    return {"as_of": min(stamps, default=None), "access": mode,
            "sources": {repo: {key: value for key, value in source.items() if key != "lanes"}
                        for repo, source in sources.items()},
            "lanes": lanes, "activity": activity}


class Dashboard:
    def __init__(self, cache_path, client_factory=GitHub):
        self.path = Path(cache_path).with_name("mission-v2.json")
        self.client_factory = client_factory
        self.lock = Lock()
        self.attempt = None
        self.mode = "unknown"
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("sources"), dict):
                raise ValueError
            self.sources = {repo: source for repo, source in saved["sources"].items()
                            if repo in REPOS and isinstance(source, dict)
                            and self.valid_source(source)}
            self.mode = saved.get("access", "unknown")
            self.attempt = timestamp(saved.get("attempt"))
        except (OSError, ValueError):
            self.sources = {}

    @staticmethod
    def valid_source(source: dict) -> bool:
        """Inputs: A cached source.
        Outputs: whether it has valid lane and timestamp structure.
        Errors: none.
        """
        lanes = source.get("lanes", {})
        return (isinstance(lanes, dict)
                and all(key in LANES and isinstance(items, list)
                        and all(isinstance(item, dict) and isinstance(item.get("repo"), str)
                                for item in items) for key, items in lanes.items())
                and (not source.get("as_of") or timestamp(source["as_of"]) is not None))

    def get(self, now: datetime, force: bool = False) -> dict:
        """Inputs: Current time and refresh flag.
        Outputs: a dashboard snapshot.
        Errors: source failures use cache.
        """
        with self.lock:
            if self.attempt and now <= self.attempt:
                return build_dashboard(self.sources, self.mode)
            if not force and self.attempt and now - self.attempt < REFRESH:
                return build_dashboard(self.sources, self.mode)
            github = self.client_factory()
            stamp = now.isoformat()
            self.mode = github.mode

            def refresh(repo: str) -> dict:
                """Inputs: A repository name.
                Outputs: lanes or cache with a source status.
                Errors: none for source failures.
                """
                try:
                    data = collect_repo(github, repo)
                    run_problem = data.pop("run_problem", None)
                    cleaned = json.loads(github.clean(json.dumps(data, ensure_ascii=False)))
                    source = {"as_of": stamp, "status": "live", "lanes": cleaned, "access": github.mode}
                    if run_problem:
                        source["run_problem"] = run_problem
                        previous = self.sources.get(repo, {})
                        if run_problem == "offline" and previous.get("as_of"):
                            cleaned["builder"] = previous.get("lanes", {}).get("builder", [])
                            source["as_of"] = previous["as_of"]
                    return source
                except (GitHubUnavailable, KeyError, TypeError, ValueError) as error:
                    status = ("sign-in required" if github.mode == "public" else "access unavailable"
                              ) if isinstance(error, GitHubAccessDenied) else "offline"
                    if status == "sign-in required":
                        return {"status": status}
                    return dict(self.sources.get(repo, {}), status=status)

            with ThreadPoolExecutor(max_workers=len(REPOS)) as executor:
                self.sources = dict(zip(REPOS, executor.map(refresh, REPOS)))
            self.attempt = now
            self.cache()
            return build_dashboard(self.sources, self.mode)

    def cache(self) -> None:
        """Inputs: The last refresh results.
        Outputs: a local JSON file.
        Errors: unwritable storage leaves data in memory.
        """
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"sources": self.sources, "access": self.mode,
                                  "attempt": self.attempt.isoformat()})
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                    suffix=".json", delete=False) as handle:
                temporary = Path(handle.name)
                try:
                    print(payload, file=handle)
                    handle.flush()
                    os.replace(temporary, self.path)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError:
            return


# The dashboard and the original snapshot have separate cache formats and routes.

_MISSION_V1_REQUEST = handle_mission_request
DASHBOARD_PATH = "/api/mission/dashboard"
DASHBOARD_ASSETS = {"demo.html": CONTENT_TYPES["index.html"],
                    "dashboard.js": CONTENT_TYPES["app.js"]}


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: server config, a request record and optional request time.
    Outputs: a dashboard, asset, legacy reply or HTTP refusal. Errors: none for invalid requests.
    """
    if not isinstance(request_dict, dict):
        return _MISSION_V1_REQUEST(config, request_dict, now)
    path = request_dict.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        return _MISSION_V1_REQUEST(config, request_dict, now)
    if path in ("/?demo=1", "/index.html?demo=1", "/demo.html?demo=1"):
        return _MISSION_V1_REQUEST(config, dict(request_dict, path="/"), now)
    asset = path[1:]
    if asset not in DASHBOARD_ASSETS and path not in (DASHBOARD_PATH, DASHBOARD_PATH + "?refresh=1"):
        return _MISSION_V1_REQUEST(config, request_dict, now)
    problem = _config_problem(config)
    if problem:
        return _blocked(500, problem)
    if str(request_dict.get("method", "")).upper() != "GET":
        return _blocked(405, "this route only answers GET", {"Allow": "GET"})
    if asset in DASHBOARD_ASSETS:
        folder = _web_dir(config)
        target = folder / asset
        try:
            if folder.is_symlink() or target.is_symlink() or target.resolve().parent != folder.resolve():
                return _blocked(403, "unsafe file")
            return _response(200, target.read_text(encoding="utf-8"), DASHBOARD_ASSETS[asset])
        except (OSError, UnicodeError):
            return _blocked(404, "not found")
    headers = request_dict.get("headers", {})
    host = ""
    if isinstance(headers, dict):
        host = next((value for key, value in headers.items() if str(key).casefold() == "host"), "")
    if not isinstance(host, str) or (host and not re.fullmatch(
            r"(?:127\.0\.0\.1|localhost)(?::[0-9]+)?", host, re.I)):
        return _blocked(403, "dashboard requires a loopback Host")
    dashboard = config.get("dashboard")
    if dashboard is None:
        return _blocked(503, "dashboard source is unavailable")
    try:
        moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    except ValueError:
        return _blocked(400, "now must be a time with a time zone")
    used = config.get("dashboard_used")
    if used is not None:
        used.set()
    return _response(200, dashboard.get(moment, force=path.endswith("?refresh=1")),
                     extra={"Cache-Control": "no-store"})


def start_mission_dashboard() -> None:
    """Inputs: optional settings in the home directory. Outputs: a loopback server.
    Errors: invalid settings and server startup failures.
    """
    root = Path(__file__).resolve().parent.parent
    cache = Path.home() / ".cache" / "apccs"
    settings = {"repo_root": root, "chain_path": cache / "chain.jsonl",
                "status_path": cache / "status.jsonl", "github_cache_path": cache / "github.json"}
    settings_path = Path.home() / ".apccs_mission.json"
    if settings_path.is_file():
        settings.update(json.loads(settings_path.read_text(encoding="utf-8")))
    dashboard = Dashboard(settings["github_cache_path"])
    settings["dashboard"] = dashboard
    stopped = threading.Event()
    used = threading.Event()
    settings["dashboard_used"] = used

    def refresh_dashboard() -> None:
        """Inputs: dashboard and events. Outputs: periodic cache refreshes after the first live view.
        Errors: handled by the cache.
        """
        used.wait()
        while not stopped.wait(REFRESH.total_seconds()):
            dashboard.get(datetime.now(timezone.utc))

    refresher = threading.Thread(target=refresh_dashboard, name="mission-dashboard-refresh", daemon=True)
    refresher.start()
    try:
        run_mission_server(settings, port=int(settings.get("port", DEFAULT_PORT)))
    finally:
        stopped.set()
        used.set()


# Mission Control screens. Keep the snapshot and v2 API compatible for existing clients.
from collections.abc import Iterable
import hmac
import secrets
from urllib.parse import parse_qs

from apccs_status import _append_record

PROJECTS = (*REPOS, "omniguide", "corolla-obd")
SCREENS_PATH = "/api/mission/screens"
APPROVAL_PATH = "/api/mission/approval"
SESSION_PATH = "/api/mission/session"
BUILDERS = {"codex-ci": "ChatGPT", "opencode": "OpenCode", "muse": "Muse"}


def approval_card(github: GitHub, entry: dict, pull: dict) -> dict:
    """Inputs: GitHub, a waiting row and its pull request.
    Outputs: the approval card metadata. Errors: unavailable file data prompts review.
    """
    base = f"/repos/{OWNER}/{entry['repo']}/pulls/{entry['number']}"
    head = pull.get("head") or {}
    count = None
    review = entry["repo"] == "deepseek-phone-bridge"
    try:
        detail = github.get(base)
        count = detail.get("changed_files") if isinstance(detail, dict) else None
        if not review:
            for file in pages(github, base + "/files"):
                for name in (file.get("filename"), file.get("previous_filename")):
                    if isinstance(name, str) and (name.startswith(".github/workflows/")
                                                 or name == "phone/phone_runner.py"):
                        review = True
    except GitHubUnavailable:
        review = True
    return dict(entry, changed_files=count, review=review, head=head.get("sha"),
                builder=BUILDERS.get(str(head.get("ref", "")).partition("/")[0], "Unknown builder"),
                held="hold" in labels(pull))


def log_rows(lines: Iterable[str], source: str) -> list:
    """Inputs: JSONL lines and a source name.
    Outputs: display rows. Errors: malformed records are skipped.
    """
    rows = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or not timestamp(record.get("time")):
            continue
        if source == "Action":
            repo, number = record.get("repo"), record.get("pr")
            action, state = record.get("action"), record.get("result")
            if repo not in PROJECTS or action not in ("merge", "hold"):
                continue
            title = action.capitalize()
        else:
            repo, number = "Opencode-", record.get("issue")
            state = record.get("event")
            if state not in ("granted", "refused", "finished"):
                continue
            title = "Termux access"
        if type(number) is not int or number < 1 or not isinstance(state, str):
            continue
        details = []
        for label in ("reason", "exit_code", "duration"):
            value = record.get(label)
            if isinstance(value, (str, int, float)):
                details.append(TOKEN_PATTERN.sub("[redacted]", f"{label} · {value}"))
        rows.append({"repo": repo, "title": f"{title} #{number}", "state": TOKEN_PATTERN.sub("[redacted]", state),
                     "at": record["time"], "source": source, "details": details})
    return rows


def termux_access_path() -> Path:
    """Inputs: the running bridge process, when visible, and the home directory.
    Outputs: the phone runner's access log path. Errors: inaccessible processes use the default.
    """
    home = Path.home()
    folder = home / "storage/shared/code_requests"
    try:
        processes = sorted((path for path in Path("/proc").iterdir() if path.name.isdigit()),
                           key=lambda path: int(path.name))
    except OSError:
        processes = []
    for process in processes:
        try:
            args = (process / "cmdline").read_bytes().decode(errors="replace").rstrip("\0").split("\0")
        except OSError:
            continue
        if not any(arg.endswith("deepseek-github-bridge/bridge.py") for arg in args):
            continue
        for index, arg in enumerate(args):
            if arg == "--input" and index + 1 < len(args) and args[index + 1]:
                return Path(args[index + 1]).expanduser() / "bot-access-log.jsonl"
            if arg.startswith("--input=") and arg[8:]:
                return Path(arg[8:]).expanduser() / "bot-access-log.jsonl"
        break
    return folder / "bot-access-log.jsonl"


def read_screen_log(path: Path, source: str) -> tuple[list, bool]:
    """Inputs: the local log path and source name. Outputs: rows and availability.
    Errors: a read failure is returned as unavailable.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return log_rows(lines, source), True
    except FileNotFoundError:
        return [], source == "Action"
    except OSError:
        return [], False


class ScreenGitHub:
    """Collect pulls and phone result details while reusing the dashboard lanes."""

    def __init__(self, github: GitHub, repo: str) -> None:
        self.github = github
        self.mode = github.mode
        self.base = f"/repos/{OWNER}/{repo}"
        self.pulls = []
        self.phone_issues = []
        self.phone_comments = {}

    def get(self, endpoint: str) -> dict | list:
        """Inputs: a v2 GitHub endpoint. Outputs: its payload, with pulls and phone jobs retained.
        Errors: GitHubUnavailable when the upstream API fails.
        """
        if endpoint.startswith(self.base + "/pulls?"):
            endpoint = re.sub(r"state=open\b", "state=all", endpoint, count=1)
            result = self.github.get(endpoint)
            if isinstance(result, list):
                self.pulls.extend(result)
            return result
        result = self.github.get(endpoint)
        if self.base.endswith("/workflows") and isinstance(result, list):
            if endpoint.startswith(self.base + "/issues?") and "labels=phone-job" in endpoint:
                self.phone_issues.extend(item for item in result if "pull_request" not in item)
            match = re.fullmatch(re.escape(self.base) + r"/issues/(\d+)/comments\?.*", endpoint)
            if match:
                self.phone_comments.setdefault(int(match[1]), []).extend(result)
        return result


def collect_screen_repo(github: GitHub, repo: str) -> dict:
    """Inputs: GitHub and a project name. Outputs: lanes, pull counts and log rows.
    Errors: GitHubUnavailable when required repository data cannot be read.
    """
    client = ScreenGitHub(github, repo)
    lanes = collect_repo(client, repo)
    pull_map = {pull["number"]: pull for pull in client.pulls}
    lanes["waiting"] = [
        approval_card(github, entry, pull_map[entry["number"]]) if "/pull/" in entry["path"] else entry
        for entry in lanes["waiting"]
    ]
    merged = sorted(lanes["owner"], key=lambda item: sort_time(item, "at"), reverse=True)
    workflow_logs = []
    base = client.base
    for resource, key, source, date_field in (
        ("actions/runs", "workflow_runs", "Workflow run", "updated_at"),
        ("releases", None, "Release", "published_at"),
    ):
        try:
            for item in pages(github, f"{base}/{resource}", key, limit=50):
                if not timestamp(item.get(date_field)):
                    continue
                if source == "Release":
                    if item.get("draft"):
                        continue
                    entry = {"repo": repo, "title": item.get("name") or item.get("tag_name") or "Release",
                             "state": "Published", "details": []}
                else:
                    entry = row(repo, item, item.get("conclusion") or item.get("status", "Unknown"))
                apk = bool(re.search(r"\bapk\b", f"{item.get('name')} {item.get('path')}", re.I))
                workflow_logs.append(dict(entry, at=item[date_field], source=source,
                                          milestone=source == "Release" or (apk and entry["state"] == "success")))
        except GitHubUnavailable:
            lanes["run_problem"] = "Some workflow or release history is unavailable"
    logs = [dict(entry, source="Merge", milestone=True) for entry in merged]
    for issue in client.phone_issues:
        entry, _, result = phone_result(issue, client.phone_comments.get(issue["number"], []))
        apk = re.search(r"\bapk\b", entry["title"] + "\n" + result, re.I)
        built = re.search(r"\b(?:success(?:ful|fully)?|completed|built)\b", result, re.I)
        logs.append(dict(entry, source="Phone job", details=result.splitlines(),
                         milestone=bool(apk and built and entry["state"] not in ("Error", "Waiting for you"))))
    logs.extend(workflow_logs)
    return {"lanes": lanes, "open_count": sum(pull.get("state") == "open" for pull in client.pulls),
            "merged": merged[:20], "logs": logs}


def project_snapshot(sources: dict, project: str, local_logs: list) -> dict:
    """Inputs: repository data, an optional project and local logs.
    Outputs: filtered lanes and activity with project totals. Errors: ValueError for an unknown project.
    """
    if project and project not in PROJECTS:
        raise ValueError("Unknown project")
    selected = {repo: source for repo, source in sources.items() if not project or repo == project}
    lanes = {key: [] for key in LANES}
    for source in selected.values():
        for key in lanes:
            lanes[key].extend(source.get("lanes", {}).get(key, []))
    for key, entries in lanes.items():
        entries.sort(key=lambda item: sort_time(item, "created_at" if key == "waiting" else "at"), reverse=True)
    activity = {key: entries[0] for key, entries in lanes.items() if entries}
    for key in ("phone", "owner", "architect", "pulls"):
        lanes[key] = lanes[key][:5]
    logs = [entry for entry in local_logs if not project or entry["repo"] == project]
    for source in selected.values():
        logs.extend(source.get("logs", []))
    logs.sort(key=lambda item: sort_time(item, "at"), reverse=True)
    return {"lanes": lanes, "logs": logs, "project": project,
            "sources": {repo: {key: source[key] for key in ("status", "as_of") if key in source}
                        for repo, source in selected.items()},
            "as_of": min((source["as_of"] for source in selected.values() if source.get("as_of")), default=None),
            "activity": activity,
            "projects": {repo: {key: sources.get(repo, {}).get(key) for key in ("open_count", "merged")}
                         for repo in PROJECTS}}


class MissionScreens:
    def __init__(self, config: dict) -> None:
        self.lock = Lock()
        self.action_lock = Lock()
        self.secret = secrets.token_bytes(32)
        self.factory = config.get("screens_client_factory", GitHub)
        self.actions = Path(config.get("actions_path", Path.home() / ".apccs_mission/actions.jsonl"))
        self.access_path = config.get("termux_access_path")
        self.sources = {}
        self.attempt = None
        self.access = "unknown"

    def issue_session(self, now: datetime) -> str:
        """Inputs: current time. Outputs: a new signed browser session token. Errors: none."""
        payload = f"{int(now.timestamp())}.{secrets.token_urlsafe(24)}"
        return payload + "." + hmac.digest(self.secret, payload.encode(), "sha256").hex()

    def valid_session(self, token: str, now: datetime) -> bool:
        """Inputs: token and current time. Outputs: whether the signature and age are valid. Errors: none."""
        if not re.fullmatch(r"[0-9]{1,12}\.[\w-]{32}\.[a-f0-9]{64}", token, re.ASCII):
            return False
        payload, signature = token.rsplit(".", 1)
        age = now.timestamp() - int(payload.partition(".")[0])
        return 0 <= age < 86400 and hmac.compare_digest(
            signature, hmac.digest(self.secret, payload.encode(), "sha256").hex())

    def get(self, now: datetime, project: str, force: bool) -> dict:
        """Inputs: current time, project and refresh flag. Outputs: a filtered screen snapshot.
        Errors: source failures use cached lanes when available.
        """
        with self.lock:
            if self.attempt is None or (now > self.attempt and (force or now - self.attempt >= REFRESH)):
                github = self.factory()
                self.access = github.mode

                def refresh(repo: str) -> dict:
                    """Inputs: project name. Outputs: live or cached source data.
                    Errors: repository failures are represented in the source status.
                    """
                    try:
                        source = json.loads(github.clean(json.dumps(collect_screen_repo(github, repo))))
                        status = source["lanes"].pop("run_problem", None)
                        source.update(as_of=now.isoformat(), status=status or "live")
                        return source
                    except GitHubAccessDenied:
                        return {"status": "sign-in required" if github.mode == "public" else "access unavailable"}
                    except (GitHubUnavailable, ValueError, TypeError, KeyError):
                        return dict(self.sources.get(repo, {}), status="offline")

                with ThreadPoolExecutor(max_workers=len(PROJECTS)) as workers:
                    self.sources = dict(zip(PROJECTS, workers.map(refresh, PROJECTS)))
                self.attempt = now
            actions, action_ok = read_screen_log(self.actions, "Action")
            access_path = Path(self.access_path) if self.access_path else termux_access_path()
            access, access_ok = read_screen_log(access_path, "Termux")
            result = project_snapshot(self.sources, project, actions + access)
            result.update(access=self.access, log_sources={"Action": action_ok, "Termux": access_ok})
            return result

    def act(self, action: str, repo: str, number: int, head: str, now: datetime) -> dict:
        """Inputs: a validated action, pull request, confirmed head and current time.
        Outputs: the action result after appending an audit row. Errors: CLI and audit failures become HTTP errors.
        """
        target = f"{OWNER}/{repo}"
        base = f"/repos/{target}"
        record = {"time": now.isoformat(), "repo": repo, "pr": number, "action": action}
        status, result = 502, "GitHub CLI action failed"
        with self.action_lock:
            try:
                self.actions.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                destination = self.actions if self.actions.exists() else self.actions.parent
                if (self.actions.is_symlink() or (self.actions.exists() and not self.actions.is_file())
                        or not os.access(destination, os.W_OK)):
                    return _blocked(500, "Action log unavailable")
                try:
                    github = self.factory()
                    if github.mode != "cli":
                        raise GitHubUnavailable
                    pull = github.get(f"{base}/pulls/{number}")
                    current_head = (pull.get("head") or {}).get("sha")
                    if pull.get("state") != "open" or pull.get("draft"):
                        status, result = 409, "Pull request is no longer ready for approval"
                    elif current_head != head:
                        status, result = 409, "Pull request changed. Refresh and review it again"
                    else:
                        state = checks(github, base, pull) if action == "merge" else ""
                        if state in ("Checks failed", "Checks unavailable"):
                            status, result = 409, state
                        else:
                            args = ["gh", "pr", "merge" if action == "merge" else "edit",
                                    str(number), "--repo", target]
                            args += (["--squash", "--match-head-commit", head] if action == "merge"
                                     else ["--add-label", "hold"])
                            env = dict(github.env, GH_HOST="github.com")
                            def run_cli(command: list) -> bool:
                                """Inputs: gh argument list. Outputs: success status.
                                Errors: OSError or TimeoutExpired when gh cannot finish.
                                """
                                return subprocess.run(command, stdin=subprocess.DEVNULL,
                                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                      env=env, timeout=25).returncode == 0
                            success = run_cli(args)
                            if not success and action == "hold" and run_cli(
                                    ["gh", "label", "create", "hold", "--repo", target]):
                                success = run_cli(args)
                            if success:
                                status, result = 200, "Merge accepted by GitHub" if action == "merge" else "Held"
                except (GitHubUnavailable, OSError, subprocess.TimeoutExpired, AttributeError, TypeError):
                    pass
                _append_record(self.actions, dict(record, result=result))
            except (OSError, ValueError):
                return _blocked(500, "Action log unavailable. Check GitHub before retrying")
        if status == 200:
            with self.lock:
                self.attempt = None
        return _response(status, {"result": result}, extra={"Cache-Control": "no-store"})


_SCREENS_PREVIOUS_REQUEST = handle_mission_request
_SCREENS_PREVIOUS_RUN = run_mission_server


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: server configuration, an HTTP request and optional time.
    Outputs: a screen or legacy response. Errors: invalid requests receive HTTP refusals.
    """
    raw = request_dict.get("path") if isinstance(request_dict, dict) else None
    route = raw.partition("?")[0] if isinstance(raw, str) else None
    if route not in (SCREENS_PATH, SESSION_PATH, APPROVAL_PATH):
        response = _SCREENS_PREVIOUS_REQUEST(config, request_dict, now)
        if route in ("/", "/index.html", "/demo.html"):
            response["headers"]["X-Frame-Options"] = "DENY"
        return response
    headers = request_dict.get("headers")
    headers = {str(key).casefold(): value for key, value in headers.items()} if isinstance(headers, dict) else {}
    host = headers.get("host", "")
    if (request_dict.get("client_ip") != "127.0.0.1" or not isinstance(host, str)
            or not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]+)?", host, re.I)
            or headers.get("origin", f"http://{host}") != f"http://{host}"):
        return _blocked(403, "Loopback requests only")
    path, _, query = raw.partition("?")
    method = "POST" if path == APPROVAL_PATH else "GET"
    if request_dict.get("method") != method:
        return _blocked(405, "Method refused", {"Allow": method})
    screens = config.get("screens") if isinstance(config, dict) else None
    if screens is None:
        return _blocked(503, "Mission Control screens are unavailable")
    try:
        moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
        params = parse_qs(query, keep_blank_values=True, max_num_fields=4)
    except ValueError:
        return _blocked(400, "Invalid request")
    if "demo" in params:
        return _blocked(400, "Demo runs in the browser")
    no_store = {"Cache-Control": "no-store"}
    if path == SESSION_PATH:
        return _response(200, {"token": screens.issue_session(moment)}, extra=no_store)
    if path == SCREENS_PATH:
        project = params.get("project", [""])[0]
        if project and project not in PROJECTS:
            return _blocked(400, "Unknown project")
        return _response(200, screens.get(moment, project, params.get("refresh") == ["1"]), extra=no_store)
    token = headers.get("x-mission-session")
    if not isinstance(token, str) or not screens.valid_session(token, moment):
        return _blocked(403, "Mission Control session required")
    try:
        body = json.loads(request_dict.get("body", ""))
    except (TypeError, ValueError):
        return _blocked(400, "Invalid action")
    if not isinstance(body, dict):
        return _blocked(400, "Invalid action")
    action, repo, number, head = (body.get(key) for key in ("action", "repo", "pr", "head"))
    if (action not in ("merge", "hold") or repo not in PROJECTS or type(number) is not int
            or not 0 < number <= 2147483647 or not isinstance(head, str)
            or not re.fullmatch(r"[a-fA-F0-9]{40,64}", head)):
        return _blocked(400, "Invalid action")
    return screens.act(action, repo, number, head, moment)


def run_mission_server(config: dict, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                       ready_event: threading.Event | None = None) -> None:
    """Inputs: server configuration, bind address, port and optional ready event.
    Outputs: a running loopback server. Errors: invalid config or socket setup failures.
    """
    if isinstance(config, dict) and config.get("dashboard") is not None and "screens" not in config:
        config = dict(config, screens=MissionScreens(config))
    _SCREENS_PREVIOUS_RUN(config, host, port, ready_event)


# Bots uses the screens session and action log shared with the approval controls.
from apccs2_mission_bots import (
    classify_failure, load_workers, recorded_time, route_task,
    suggest_tasks, worker_status,
)

BOTS_PATH = "/api/mission/bots"
BOT_START_PATH = BOTS_PATH + "/start"
BOT_ROUTE_PATH = BOTS_PATH + "/route"
BOT_MUSE_PATH = BOTS_PATH + "/muse"
BOT_WORKFLOW = f"{OWNER}/workflows"
BOT_RUNS = f"/repos/{BOT_WORKFLOW}/actions/workflows/codex-ci.yml/runs"
_CODEX_OUT = re.compile(r"^\s*USAGE:\s*Codex OUT\s*·\s*resets\s+(.+)$", re.I | re.M)


def _bot_task(issue: dict, kind: str) -> dict:
    return {"number": issue["number"], "title": issue["title"], "kind": kind}


def _bot_queue(github, repo, label):
    endpoint = f"/repos/{OWNER}/{repo}/issues?state=open&labels={label}&sort=created&direction=asc"
    return [issue for issue in pages(github, endpoint) if "pull_request" not in issue]


class MissionBots:
    def __init__(self, screens, config):
        self.screens = screens
        self.muse_path = Path(config.get("muse_cards_path", screens.actions.with_name("muse_cards.jsonl")))
        self.workers = load_workers(config.get("workers_path"))
        self.lock = Lock()
        self.snapshot = {}
        self.refreshed = None
        self.code_decisions = 0
        self.decisions = 0
        self.last_start = None

    def collect(self, now: datetime, force: bool = False) -> dict:
        """Inputs: time and refresh flag. Outputs: a live or cached snapshot. Errors: failed sources are marked."""
        with self.lock:
            if self.refreshed is not None and not force and now - self.refreshed < REFRESH:
                return self.snapshot
            self.snapshot = self._collect(now)
            self.refreshed = now
            return self.snapshot

    def _collect(self, now):
        github = self.screens.factory()
        workers = {worker["id"]: dict(worker) for worker in self.workers}
        codex = workers["codex"]
        queues, problems, failures, signals = {}, {}, [], []
        workflow_next = None
        for lane, repo, label, kind in (
            ("codex", "apccs", "codex-ci", "code"), ("opencode", "Opencode-", "oc-queue", "research")
        ):
            try:
                issues = _bot_queue(github, repo, label)
                active = {"taken", "codex-taken", "oc-taken", "in-progress", "in progress",
                          "pr opened", "pr-opened", "codex-pr-opened", "hold", "blocked"}
                queues[lane] = [_bot_task(issue, kind) for issue in issues
                                if not issue.get("assignees") and not labels(issue) & active]
                if any(labels(issue) & {"taken", "codex-taken", "oc-taken", "in-progress", "in progress"}
                       for issue in issues):
                    workers[lane]["status"] = "busy"
                recent_activity = [timestamp(issue.get("updated_at")) for issue in issues
                                   if labels(issue) & active and timestamp(issue.get("updated_at"))]
                if recent_activity and lane != "codex":
                    workers[lane]["last_used"] = max(recent_activity).isoformat()
                if lane == "codex":
                    workflow_next = min((issue["number"] for issue in issues
                                         if "codex-taken" not in labels(issue)), default=None)
                    recent = sorted(issues, key=lambda item: sort_time(item, "updated_at"), reverse=True)
                    for issue in recent[:12]:
                        if issue.get("comments"):
                            for comment in pages(github, f"/repos/{OWNER}/apccs/issues/{issue['number']}/comments"):
                                at = timestamp(comment.get("created_at"))
                                body = comment.get("body") or ""
                                if at and _CODEX_OUT.search(body):
                                    signals.append((at, body))
                                if at and classify_failure(body or "unknown")["cause"] in ("usage", "sign_in"):
                                    failures.append(dict(classify_failure(body), title=issue["title"],
                                                         at=at.isoformat(), repo="apccs"))
            except (GitHubUnavailable, KeyError, TypeError, ValueError):
                queues.pop(lane, None)
                problems[lane] = "Queue unavailable"
        try:
            cards = self._muse_cards()
            suggest_tasks([], {"muse": cards}, now)
            queues["muse"] = cards
        except FileNotFoundError:
            queues["muse"] = []
        except (OSError, ValueError):
            problems["muse"] = "Muse cards could not be read"

        try:
            runs = pages(github, BOT_RUNS, "workflow_runs", limit=8)
        except GitHubUnavailable:
            runs = []
            problems["runs"] = "Codex workflow status unavailable"
        busy = any(run.get("status") in ("queued", "in_progress", "waiting", "pending", "requested")
                   for run in runs)
        completed = [run for run in runs if timestamp(run.get("updated_at")) and run.get("status") == "completed"]
        if completed:
            codex["last_used"] = max(timestamp(run["updated_at"]) for run in completed).isoformat()
        latest_success = max((timestamp(run["updated_at"]) for run in completed
                              if run.get("conclusion") == "success"), default=None)
        if signals:
            at, body = max(signals)
            if latest_success is None or at >= latest_success:
                reset = _CODEX_OUT.search(body)[1].strip()
                until = recorded_time(reset) or timestamp(reset)
                codex.pop("out_until", None)
                if until:
                    codex["out_until"] = until.isoformat()
                elif reset.casefold() != "unknown":
                    codex["reset_hint"] = reset[:120]
                codex["status"] = "out"
        if worker_status(codex, now) != "out":
            if busy:
                codex["status"] = "busy"
            elif "runs" in problems or "codex" in problems:
                codex["status"] = "blocked"
        if "opencode" in problems:
            workers["opencode"]["status"] = "blocked"

        for run in completed[:5]:
            conclusion = run.get("conclusion")
            if conclusion not in ("failure", "timed_out", "startup_failure", "action_required"):
                continue
            evidence = [conclusion]
            try:
                jobs = pages(github, f"/repos/{BOT_WORKFLOW}/actions/runs/{run['id']}/jobs", "jobs")
                for job in jobs:
                    for step in job.get("steps") or []:
                        if step.get("conclusion") in ("failure", "timed_out"):
                            evidence.append(f"{step.get('name', '')} {step['conclusion']}")
            except (GitHubUnavailable, KeyError):
                pass
            failure = classify_failure(" ".join(evidence))
            if failure["cause"] == "unknown" and github.mode == "cli" and type(run.get("id")) is int:
                try:
                    detail = subprocess.run(
                        ["gh", "run", "view", str(run["id"]), "--repo", BOT_WORKFLOW, "--log-failed"],
                        env=dict(github.env, GH_HOST="github.com"), stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                        errors="replace", timeout=12, check=False,
                    )
                    if detail.returncode == 0:
                        failure = classify_failure(detail.stdout[-65536:] or "failure")
                except (OSError, subprocess.TimeoutExpired):
                    pass
            failures.append(dict(failure, repo="workflows",
                                 title=run.get("name") or "Codex CI", at=run["updated_at"]))

        access_path = Path(self.screens.access_path) if self.screens.access_path else termux_access_path()
        access, _ = read_screen_log(access_path, "Termux")
        for entry in access:
            if entry["state"] == "refused":
                evidence = " ".join(entry["details"]) or "Termux refused"
                failures.append(dict(classify_failure(evidence), title=entry["title"],
                                     at=entry["at"], repo=entry["repo"]))
        with self.screens.lock:
            logs = [entry for source in self.screens.sources.values() for entry in source.get("logs", [])]
        for entry in logs:
            if (entry["source"] == "Workflow run" and entry["repo"] != "workflows"
                    and entry["state"] in ("failure", "timed_out", "startup_failure", "action_required")):
                failures.append(dict(classify_failure(" ".join([entry["title"], entry["state"]])),
                                     title=entry["title"], at=entry["at"], repo=entry["repo"]))
            if entry["source"] == "Phone job" and entry["state"] in ("Error", "Waiting for you"):
                failure = classify_failure(" ".join([entry["title"], *entry["details"]]))
                if entry["state"] == "Error" or failure["cause"] != "unknown":
                    failures.append(dict(failure, title=entry["title"], at=entry["at"], repo=entry["repo"]))
        with self.screens.lock:
            for worker, repo in (("qwen-phone", "workflows"), ("qwen-laptop", "Opencode-")):
                models = self.screens.sources.get(repo, {}).get("lanes", {}).get("models", [])
                bench = [entry["at"] for entry in models if timestamp(entry.get("at"))]
                if bench:
                    workers[worker]["last_used"] = max(bench, key=timestamp)

        routing = suggest_tasks(list(workers.values()), queues, now)
        for suggestion in routing["suggestions"]:
            if suggestion["lane"] == "codex" and suggestion["task"] and suggestion["task"]["number"] != workflow_next:
                suggestion["task"] = None
                problems["codex"] = "The workflow's next issue is unavailable for Start"
        for worker in workers.values():
            worker["status"] = worker_status(worker, now)
        failures.sort(key=lambda item: sort_time(item, "at"), reverse=True)
        result = dict(routing, workers=list(workers.values()), failures=failures[:12],
                      problems=problems, as_of=now.isoformat())
        return json.loads(github.clean(json.dumps(result)))

    def route(self, kind: str, now: datetime) -> dict:
        """Inputs: work kind and time. Outputs: a route and the decision counts. Errors: unknown work kind."""
        snapshot = self.collect(now)
        choice = route_task(snapshot["workers"], kind, now)
        with self.lock:
            self.decisions += 1
            self.code_decisions += choice["worker"] is not None
            return dict(choice, **self.counts())

    def counts(self) -> dict:
        """Inputs: current server counters. Outputs: routing totals. Errors: none."""
        return {"code_decisions": self.code_decisions, "decisions": self.decisions}

    def _muse_cards(self) -> list[dict]:
        return [json.loads(line) for line in self.muse_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def add_muse_card(self, body: dict, now: datetime) -> dict:
        """Inputs: card fields and time. Outputs: an HTTP result. Errors: invalid cards or storage failure."""
        title = body.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 500:
            return _blocked(400, "Enter a Muse card of up to 500 characters")
        with self.lock:
            try:
                try:
                    cards = self._muse_cards()
                except FileNotFoundError:
                    cards = []
                suggest_tasks([], {"muse": cards}, now)
                number = max((card["number"] for card in cards), default=0) + 1
                card = {"number": number, "title": TOKEN_PATTERN.sub("[redacted]", title.strip()),
                        "kind": body.get("kind")}
                suggest_tasks([], {"muse": [card]}, now)
            except (OSError, ValueError):
                return _blocked(400, "Invalid Muse card or card file")
            try:
                self.muse_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                _append_record(self.muse_path, card)
            except (OSError, ValueError):
                return _blocked(500, "Muse card could not be saved")
            self.refreshed = None
        return _response(201, {"result": "Muse card queued"}, extra={"Cache-Control": "no-store"})

    def start(self, number: int, now: datetime) -> dict:
        """Inputs: a queued issue and time. Outputs: an audited dispatch result. Errors: HTTP refusal or failure."""
        with self.screens.action_lock:
            path = self.screens.actions
            record = dict(time=now.isoformat(), repo="apccs", pr=number, action="start")
            try:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    return _blocked(500, "Action log unavailable")
                _append_record(path, dict(record, result="Start requested"))
                status, result = self._dispatch(number, now)
                _append_record(path, dict(record, result=result))
            except (OSError, ValueError):
                return _blocked(500, "Action log unavailable. Check GitHub before retrying")
        return _response(status, {"result": result}, extra={"Cache-Control": "no-store"})

    def _dispatch(self, number, now):
        if self.last_start and now - self.last_start < REFRESH:
            return 409, "A Start was just accepted. Check the workflow before retrying."
        snapshot = self.collect(now, force=True)
        if "runs" in snapshot["problems"]:
            return 503, "Workflow status unavailable"
        task = next((item["task"] for item in snapshot["suggestions"] if item["lane"] == "codex"), None)
        if not task or task["number"] != number:
            return 409, "Codex queue or availability changed. Refresh and review the next task."
        github = self.screens.factory()
        if github.mode != "cli":
            return 503, "Sign in to GitHub CLI on the phone"
        try:
            reply = subprocess.run(["gh", "workflow", "run", "codex-ci.yml", "--repo", BOT_WORKFLOW,
                                    "-f", "dry_run=false"], env=dict(github.env, GH_HOST="github.com"),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=25, check=False)
        except subprocess.TimeoutExpired:
            self.last_start = now
            return 504, "Start timed out. Check the workflow before retrying."
        except OSError:
            return 502, "GitHub CLI could not run"
        if reply.returncode:
            return 502, "GitHub CLI rejected Start"
        self.last_start = now
        with self.lock:
            self.snapshot["suggestions"] = [item for item in self.snapshot["suggestions"] if item["lane"] != "codex"]
        return 200, "Codex workflow dispatch accepted"


_BOTS_PREVIOUS_REQUEST = handle_mission_request


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: request, configuration and optional time. Outputs: an HTTP response. Errors: invalid actions are refused."""
    raw = request_dict.get("path") if isinstance(request_dict, dict) else None
    path, _, query = raw.partition("?") if isinstance(raw, str) else ("", "", "")
    if path not in (BOTS_PATH, BOT_START_PATH, BOT_ROUTE_PATH, BOT_MUSE_PATH):
        return _BOTS_PREVIOUS_REQUEST(config, request_dict, now)
    # Use the screens endpoint's loopback, Origin and request-time validation.
    probe = dict(request_dict, method="GET", path=SESSION_PATH)
    refusal = _BOTS_PREVIOUS_REQUEST(config, probe, now)
    if refusal["http_status"] != 200:
        return refusal
    method = "GET" if path == BOTS_PATH else "POST"
    if request_dict.get("method") != method:
        return _blocked(405, "Method refused", {"Allow": method})
    if query not in ("", "refresh=1") or (query and path != BOTS_PATH):
        return _blocked(400, "Invalid request")
    moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    screens = config["screens"]
    with screens.lock:
        try:
            if not hasattr(screens, "bots"):
                screens.bots = MissionBots(screens, config)
        except (OSError, ValueError):
            return _blocked(503, "Worker registry unavailable")
    bots = screens.bots
    no_store = {"Cache-Control": "no-store"}
    if method == "GET":
        return _response(200, dict(bots.collect(moment, force=bool(query)), **bots.counts()), extra=no_store)
    token = next((value for key, value in request_dict["headers"].items()
                  if str(key).casefold() == "x-mission-session"), None)
    if not isinstance(token, str) or not screens.valid_session(token, moment):
        return _blocked(403, "Mission Control session required")
    try:
        body = json.loads(request_dict.get("body", ""))
        if not isinstance(body, dict):
            raise ValueError
        if path == BOT_ROUTE_PATH and set(body) == {"kind"}:
            return _response(200, bots.route(body["kind"], moment), extra=no_store)
        if path == BOT_MUSE_PATH and set(body) == {"title", "kind"}:
            return bots.add_muse_card(body, moment)
        if path == BOT_START_PATH and set(body) == {"worker", "number"} and body["worker"] == "codex":
            number = body["number"]
            if type(number) is int and 0 < number <= 2147483647:
                return bots.start(number, moment)
    except (TypeError, ValueError):
        pass
    return _blocked(400, "Invalid Bots action")


DASHBOARD_ASSETS.update({
    "welcome.html": CONTENT_TYPES["index.html"],
    "welcome.js": CONTENT_TYPES["app.js"],
    "help.js": CONTENT_TYPES["app.js"],
    "help_test.html": CONTENT_TYPES["index.html"],
})


# Control panel batch 3 reuses the dashboard's static file handling.
import sys
from urllib.parse import urlsplit


def _prior_art_cards(output: str) -> list[dict]:
    """Inputs: CLI JSON text. Outputs: linked cards. Errors: invalid JSON or result envelope."""
    payload = json.loads(output)
    rows = payload.get("results") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Expected prior-art results")
    cards = []
    for row in rows[:50]:
        if not isinstance(row, dict):
            continue
        url = row.get("url") or row.get("html_url") or row.get("link")
        if not isinstance(url, str) or len(url) > 2048:
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
                continue
        except ValueError:
            continue
        title = row.get("title") or row.get("name")
        description = row.get("description") or row.get("summary")
        cards.append({
            "title": title[:300] if isinstance(title, str) else parsed.hostname,
            "url": url,
            "description": description[:1500] if isinstance(description, str) else "",
        })
    return cards


def _answer_prior_art(request: dict) -> tuple[int, dict]:
    """Inputs: HTTP request record. Outputs: status and JSON body. Errors: returned as HTTP failures."""
    raw_headers = request.get("headers")
    headers = {str(key).casefold(): value for key, value in raw_headers.items()} if isinstance(raw_headers, dict) else {}
    host = headers.get("host", "")
    if (request.get("client_ip") != "127.0.0.1" or not isinstance(host, str)
            or not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]+)?", host, re.I)
            or headers.get("origin", f"http://{host}") != f"http://{host}"):
        return 403, {"reason": "Loopback requests only"}
    if request.get("method") != "POST":
        return 405, {"reason": "Use POST"}
    content_type = headers.get("content-type")
    if not isinstance(content_type, str) or content_type.split(";", 1)[0].strip().lower() != "application/json":
        return 415, {"reason": "Send JSON"}
    try:
        body = json.loads(request.get("body", ""))
        query = body.get("text") if isinstance(body, dict) else None
        if (not isinstance(query, str) or not 1 <= len(query.strip()) <= 1000
                or "\0" in query or query.strip().startswith("-")):
            raise ValueError
    except (TypeError, ValueError):
        return 400, {"reason": "Enter 1 to 1000 characters describing the idea."}

    tool = Path.home() / "repos" / "Opencode-" / "tools" / "prior_art" / "check.py"
    if not tool.is_file():
        return 503, {"reason": "tool not installed yet"}
    try:
        completed = subprocess.run(
            [sys.executable, str(tool), query.strip(), "--json"],
            cwd=tool.parents[2], capture_output=True, text=True,
            encoding="utf-8", timeout=30, check=True,
        )
        return 200, {"results": _prior_art_cards(completed.stdout)}
    except subprocess.TimeoutExpired:
        return 504, {"reason": "Prior-art search timed out."}
    except (OSError, ValueError, subprocess.CalledProcessError):
        return 502, {"reason": "Prior-art tool did not return results."}

_PRIOR_ART_ASSETS = {
    "prior-art.html": CONTENT_TYPES["index.html"],
    "prior-art.js": CONTENT_TYPES["app.js"],
    "prior-art.css": CONTENT_TYPES["style.css"],
}
DASHBOARD_ASSETS.update(_PRIOR_ART_ASSETS)
_PRIOR_ART_PREVIOUS_REQUEST = handle_mission_request


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: config and request. Outputs: HTTP response. Errors: returned as HTTP failures."""
    path = request_dict.get("path") if isinstance(request_dict, dict) else None
    if path == "/api/mission/prior-art":
        status, body = _answer_prior_art(request_dict)
        headers = {"Cache-Control": "no-store"}
        if status == 405:
            headers["Allow"] = "POST"
        return _response(status, body, extra=headers)
    if isinstance(path, str) and path.removeprefix("/") in _PRIOR_ART_ASSETS:
        problem = _config_problem(config)
        if problem:
            return _blocked(500, problem)
        assets = Path(config["repo_root"]) / "web" / "mission-prior-art"
        config = dict(config, web_dir=assets)
    return _PRIOR_ART_PREVIOUS_REQUEST(config, request_dict, now)


# Fix-it uses the same loopback request boundary as the other Mission screens.
import apccs2_fixit as fixit
from apccs2_mission_bots import workers_for_profile

_FIXIT_RUN = run_mission_server
_FIXIT_REQUEST = handle_mission_request
_FIXIT_BOTS = MissionBots
_FIXIT_SCREENS = MissionScreens
FIXIT_PATH = "/api/mission/fixit"


def _active_profile(config):
    return config.get("profile", os.environ.get("APCCS_PROFILE", "owner"))


class MissionFixit:
    def __init__(self, config):
        self.profile = _active_profile(config)
        self.settings = fixit.registry()
        fixit.profile_settings(self.profile, self.settings)
        self.data = fixit.new_ledger()
        self.github = config.get("fixit_client_factory", fixit.GitHub)
        self.problem = None

    def monitor(self, stopped: threading.Event) -> None:
        """Inputs: Server stop event. Outputs: Latest ledger snapshot refreshed every fifteen minutes.
        Errors: GitHub failures become status.
        """
        while not stopped.is_set():
            started = datetime.now(timezone.utc)
            try:
                self.data = fixit.sweep(self.github(), started, self.profile, self.settings)
                self.problem = None
            except (fixit.GitHubError, OSError, ValueError, KeyError):
                self.problem = "Fix-it sweep unavailable. Showing the last saved result."
                try:
                    self.data = fixit.Ledger(self.github()).load().data
                except (fixit.GitHubError, OSError, ValueError):
                    pass
            elapsed = (datetime.now(timezone.utc) - started).total_seconds()
            stopped.wait(max(0, 15 * 60 - elapsed))

    def snapshot(self, now: datetime) -> dict:
        """Inputs: Ledger, time and profile. Outputs: Fix-it cards, totals and source statuses.
        Errors: Invalid configuration raises.
        """
        return dict(fixit.snapshot(self.data, now, self.profile, self.settings), problem=self.problem)


class MissionScreens(_FIXIT_SCREENS):
    def __init__(self, config):
        super().__init__(config)
        self.profile = _active_profile(config)

    def act(self, action: str, repo: str, number: int, head: str, now: datetime) -> dict:
        """Inputs: Validated action and pull request. Outputs: Action response with profile restrictions.
        Errors: Invalid profile raises.
        """
        if action == "merge" and not fixit.profile_settings(self.profile, fixit.registry())["allow_merges"]:
            return _blocked(403, "Merges are unavailable in this profile")
        return super().act(action, repo, number, head, now)


class MissionBots(_FIXIT_BOTS):
    def __init__(self, screens, config):
        super().__init__(screens, config)
        self.fixit = config.get("fixit")
        self.profile = _active_profile(config)

    def _collect(self, now):
        result = super()._collect(now)
        if self.profile == "owner" and self.fixit is None:
            return result
        settings = self.fixit.settings if self.fixit else fixit.registry()
        data = self.fixit.data if self.fixit else fixit.new_ledger()
        result["workers"] = workers_for_profile(result["workers"], self.profile, settings, data, now)
        blocked = {worker["id"] for worker in result["workers"] if worker["status"] == "blocked"}
        result["suggestions"] = [item for item in result["suggestions"] if item["worker"] not in blocked]
        result["profile"] = self.profile
        return result


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None=None) -> dict:
    """Inputs: Server config and browser request. Outputs: Fix-it or existing Mission Control response.
    Errors: Invalid requests receive an HTTP error.
    """
    if not isinstance(request_dict, dict) or request_dict.get("path") != FIXIT_PATH:
        return _FIXIT_REQUEST(config, request_dict, now)
    probe = _FIXIT_REQUEST(config, dict(request_dict, method="GET", path=SESSION_PATH), now)
    if probe["http_status"] != 200:
        return probe
    if request_dict.get("method") != "GET":
        return _blocked(405, "Method refused", {"Allow": "GET"})
    monitor = config.get("fixit")
    if monitor is None:
        return _blocked(503, "Fix-it is unavailable")
    moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    return _response(200, monitor.snapshot(moment), extra={"Cache-Control": "no-store"})


def run_mission_server(config: dict, host: str="127.0.0.1", port: int=DEFAULT_PORT, ready_event: threading.Event | None=None) -> None:
    """Inputs: Server settings and loopback address. Outputs: Mission Control and its Fix-it monitor.
    Errors: Invalid config or server startup failures propagate.
    """
    if not isinstance(config, dict) or config.get("dashboard") is None or host != "127.0.0.1":
        return _FIXIT_RUN(config, host, port, ready_event)
    monitor = MissionFixit(config)
    stopped = threading.Event()
    # The default dashboard launcher has a usage event. Test and embedded
    # servers can supply their own client explicitly.
    if "dashboard_used" in config or "fixit_client_factory" in config:
        threading.Thread(target=monitor.monitor, args=(stopped,), name="mission-fixit", daemon=True).start()
    try:
        return _FIXIT_RUN(dict(config, fixit=monitor), host, port, ready_event)
    finally:
        stopped.set()


from apccs2_conductor import ConductorGitHub, ConductorLedger

_CONDUCTOR_REQUEST = handle_mission_request
CONDUCTOR_PATH = "/api/mission/conductor"


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: server configuration, browser request and optional request time.
    Outputs: conductor status or the outcome of a pause or resume request.
    Errors: invalid requests and unavailable GitHub state become HTTP errors.
    """
    if not isinstance(request_dict, dict) or request_dict.get("path") != CONDUCTOR_PATH:
        return _CONDUCTOR_REQUEST(config, request_dict, now)
    probe = _CONDUCTOR_REQUEST(config, dict(request_dict, method="GET", path=SESSION_PATH), now)
    if probe["http_status"] != 200:
        return probe
    moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    screens = config["screens"]
    method = request_dict.get("method")
    no_store = {"Cache-Control": "no-store"}
    if method not in ("GET", "POST"):
        return _blocked(405, "Method refused", {"Allow": "GET, POST"})
    if method == "POST":
        token = next((value for key, value in request_dict["headers"].items()
                      if str(key).casefold() == "x-mission-session"), None)
        if not isinstance(token, str) or not screens.valid_session(token, moment):
            return _blocked(403, "Mission Control session required")
        if _active_profile(config) != "owner":
            return _blocked(403, "Owner profile required")
        try:
            body = json.loads(request_dict.get("body", ""))
        except (TypeError, ValueError):
            return _blocked(400, "Invalid Conductor action")
        if body not in ({"action": "pause"}, {"action": "resume"}):
            return _blocked(400, "Invalid Conductor action")
    github = config.get("conductor_client")
    if github is None:
        github = ConductorGitHub()
    try:
        if method == "POST":
            with screens.action_lock:
                if body["action"] == "resume":
                    github.resume()
                elif not github.stops():
                    github.pause()
            paused = bool(github.stops() or github.stop_file())
            return _response(200, {"paused": paused}, extra=no_store)
        data = ConductorLedger(github).load().data
        snapshot = {key: data.get(key) for key in
                    ("at", "milestone", "next_task", "lanes", "wake", "message", "ticks")}
        snapshot["stop_file"] = github.stop_file()
        snapshot["paused"] = bool(github.stops() or snapshot["stop_file"])
        snapshot["can_control"] = _active_profile(config) == "owner"
        return _response(200, snapshot, extra=no_store)
    except (fixit.GitHubError, OSError, ValueError):
        return _blocked(503, "Conductor status or action unavailable")


# Keep checkout freshness separate from the slower activity and approval refresh.
from apccs2_mission_versions import (
    VERSIONS_PATH, MissionVersions, git_commit, merged_pull_state, revision,
)

_PRIOR_ART_ASSETS["versions.js"] = CONTENT_TYPES["app.js"]
DASHBOARD_ASSETS["versions.js"] = CONTENT_TYPES["app.js"]
_VERSION_REQUEST = handle_mission_request
_VERSION_RUN = run_mission_server
_VERSION_ROW = row


def row(repo: str, item: dict, state: str, details: list | None = None) -> dict:
    """Inputs: repository and item. Outputs: a row with the main merge SHA when available. Errors: invalid item ID."""
    entry = _VERSION_ROW(repo, item, state, details)
    base = item.get("base")
    merge = revision(item.get("merge_commit_sha"), full=True)
    if item.get("merged_at") and merge and isinstance(base, dict) and base.get("ref") == "main":
        entry["merge_commit"] = merge
    return entry


class MissionScreens(MissionScreens):
    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.repo_root = Path(config["repo_root"]) if "repo_root" in config else None

    def get(self, now: datetime, project: str, force: bool) -> dict:
        """Inputs: time, project and refresh flag. Outputs: screens with recent merge cards. Errors: unavailable checkouts are reported."""
        result = super().get(now, project, force)
        if self.repo_root is None:
            return result
        waiting = result["lanes"]["waiting"]
        for repo, source in result["projects"].items():
            if project and repo != project:
                continue
            merges = [entry for entry in (source["merged"] or []) if entry.get("merge_commit")][:5]
            if not merges:
                continue
            checkout = self.repo_root if repo == "apccs" else self.repo_root.parent / repo
            head = git_commit(checkout)
            if head is None and repo == "deepseek-phone-bridge":
                for candidate in (self.repo_root.parent / "deepseek-github-bridge",
                                  Path.home() / "deepseek-github-bridge"):
                    head = git_commit(candidate)
                    if head:
                        checkout = candidate
                        break
            waiting.extend(dict(entry, pull_status=merged_pull_state(checkout, head, entry["merge_commit"]))
                           for entry in merges)
        return result


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: config and loopback request. Outputs: version status or existing response. Errors: HTTP refusals."""
    raw = request_dict.get("path") if isinstance(request_dict, dict) else None
    path, _, query = raw.partition("?") if isinstance(raw, str) else ("", "", "")
    if path != VERSIONS_PATH:
        return _VERSION_REQUEST(config, request_dict, now)
    probe = _VERSION_REQUEST(config, dict(request_dict, method="GET", path=SESSION_PATH), now)
    if probe["http_status"] != 200:
        return probe
    if request_dict.get("method") != "GET":
        return _blocked(405, "Method refused", {"Allow": "GET"})
    if query not in ("", "refresh=1"):
        return _blocked(400, "Invalid version check")
    versions = config.get("versions")
    if versions is None:
        return _blocked(503, "Version checks are unavailable")
    moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    return _response(200, versions.get(moment, force=bool(query)), extra={"Cache-Control": "no-store"})


def run_mission_server(config: dict, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                       ready_event: threading.Event | None = None) -> None:
    """Inputs: server config and address. Outputs: a server with version status. Errors: server startup failures propagate."""
    if not isinstance(config, dict) or "dashboard_used" not in config:
        return _VERSION_RUN(config, host, port, ready_event)
    root = Path(config["repo_root"])
    access = config.get("termux_access_path")

    def _heartbeat() -> Path:
        log = Path(access) if access else termux_access_path()
        return log.with_name("bridge-status.json")

    versions = MissionVersions(root, _heartbeat, GitHub, GitHubUnavailable, OWNER)
    stopped = threading.Event()
    threading.Thread(target=versions.monitor, args=(stopped,), name="mission-versions", daemon=True).start()
    try:
        return _VERSION_RUN(dict(config, versions=versions), host, port, ready_event)
    finally:
        stopped.set()


from apccs2_fixit_loop import snapshot as fixit_v2_snapshot, sweep as fixit_v2_sweep


class MissionFixit(MissionFixit):
    """Read and refresh the v2 ledger through the existing Fix-it endpoint."""

    def __init__(self, config):
        super().__init__(config)
        self.controller = config.get("fixit_verification_controller")
        self.candidate_author = config.get("fixit_opencode_author")
        self.codex_dispatch = config.get("fixit_owner_codex_dispatch")

    def monitor(self, stopped: threading.Event) -> None:
        """Inputs: Mission server stop event. Outputs: updated Fix-it ledger view.
        Errors: GitHub and configuration failures become a dashboard status.
        """
        while not stopped.is_set():
            started = datetime.now(timezone.utc)
            try:
                self.data = fixit_v2_sweep(
                    self.github(), started, self.profile, self.settings,
                    controller=self.controller, candidate_author=self.candidate_author,
                    codex_dispatch=self.codex_dispatch,
                )
                self.problem = None
            except (fixit.GitHubError, OSError, ValueError, KeyError):
                self.problem = "Fix-it sweep unavailable. Showing the last saved result."
                try:
                    self.data = fixit.Ledger(self.github()).load().data
                except (fixit.GitHubError, OSError, ValueError):
                    pass
            elapsed = (datetime.now(timezone.utc) - started).total_seconds()
            stopped.wait(max(0, 15 * 60 - elapsed))

    def snapshot(self, now: datetime) -> dict:
        """Inputs: display time. Outputs: recent attempts and source status.
        Errors: invalid ledger or profile configuration raises.
        """
        return dict(fixit_v2_snapshot(self.data, now, self.profile, self.settings), problem=self.problem)


_WORKER_HEALTH_REQUEST = handle_mission_request
WORKER_HEALTH_PATH = "/api/mission/worker-health"


def handle_mission_request(config: dict, request_dict: dict, now: datetime|None=None) -> dict:
    """Show the monitored Conductor's published health and context snapshot.

    Inputs: Mission server configuration and request. Outputs: Authorized health response or existing route response.
    Errors: Unavailable data becomes an HTTP error.
    """
    if not isinstance(request_dict, dict) or request_dict.get("path") != WORKER_HEALTH_PATH:
        return _WORKER_HEALTH_REQUEST(config, request_dict, now)
    session = _WORKER_HEALTH_REQUEST(config, dict(request_dict, method="GET", path=SESSION_PATH), now)
    if session["http_status"] != 200:
        return session
    if request_dict.get("method") != "GET":
        return _blocked(405, "Method refused", {"Allow": "GET"})
    try:
        github = config.get("conductor_client") or ConductorGitHub()
        data = ConductorLedger(github).load().data
    except (fixit.GitHubError, OSError, ValueError):
        return _blocked(503, "Worker health is unavailable")
    snapshot = {key: data.get(key) for key in ("health", "canary_tokens", "canary_cards", "context")}
    return _response(200, snapshot, extra={"Cache-Control": "no-store"})


class MissionScreens(MissionScreens):
    """Expose builder completion verdicts alongside the existing screen data."""

    def __init__(self, config):
        super().__init__(config)
        self.donecheck_profile = _active_profile(config)
        self.donecheck_cache = None
        self.donecheck_read_at = None

    def get(self, now: datetime, project: str, force: bool) -> dict:
        """Inputs: Time, project and refresh flag. Outputs: Builder verdict summary.
        Errors: GitHub unavailability falls back to cached results.
        """
        from urllib.parse import quote

        from apccs2_donecheck import summarize_comments

        result = super().get(now, project, force)
        if project not in ("", "apccs"):
            return result
        if (self.donecheck_read_at is None or force or
                now - self.donecheck_read_at >= REFRESH):
            self.donecheck_read_at = now
            since = (now - timedelta(days=30)).isoformat()
            try:
                self.donecheck_cache = pages(
                    self.factory(), f"/repos/{OWNER}/apccs/issues/comments?"
                    f"since={quote(since, safe='')}")
            except (GitHubAccessDenied, GitHubUnavailable, TypeError, ValueError, KeyError):
                pass
        if self.donecheck_cache is not None:
            result["done_check"] = summarize_comments(
                self.donecheck_cache, now, kid=self.donecheck_profile == "kid")
        return result


from apccs2_intake_chat import IntakeChat
import apccs2_intake_projects as intake_projects

_INTAKE_PREVIOUS_REQUEST = handle_mission_request
_INTAKE_CHAT = IntakeChat()
INTAKE_PATH = "/api/mission/projects"


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: Mission Control config, request and time.
    Outputs: Project list or intake response. Errors: HTTP error for invalid requests.
    """
    if not isinstance(request_dict, dict) or request_dict.get("path") != INTAKE_PATH:
        return _INTAKE_PREVIOUS_REQUEST(config, request_dict, now)
    probe = _INTAKE_PREVIOUS_REQUEST(config, dict(request_dict, method="GET", path=SESSION_PATH), now)
    if probe["http_status"] != 200:
        return probe
    profile = _active_profile(config)
    projects = intake_projects.Projects(config.get("intake_root", Path(__file__).resolve().parent.parent))
    method = request_dict.get("method")
    moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    no_store = {"Cache-Control": "no-store"}
    try:
        if method == "GET":
            result = {"projects": projects.list_projects(profile), "profile": profile}
            if profile == "kid":
                approved = kid_model_pairs(config.get("kid_models_path", DEFAULT_MODELS),
                                           config.get("kid_model_policy_path", DEFAULT_POLICY))
                result["models"] = [{"route": route, "model": model} for route, model in sorted(approved)]
            return _response(200, result, extra=no_store)
        if method != "POST":
            return _blocked(405, "Method refused", {"Allow": "GET, POST"})
        token = next((value for key, value in request_dict["headers"].items()
                      if str(key).casefold() == "x-mission-session"), None)
        if not isinstance(token, str) or not config["screens"].valid_session(token, moment):
            return _blocked(403, "Mission Control session required")
        body = json.loads(request_dict.get("body", ""))
        chat = config.get("intake_chat", _INTAKE_CHAT)
        return _response(200, chat.respond(projects, token, profile, body, moment,
                                           config.get("intake_second_opinion")), extra=no_store)
    except PermissionError as error:
        return _response(403, {"error": str(error)}, extra=no_store)
    except (TypeError, ValueError) as error:
        return _response(400, {"error": str(error)}, extra=no_store)
    except OSError:
        return _response(503, {"error": "Projects are unavailable right now."}, extra=no_store)


_PROJECT_REQUEST = handle_mission_request


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: Mission Control config, request and time.
    Outputs: Existing response with project failures on Fix-it.
    Errors: Project I/O errors leave the existing response available.
    """
    response = _PROJECT_REQUEST(config, request_dict, now)
    if (not isinstance(request_dict, dict) or request_dict.get("path") != FIXIT_PATH
            or request_dict.get("method") != "GET" or response["http_status"] not in {200, 503}):
        return response
    projects = intake_projects.Projects(config.get("intake_root", Path(__file__).resolve().parent.parent))
    moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    profile = _active_profile(config)
    try:
        cards = projects.failures(profile, moment)
    except (OSError, ValueError):
        return response
    if not cards:
        return response
    data = (response["body"] if response["http_status"] == 200
            else fixit.snapshot(fixit.new_ledger(), moment, profile, fixit.registry()))
    data["failures"] = sorted([*data["failures"], *cards], key=lambda card: card["at"], reverse=True)
    return _response(200, data, extra={"Cache-Control": "no-store"})


from apccs2_intake_ci import daily_cards
from apccs2_kid_budget import workspace_budget as kid_workspace_budget
from apccs2_kid_models import DEFAULT_MODELS, DEFAULT_POLICY, kid_model_pairs
from apccs2_project_updates import PICTURE_TYPES, latest_picture, accept_shared_picture
import base64

_KID_PROJECT_REQUEST = handle_mission_request
_KID_BUDGET_PATH = "/api/mission/kid-budget"
_KID_MEDIA_PATH = "/api/mission/project-picture"


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: Server configuration, Mission Control request and time.
    Outputs: Monthly budget status, daily summary, image bytes or upload receipt.
    Errors: Invalid requests receive an HTTP error.
    """
    if not isinstance(request_dict, dict):
        return _KID_PROJECT_REQUEST(config, request_dict, now)
    path = request_dict.get("path")
    route = path.partition("?")[0] if isinstance(path, str) else None
    if route in {SCREENS_PATH, DASHBOARD_PATH} and _active_profile(config) == "kid":
        response = _KID_PROJECT_REQUEST(config, request_dict, now)
        if response["http_status"] != 200:
            return response
        data = response["body"]
        # These feeds contain unstructured model names and provider diagnostics.
        hidden = {"models", "phone"}
        lanes = {name: [] if name in hidden else rows for name, rows in data["lanes"].items()}
        activity = {name: row for name, row in data["activity"].items() if name not in hidden}
        filtered = dict(data, lanes=lanes, activity=activity)
        if "logs" in data:
            filtered["logs"] = [row for row in data["logs"] if row.get("source") not in {"Phone job", "Termux"}
                                and row.get("repo") != "Opencode-"]
        return dict(response, body=filtered)
    if not isinstance(path, str) or (path != _KID_BUDGET_PATH
                                    and not path.startswith(_KID_MEDIA_PATH + "/")):
        return _KID_PROJECT_REQUEST(config, request_dict, now)
    probe = _INTAKE_PREVIOUS_REQUEST(config, dict(request_dict, method="GET", path=SESSION_PATH), now)
    if probe["http_status"] != 200:
        return probe
    profile = _active_profile(config)
    root = config.get("intake_root", Path(__file__).resolve().parent.parent)
    method = request_dict.get("method")
    moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    no_store = {"Cache-Control": "no-store"}
    if method not in {"GET", "POST"}:
        return _blocked(405, "Method refused", {"Allow": "GET, POST"})
    if method == "POST":
        token = next((value for key, value in request_dict["headers"].items()
                      if str(key).casefold() == "x-mission-session"), None)
        if not isinstance(token, str) or not config["screens"].valid_session(token, moment):
            return _blocked(403, "Mission Control session required")
    try:
        if path == _KID_BUDGET_PATH:
            budget = kid_workspace_budget(root)
            result = budget.add_more(moment.date(), profile) if method == "POST" else budget.status(
                moment.date(), profile)
            if method == "GET" and profile == "owner":
                result["daily_summary"] = daily_cards(intake_projects.Projects(root), moment.date(), result["used"])
            return _response(200, result, extra=no_store)
        slug = path.removeprefix(_KID_MEDIA_PATH + "/")
        projects = intake_projects.Projects(root)
        with intake_projects.LOCK:
            state = projects.state(slug)
            if profile not in {"owner", state["profile"]}:
                raise PermissionError("This project is private.")
            if state["profile"] != "kid":
                raise ValueError("Picture updates are available for kid projects.")
            project = projects.path(slug)
            if method == "POST":
                if state.get("stack") not in {"game", "roblox"}:
                    raise ValueError("Share a picture for a game project.")
                data = base64.b64decode(request_dict.get("body", ""), validate=True)
                accept_shared_picture(project, data)
                return _response(200, {"saved": True}, extra=no_store)
            picture = latest_picture(project)
            if picture is None:
                return _blocked(404, "No project picture yet")
            return _response(200, picture.read_bytes(), content_type=PICTURE_TYPES[picture.suffix],
                             extra=dict(no_store, **{"X-Content-Type-Options": "nosniff"}))
    except PermissionError as error:
        return _response(403, {"error": str(error)}, extra=no_store)
    except (TypeError, ValueError) as error:
        return _response(400, {"error": str(error)}, extra=no_store)
    except OSError:
        return _blocked(503, "Project updates are unavailable")


_KID_PREVIOUS_ANSWER = _answer_request


def _answer_request(handler: BaseHTTPRequestHandler, config: dict) -> None:
    """Inputs: HTTP handler and Mission Control config.
    Outputs: Response for the request, including authenticated picture uploads.
    Errors: Invalid headers or authorization receive an HTTP refusal.
    """
    if handler.command != "POST" or not handler.path.startswith(_KID_MEDIA_PATH + "/"):
        return _KID_PREVIOUS_ANSWER(handler, config)
    headers = dict(handler.headers.items())
    request = {"path": handler.path, "method": handler.command,
               "client_ip": handler.client_address[0], "headers": headers}
    probe = _INTAKE_PREVIOUS_REQUEST(config, dict(request, method="GET", path=SESSION_PATH))
    if probe["http_status"] != 200:
        return _send_response(handler, probe)
    token = handler.headers.get("X-Mission-Session")
    if not token or not config["screens"].valid_session(token, datetime.now(timezone.utc)):
        return _send_response(handler, _blocked(403, "Mission Control session required"))
    length = handler.headers.get("Content-Length", "")
    if not length.isascii() or not length.isdecimal() or len(length) > 7 or int(length) > 6_666_668:
        return _send_response(handler, _blocked(413, "Choose a picture under 5 MB"))
    request["body"] = handler.rfile.read(int(length)).decode("ascii", "replace")
    _send_response(handler, handle_mission_request(config, request))


# Mission Control panel plug-ins.
import apccs2_panels

_PANEL_REQUEST = handle_mission_request
_PANELS = apccs2_panels.load_panels(apccs2_panels)
_PANELS_PATH = "/api/panels"
_PANEL_ASSETS = {f"/panels/{panel.id}.js" for panel in _PANELS.values() if panel.data is not None}


def _panel_asset(config: dict, method: str, path: str) -> dict:
    """Inputs: config, method and script path. Outputs: JavaScript or HTTP error. Errors: none raised."""
    problem = _config_problem(config)
    if problem:
        return _blocked(500, problem)
    if method != "GET":
        return _blocked(405, "Method refused", {"Allow": "GET"})
    web = _web_dir(config).absolute()
    folder = web.parent / "mission_panels"
    target = folder / path.rsplit("/", 1)[1]
    try:
        if web.is_symlink() or folder.is_symlink() or target.is_symlink():
            return _blocked(403, "unsafe file")
        if not target.is_file():
            return _blocked(404, "not found")
        script = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return _blocked(404, "not found")
    return _response(200, script, CONTENT_TYPES["app.js"])


def handle_mission_request(config: dict, request_dict: dict, now: datetime | None = None) -> dict:
    """Inputs: config, HTTP request and time. Outputs: panel or existing response. Errors: HTTP refusals."""
    raw = request_dict.get("path") if isinstance(request_dict, dict) else None
    path = raw.partition("?")[0] if isinstance(raw, str) else ""
    if path in _PANEL_ASSETS:
        return _panel_asset(config, request_dict.get("method"), path)
    if path != _PANELS_PATH and not path.startswith(_PANELS_PATH + "/"):
        return _PANEL_REQUEST(config, request_dict, now)
    if _unsafe_path(path):
        return _blocked(400, "unsafe path refused")
    problem = _config_problem(config)
    if problem:
        return _blocked(500, problem)
    headers = request_dict.get("headers", {})
    headers = {str(key).casefold(): value for key, value in headers.items()} if isinstance(headers, dict) else {}
    host = headers.get("host", "")
    if (request_dict.get("client_ip") != "127.0.0.1" or not isinstance(host, str)
            or not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]+)?", host, re.I)
            or headers.get("origin", f"http://{host}") != f"http://{host}"):
        return _blocked(403, "Loopback requests only")
    method = request_dict.get("method")
    no_store = {"Cache-Control": "no-store"}
    if path == _PANELS_PATH:
        if method != "GET":
            return _blocked(405, "Method refused", {"Allow": "GET"})
        return _response(200, {"panels": [panel.metadata() for panel in _PANELS.values()]}, extra=no_store)
    panel = _PANELS.get(path.removeprefix(_PANELS_PATH + "/"))
    if panel is None:
        return _blocked(404, "Unknown panel")
    try:
        moment = datetime.now(timezone.utc) if now is None else _parse_time(now, "now")
    except ValueError:
        return _blocked(400, "Invalid request time")
    ctx = {"config": config, "now": moment}
    if method == "GET":
        if panel.data is None:
            return _response(500, {"error": panel.metadata()["error"]}, extra=no_store)
        status, body = apccs2_panels.call_panel(panel.data, ctx)
    elif method == "POST" and panel.actions is not None:
        screens = config.get("screens")
        token = headers.get("x-mission-session")
        if (screens is None or not isinstance(token, str) or not screens.valid_session(token, moment)
                or _active_profile(config) != "owner"):
            return _blocked(403, "Owner Mission Control session required")
        try:
            action = json.loads(request_dict.get("body", ""))
        except (ValueError, TypeError):
            return _blocked(400, "Invalid panel action")
        if (not isinstance(action, dict) or not isinstance(action.get("name"), str)
                or not action["name"].strip() or not isinstance(action.get("payload"), dict)):
            return _blocked(400, "Invalid panel action")
        status, body = apccs2_panels.call_panel(panel.actions, ctx, action["name"], action["payload"])
    else:
        allow = "GET, POST" if panel.actions is not None else "GET"
        return _blocked(405, "Method refused", {"Allow": allow})
    return _response(status, body, extra=no_store)
