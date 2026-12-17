"""Read-only lane selection and explanation.

Inputs: Issues, lane capabilities and observations.
Outputs: Read-only lane selection and explanation.
Errors: Invalid inputs or failed checks are reported to the caller.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess

from apccs2_job_fit import HOME_REPO, job_needs
from apccs2_lane_adapters import ADAPTERS
from apccs2_lane_register import load
from apccs2_router import LEGAL_TERMS, _normalized, _utc


def _reject(name, lane, needs, profile, observed, now, client):
    if lane["status"] != "active":
        return lane["status"] + (" - " + lane["off_reason"] if lane.get("off_reason") else "")
    if "kid" in needs["data"]:
        allowed = profile.get("allowlist", ()) if isinstance(profile, dict) else ()
        if (isinstance(allowed, str) or name not in allowed or lane.get("owner_only")
                or lane.get("owner-only")):
            return "kid profile restriction"
    for tag in needs["data"]:
        if tag in lane.get("never", []):
            return f"forbidden data: {tag}"
    for kind in needs["kinds"]:
        if kind not in lane["can"]:
            return f"cannot do {kind}"
    repo = needs["repo"]
    if repo and lane.get("repos") and repo not in lane["repos"]:
        return f"repository not allowed: {repo}"
    limits = {k: entry["value"] for k, entry in lane.get("limits", {}).items()}
    for key in needs["required_limits"]:
        if limits.get(key, "unknown") == "unknown":
            return f"unknown limit: {key}"
    if "workflow" in needs["kinds"] and limits.get("push_workflows", True) is not True:
        return "workflow push unavailable"
    if needs["web"] and "web_unlock" in limits:
        unlock = limits["web_unlock"]
        if unlock == "unknown" or _utc(unlock) > now:
            return f"web unavailable until {unlock}"
    until = observed.get("usage_out", {}).get(name)
    if until and _utc(until) > now:
        return f"usage out until {until}"
    adapter = ADAPTERS.get(lane["surface"]["type"])
    if not adapter:
        return "unsupported surface"
    try:
        ready, reason = adapter.status(lane, client)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        return f"readiness check failed: {error}"
    return None if ready else reason


def route(issue: dict, register: dict, observed: dict, now: datetime | str, client: object) -> dict:
    """Inputs: issue, register, observed, now, client
    usage_out maps IDs to UTC resets. pass_rate entries contain runs and rate.
    Outputs: Chosen lane, fallbacks, rejection reasons and needs.
    Errors: Invalid input or unavailable service."""
    needs = job_needs(issue)
    text = _normalized((issue.get("title") or "") + "\n" + (issue.get("body") or ""))
    profile = issue.get("profile", "owner")
    data = set(issue.get("data", []))
    if LEGAL_TERMS.search(text) or issue.get("legal") or "legal" in needs["kinds"]:
        data.add("legal")
    if profile == "kid" or isinstance(profile, dict) and profile.get("kind") == "kid":
        data.add("kid")
    for tag in ("private", "client", "kid"):
        if issue.get(tag) or re.search(rf"\b{tag}\b", text):
            data.add(tag)
    needs.update(data=sorted(data), required_limits=issue.get("required_limits", []),
                 web=bool(issue.get("web") or re.search(r"\bweb\b", text)))
    rejected, ranked = {}, []
    kind = needs["task_kind"]
    for name, lane in register["lanes"].items():
        reason = _reject(name, lane, needs, profile, observed, _utc(now), client)
        if reason is not None:
            rejected[name] = reason
            continue
        sample = observed.get("pass_rate", {}).get(name, {}).get(kind, {})
        best = lane["best_for"]
        position = best.index(kind) if kind in best else float("inf")
        rate = sample["rate"] if sample.get("runs", 0) >= 5 else -1
        ranked.append((-rate, position, lane["fallback_rank"], lane["cost_rank"], name))
    order = [row[-1] for row in sorted(ranked)]
    return dict(chosen=order[0] if order else None, fallbacks=order[1:], rejected=rejected, needs=needs)


class GitHub:
    def get(self, path: str) -> dict | None:
        """Inputs: path
        Outputs: Resource metadata or a missing label.
        Errors: Invalid input or unavailable service."""
        response = subprocess.run(["gh", "api", path], capture_output=True, text=True)
        if response.returncode and "/labels/" in path and "404" in response.stderr:
            return None
        response.check_returncode()
        return json.loads(response.stdout)


class Offline:
    def get(self, path: str) -> dict | None:
        """Inputs: path
        Outputs: Resource metadata or a missing label.
        Errors: Invalid input or unavailable service."""
        return {"state": "active", "workflow_runs": []}


def main() -> None:
    """Inputs: Local test fixtures or command arguments.
    Outputs: Printed routing explanation.
    Errors: Argument, file or API errors."""
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--explain", type=int)
    mode.add_argument("--explain-file", type=Path)
    args = parser.parse_args()
    if args.explain_file:
        print("Offline estimate assumes active workflows, present labels and idle lanes.")
        client = Offline()
        issue = {"body": args.explain_file.read_text(encoding="utf-8")}
    else:
        client = GitHub()
        issue = client.get(f"repos/{HOME_REPO}/issues/{args.explain}")
    decision = route(issue, load(), {}, datetime.now(timezone.utc), client)
    print("Chosen:", decision["chosen"])
    print("Fallbacks:", ", ".join(decision["fallbacks"]) or "none")
    for name, reason in decision["rejected"].items():
        print(f"Rejected {name}: {reason}")


if __name__ == "__main__":
    main()


_before_job_needs = job_needs
_before_route = route


def _url_research(issue: dict) -> bool:
    """Inputs: Job text. Outputs: Research with a URL. Errors: Invalid text."""
    text = (issue.get("title") or "") + "\n" + (issue.get("body") or "")
    return bool(re.search(r"\bresearch\b", text, re.I) and re.search(r"https?://", text, re.I))


def job_needs(issue: dict, profile: str | dict | None = None) -> dict:
    """Inputs: Job and profile. Outputs: Requirements including URL access. Errors: Invalid job."""
    needs = _before_job_needs(issue, profile)
    if _url_research(issue):
        needs["web"] = True
    return needs


def route(issue: dict, register: dict, observed: dict, now: datetime | str, client: object) -> dict:
    """Inputs: Job and lane state. Outputs: Lane decision. Errors: Invalid job or register."""
    # The original route recomputes web access from the issue after calling job_needs.
    if _url_research(issue):
        issue = dict(issue, web=True)
    return _before_route(issue, register, observed, now, client)
