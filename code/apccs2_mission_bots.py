"""Worker records, routing decisions and failure cards for Mission Control.

Inputs: worker status, queued tasks, and failure evidence.
Outputs: validated worker records, route choices, and owner-facing fixes.
Errors: malformed inputs raise ValueError.
"""

from datetime import datetime
import json
from pathlib import Path
import re

KINDS = ("code", "research", "test", "chat")
TIERS = {"local": 0, "cloud": 1, "plan": 2}
LANES = ("codex", "opencode", "muse")
DEEPSEEK_UNTIL = datetime.fromisoformat("2026-12-16T21:13:00-08:00")


def recorded_time(value: object) -> datetime | None:
    """Inputs: a timestamp. Outputs: an aware datetime or None. Errors: none."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
        return moment if moment.tzinfo else None
    except ValueError:
        return None


def load_workers(path: str | Path | None = None) -> list[dict]:
    """Inputs: an optional registry path. Outputs: worker records. Errors: invalid or unreadable registry."""
    path = Path(path) if path is not None else Path(__file__).with_name("apccs_workers.json")
    workers = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(workers, list) or not workers:
        raise ValueError("Expected a nonempty list of workers")
    seen = set()
    for worker in workers:
        if not isinstance(worker, dict):
            raise ValueError("Invalid worker record")
        ident = worker.get("id")
        kinds = worker.get("kinds")
        status = worker.get("status")
        if (not isinstance(ident, str) or not ident or ident in seen
                or not isinstance(worker.get("name"), str) or not worker["name"].strip()
                or worker.get("cost") not in ("free", "plan", "paid")
                or worker.get("tier") not in (*TIERS, "manual")
                or worker.get("lane") not in (*LANES, None)
                or type(worker.get("auto_route")) is not bool
                or not isinstance(kinds, list) or not kinds or any(kind not in KINDS for kind in kinds)
                or status not in ("ready", "busy", "out", "blocked")
                or "last_used" not in worker
                or (worker["last_used"] is not None and not recorded_time(worker["last_used"]))
                or (worker.get("out_until") is not None and not recorded_time(worker["out_until"]))
                or (worker.get("blocked_until") is not None and not recorded_time(worker["blocked_until"]))):
            raise ValueError("Invalid worker record")
        seen.add(ident)
    return workers


def worker_status(worker: dict, now: datetime) -> str:
    """Inputs: a worker and time. Outputs: effective availability. Errors: invalid worker or time."""
    if worker["id"] == "deepseek":
        return "blocked" if now < DEEPSEEK_UNTIL else "ready"
    until = recorded_time(worker.get("out_until"))
    return "ready" if worker["status"] == "out" and until and now >= until else worker["status"]


def route_task(workers: list[dict], kind: str, now: datetime, *, demo: bool = False) -> dict:
    """Inputs: workers, task kind and time. Outputs: choice and reason. Errors: unknown task kind."""
    if kind not in KINDS:
        raise ValueError("Unknown task kind")
    eligible = [
        worker for worker in workers
        if kind in worker["kinds"] and worker["auto_route"] and worker["tier"] in TIERS
        and worker["id"] not in ("deepseek", "claude") and worker["cost"] != "paid"
        and (worker["id"] != "qwen-web" or not demo)
        and worker_status(worker, now) == "ready"
    ]
    if not eligible:
        return {"worker": None, "reason": f"No ready automatic route for {kind}."}
    selected = min(eligible, key=lambda worker: (TIERS[worker["tier"]], worker["id"]))
    tier = {"local": "local", "cloud": "free cloud", "plan": "plan"}[selected["tier"]]
    return {"worker": selected["id"], "reason": f"{selected['name']} is ready for {kind} on the {tier} route."}


def suggest_tasks(workers: list[dict], queues: dict, now: datetime) -> dict:
    """Inputs: workers, queues and time. Outputs: depths and suggestions. Errors: invalid queues."""
    if not isinstance(queues, dict) or any(
        lane not in LANES or not isinstance(tasks, list) or any(
            not isinstance(task, dict) or type(task.get("number")) is not int
            or task["number"] < 1 or task.get("kind") not in KINDS
            or not isinstance(task.get("title"), str) for task in tasks)
        for lane, tasks in queues.items()
    ):
        raise ValueError("Invalid queue")
    pending = {lane: sorted(queues.get(lane, []), key=lambda task: task["number"]) for lane in LANES}
    depths = {lane: len(tasks) if lane in queues else None for lane, tasks in pending.items()}
    suggestions = []
    for worker in workers:
        if worker["lane"] not in pending or worker_status(worker, now) != "ready":
            continue
        tasks = pending[worker["lane"]]
        # The Codex workflow itself selects the oldest issue.
        candidates = tasks[:1] if worker["lane"] == "codex" else tasks
        task = next((item for item in candidates if item["kind"] in worker["kinds"]), None)
        if task:
            tasks.remove(task)
        suggestions.append({"worker": worker["id"], "lane": worker["lane"], "task": task})
    return {"depths": depths, "suggestions": suggestions}


FAILURES = (
    ("termux_off", r"bots can use termux.*(?:off|disabled)|termux.*access.*disabled|\b(?:access|toggle)[_-]off\b",
     "Turn on Bots can use Termux, then retry the phone job."),
    ("usage", r"usage limit|usage:\s*codex out|quota exceeded|rate.limit",
     "Wait for the usage reset, then start the job again."),
    ("sign_in", r"sign.in.*expired|(?:expired|invalid).*token|authentication failed|\b401\b",
     "Renew the worker’s sign-in, then retry the job."),
    ("timeout", r"timed?[_ -]?out|deadline exceeded|time limit",
     "Check what stalled and retry with a smaller job."),
    ("network", r"network|dns|connection (?:reset|refused)|could not resolve",
     "Restore the connection, then retry the job."),
    ("tests", r"tests?.*(?:fail|error)|(?:fail|error).*tests?|\bpytest\b|\bunittest\b",
     "Open the failing test output, fix the first failure, and rerun the tests."),
)


def classify_failure(text: str) -> dict:
    """Inputs: failure evidence. Outputs: cause and fix. Errors: empty or non-text evidence."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Expected failure text")
    for cause, pattern, fix in FAILURES:
        if re.search(pattern, text, re.IGNORECASE):
            return {"cause": cause, "fix": fix}
    return {"cause": "unknown", "fix": "Open the failed job log and check the first error."}


