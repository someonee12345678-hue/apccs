"""Compare issue requirements with measured worker capabilities, offline by default.
Inputs: Issue records and worker configuration. Outputs: Job fit decisions and checks.
Errors: Invalid configuration or unavailable data.
"""
import argparse
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

import apccs2_capability as capability
from apccs2_automerge_rules import protected_path
from apccs2_fixit import HOME_REPO
from apccs2_router import LEGAL_TERMS
from apccs2_kid_models import DEFAULT_MODELS
from apccs2_stack import inspect_project, PROFILE_PATH

ROOT = Path(__file__).resolve().parents[1]
TOOL = r"[A-Za-z0-9_][\w.+-]*"
COMMANDS = ("build", "test", "lint", "format", "format_check")
LANES = {"opencode": "opencode_nvidia", "qwen-phone": "qwen4_local"}
ROUTES = {"codex": "codex-ci"}


def commands(text: str) -> tuple:
    """Inputs: text. Outputs: Executable and module names.
    Errors: None."""
    tools, modules = set(), set()
    for command in re.findall(r"`([^`\n]+)`", text):
        words = command.strip().split()
        if words and words[0] == "./gradlew":
            tools.add("gradle")
        if not words or not re.fullmatch(TOOL, words[0]):
            continue
        if len(words) == 1 and ("." in words[0] or words[0].isupper()):
            continue
        if words[0] in {"import", "from", "Repository:", "Missing"}:
            continue
        tools.add(words[0])
        if len(words) >= 3 and words[:2] == ["python3", "-m"] and re.fullmatch(TOOL, words[2]):
            modules.add(words[2])
        tools.update(re.findall(r"-exec (" + TOOL + r")\s", command))
        if "$(find " in command:
            tools.add("find")
    return tools | modules, modules


def inventory(now: datetime, root: Path=ROOT) -> dict:
    """Inputs: now, root. Outputs: Dated local tool availability.
    Errors: Invalid configuration or project data."""
    tools, modules = set(), set()
    profiles = json.loads(PROFILE_PATH.read_text())
    for profile in profiles.values():
        for config in [profile, *(v["overrides"] for v in profile.get("variants", []))]:
            aliases = {"Node.js": "node", "Python 3": "python3", "npm CLI": "npm", "OpenJDK": "java",
                       "Bats-core": "bats", "Maven": "mvn", "Android SDK (Android projects)": "sdkmanager"}
            tools.update(aliases.get(t, t.lower()) for t in config.get("tools", {}))
            names, mods = commands(" ".join(f"`{config[key]}`" for key in COMMANDS if key in config))
            tools.update(names)
            modules.update(mods)
    for path in root.rglob("HARNESS.md"):
        if not path.is_symlink():
            names, mods = commands(path.read_text())
            tools.update(names)
            modules.update(mods)
    return {"date": now.date().isoformat(), "tools": {
        tool: bool(shutil.which(tool) or (tool in modules and "." not in tool
                                          and importlib.util.find_spec(tool))) for tool in sorted(tools)}}


