"""Read-only phone chat bridge status for the offline control panel.

Inputs: local evidence. Outputs: HTML and JSON. Errors: BP_, BR_ and RR_ validation errors."""

import html
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import apccs2_bridge_route as bridge
import apccs2_control_panel as panel
import apccs2_more_screens as more
import apccs2_panel_offline as offline
import apccs2_review_router as router
import apccs2_toolbox_fixes as fixes

NOTES = ("Human review required. The bridge runs no tests.",
         "Chat jobs need the Folder Agent open and watching.",
         "This page sends nothing.")


def _status_path(config: dict) -> Path | None:
    """Inputs: panel config. Outputs: optional repository path. Errors: BP_BAD_CONFIG."""
    if not isinstance(config, dict):
        raise ValueError("BP_BAD_CONFIG")
    if "bridge_status_file" not in config:
        return None
    root = config.get("repo_root")
    name = config["bridge_status_file"]
    if not isinstance(root, (str, Path)) or not str(root).strip() or not isinstance(name, str):
        raise ValueError("BP_BAD_CONFIG")
    try:
        if fixes.check_copy_path(str(root), name)["accepted"]:
            return (Path(root) / name).resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("BP_BAD_CONFIG") from error
    raise ValueError("BP_BAD_CONFIG")


def bridge_page_data(config: dict) -> dict:
    """Inputs: repository config. Outputs: bridge snapshot. Errors: BP_BAD_CONFIG, BP_BAD_FILE, BR_ or RR_."""
    path = _status_path(config)
    missing = {"status": "NOT CHECKED", "reason": "no bridge status file", "notes": list(NOTES)}
    if path is None:
        return missing
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return missing
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("BP_BAD_FILE") from error
    try:
        if not isinstance(record, dict) or not isinstance(record["route"], dict):
            raise ValueError("BP_BAD_FILE")
        if not all(isinstance(record[key], list) for key in ("jobs", "reviews")):
            raise ValueError("BP_BAD_FILE")
        route = bridge.route_record(**record["route"])
        if not all(isinstance(value, str) for value in route.values()):
            raise ValueError("BP_BAD_FILE")
        last_job = last_error = None
        for job in record["jobs"]:
            last_job = bridge.job_status(job)
            if last_job["state"] == "failed":
                last_error = last_job["reason"]
        reviews = []
        for item in record["reviews"]:
            if not isinstance(item, dict) or set(item) != {"repo", "pr", "builder", "stage"}:
                raise ValueError("BP_BAD_FILE")
            router._check_pr(item["repo"], item["pr"])
            reviews.append(router.choose_reviewer(item["builder"], router.reviewer_table(), item["stage"]))
        return {"route": route, "last_job": last_job, "last_error": last_error,
                "reviews": reviews, "notes": list(NOTES)}
    except (KeyError, TypeError) as error:
        raise ValueError("BP_BAD_FILE") from error


def _reason(value: str | dict) -> str:
    """Inputs: job reason. Outputs: escaped description. Errors: BP_BAD_DATA for invalid values."""
    if isinstance(value, dict):
        return html.escape(value["kind"]) + " — " + html.escape(value["detail"])
    return html.escape(value)


def _details(data: dict) -> list[str]:
    """Inputs: snapshot. Outputs: escaped status sections. Errors: invalid or missing fields."""
    if data.get("status") == "NOT CHECKED":
        return ["<p>NOT CHECKED — " + html.escape(data["reason"]) + "</p>"]
    route = data["route"]
    parts = ["<h2>Route</h2><dl>"]
    for key in ("route", "provider", "queue_repo", "checked_on", "checked_by", "terms_status",
                "unattended", "runs_tests", "merges", "consumer_limits", "review"):
        parts.append(f'<dt>{key.replace("_", " ").capitalize()}</dt><dd>{html.escape(route[key])}</dd>')
    parts.append("</dl><h2>Last job</h2>")
    job = data["last_job"]
    if job is None:
        parts.append("<p>No job recorded</p>")
    else:
        parts.append(f'<p>{html.escape(job["state"])} — {html.escape(job["time"])} {_reason(job["reason"])}</p>')
        link = job["pr_link"]
        if link:
            if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/pull/[0-9]+", link):
                raise ValueError("BP_BAD_DATA")
            parts.append(f'<a href="{html.escape(link)}">Pull request</a>')
    error = data["last_error"]
    parts.append("<h2>Last error</h2><p>" + ("None" if error is None else _reason(error)) + "</p>")
    parts.append("<h2>Review routes</h2>")
    if not isinstance(data["reviews"], list):
        raise ValueError("BP_BAD_DATA")
    for review in data["reviews"]:
        status = review["status"]
        field = {"ROUTED": "reviewer", "AUDIT PENDING": "reason"}[status]
        parts.append(f"<p>{html.escape(status)} — {html.escape(review[field])}</p>")
    return parts


