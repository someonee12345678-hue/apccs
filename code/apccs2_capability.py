"""Build capability profiles from task-attributed measurement receipts.

Each receipt identifies a route, model, run id, source, task kind and stack.
Reports for the same run may contribute different fields. Missing fields stay unknown.

Inputs: Attributed measurements from fix-it, Codex CI, certification and bench sources.
Outputs: Capabilities, task scores and matching playbooks.
Errors: Invalid or conflicting receipts raise ValueError.
"""

import argparse
from collections import defaultdict
from collections.abc import Iterable
import json
from math import isfinite
from pathlib import Path
from statistics import median

from apccs2_fixit import tokens as codex_tokens

PROFILE_PATH = Path(__file__).resolve().parents[1] / "plan" / "CAPABILITY_PROFILES.json"
SOURCES = {"fix-it", "codex-ci", "certification", "bench"}
METRICS = ("tokens", "minutes", "context_limit", "cost")
TEXT_FIELDS = ("route", "model", "run_id", "source", "task_kind", "stack")


def _number(value, *, integral=False) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return False
    return isinstance(value, int) if integral else isfinite(value)


def build_profiles(receipts: Iterable[dict], routes: Iterable[dict] = ()) -> list[dict]:
    """Aggregate unique runs. Cost is measured in microdollars per completed attempt.

    Inputs: Measured receipts and optional route/model entries.
    Outputs: One profile per route/model.
    Errors: Invalid or conflicting measurements raise.
    """
    profiles = {(item["route"], item["model"]): {
        "route": item["route"], "model": item["model"], "name": item.get("name", item["model"]),
        "scores": [], "context_limit": None, "failures": [], "sources": [],
    } for item in routes}
    observations = {}
    for receipt in receipts:
        if not isinstance(receipt, dict) or any(
            not isinstance(receipt.get(key), str) or not receipt[key].strip() for key in TEXT_FIELDS
        ) or receipt["source"] not in SOURCES:
            raise ValueError("A receipt needs a route, model, run ID, recognized source, task kind and stack.")
        key = (receipt["route"], receipt["model"])
        if key not in profiles:
            profiles[key] = {"route": key[0], "model": key[1], "name": key[1],
                             "scores": [], "context_limit": None, "failures": [], "sources": []}
        profile = profiles[key]
        source = receipt["source"]
        if source not in profile["sources"]:
            profile["sources"].append(source)
        values = {metric: receipt[metric] for metric in METRICS if receipt.get(metric) is not None}
        if source == "codex-ci" and "comment" in receipt:
            comment = receipt["comment"]
            if not isinstance(comment, str):
                raise ValueError("The Codex receipt comment must be text.")
            count = codex_tokens(comment) or codex_tokens("Draft PR:\n" + comment)
            if count is not None:
                values["tokens"] = count
        for metric, value in values.items():
            if not _number(value, integral=metric in {"tokens", "context_limit"}) or (
                metric == "context_limit" and not value
            ):
                raise ValueError(f"Invalid measured {metric}.")
        outcome = receipt.get("outcome")
        if outcome not in (None, "OK", "FAILED", "NOT_RUN"):
            raise ValueError("Invalid measured outcome.")
        if outcome not in (None, "NOT_RUN"):
            values["outcome"] = outcome
        task, stack = receipt["task_kind"], receipt["stack"]
        values.update(task_kind=task, stack=stack)
        record = observations.setdefault((*key, receipt["run_id"]), {})
        if any(field in record and record[field] != value for field, value in values.items()):
            raise ValueError("Conflicting measurements for the same run.")
        record.update(values)
        if "failure_pattern" in receipt:
            if outcome != "FAILED" or any(not isinstance(receipt.get(field), str) or not receipt[field].strip()
                                          for field in ("failure_pattern", "mitigation", "check")):
                raise ValueError("Failure patterns require a failed run, mitigation and verification check.")
            failure = {"task_kind": task, "stack": stack, "problem": receipt["failure_pattern"],
                       "mitigation": receipt["mitigation"], "check": receipt["check"]}
            if failure not in profile["failures"]:
                profile["failures"].append(failure)

    groups = defaultdict(list)
    for (route, model, _), run in observations.items():
        profile = profiles[route, model]
        if "context_limit" in run:
            limits = [value for value in (profile["context_limit"], run["context_limit"]) if value is not None]
            profile["context_limit"] = min(limits)
        groups[route, model, run["task_kind"], run["stack"]].append(run)
    for (route, model, task, stack), runs in sorted(groups.items()):
        outcomes = [run["outcome"] for run in runs if "outcome" in run]
        score = {"task_kind": task, "stack": stack, "attempts": len(outcomes),
                 "success_rate": outcomes.count("OK") / len(outcomes) if outcomes else None}
        for metric in ("tokens", "minutes", "cost"):
            samples = [run[metric] for run in runs if metric in run]
            score[metric] = median(samples) if samples else None
        profiles[route, model]["scores"].append(score)
    return list(profiles.values())