def job_needs(issue: dict, profile: str | dict | None=None) -> dict:
    """Inputs: issue, profile. Outputs: Repository, tasks, tools and policy constraints.
    Errors: Invalid configuration or project data."""
    config = profile if isinstance(profile, dict) else {}
    body = issue.get("body") or ""
    text = (issue.get("title") or "") + "\n" + body
    targets = re.findall(r"^Repository:[ \t]*([\w.-]+/[\w.-]+)[ \t]*\r?$", body, re.M)
    repo = targets[0] if len(targets) == 1 else ""
    paths = sorted({str(Path(p)) for p in re.findall(r"`([\w./+-]+)`", body)
                    if "/" in p or "." in p})
    kinds = [name for name, found in (
        ("legal", LEGAL_TERMS.search(text)), ("workflow", re.search(r"(?:\.github|runner)/", text)),
        ("ui", re.search(r"web/|panels?\b", text, re.I)), ("phone", re.search(r"\bphone\b", text, re.I)),
        ("research", re.search(r"\bresearch\b", text, re.I)), ("model", re.search(r"\bmodels?\b", text, re.I))
    ) if found]
    if not kinds or set(kinds) != {"research"} or re.search(r"\bcode\b", text, re.I):
        kinds.append("code")
    tools, modules = commands(body)
    for command in re.findall(r"(?i)\b(pip3?|npm)(?= install\b)|\b(git)(?= clone\b)|\b(curl|wget)\b", body):
        tools.update(name.lower() for name in command if name)
    rules = config.get("rules", (ROOT / "AGENTS.md").read_text() if repo == HOME_REPO else "")
    folder = config.get("project")
    named = re.search(r"(?im)^Project(?: folder)?:[ \t]*`?([\w./-]+)", body)
    if not named:
        named = re.search(r"`(projects/[\w.-]+)/?", body)
    if not folder and repo == HOME_REPO and named:
        candidate = (ROOT / named[1]).resolve()
        if (candidate.is_relative_to(ROOT) and candidate != ROOT and candidate.is_dir()
                and candidate.relative_to(ROOT).parts[0] not in {".git", ".github", "tools"}):
            folder = candidate
    stacks, fixes, harness = {}, {}, []
    if folder:
        folder = Path(folder)
        stacks = inspect_project(folder)["stacks"]
        harness = [name for name in ("HARNESS.md", "acceptance") if not (folder / name).exists()]
        if any((folder / file).is_symlink() for file in ("HARNESS.md", "AGENTS.md", "acceptance")):
            raise ValueError("Project rules and harness must be local")
        if "HARNESS.md" not in harness:
            tools.update(commands((folder / "HARNESS.md").read_text())[0])
        if (folder / "AGENTS.md").is_file():
            rules += "\n" + (folder / "AGENTS.md").read_text()
        for stack in stacks.values():
            for location in stack["locations"].values():
                tools.update(commands(" ".join(f"`{location[k]}`" for k in COMMANDS))[0])
                fixes.update(location.get("install", {}))
    imports = re.findall(r"(?:^|`)\s*(?:from|import)\s+([\w]+)", body, re.M)
    external = [m for m in imports if m not in sys.stdlib_module_names and not m.startswith("apccs")
                and not any((Path(folder or ROOT) / suffix).exists() for suffix in (m, m + ".py"))]
    conflicts = []
    if re.search(r"standard library only", rules, re.I) and (external or re.search(r"\b(?:pip3?|sdk)\b", text, re.I)):
        conflicts.append("a standard library only implementation")
    return dict(repo=repo, paths=paths, kinds=kinds, task_kind=kinds[0], stack="+".join(stacks) or "unknown",
                project=folder, harness=harness, fixes=fixes, tools=sorted(tools), modules=sorted(modules),
                secrets=sorted(set(re.findall(r"\b[A-Z][A-Z0-9_]*_(?:TOKEN|KEY|SECRET)\b", text))),
                network=bool(re.search(r"\b(?:(?:pip3?|npm)\s+install|git\s+clone|curl|wget|download)\b"
                                       r"|(?:fetch|get|request)\s*[(\s]*['\"`]?https://", text, re.I)),
                protected=[p for p in paths if protected_path(p)], conflicts=conflicts,
                tokens=len(text.encode()) + 128)


def lane_supply(worker: str) -> dict:
    """Inputs: worker. Outputs: Configured worker and capability metadata.
    Errors: Invalid configuration or project data."""
    workers = json.loads((ROOT / "code/apccs_workers.json").read_text())["workers"]
    lanes = json.loads((ROOT / "plan/lane_profiles.json").read_text())
    profiles = json.loads(capability.PROFILE_PATH.read_text())["profiles"]
    record = next((w for w in workers if w["id"] == worker), {"id": worker, "status": "unknown"})
    measured = next((p for p in profiles if p["route"] == ROUTES.get(worker, worker)), {})
    if worker == "qwen-phone" and os.getenv("CONDUCTOR_PHONE_MODEL"):
        measured = dict(measured, model=os.environ["CONDUCTOR_PHONE_MODEL"])
    model = measured.get("model", record.get("model", ""))
    if model and DEFAULT_MODELS.is_file():
        models = json.loads(DEFAULT_MODELS.read_text())["models"]
        entries = models.items() if isinstance(models, dict) else ((r["id"], r) for r in models)
        for name, entry in entries:
            names = {str(alias).casefold() for alias in (name, entry.get("id"), entry.get("name"), entry.get("model"))}
            if entry.get("access") == "owner-only" and names.intersection(model.casefold().split("/")):
                record["owner_only"] = True
    return {**record, **lanes.get(LANES.get(worker, worker), {}), **measured,
            "network": worker != "codex", "tools": {}, "secrets": None}


