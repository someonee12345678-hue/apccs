"""Shape lane prompts and classify terminal results.

Inputs: lane configuration and job records.
Outputs: validated prompts and actions.
Errors: invalid data or unavailable services.
"""
import json
from pathlib import Path
import re

from apccs2_failure_modes import model_id_violations
from apccs2_job_fit import HOME_REPO
from apccs2_lane_register import load

CHECKS = {"pr_exists", "tests_green", "deliverable_present", "sources_present",
          "no_legal_text", "model_is_qwen4"}
DEFAULT = Path(__file__).resolve().parents[1] / "plan/lane_harness.json"


def validate_harness(data: dict, register: dict | None = None) -> list[str]:
    """Inputs: data, register.
    Outputs: validation codes for invalid lanes, numbers and checks.
    Errors: invalid configuration or job data."""
    lanes = (register or load())["lanes"]
    errors = []
    if data.get("schema") != 1 or not isinstance(data.get("lanes"), dict):
        return ["LH_SCHEMA"]
    for name, row in data["lanes"].items():
        if name not in lanes:
            errors.append("LH_LANE")
        if not isinstance(row, dict) or not isinstance(row.get("validate"), list):
            errors.append("LH_FIELDS")
            continue
        if any(key not in CHECKS for key in row["validate"]):
            errors.append("LH_CHECK")
        if any(isinstance(v, (int, float)) and v < 0 for v in row.values()):
            errors.append("LH_NEGATIVE")
        if not {"prompt_shape", "batch_size", "timeout_minutes", "retries",
                "rate_limit", "cleanup"} <= row.keys():
            errors.append("LH_FIELDS")
        for key in ("batch_size", "research_batch_size"):
            if type(row.get(key, 1)) is not int or row.get(key, 1) < 1:
                errors.append("LH_SIZE")
    if any(v["status"] != "off" and k not in data["lanes"] for k, v in lanes.items()):
        errors.append("LH_MISSING")
    return errors


def load_harness(path: str | Path = DEFAULT) -> dict:
    """Inputs: path.
    Outputs: validated harness configuration.
    Errors: invalid configuration or job data."""
    data = json.loads(Path(path).read_text(encoding="utf8"))
    errors = validate_harness(data)
    if errors:
        raise ValueError(errors)
    return data


def prepare(job_text: str | dict, lane_id: str) -> list[str]:
    """Inputs: job_text, lane_id.
    Outputs: prompts with shared inline inputs repeated in each batch.
    Errors: invalid configuration or job data."""

    row = load_harness()["lanes"][lane_id]
    job = job_text if isinstance(job_text, dict) else {"body": job_text}
    body = job.get("body") or ""
    task, _, tail = body.partition("\n---\n")
    items = job.get("items", [])
    size = row["batch_size"]
    if lane_id == "codex":
        repo = re.search(r"(?im)^Repository: *(.*)$", task)
        task = re.sub(r"(?im)^Repository:.*\n?", "", task)
        task = "Repository: " + (repo[1] if repo else HOME_REPO) + "\n" + task
        if job.get("task_kind") == "research" or re.search("research", task, re.I):
            size = row["research_batch_size"]
    if not items and (size > 1 or lane_id == "codex"):
        lines = task.rstrip().splitlines()
        start = next((i for i, line in enumerate(lines)
                      if re.match(r"^(?:[-*]|\d+[.)]) ", line)
                      or (size > 1 and re.match(r"(?i)^item\b", line))), len(lines))
        if len(lines) - start > size and (size > 1 or "module family" in task.lower()):
            task, items = "\n".join(lines[:start]), lines[start:]
    prompts = []
    for i in range(0, max(1, len(items)), size):
        parts = [task, *items[i:i+size], job.get("inputs"), row["prompt_shape"],
                 "Checks", *("- " + key for key in row["validate"]), row["cleanup"]]
        if lane_id == "chatgpt":
            parts.append("Deliverable: " + job.get("deliverable", "answer.md"))
        if tail:
            parts.extend(["---", tail])
        prompts.append("\n".join(str(p) for p in parts if p))
    return prompts


def check(result: dict, lane_id: str) -> str:
    """Inputs: result, lane_id.
    Outputs: one action for the result and retry budget.
    Errors: invalid configuration or job data."""
    row = load_harness()["lanes"][lane_id]
    mode = result.get("failure_mode") or result.get("mode")
    if mode in row.get("retryable", []) and result.get("retries", 0) < row["retries"]:
        return "retry"
    known = {f["mode"] for f in load()["lanes"][lane_id]["known_failures"]}
    if mode:
        return "owner" if mode == "owner" or (mode in known and mode == "usage-out") else "next_lane"
    for key in row["validate"]:
        if key == "model_is_qwen4":
            model = str(result.get("model_id", "")).lower().split("/")[-1]
            if not re.fullmatch(r"qwen4(?:[.:-][a-z0-9_.:-]+)?", model) or model_id_violations("local/" + model, {"local/": "local/qwen4"}):
                return "next_lane"
        elif result.get(key) is not True:
            return "owner" if key == "no_legal_text" else "next_lane"
    return "done"