def bridge_page_html(data: dict) -> str:
    """Inputs: bridge snapshot. Outputs: static page. Errors: BP_BAD_DATA."""
    try:
        if data["notes"] != list(NOTES):
            raise ValueError("BP_BAD_DATA")
        parts = ['<!doctype html><html lang="en"><meta charset="utf-8">',
                 '<meta name="viewport" content="width=device-width, initial-scale=1">',
                 '<title>Phone chat bridge</title><main><h1>Phone chat bridge</h1>']
        parts.extend(_details(data))
        parts.append("<h2>Queue issue titles</h2>")
        for kind in ("text", "code"):
            issue = bridge.request_text(kind, "<title>", "apccs", [], "Preview", False)
            parts.append("<p><code>" + html.escape(issue["title"]) + "</code></p>")
        parts.extend("<p>" + html.escape(note) + "</p>" for note in NOTES)
        return "\n".join(parts + ["</main></html>"])
    except (KeyError, AttributeError, TypeError, ValueError) as error:
        raise ValueError("BP_BAD_DATA") from error


def handle_bridge_request(config: dict, request: dict, panel_handlers: dict | None = None,
                          more_handlers: dict | None = None) -> dict:
    """Inputs: panel request and handlers. Outputs: panel or bridge reply. Errors: generic 500."""
    try:
        if more_handlers is None:
            more_handlers = fixes.build_fixed_more_handlers()
        reply = offline.handle_offline_request(config, request, panel_handlers, more_handlers)
        if reply.get("http_status") != 404 or reply.get("body") != more.NOT_FOUND:
            return reply
        path = request["path"].partition("?")[0]
        if path not in ("/bridge.html", "/api/bridge/status"):
            return reply
        if request["method"].upper() != "GET":
            return offline._reply(405, {"status": "BLOCKED", "reason": "use GET"}, extra={"Allow": "GET"})
        data = bridge_page_data(config)
        if path == "/api/bridge/status":
            return offline._reply(200, data)
        return offline._reply(200, bridge_page_html(data), "text/html; charset=utf-8",
                              {"Content-Security-Policy": panel.CSP_LINE})
    except Exception:
        return offline._reply(500, {"status": "ERROR", "reason": "internal error"})


def run_bridge_server(config: dict, host: str = "127.0.0.1", port: int = panel.DEFAULT_PORT,
                      ready_event: threading.Event | None = None) -> None:
    """Inputs: local panel settings. Outputs: serves until shutdown. Errors: BP_HOST_REFUSED, BP_BAD_PORT, BP_BAD_CONFIG."""
    if not isinstance(host, str) or host not in panel.ALLOWED_HOSTS:
        raise ValueError("BP_HOST_REFUSED")
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("BP_BAD_PORT")
    if offline._config_problem(config):
        raise ValueError("BP_BAD_CONFIG")
    _status_path(config)
    handlers = panel.build_panel_handlers()
    extras = fixes.build_fixed_more_handlers()

    class Handler(BaseHTTPRequestHandler):
        """Dispatch all HTTP methods through the panel checks."""

        log_message = offline._stay_quiet

        def dispatch_method(self, name: str) -> object:
            """Inputs: attribute name. Outputs: HTTP responder. Errors: AttributeError for other names."""
            if name.startswith("do_"):
                return self.answer
            raise AttributeError(name)


        def answer(self) -> None:
            """Inputs: incoming HTTP request. Outputs: response bytes. Errors: transport failures propagate."""
            length = self.headers.get("Content-Length", "")
            body = self.rfile.read(min(int(length), panel.MAX_BODY_BYTES + 1)) if length.isdigit() else None
            request = {"method": self.command, "path": self.path, "headers": dict(self.headers),
                       "client_ip": self.client_address[0], "body": body}
            offline._send_response(self, handle_bridge_request(config, request, handlers, extras))

    handler_type = type("BridgeHandler", (Handler,), {"__getattr__": Handler.dispatch_method})
    with ThreadingHTTPServer((host, port), handler_type) as server:
        config["port"] = server.server_port
        if ready_event is not None:
            ready_event.server_port = server.server_port
            ready_event.server = server
            ready_event.set()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


def bridge_secret_check(texts: dict) -> dict:
    """Inputs: named texts. Outputs: PASS or FAIL and matching names. Errors: BP_BAD_TEXTS."""
    if not isinstance(texts, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                          for k, v in texts.items()):
        raise ValueError("BP_BAD_TEXTS")
    markers = ("ghp" "_", "github" "_pat_", "AI" "za", "sk" "-", "-----" "BEGIN",
               "Authorization" ":", "urllib.request." "urlopen(", "http." "client", "socket." "create_connection")
    failed = [name for name, value in texts.items() if any(marker in value for marker in markers)]
    return {"status": "FAIL" if failed else "PASS", "failed": failed}