def check(needs: dict, supply: dict) -> dict:
    """Inputs: needs, supply. Outputs: Verdict with findings and dispatch steps.
    Errors: Invalid configuration or project data."""
    missing, steps, levels = [], [], []
    worker = supply["id"]

    def add(kind: str, need: str, level: str="GAP", fix: str="") -> None:
        """Inputs: kind, need, level, fix. Outputs: One finding added to the verdict.
        Errors: None."""
        levels.append(level)
        missing.append(dict(key=f"{kind}:{need}", kind=kind, need=need, fix=fix))

    blocked = supply.get("blocked_until")
    if blocked:
        until = datetime.fromisoformat(blocked)
        blocked = until > datetime.now(until.tzinfo)
    if supply.get("status") != "ready" or blocked:
        add("lane", f"{worker} unavailable")
    if (supply.get("access") == "owner-only" or supply.get("owner_only")
            or supply.get("owner-only") or supply.get("auto_route") is False):
        add("lane", "automatic routing disabled")
    if "legal" in needs["kinds"] and "deepseek" in (worker + str(supply.get("model"))).lower():
        add("lane", "legal work needs a different model")
    for kind, flag in (("code", "can_code"), ("research", "can_research"), ("workflow", "can_edit_workflows")):
        if kind in needs["kinds"] and (not supply.get(flag) or
                                       (kind != "workflow" and kind not in supply.get("kinds", []))):
            add("skill", kind)
    for path in needs["protected"]:
        add("protected", f"permission to change {path}")
    for conflict in needs["conflicts"]:
        add("rule", conflict)
    if needs["network"] and not supply["network"]:
        add("network", "network access")
    for secret in needs["secrets"]:
        if supply["secrets"] is None:
            steps.append(f"Secret {secret} availability NOT CHECKED.")
        elif secret not in supply["secrets"]:
            add("secret", secret, "OWNER", "Ask the Owner to configure the repository secret")
    for tool in needs["tools"]:
        present = supply["tools"].get(tool)
        if present in (None, "NOT CHECKED"):
            probe = f"command -v {tool}"
            steps.append(f"First check `{probe}`; if missing, stop with `Missing tool: {tool}`.")
        elif not present:
            fix = needs["fixes"].get(tool) if supply["network"] else None
            add("tool", tool, "SETUP" if fix else "GAP", fix or "")
    if needs["harness"]:
        add("harness", " and ".join(needs["harness"]), "SETUP", "refresh project harness")
    if needs["tokens"] > supply.get("max_context", sys.maxsize) // 2:
        add("context", "a smaller task", "SETUP", "split the task")
    kind, stack = needs["task_kind"], needs["stack"]
    for score in supply.get("scores", []):
        rate = score["success_rate"]
        if (score["task_kind"], score["stack"]) == (kind, stack) and rate is not None and rate < .8:
            add("score", f"{worker} success below 80% for {kind} on {stack}")
    book = capability.playbook({"failures": supply.get("failures", [])}, kind, stack)
    steps.extend([book["preamble"], *book["checks"]])
    verdict = next((v for v in ("OWNER", "GAP", "SETUP") if v in levels), "READY")
    reason = ", ".join(item["need"] for item in missing)
    line = f"Fit check: {worker} is waiting for {reason}." if missing else f"Fit check: ready on {worker}."
    return dict(verdict=verdict, missing=missing, playbook="\n".join(filter(None, steps)), line=line)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--issue-file", type=Path, required=True)
    parser.add_argument("--worker", required=True)
    args = parser.parse_args()
    result = check(job_needs(json.loads(args.issue_file.read_text())), lane_supply(args.worker))
    print(result["verdict"], result["line"])


# Cost of attempts and of successful jobs (#424).
from collections import defaultdict
from datetime import timedelta
from statistics import median

from apccs2_fixit import timestamp