def fixit_receipts(ledger: dict, attribution: list[dict]) -> list[dict]:
    """Join recorded Fix-it failures to explicitly attributed worker attempts.

    An attribution supplies the normal receipt identifiers and an occurrence
    (repository, event, attempt). Unattributed tool failures do not score a model.

    Inputs: Native Fix-it ledger and attributed occurrences.
    Outputs: Failure observations for the specified attempts.
    Errors: Missing occurrences or fields raise.
    """
    failures = {tuple(occurrence): row for row in ledger["failures"].values()
                for occurrence in row["occurrences"]}
    receipts = []
    for row in attribution:
        occurrence = tuple(row["occurrence"])
        if occurrence not in failures:
            raise ValueError("The attributed Fix-it occurrence is missing.")
        record = failures[occurrence]
        receipt = {key: row[key] for key in TEXT_FIELDS if key != "source"}
        receipt.update(source="fix-it", outcome="FAILED")
        if row.get("check") and record.get("class") and record.get("next"):
            receipt.update(failure_pattern=record["class"], mitigation=record["next"], check=row["check"])
        receipts.append(receipt)
    return receipts


def playbook(profile: dict, task_kind: str, stack: str) -> dict:
    """Build a prompt and verification checklist from matching failure evidence.

    Inputs: Profile, task kind and stack.
    Outputs: Prompt preamble, steps and verification checks.
    Errors: Malformed profile fields raise.
    """
    failures = [row for row in profile["failures"] if row["task_kind"] == task_kind and row["stack"] == stack]
    return {"preamble": "\n".join(f"Known failure: {row['problem']}. Apply: {row['mitigation']}"
                                  for row in failures),
            "steps": [row["mitigation"] for row in failures],
            "checks": [row["check"] for row in failures]}


