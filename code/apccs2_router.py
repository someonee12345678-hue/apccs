"""Deterministic lane selection and caller-owned JSONL decision records.

Inputs: tasks, lane capabilities, profiles, and UTC-aware decision times.
Outputs: routing decisions and JSONL records.
Errors: invalid inputs and unreadable lane defaults.
"""

import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

# Source: someonee12345678-hue/deepseek-phone-bridge, job_protocol.LEGAL_TERMS.
LEGAL_TERMS = re.compile(
    r"\b(?:legal|illegal|laws?|case[\W_]*law|court(?:room|house|s)?|lawsuits?|litigat\w*|"
    r"attorneys?|lawyers?|paralegals?|judges?|judicial|jurisprudence|statutes?|statutory|"
    r"plaintiffs?|defendants?|prosecut\w*|subpoenas?|affidavits?|indictments?|"
    r"legislation|ordinances?|jurisdiction|contracts?|torts?|arbitration|"
    r"legaltech|legalese|civil[\W_]+rights|criminal[\W_]+charges|uclrcde|canlii|tribunals?|self[\W_]*represented)\b",
    re.IGNORECASE,
)
DEEPSEEK_WEB_UNLOCK = datetime(2026, 12, 17, 5, 13, tzinfo=timezone.utc)
RESTRICTED_WORK = re.compile(r"(?<![\w.])\.github(?:[/\\]|\b)|\b(?:runners?|secrets?)\b")
PROFILES_PATH = Path(__file__).resolve().parent.parent / "plan" / "lane_profiles.json"


def _utc(now):
    if isinstance(now, str):
        now = datetime.fromisoformat(now)
    if now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    return now.astimezone(timezone.utc)


def _normalized(text):
    return unicodedata.normalize("NFKC", text).casefold().replace("_", " ")


def _blocked(name, lane, kid, allowlist, legal, restricted, now):
    if restricted and name != "codex":
        return True
    if kid and (name not in allowlist or lane.get("owner_only") or lane.get("owner-only")):
        return True
    if lane.get("cooldown") or lane.get("out_of_quota"):
        return True
    if lane.get("status") in ("cooldown", "out_of_quota"):
        return True
    identity = _normalized(" ".join((name, lane.get("provider", ""), lane.get("model", ""))))
    identity = re.sub(r"[^a-z0-9]+", " ", identity)
    deepseek = "deepseek" in identity
    web = "web" in identity.split() or lane.get("channel") == "web"
    return deepseek and (legal or (web and now < DEEPSEEK_WEB_UNLOCK))


def decide(
    task: str | dict,
    lanes: dict | None,
    profile: str | dict,
    now: str | datetime,
    *,
    failed_lanes: list[str] | tuple[str, ...] = (),
) -> dict:
    """Choose from a mapping of lane IDs to overrides, or use defaults with None.

    Inputs: task text or a mapping with text, optional paths, and boolean
    needs_code, needs_research and needs_workflows. Profile is "owner", "kid",
    or a mapping with kind and allowlist. Times must include a UTC offset.
    Outputs: chosen lane, eligible IDs in cost and ID order, reason and token estimate.
    Errors: ValueError for invalid times, allowlists or unknown failed lanes.
    Invalid task or lane entries and unreadable defaults propagate their errors.
    """
    if isinstance(task, str):
        task = {"text": task}
    now = _utc(now)
    text = task["text"]
    paths = task.get("paths", ())
    content = _normalized("\n".join((text, *paths)))
    legal = task.get("legal") or LEGAL_TERMS.search(content)
    restricted = task.get("needs_workflows") or RESTRICTED_WORK.search(content)
    kid = profile == "kid" or isinstance(profile, dict) and profile.get("kind") == "kid"
    allowlist = profile.get("allowlist", ()) if isinstance(profile, dict) else ()
    if isinstance(allowlist, str):
        raise ValueError("allowlist must be a collection of lane IDs")

    defaults = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
    if lanes is None:
        lanes = defaults
    catalog = {name: defaults.get(name, {}) | lane for name, lane in lanes.items()}
    est_tokens = (len(text.encode("utf-8")) + 3) // 4
    failed = set(failed_lanes)
    if failed.difference(catalog):
        raise ValueError("failed lanes must be present in the catalog")
    failed_rank = max((catalog[name]["cost_rank"] for name in failed), default=-1)
    requirements = {
        "can_code": task.get("needs_code"),
        "can_research": task.get("needs_research"),
        "can_edit_workflows": restricted,
    }
    eligible = []
    for name, lane in catalog.items():
        if _blocked(name, lane, kid, allowlist, legal, restricted, now):
            continue
        if est_tokens > lane["max_context"] or lane["cost_rank"] <= failed_rank:
            continue
        if all(not needed or lane.get(capability) is True for capability, needed in requirements.items()):
            eligible.append(name)

    candidates = sorted(eligible, key=lambda name: (catalog[name]["cost_rank"], name))
    chosen = next(iter(candidates), None)
    reason = "escalated" if failed else "cheapest_capable"
    if chosen is None:
        reason = "no_higher_eligible_lane" if failed else "no_eligible_lane"
    return dict(chosen=chosen, candidates=candidates, reason=reason, est_tokens=est_tokens)


def record_decision(task: str | dict, decision: dict, now: str | datetime) -> str:
    """Return one JSONL line using the Unity Gateway bounded-preview idea.

    Inputs: the original task, its routing decision and a timezone-aware time.
    Outputs: a newline-terminated JSON record with a digest and bounded preview.
    Errors: invalid task, decision or time.
    """
    text = task if isinstance(task, str) else task["text"]
    record = {
        "time": _utc(now).isoformat().replace("+00:00", "Z"),
        "task_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "task_length": len(text),
        "task_preview": text[:160] if len(text) > 160 else "",
        "candidates": decision["candidates"],
        "chosen": decision["chosen"],
        "reason": decision["reason"],
    }
    return json.dumps(record, ensure_ascii=True) + "\n"