def cost_table(receipts: list[dict], now: datetime) -> list[dict]:
    """Inputs: Unique terminal job receipts and an aware observation time.
    Outputs: Rolling costs per lane and job kind. Failed attempts count as spend.
    Errors: Conflicting duplicate jobs or a naive time raise ValueError.
    """
    if now.tzinfo is None:
        raise ValueError("Cost windows require an aware time")
    groups = defaultdict(list)
    seen = {}
    for job in receipts:
        key = job["lane"], job["run_id"]
        if key in seen:
            if seen[key] != job:
                raise ValueError("Conflicting job receipt")
            continue
        seen[key] = job
        at = timestamp(job["at"])
        if not at or at > now:
            continue
        for days in (7, 30):
            if now - timedelta(days=days) <= at:
                groups[days, job["task_kind"], job["lane"]].append(job)
    rows = []
    for (days, kind, lane), jobs in sorted(groups.items()):
        measured = [j for j in jobs if type(j["tokens"]) is int]
        costs = [j["tokens"] for j in measured]
        passed = sum(j["outcome"] == "OK" for j in measured)
        rate = sum(j["outcome"] == "OK" for j in jobs) / len(jobs)
        rows.append(dict(days=days, kind=kind, lane=lane, jobs=len(jobs),
                         pass_rate=rate, measured=len(costs),
                         median=median(costs) if costs else capability.UNKNOWN,
                         per_pass=sum(costs) / passed if passed else capability.UNKNOWN))
    return rows


def costly_lanes(rows: list[dict]) -> list[dict]:
    """Inputs: Rolling cost rows.
    Outputs: One flag per lane and kind, preferring the shorter matching window.
    Errors: Malformed table rows raise. Unmeasured jobs cannot establish a flag.
    """
    groups = defaultdict(list)
    for row in rows:
        if (row["pass_rate"] >= .8 and row["jobs"] >= 5 and row["measured"] >= 5
                and row["per_pass"] != capability.UNKNOWN):
            groups[row["days"], row["kind"]].append(row)
    flags = {}
    for _, candidates in sorted(groups.items()):
        cheapest = min(candidates, key=lambda item: item["per_pass"])
        for row in candidates:
            if row["per_pass"] > 2 * cheapest["per_pass"]:
                flags.setdefault((row["lane"], row["kind"]), dict(
                    lane=row["lane"], kind=row["kind"], days=row["days"],
                    per_pass=row["per_pass"], cheapest=cheapest["lane"],
                    baseline=cheapest["per_pass"]))
    return list(flags.values())


def weekly_cost_review(ledger: dict, rows: list[dict], now: datetime) -> list[dict]:
    """Inputs: Conductor ledger, current costs and UTC time.
    Outputs: Flags effective until the next weekly review, with one ledger row per flag.
    Errors: Malformed costs raise without replacing the prior review.
    """
    review = ledger.get("cost_review", {})
    last = timestamp(review.get("at"))
    if last and now < last + timedelta(days=7):
        return review["flags"]
    flags = costly_lanes(rows)
    at = now.isoformat()
    ledger["cost_review"] = {"at": at, "flags": flags}
    log = ledger.get("cost_log", [])
    ledger["cost_log"] = (log + [dict(flag, at=at, reason="passes but costly")
                                 for flag in flags])[-50:]
    return flags


def render_costs(rows: list[dict], flags: list[dict]) -> str:
    """Inputs: Rolling cost table and active weekly flags.
    Outputs: Markdown section with measurement coverage. Errors: Invalid rows raise.
    """
    def _fmt(value):
        return value if value == capability.UNKNOWN else f"{value:,.1f}".removesuffix(".0")

    active = {(flag["lane"], flag["kind"]) for flag in flags}
    lines = ["## Job costs", "",
             "Tokens per pass includes failed attempts. Only jobs with measured usage enter "
             "token statistics. Flags are reviewed weekly.", "",
             "| Days | Lane | Kind | Jobs | Pass rate | Measured | Median tokens/job | Tokens per passed job | Flag |",
             "|---:|---|---|---:|---:|---:|---:|---:|---|"]
    for row in rows:
        flag = "passes but costly" if (row["lane"], row["kind"]) in active else ""
        lines.append(f"| {row['days']} | {row['lane']} | {row['kind']} | {row['jobs']} "
                     f"| {row['pass_rate']:.0%} | {row['measured']} | {_fmt(row['median'])} "
                     f"| {_fmt(row['per_pass'])} | {flag} |")
    if not rows:
        lines.append("| 7 / 30 | — | — | 0 | — | 0 | unknown | unknown | |")
    return "\n".join(lines)