_WORKER_LIST = load_workers
_ROUTE_LADDER = route_task


def load_workers(path: str | Path | None = None) -> list[dict]:
    """Inputs: Registry path. Outputs: Validated profiled or legacy worker records.
    Errors: Invalid registry or file access raises.
    """
    from apccs2_fixit import registry

    workers = registry(path)
    if isinstance(workers, list):
        return _WORKER_LIST(path)
    records = workers.get("workers")
    if not isinstance(records, list) or not records:
        raise ValueError("Expected a nonempty list of workers")
    return _validated_worker_records(records)


def _validated_worker_records(records):
    seen = set()
    for worker in records:
        if not isinstance(worker, dict):
            raise ValueError("Invalid worker record")
        ident = worker.get("id")
        if (not isinstance(ident, str) or not ident or ident in seen
                or not isinstance(worker.get("name"), str) or not worker["name"].strip()
                or worker.get("cost") not in ("free", "plan", "paid")
                or worker.get("tier") not in (*TIERS, "manual")
                or worker.get("lane") not in (*LANES, None)
                or type(worker.get("auto_route")) is not bool
                or not isinstance(worker.get("kinds"), list) or not worker["kinds"]
                or any(kind not in KINDS for kind in worker["kinds"])
                or worker.get("status") not in ("ready", "busy", "out", "blocked")
                or "last_used" not in worker
                or any(worker.get(field) is not None and not recorded_time(worker[field])
                       for field in ("last_used", "out_until", "blocked_until"))):
            raise ValueError("Invalid worker record")
        seen.add(ident)
    return records


def workers_for_profile(workers: list[dict], profile: str, settings: dict | None, data: dict, now: datetime) -> list[dict]:
    """Inputs: Workers, profile, ledger and time. Outputs: Eligible workers and blocked workers.
    Errors: Invalid profile or settings raises.
    """
    from apccs2_fixit import profile_settings, repair_block

    profile_settings(profile, settings)
    effective = []
    for worker in workers:
        lane = worker["lane"] or worker["id"]
        restricted = profile == "kid" and (
            worker["cost"] != "free" or worker["tier"] not in ("local", "cloud")
        )
        metered = worker["lane"] is not None and repair_block(data, profile, settings, lane, now)
        if restricted or metered:
            worker = dict(worker, status="blocked", auto_route=False)
        effective.append(worker)
    return effective


def route_task(workers: list[dict], kind: str, now: datetime, *, demo: bool = False,
               profile: str = "owner", settings: dict | None=None, ledger: dict | None=None) -> dict:
    """Inputs: Workers, task type, time and profile. Outputs: Route choice.
    Errors: Invalid task or profile raises.
    """
    from apccs2_fixit import new_ledger, registry

    if profile != "owner" or ledger is not None:
        workers = workers_for_profile(workers, profile, settings or registry(), ledger or new_ledger(), now)
    return _ROUTE_LADDER(workers, kind, now, demo=demo)