def main() -> None:
    """Inputs: Local JSONL receipts and optional route and ledger files.
    Outputs: Profiles as JSON on standard output.
    Errors: Invalid input and missing files fail.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path, nargs="*")
    parser.add_argument("--registry", type=Path, default=PROFILE_PATH)
    parser.add_argument("--ladder", type=Path, help="Configured B2 ladder, including free model names")
    parser.add_argument("--fixit-ledger", type=Path)
    parser.add_argument("--fixit-attribution", type=Path)
    args = parser.parse_args()
    if bool(args.fixit_ledger) != bool(args.fixit_attribution):
        parser.error("the Fix-it ledger and attribution are required together")
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    receipts = (json.loads(line) for path in args.receipts
                for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    routes = {(row["route"], row["model"]): row for row in registry["profiles"]}
    if args.ladder:
        from apccs2_route_ladder import load_route_ladder
        ladder = load_route_ladder(args.ladder.read_text(encoding="utf-8"))
        for row in ladder["routes"]:
            if not row["paid"]:
                for model in row["models"]:
                    routes.setdefault((row["route"], model), {"route": row["route"], "model": model})
    failures = []
    if args.fixit_ledger:
        ledger = json.loads(args.fixit_ledger.read_text(encoding="utf-8"))
        attribution = json.loads(args.fixit_attribution.read_text(encoding="utf-8"))
        failures = fixit_receipts(ledger, attribution)
    registry["profiles"] = build_profiles([*failures, *receipts], routes.values())
    print(json.dumps(registry, indent=2))


if __name__ == "__main__":
    main()


# Job costs (#424). The runner's input count already includes cached input.
import re

UNKNOWN = "unknown"
_COUNT = r"([0-9]+(?:,[0-9]{3})*)"
_CODEX_USAGE = re.compile(
    rf"Tokens:\s*{_COUNT}\s+in(?:\s*\({_COUNT}\s+cached\))?,?\s*{_COUNT}\s+out\b", re.I)


def _count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(_COUNT, value):
        return int(value.replace(",", ""))
    return UNKNOWN


def _usage(incoming=None, cached=None, outgoing=None, total=None):
    incoming, cached, outgoing, total = map(_count, (incoming, cached, outgoing, total))
    if total == UNKNOWN and UNKNOWN not in (incoming, outgoing):
        total = incoming + outgoing
    return dict(tokens_in=incoming, cached_in=cached, tokens_out=outgoing, tokens=total)


def _usage_event(event):
    if event.get("event") == "record":
        # The budget's daily 'tokens' includes estimates for unmeasured jobs.
        if event.get("jobs", 1) != 1 or event.get("estimated"):
            return _usage()
        return _usage(total=event.get("measured_tokens", event.get("tokens")))
    data = event.get("usage") or event.get("tokens") or event
    if not isinstance(data, dict):
        return _usage()
    cache = data.get("cache") or data.get("input_tokens_details") or {}
    cached = data.get("cached_input_tokens", data.get("cached_tokens"))
    if isinstance(cache, dict):
        cached = cache.get("read", cache.get("cached_tokens", cached))
    return _usage(data.get("input_tokens", data.get("input")), cached,
                  data.get("output_tokens", data.get("output")),
                  data.get("total_tokens", data.get("total")))


def parse_usage(text: str, *, lane: str = "", run_id: str = "") -> dict:
    """Inputs: Codex comment, runner log or job summary.
    Outputs: Input, cached input, output and total token measurements.
    Errors: Non-text raises ValueError. Missing measurements stay unknown.
    """
    if not isinstance(text, str):
        raise ValueError("Expected usage text")
    steps = []
    result = _usage()
    for line in text.splitlines():
        match = _CODEX_USAGE.search(line)
        if match:
            return _usage(*match.groups())
        simple = re.fullmatch(r"\s*Tokens:\s*" + _COUNT + r"(?:\s+tokens)?\s*", line, re.I)
        if simple:
            return _usage(total=simple[1])
        if "lane_budget.py record" in line:
            budget_lane = re.search(r"--lane[ =]+([\w-]+)", line)
            if budget_lane and lane and lane != budget_lane[1]:
                continue
            measured = re.search(r"--tokens[ =]+" + _COUNT + r"\b", line)
            if measured and not re.search(r"--jobs(?:=| )(?!1\b)", line):
                result = _usage(total=measured[1])
        if "{" in line:
            try:
                event = json.loads(line[line.index("{"):])
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            part = event.get("part") or event
            if not isinstance(part, dict):
                continue
            if part.get("event") == "record" and (
                    lane and part.get("lane", lane) != lane
                    or run_id and part.get("run_id", run_id) != run_id):
                continue
            values = _usage_event(part)
            if values["tokens"] != UNKNOWN:
                if event.get("type") == "step_finish" or part.get("type") == "step-finish":
                    steps.append(values)
                else:
                    result = values
        elif re.search(r"\b(?:usage|tokens):", line, re.I):
            fields = dict(re.findall(
                r"\b(cached(?:_input)?|input|output|total|in|out)(?:_tokens)?[ :=]+" + _COUNT,
                line.lower()))
            if not fields:
                fields = {name: count for count, name in re.findall(
                    _COUNT + r"\s+(cached|input|output|total|in|out)\b", line.lower())}
            parsed = _usage(fields.get("input", fields.get("in")),
                            fields.get("cached", fields.get("cached_input")),
                            fields.get("output", fields.get("out")), fields.get("total"))
            if parsed["tokens"] != UNKNOWN:
                result = parsed
    if steps:
        return {key: sum(row[key] for row in steps)
                if all(row[key] != UNKNOWN for row in steps) else UNKNOWN for key in result}
    return result


def job_receipt(lane: str, run_id: str, needs: dict, outcome: str, at: str,
                *, model: str = UNKNOWN, harness: str = UNKNOWN, minutes: object = UNKNOWN,
                usage: str = "", budget: dict | None = None) -> dict:
    """Inputs: One attributed job, its terminal result and measured usage.
    Outputs: One receipt. Budget records only fill a missing total for this job.
    Errors: Invalid identity, outcome or duration raises ValueError.
    """
    if (not isinstance(lane, str) or not lane.strip() or not isinstance(run_id, str)
            or not run_id.strip() or outcome not in ("OK", "FAILED")):
        raise ValueError("A completed job needs a lane, ID and outcome")
    if minutes != UNKNOWN and not _number(minutes):
        raise ValueError("Invalid job duration")
    values = parse_usage(usage, lane=lane, run_id=run_id)
    if (values["tokens"] == UNKNOWN and budget and budget.get("event") == "record"
            and budget.get("lane") == lane and budget.get("run_id") == run_id):
        values["tokens"] = _usage_event(budget)["tokens"]
    return dict(route="codex-ci" if lane == "codex" else lane, lane=lane,
                run_id=run_id, task_kind=needs["task_kind"], stack=needs["stack"],
                model=model or UNKNOWN, harness=harness, minutes=minutes, at=at,
                outcome=outcome, source="codex-ci" if lane == "codex" else "job-fit",
                **values)


SOURCES.add("job-fit")
_build_measured_profiles = build_profiles


def build_profiles(receipts: Iterable[dict], routes: Iterable[dict] = ()) -> list[dict]:
    """Inputs: Capability or job-fit receipts and optional routes.
    Outputs: Existing capability scores, omitting unknown measurements.
    Errors: The original receipt validation applies to all measured values.
    """
    normalized = ({key: value for key, value in row.items()
                   if not (key in METRICS and value == UNKNOWN)}
                  if isinstance(row, dict) else row for row in receipts)
    return _build_measured_profiles(normalized, routes)
