"""PB-1 phone bridge records and offline queue previews.

Inputs: issue evidence and request fields. Outputs: status and previews. Errors: BR_ validation errors.
"""

import re
from datetime import date
from pathlib import PureWindowsPath

TARGETS = ("apccs", "uclrcde", "omniguide", "corolla-obd")
_REPO = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
_PULL = re.compile(r"https://github\.com/" + _REPO + r"/pull/[0-9]+\b")
_MARKER = re.compile(
    r"<!--\s*(?:phone-bridge:([0-9]+):(picked-up|sent|applied|failed|apk-start|apk-result)"
    r"|deepseek-phone-bridge-(code-)?result:([0-9]+)):[0-9a-fA-F]+\s*-->"
)
_STATES = {
    "picked-up": "picked up", "sent": "sent to chatbot", "reply": "reply received",
    "applied": "diff applied", "code-result": "pull request created", "failed": "failed",
}


def route_record(provider: str, queue_repo: str, checked_on: str,
                 terms_status: str = "NOT CHECKED", checked_by: str = "Claude") -> dict:
    """Inputs: route and check metadata. Outputs: capabilities. Errors: invalid provider, repo or date."""
    if provider not in ("DeepSeek", "Claude"):
        raise ValueError("BR_BAD_PROVIDER: unsupported provider")
    if not isinstance(queue_repo, str) or not re.fullmatch(_REPO, queue_repo):
        raise ValueError("BR_BAD_REPO: expected owner/name")
    try:
        if not isinstance(checked_on, str) or date.fromisoformat(checked_on).isoformat() != checked_on:
            raise ValueError
    except ValueError:
        raise ValueError("BR_BAD_DATE: expected YYYY-MM-DD") from None
    return {
        "provider": provider, "queue_repo": queue_repo, "checked_on": checked_on,
        "terms_status": terms_status, "checked_by": checked_by,
        "route": "Android UI bridge: phone WebView with the Owner's signed-in session, no API key",
        "unattended": "no (chat jobs need the Folder Agent open and watching)",
        "runs_tests": "no", "merges": "no", "consumer_limits": "unknown",
        "review": "by an independent reviewer (Batch PB-2)",
    }


def read_bridge_markers(text: str) -> list:
    """Inputs: comment text. Outputs: ordered issue and state pairs. Errors: BR_BAD_TEXT."""
    if not isinstance(text, str):
        raise ValueError("BR_BAD_TEXT: expected a string")
    markers = []
    for match in _MARKER.finditer(text):
        number, state, code, result_number = match.groups()
        try:
            issue = int(number or result_number)
        except ValueError:
            continue
        markers.append({"issue": issue, "state": state or ("code-result" if code else "reply")})
    return markers


def job_status(evidence: dict) -> dict:
    """Inputs: issue with ordered comments. Outputs: latest state and evidence. Errors: BR_BAD_EVIDENCE."""
    if not (isinstance(evidence, dict) and isinstance(evidence.get("title"), str)
            and isinstance(evidence.get("open"), bool) and isinstance(evidence.get("comments"), list)):
        raise ValueError("BR_BAD_EVIDENCE: expected title, open flag and comments")
    result = {"state": "queued" if evidence["open"] else "unknown",
              "reason": "", "time": "", "pr_link": ""}
    for comment in evidence["comments"]:
        if not (isinstance(comment, dict) and isinstance(comment.get("body"), str)
                and isinstance(comment.get("time"), str)):
            raise ValueError("BR_BAD_EVIDENCE: expected comment body and time")
        body = comment["body"]
        markers = read_bridge_markers(body)
        if markers:
            state = markers[-1]["state"]
            link = _PULL.search(body) if state == "code-result" else None
            result = {"state": _STATES.get(state, "unknown"), "time": comment["time"],
                      "reason": failure_reason(body) if state == "failed" else "",
                      "pr_link": link.group() if link else ""}
    return result


def failure_reason(text: str) -> dict:
    """Only dirty checkout is verified. Other classifications use keyword matches.

    Inputs: failed comment. Outputs: kind and first visible line. Errors: BR_BAD_TEXT.
    """
    if not isinstance(text, str):
        raise ValueError("BR_BAD_TEXT: expected a string")
    visible = _MARKER.sub("", text).strip()
    kinds = (
        ("dirty checkout", ("Target checkout has local changes",)),
        ("bad target", ("TARGET",)),
        ("files too large", ("48,000", "FILES")),
        ("pull request not created", ("PR creation", "push")),
        ("held for review", ("held",)),
    )
    for kind, keywords in kinds:
        if any(word in visible for word in keywords):
            break
    else:
        kind = "other"
    return {"kind": kind, "detail": visible.splitlines()[0] if visible else ""}


def _valid_path(path: str) -> bool:
    """Inputs: one queue path. Outputs: whether safe for the FILES line. Errors: none."""
    return (isinstance(path, str) and bool(path.strip()) and path == path.strip()
            and not PureWindowsPath(path).anchor and ".." not in path and ".git" not in path
            and "," not in path and len(path.splitlines()) == 1 and "\x00" not in path)


def request_text(kind: str, title: str, target: str, files: list, prompt: str, ready: bool) -> dict:
    """Inputs: queue fields. Outputs: unsent issue. Errors: bad kind, target, files, prompt or secret."""
    if kind not in ("code", "text"):
        raise ValueError("BR_BAD_KIND: expected code or text")
    if target not in TARGETS:
        raise ValueError("BR_BAD_TARGET: unsupported repository")
    if (not isinstance(files, list) or len(files) > 32 or not all(map(_valid_path, files))
            or len(set(files)) != len(files)):
        raise ValueError("BR_BAD_FILES: expected up to 32 distinct relative paths")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("BR_EMPTY_PROMPT: prompt required")
    if any(key in title or key in prompt for key in ("ghp_", "github_pat_", "AIza", "sk-", "-----BEGIN")):
        raise ValueError("BR_SECRET: possible secret in request")
    lines = ["DEEPSEEK-PHONE-BRIDGE/1"]
    prefix = "[DeepSeek]"
    if kind == "code":
        prefix = "[DeepSeek-Code]"
        lines.extend(["TARGET: someonee12345678-hue/" + target, "FILES: " + ", ".join(files)])
        if ready:
            lines.append("READY: yes")
    lines.extend(["", "PROMPT:", prompt])
    return {"title": f"{prefix} {title}", "body": "\n".join(lines)}
