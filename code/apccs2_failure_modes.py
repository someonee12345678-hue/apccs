"""Weekly failure modes for the bot factory (apccs #420).

Inputs: Failed workflow runs and related issues from apccs, Opencode- and
workflows, read through an injected GitHub client; mode rules from
plan/failure_modes.json; an optional free-model note callable and a lane
budget callable for traces no rule matches.
Outputs: Traces coded to named modes, per-mode weekly counts, one markdown
page (Workflows issue "Failure modes (weekly)", edited in place, apccs
fallback), suggested modes from open-coding notes, pre-merge code checks for
the top modes, and once-per-mode codex-ci job issues for Opencode- checks.
Errors: Client and model errors are reported in the result dict, never
raised into the Conductor tick; secret-looking text is redacted before any
trace line is stored or rendered. Standard library only, Python 3.11.
"""

from __future__ import annotations

import ast
import json
import os
import re
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

OWNER = "someonee12345678-hue"
REPOS = (f"{OWNER}/apccs", f"{OWNER}/Opencode-", f"{OWNER}/workflows")
PAGE_REPO = f"{OWNER}/workflows"
FALLBACK_REPO = f"{OWNER}/apccs"
PAGE_TITLE = "Failure modes (weekly)"
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure", "action_required"}
LANE_WORDS = ("codex", "opencode")
MAX_NOTES_PER_WEEK = 30
VANCOUVER = ZoneInfo("America/Vancouver")
# The token environment names the Conductor already uses (apccs2_conductor
# ConductorGitHub); values are read from the environment only, never printed.
TOKEN_ENV_NAMES = ("CONDUCTOR_TOKEN", "APCCS_GITHUB_READ_TOKEN", "GH_TOKEN")
MODES_PATH = Path(__file__).resolve().parents[1] / "plan" / "failure_modes.json"

_SECRET = re.compile(
    r"(?i)(gh[pousr]_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9_-]{8,}"
    r"|AKIA[0-9A-Z]{12,}|xox[baprs]-[A-Za-z0-9-]{8,}"
    r"|(?:api[_-]?key|access[_-]?token|auth|bearer|password|secret|token)"
    r"\s*[:=]\s*\S+|[A-Za-z0-9+/=_-]{40,})")
_ERROR_HINT = re.compile(
    r"(?i)error|fail|exception|traceback|429|timed?\s*out|refused|missing|"
    r"invalid|denied|not found|too (?:many|large)|limit|balance|startup")


def redact(line: str) -> str:
    """Inputs: One log line. Outputs: The line with key-like text removed.
    Errors: None."""
    return _SECRET.sub("[redacted]", str(line))[:300]


def error_lines(text: str, limit: int = 20) -> list[str]:
    """Inputs: Raw log text. Outputs: First error-looking lines, redacted.
    Errors: None; non-error text yields the first lines instead."""
    lines = [redact(line.strip()) for line in str(text).splitlines() if line.strip()]
    hits = [line for line in lines if _ERROR_HINT.search(line)]
    return (hits or lines)[:limit]


def load_modes(path: Path | str | None = None) -> list[dict]:
    """Inputs: Optional path to failure_modes.json.
    Outputs: Mode dicts in file order (rule order is match order).
    Errors: OSError/ValueError propagate to the caller."""
    data = json.loads(Path(path or MODES_PATH).read_text(encoding="utf-8"))
    modes = data["modes"] if isinstance(data, dict) else data
    for mode in modes:
        re.compile(mode["rule"])
    return modes


def _trace_text(trace: dict) -> str:
    parts = [trace.get("repo", ""), trace.get("workflow", ""), trace.get("step", ""),
             trace.get("conclusion", ""), trace.get("kind", "")]
    parts += list(trace.get("error_lines") or [])
    return "\n".join(str(part) for part in parts)


def code(trace: dict, modes: list[dict] | None = None) -> str | None:
    """Inputs: One trace and the mode rules.
    Outputs: The first matching mode name, or None when unmatched.
    Errors: A bad rule regex raises re.error (load_modes checks first)."""
    text = _trace_text(trace)
    for mode in (modes if modes is not None else load_modes()):
        if re.search(mode["rule"], text, re.I | re.M):
            return mode["mode"]
    return None


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _run_trace(repo: str, run: dict, client: object) -> dict:
    lines: list[str] = []
    step = str(run.get("step") or "")
    if hasattr(client, "run_error_lines") and callable(client.run_error_lines):
        try:
            got = client.run_error_lines(repo, run)
            if isinstance(got, dict):
                step = step or str(got.get("step") or "")
                lines = list(got.get("error_lines") or [])
            elif isinstance(got, str):
                lines = error_lines(got)
            else:
                lines = [redact(line) for line in (got or [])][:20]
        except Exception:  # log read is best-effort; the run itself is the trace
            lines = []
    if not lines:
        lines = error_lines(str(run.get("error") or run.get("name") or ""))
    return {
        "repo": repo, "workflow": str(run.get("name") or run.get("workflow") or ""),
        "step": step, "conclusion": str(run.get("conclusion") or ""),
        "run_link": str(run.get("html_url") or run.get("run_link") or ""),
        "time": _parse_time(run.get("created_at") or run.get("time")),
        "error_lines": lines[:20], "kind": str(run.get("kind") or "run"),
        "pull_requests": run.get("pull_requests") or [],
    }


def collect(since: datetime, client: object | None = None,
            repos: tuple[str, ...] = REPOS,
            until: datetime | None = None) -> list[dict]:
    """Inputs: Window start, an injected client with list_runs(repo, since)
    (and optionally run_error_lines, list_issues, factory_repairs), repos.
    Outputs: Traces for failed/timed-out/startup-failure runs, Codex CI and
    OpenCode lane runs that ended without a PR, factory repair results and
    codex-ci-fix issues, where the client supports each source.
    Errors: A source the client lacks is skipped; client errors propagate
    per repo only through weekly(), which records them."""
    client = client if client is not None else GitHubClient()
    until = until or datetime.now(timezone.utc)
    traces: list[dict] = []
    for repo in repos:
        for run in client.list_runs(repo, since) or []:
            when = _parse_time(run.get("created_at") or run.get("time"))
            if when is not None and not (since <= when <= until):
                continue
            conclusion = str(run.get("conclusion") or "")
            name = str(run.get("name") or run.get("workflow") or "").casefold()
            lane_no_pr = (any(word in name for word in LANE_WORDS)
                          and conclusion not in ("", "success", "cancelled", "skipped")
                          and not (run.get("pull_requests") or []))
            if conclusion in FAILED_CONCLUSIONS or lane_no_pr:
                trace = _run_trace(repo, run, client)
                if lane_no_pr and conclusion not in FAILED_CONCLUSIONS:
                    trace["kind"] = "lane-no-pr"
                traces.append(trace)
        if hasattr(client, "list_issues") and callable(client.list_issues):
            try:
                issues = client.list_issues(repo, "codex-ci-fix") or []
            except Exception:
                issues = []
            for issue in issues:
                when = _parse_time(issue.get("created_at"))
                if when is not None and not (since <= when <= until):
                    continue
                traces.append({
                    "repo": repo, "workflow": "codex-ci-fix issue", "step": "",
                    "conclusion": "failure", "kind": "codex-ci-fix",
                    "run_link": str(issue.get("html_url") or ""), "time": when,
                    "error_lines": error_lines(
                        f"{issue.get('title', '')}\n{issue.get('body', '')}"),
                    "pull_requests": []})
        if hasattr(client, "factory_repairs") and callable(client.factory_repairs):
            try:
                rows = client.factory_repairs(repo, since) or []
            except Exception:
                rows = []
            for row in rows:
                trace = _run_trace(repo, {**row, "kind": "factory-repair",
                                          "name": row.get("name") or "factory repair",
                                          "conclusion": row.get("conclusion") or "failure"},
                                   client)
                traces.append(trace)
    traces.sort(key=lambda trace: trace["time"] or since)
    return traces


def open_coding(unmatched: list[dict], note_fn: object | None,
                budget_ok: object | None = None,
                cap: int = MAX_NOTES_PER_WEEK) -> dict:
    """Inputs: Unmatched traces, a free-model note callable (trace -> str),
    an optional budget callable (trace -> bool) asked before each call.
    Outputs: {"notes": [{trace, note}], "skipped": n, "over_cap": n}; at
    most cap model calls, a lane with no budget room is skipped.
    Errors: A note call that raises is recorded as a skipped trace."""
    notes, skipped = [], 0
    for trace in unmatched[:cap]:
        if note_fn is None or (callable(budget_ok) and not budget_ok(trace)):
            skipped += 1
            continue
        try:
            note = str(note_fn(trace)).strip().splitlines()[0][:200]
        except Exception:
            skipped += 1
            continue
        notes.append({"trace": trace, "note": redact(note)})
    return {"notes": notes, "skipped": skipped,
            "over_cap": max(0, len(unmatched) - cap)}


_STOP = {"the", "a", "an", "was", "were", "with", "without", "from", "that",
         "this", "run", "failed", "failure", "error", "job", "step", "and"}


def group_notes(notes: list[dict]) -> list[dict]:
    """Inputs: Open-coding notes. Outputs: Suggested modes grouped by the
    strongest shared word, each with its notes. Errors: None."""
    groups: dict[str, list[dict]] = {}
    for item in notes:
        words = [w for w in re.findall(r"[a-z][a-z0-9_-]{2,}", item["note"].casefold())
                 if w not in _STOP]
        key = Counter(words).most_common(1)[0][0] if words else "unmatched"
        groups.setdefault(key, []).append(item)
    return [{"suggested_mode": key, "notes": items, "count": len(items),
             "status": "suggested"}
            for key, items in sorted(groups.items(), key=lambda kv: -len(kv[1]))]


def promote_suggestion(suggestion: dict, rule: str, traces: list[dict],
                       owner_job: str = "needs-claude") -> dict:
    """Inputs: A suggested mode, its regex/code-check rule, all traces.
    Outputs: The mode as a rule plus how many traces it re-codes; a
    suggestion becomes a rule only through this re-run over all traces.
    Errors: re.error for a bad rule."""
    pattern = re.compile(rule, re.I | re.M)
    matched = [t for t in traces if pattern.search(_trace_text(t))]
    return {"mode": suggestion["suggested_mode"], "rule": rule,
            "owner_job": owner_job, "status": "active",
            "example": matched[0]["run_link"] if matched else "",
            "recoded": len(matched)}


def week_label(moment: datetime) -> str:
    """Inputs: A moment. Outputs: ISO week label in Vancouver time.
    Errors: None."""
    iso = moment.astimezone(VANCOUVER).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def week_marker(label: str) -> str:
    """Inputs: Week label. Outputs: The page marker for that week.
    Errors: None."""
    return f"<!-- failure-modes-week:{label} -->"


def count(traces: list[dict], week_start: datetime,
          modes: list[dict] | None = None) -> list[dict]:
    """Inputs: Coded or uncoded traces, this week's start, mode rules.
    Outputs: Per mode: this week, last week, first/last seen, repo(s),
    owner job, status, first error line and an example run link.
    Errors: None; unmatched traces count under "unmatched"."""
    modes = modes if modes is not None else load_modes()
    by_name = {mode["mode"]: mode for mode in modes}
    last_start = week_start - timedelta(days=7)
    rows: dict[str, dict] = {}
    for trace in traces:
        name = trace.get("mode") or code(trace, modes) or "unmatched"
        when = trace.get("time")
        row = rows.setdefault(name, {
            "mode": name, "this_week": 0, "last_week": 0, "first_seen": when,
            "last_seen": when, "repos": set(), "example": trace.get("run_link", ""),
            "first_error": (trace.get("error_lines") or [""])[0],
            "owner_job": by_name.get(name, {}).get("owner_job", "needs-claude"),
            "status": by_name.get(name, {}).get("status", "unmatched")})
        if when is not None:
            if week_start <= when < week_start + timedelta(days=7):
                row["this_week"] += 1
            elif last_start <= when < week_start:
                row["last_week"] += 1
            if row["first_seen"] is None or when < row["first_seen"]:
                row["first_seen"] = when
            if row["last_seen"] is None or when > row["last_seen"]:
                row["last_seen"], row["example"] = when, trace.get("run_link", "")
        row["repos"].add(trace.get("repo", ""))
    result = []
    for row in rows.values():
        row = {**row, "repos": sorted(r for r in row["repos"] if r),
               "repo": ", ".join(sorted(r for r in row["repos"] if r))}
        result.append(row)
    return sorted(result, key=lambda r: (-r["this_week"], -r["last_week"], r["mode"]))


def _trend(this_week: int, last_week: int) -> str:
    return "▲" if this_week > last_week else "▼" if this_week < last_week else "→"


def render_page(rows: list[dict], notes: list[dict], label: str,
                judges: list[dict] | None = None,
                fallback_note: str = "") -> str:
    """Inputs: Count rows, unmatched notes, week label, judge states.
    Outputs: The page body: marker, mode table, unmatched notes, judges.
    Errors: None."""
    lines = [week_marker(label), f"# {PAGE_TITLE} — {label}", ""]
    if fallback_note:
        lines += [f"> {fallback_note}", ""]
    lines += ["| Mode | This week | Last week | Trend | First error line | Example run | Owner job |",
              "|---|---:|---:|---|---|---|---|"]
    for row in rows:
        first = redact(row.get("first_error", "")).replace("|", "\\|")[:120]
        example = row.get("example") or ""
        link = f"[run]({example})" if example.startswith("http") else example
        spec = " (spec: wording fix)" if row.get("status") == "spec" else ""
        lines.append(f"| {row['mode']}{spec} | {row['this_week']} | {row['last_week']} "
                     f"| {_trend(row['this_week'], row['last_week'])} | {first} "
                     f"| {link} | {row.get('owner_job', '')} |")
    lines += ["", "## Unmatched-trace notes", ""]
    if notes:
        lines += [f"- {redact(item['note'])} ({item['trace'].get('run_link', '')})"
                  for item in notes]
    else:
        lines.append("- None this week.")
    if judges:
        lines += ["", "## Model judges", ""]
        for judge in judges:
            state = "on" if judge.get("enabled") else "off (below the bar)"
            lines.append(f"- {judge['mode']}: {state}; sample {judge.get('sample', 0)}, "
                         f"TPR {judge.get('tpr', 0):.2f}, TNR {judge.get('tnr', 0):.2f}")
    lines += ["", "_Counts are coded by deterministic rules in "
              "plan/failure_modes.json; unmatched traces get at most "
              f"{MAX_NOTES_PER_WEEK} free-model notes a week._"]
    return "\n".join(lines) + "\n"


def judge_gate(sample: list, mode: str = "") -> dict:
    """Inputs: Labelled sample of (actual, predicted) pass/fail pairs, one
    narrow mode per judge. Outputs: Enabled only at sample >= 30 with
    TPR >= 0.9 first and then TNR >= 0.9; rates and sample size.
    Errors: None; an empty or one-sided sample stays off."""
    pairs = [(bool(a), bool(p)) for a, p in sample]
    positives = [p for a, p in pairs if a]
    negatives = [p for a, p in pairs if not a]
    tpr = sum(positives) / len(positives) if positives else 0.0
    tnr = sum(not p for p in negatives) / len(negatives) if negatives else 0.0
    enabled = len(pairs) >= 30 and tpr >= 0.9 and tnr >= 0.9
    return {"mode": mode, "enabled": enabled, "sample": len(pairs),
            "tpr": tpr, "tnr": tnr}


def judge_modes_are_single(judges: list[dict]) -> bool:
    """Inputs: Judge configs. Outputs: True when at most one judge per mode.
    Errors: None."""
    names = [judge.get("mode") for judge in judges]
    return len(names) == len(set(names))


# --- Pre-merge code checks for the top modes (pure functions) ---

def sparse_checkout_paths(gate_text: str) -> list[str]:
    """Inputs: Gate workflow text. Outputs: Its sparse-checkout paths.
    Errors: None."""
    paths, inside = [], False
    for line in str(gate_text).splitlines():
        if re.match(r"\s*sparse-checkout:\s*\|?\s*$", line):
            inside = True
            continue
        if inside:
            match = re.match(r"\s+([\w./-]+\.py|[\w./-]+\.md|STOP)\s*$", line)
            if match:
                paths.append(match.group(1))
            elif line.strip():
                inside = False
    return paths


def top_level_local_imports(source: str) -> set[str]:
    """Inputs: Module source. Outputs: Top-level apccs2_ imports; lazy
    imports inside functions/try blocks are optional by design.
    Errors: SyntaxError propagates."""
    found = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            found |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return {name for name in found if name.startswith("apccs2_")}


def sparse_checkout_missing(module_sources: dict[str, str],
                            gate_text: str) -> list[str]:
    """Inputs: {module: source} for conductor/automerge rules, gate text.
    Outputs: code/<module>.py paths imported but missing from the gate's
    sparse-checkout list (the ModuleNotFoundError mode). Errors: None."""
    listed = set(sparse_checkout_paths(gate_text))
    needed = {f"code/{name}.py" for name in module_sources}
    for source in module_sources.values():
        needed |= {f"code/{name}.py" for name in top_level_local_imports(source)}
    return sorted(needed - listed)


BUILTINS = {"list", "dict", "set", "type", "str", "int", "float", "bool",
            "tuple", "object", "id", "input", "format", "filter", "map"}


def builtin_shadow_violations(source: str) -> list[str]:
    """Inputs: Python source. Outputs: "Class.method" where a class defines
    a builtin-named method and the same class uses that name in an
    annotation (the 'function' object is not subscriptable mode).
    Errors: SyntaxError propagates."""
    violations = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        methods = {item.name for item in node.body
                   if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}
        shadowed = methods & BUILTINS
        if not shadowed:
            continue
        annotated = set()
        for item in ast.walk(node):
            if isinstance(item, ast.arg) and item.annotation is not None:
                annotated |= {n.id for n in ast.walk(item.annotation)
                              if isinstance(n, ast.Name)}
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and item.returns is not None:
                annotated |= {n.id for n in ast.walk(item.returns)
                              if isinstance(n, ast.Name)}
            if isinstance(item, ast.AnnAssign):
                annotated |= {n.id for n in ast.walk(item.annotation)
                              if isinstance(n, ast.Name)}
        violations += [f"{node.name}.{name}" for name in sorted(shadowed & annotated)]
    return violations


def model_id_violations(text: str, expected_prefixes: dict[str, str]) -> list[str]:
    """Inputs: opencode.json/workflow text and {model substring: required
    provider prefix}. Outputs: Model ids missing their provider prefix
    (the minimax id mode). Errors: None."""
    violations = []
    for model_id in re.findall(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+", str(text)):
        for needle, prefix in expected_prefixes.items():
            if needle in model_id and not model_id.startswith(prefix):
                violations.append(model_id)
    return sorted(set(violations))


def issues_prompt_violations(workflow_text: str) -> list[str]:
    """Inputs: One workflow file's text. Outputs: Problems where an
    issues-event path passes no PROMPT (the missing-PROMPT mode).
    Errors: None."""
    text = str(workflow_text)
    if not re.search(r"(?m)^\s*issues\s*:", text):
        return []
    if re.search(r"(?i)\bPROMPT\b\s*[:=]", text):
        return []
    return ["issues-event workflow passes no PROMPT"]


CHECK_JOBS = {
    "opencode-wrong-model-id": "Add a pre-merge check in Opencode- PR tests: "
        "every model id in opencode.json and the workflows has the provider "
        "prefix the provider expects (see apccs plan/failure_modes.json).",
    "opencode-missing-prompt": "Add a pre-merge check in Opencode- PR tests: "
        "every issues-event path in a workflow passes a PROMPT.",
}


def open_opencode_check_jobs(client: object, modes: list[dict]) -> list[str]:
    """Inputs: Client with list_issues/create_issue, mode rules.
    Outputs: Titles of codex-ci job issues opened, once per Opencode- mode
    with a code check, deduped by marker; existing ones are not reopened.
    Errors: Client errors propagate to weekly(), which records them."""
    opened = []
    existing = ""
    if hasattr(client, "list_issues") and callable(client.list_issues):
        for label in ("codex-ci", "codex-ci-fix"):
            try:
                for issue in client.list_issues(FALLBACK_REPO, label) or []:
                    existing += f"{issue.get('title', '')}\n{issue.get('body', '')}\n"
            except Exception:
                pass
    for mode in modes:
        name = mode["mode"]
        if name not in CHECK_JOBS or f"failure-mode-check:{name}" in existing:
            continue
        body = (f"Repository: {OWNER}/Opencode-\n\n{CHECK_JOBS[name]}\n\n"
                f"<!-- failure-mode-check:{name} -->\n"
                "Opened by apccs2_failure_modes weekly run (apccs #420), "
                "once per mode. One passing and one failing made-up-data "
                "test each.")
        client.create_issue(FALLBACK_REPO, f"Pre-merge check: {name}", body,
                            labels=["codex-ci"])
        opened.append(name)
    return opened


class GitHubClient:
    """Real client over the GitHub REST API.

    Inputs: Token environment names (values never printed or stored).
    Outputs: list_runs/list_issues/create_issue/update_issue/find_issue.
    Errors: urllib errors propagate; a missing token raises RuntimeError
    naming only the environment variables checked."""

    def __init__(self, token_env_names: tuple[str, ...] = TOKEN_ENV_NAMES):
        self._token = next((os.environ[name] for name in token_env_names
                            if os.environ.get(name)), "")
        if not self._token:
            raise RuntimeError("no token in " + "/".join(token_env_names))

    def _api(self, path: str, method: str = "GET",
             data: dict | None = None) -> object:
        request = urllib.request.Request(
            f"https://api.github.com/{path}", method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Accept": "application/vnd.github+json",
                     "Authorization": f"Bearer {self._token}",
                     "Content-Type": "application/json",
                     "User-Agent": "apccs2-failure-modes"})
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
        return json.loads(body) if body else {}

    def list_runs(self, repo: str, since: datetime) -> list[dict]:
        """Inputs: Repo and window start. Outputs: Recent workflow runs.
        Errors: HTTP errors propagate."""
        stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = self._api(f"repos/{repo}/actions/runs?per_page=100&created=>={stamp}")
        return result.get("workflow_runs", []) if isinstance(result, dict) else []

    def run_error_lines(self, repo: str, run: dict) -> dict:
        """Inputs: Repo and run. Outputs: Failed step name and error lines
        from job/step conclusions (log bodies are not fetched).
        Errors: HTTP errors propagate to collect(), which tolerates them."""
        result = self._api(f"repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100")
        lines, step = [], ""
        for job in (result.get("jobs", []) if isinstance(result, dict) else []):
            for item in job.get("steps") or []:
                if item.get("conclusion") in FAILED_CONCLUSIONS:
                    step = step or str(item.get("name") or "")
                    lines.append(f"{job.get('name', '')} / {item.get('name', '')}: "
                                 f"{item.get('conclusion', '')}")
        return {"step": step, "error_lines": [redact(line) for line in lines][:20]}

    def list_issues(self, repo: str, label: str) -> list[dict]:
        """Inputs: Repo and label. Outputs: Open issues with that label.
        Errors: HTTP errors propagate."""
        result = self._api(f"repos/{repo}/issues?state=open&labels={label}&per_page=100")
        return result if isinstance(result, list) else []

    def find_issue(self, repo: str, title: str) -> dict | None:
        """Inputs: Repo and exact title. Outputs: The open issue or None.
        Errors: HTTP errors propagate."""
        result = self._api(f"repos/{repo}/issues?state=open&per_page=100")
        for issue in result if isinstance(result, list) else []:
            if issue.get("title") == title and "pull_request" not in issue:
                return issue
        return None

    def create_issue(self, repo: str, title: str, body: str,
                     labels: list[str] | None = None) -> dict:
        """Inputs: Repo, title, body, labels. Outputs: Created issue.
        Errors: HTTP errors propagate."""
        data: dict = {"title": title, "body": body}
        if labels:
            data["labels"] = labels
        return self._api(f"repos/{repo}/issues", "POST", data)

    def update_issue(self, repo: str, number: int, body: str) -> dict:
        """Inputs: Repo, issue number, new body. Outputs: Updated issue.
        Errors: HTTP errors propagate."""
        return self._api(f"repos/{repo}/issues/{number}", "PATCH", {"body": body})


class ConductorClient:
    """Adapter over the Conductor's GitHub object (api/cross/pages).

    Inputs: A ConductorGitHub-like object. Outputs: The client protocol
    above, using the Conductor's cross-repo token handling.
    Errors: The wrapped object's errors propagate."""

    def __init__(self, github: object):
        self.github = github

    def _cross(self, repo: str) -> dict:
        if hasattr(self.github, "cross") and callable(self.github.cross):
            return self.github.cross(repo)
        return {}

    def list_runs(self, repo: str, since: datetime) -> list[dict]:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = self.github.api(
            f"repos/{repo}/actions/runs?per_page=100&created=>={stamp}",
            **self._cross(repo))
        return result.get("workflow_runs", []) if isinstance(result, dict) else []

    def list_issues(self, repo: str, label: str) -> list[dict]:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        return list(self.github.pages(
            f"repos/{repo}/issues?state=open&labels={label}", **self._cross(repo)))

    def find_issue(self, repo: str, title: str) -> dict | None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        for issue in self.github.pages(f"repos/{repo}/issues?state=open",
                                       **self._cross(repo)):
            if issue.get("title") == title and "pull_request" not in issue:
                return issue
        return None

    def create_issue(self, repo: str, title: str, body: str,
                     labels: list[str] | None = None) -> dict:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        data: dict = {"title": title, "body": body}
        if labels:
            data["labels"] = labels
        return self.github.api(f"repos/{repo}/issues", method="POST", data=data,
                               **self._cross(repo))

    def update_issue(self, repo: str, number: int, body: str) -> dict:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        return self.github.api(f"repos/{repo}/issues/{number}", method="PATCH",
                               data={"body": body}, **self._cross(repo))


def publish_page(client: object, body: str) -> dict:
    """Inputs: Client and page body. Outputs: {repo, number, url, fallback}
    editing the Workflows page in place, or the apccs fallback page (with
    the reason in the body) when the Workflows write fails.
    Errors: Only a failure of both writes propagates."""
    try:
        issue = client.find_issue(PAGE_REPO, PAGE_TITLE)
        if issue:
            client.update_issue(PAGE_REPO, issue["number"], body)
            number = issue["number"]
        else:
            number = client.create_issue(PAGE_REPO, PAGE_TITLE, body)["number"]
        return {"repo": PAGE_REPO, "number": number, "fallback": False,
                "url": f"https://github.com/{PAGE_REPO}/issues/{number}"}
    except Exception as error:
        note = (f"Page kept in {FALLBACK_REPO}: writing {PAGE_REPO} issues "
                f"failed ({type(error).__name__}).")
        body = body.replace("\n\n", f"\n\n> {note}\n\n", 1)
        issue = client.find_issue(FALLBACK_REPO, PAGE_TITLE)
        if issue:
            client.update_issue(FALLBACK_REPO, issue["number"], body)
            number = issue["number"]
        else:
            number = client.create_issue(FALLBACK_REPO, PAGE_TITLE, body)["number"]
        return {"repo": FALLBACK_REPO, "number": number, "fallback": True,
                "url": f"https://github.com/{FALLBACK_REPO}/issues/{number}"}


def due(now: datetime) -> bool:
    """Inputs: A moment. Outputs: True on Monday after 06:00 Vancouver.
    Errors: None."""
    local = now.astimezone(VANCOUVER)
    return local.weekday() == 0 and (local.hour, local.minute) >= (6, 0)


def weekly(client: object | None = None, now: datetime | None = None,
           note_fn: object | None = None, budget_ok: object | None = None,
           modes: list[dict] | None = None, force: bool = False) -> dict:
    """Inputs: Client, moment, optional note/budget callables, mode rules.
    Outputs: Result dict; runs once a week (Monday after 06:00 Vancouver,
    weekly marker in the page stops a second run the same week), collects
    two weeks, codes, notes unmatched (<=30), counts, publishes the page
    and opens once-per-mode Opencode- check jobs.
    Errors: Recorded in the result, never raised."""
    now = now or datetime.now(timezone.utc)
    label = week_label(now)
    if not force and not due(now):
        return {"status": "not-due", "week": label}
    try:
        client = client if client is not None else GitHubClient()
        modes = modes if modes is not None else load_modes()
        existing = None
        for repo in (PAGE_REPO, FALLBACK_REPO):
            try:
                existing = client.find_issue(repo, PAGE_TITLE)
            except Exception:
                existing = None
            if existing:
                break
        if existing and week_marker(label) in str(existing.get("body") or ""):
            return {"status": "already-ran", "week": label,
                    "page": existing.get("html_url", "")}
        local = now.astimezone(VANCOUVER)
        week_start = (local - timedelta(days=local.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        traces = collect(week_start - timedelta(days=7), client, until=now)
        for trace in traces:
            trace["mode"] = code(trace, modes)
        unmatched = [t for t in traces if not t["mode"]]
        coding = open_coding(unmatched, note_fn, budget_ok)
        rows = count(traces, week_start, modes)
        body = render_page(rows, coding["notes"], label)
        page = publish_page(client, body)
        opened, job_error = [], ""
        try:
            opened = open_opencode_check_jobs(client, modes)
        except Exception as error:  # page already published; report, don't fail
            job_error = type(error).__name__
        return {"status": "published", "week": label, "page": page,
                "traces": len(traces), "unmatched": len(unmatched),
                "notes": len(coding["notes"]), "notes_skipped": coding["skipped"],
                "suggested": group_notes(coding["notes"]),
                "check_jobs_opened": opened, "check_job_error": job_error,
                "rows": rows}
    except Exception as error:
        return {"status": "error", "week": label,
                "error": f"{type(error).__name__}: {redact(str(error))}"}


def conductor_hook(github: object | None = None,
                   now: datetime | None = None) -> dict:
    """Inputs: The Conductor's GitHub object and moment.
    Outputs: The weekly result; failures never crash the Conductor.
    Errors: Caught and returned as a status dict."""
    try:
        client = ConductorClient(github) if github is not None else None
        return weekly(client=client, now=now)
    except Exception as error:  # weekly() already guards; belt and braces
        return {"status": "error", "error": type(error).__name__}


# --- Review fixes (apccs #420 follow-up, appended 2026-12-13) ---------------
# Appended only, per AGENTS.md rule 4; later definitions replace the earlier
# ones at call time. 1) A compound rule (workflow name plus conclusion) can
# match across trace fields. 2) Run lists read every page of the window.
# 3) The Conductor's client reads the failed jobs' real log lines.

MAX_RUN_PAGES = 10


def _trace_line(trace: dict) -> str:
    """Inputs: One trace. Outputs: Its fields on one line, for compound rules.
    Errors: None."""
    return " ".join(part for part in _trace_text(trace).splitlines() if part)


def code(trace: dict, modes: list[dict] | None = None) -> str | None:
    """Inputs: One trace and the mode rules.
    Outputs: The first mode whose rule matches a line of the trace; if none
    does, the first mode whose rule matches the trace's fields joined on one
    line (so "APCCS guard" plus "startup_failure" is recognised).
    Errors: A bad rule regex raises re.error (load_modes checks first)."""
    rules = modes if modes is not None else load_modes()
    text = _trace_text(trace)
    for mode in rules:
        if re.search(mode["rule"], text, re.I | re.M):
            return mode["mode"]
    joined = _trace_line(trace)
    for mode in rules:
        if re.search(mode["rule"], joined, re.I):
            return mode["mode"]
    return None


def _all_run_pages(fetch, repo: str, since: datetime) -> list[dict]:
    """Inputs: A fetch(path) callable, repo and window start.
    Outputs: Every workflow run created in the window, up to MAX_RUN_PAGES pages.
    Errors: Fetch errors propagate."""
    stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs: list[dict] = []
    for number in range(1, MAX_RUN_PAGES + 1):
        result = fetch(f"repos/{repo}/actions/runs?per_page=100&page={number}"
                       f"&created=>={stamp}")
        batch = result.get("workflow_runs", []) if isinstance(result, dict) else []
        runs += batch
        if len(batch) < 100:
            break
    return runs


def _github_list_runs(self, repo: str, since: datetime) -> list[dict]:
    """Inputs: Repo and window start. Outputs: All runs in the window.
    Errors: HTTP errors propagate."""
    return _all_run_pages(self._api, repo, since)


def _conductor_list_runs(self, repo: str, since: datetime) -> list[dict]:
    """Inputs: Repo and window start. Outputs: All runs in the window, read
    with the Conductor's cross-repository token. Errors: API errors propagate."""
    options = self._cross(repo)
    return _all_run_pages(lambda path: self.github.api(path, **options), repo, since)


def _failed_steps(result: object) -> tuple[str, list[str]]:
    step, lines = "", []
    for job in (result.get("jobs", []) if isinstance(result, dict) else []):
        for item in job.get("steps") or []:
            if item.get("conclusion") in FAILED_CONCLUSIONS:
                step = step or str(item.get("name") or "")
                lines.append(f"{job.get('name', '')} / {item.get('name', '')}: "
                             f"{item.get('conclusion', '')}")
    return step, lines


def _conductor_run_error_lines(self, repo: str, run: dict) -> dict:
    """Inputs: Repo and failed run. Outputs: The failed step and up to 20
    redacted error lines from the failed jobs' logs, after the step names.
    Errors: API errors propagate to collect(), which tolerates them; an
    unreadable log (expired or no CLI) leaves the step names only."""
    options = self._cross(repo)
    result = self.github.api(f"repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100",
                             **options)
    step, names = _failed_steps(result)
    log = ""
    if hasattr(self.github, "gh") and callable(self.github.gh):
        try:
            log = self.github.gh("run", "view", str(run.get("id")), "--repo", repo,
                                 "--log-failed", **options)
        except Exception:  # expired logs are common; keep the step names
            log = ""
    found = [line for line in error_lines(log) if _ERROR_HINT.search(line)] if log else []
    return {"step": step, "error_lines": ([redact(line) for line in names] + found)[:20]}


GitHubClient.list_runs = _github_list_runs
ConductorClient.list_runs = _conductor_list_runs
ConductorClient.run_error_lines = _conductor_run_error_lines


def _github_job_log(self, repo: str, job_id: object) -> str:
    """Inputs: Repo and job id. Outputs: The job's plain-text log, or "".
    Errors: None; an expired or unreadable log returns ""."""
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/jobs/{job_id}/logs",
        headers={"Accept": "application/vnd.github+json",
                 "Authorization": f"Bearer {self._token}",
                 "User-Agent": "apccs2-failure-modes"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read(2_000_000).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError):
        return ""


def _github_run_error_lines(self, repo: str, run: dict) -> dict:
    """Inputs: Repo and failed run. Outputs: The failed step and up to 20
    redacted lines: step names, then error lines from each failed job's log.
    Errors: HTTP errors on the job list propagate to collect()."""
    result = self._api(f"repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100")
    step, names = _failed_steps(result)
    found: list[str] = []
    for job in (result.get("jobs", []) if isinstance(result, dict) else []):
        if job.get("conclusion") in FAILED_CONCLUSIONS:
            log = _github_job_log(self, repo, job.get("id"))
            found += [line for line in error_lines(log) if _ERROR_HINT.search(line)] if log else []
    return {"step": step, "error_lines": ([redact(line) for line in names] + found)[:20]}


GitHubClient.run_error_lines = _github_run_error_lines


# --- Keep configured signatures in log lines (apccs #462 review, appended 2026-12-13)
def _signal_lines(log: str, limit: int = 20) -> list[str]:
    """Inputs: Raw log text and a line cap. Outputs: Redacted lines that match
    a rule in failure_modes.json first, then generic error lines, without
    repeats. Errors: None; an unreadable modes file falls back to error words."""
    try:
        rules = [re.compile(mode["rule"], re.I | re.M) for mode in load_modes()]
    except (OSError, ValueError, KeyError, re.error):
        rules = []
    lines = [redact(line.strip()) for line in str(log).splitlines() if line.strip()]
    signed = [line for line in lines if any(rule.search(line) for rule in rules)]
    generic = [line for line in lines if _ERROR_HINT.search(line)]
    kept: list[str] = []
    for line in signed + generic:
        if line not in kept:
            kept.append(line)
    return kept[:limit]


def _conductor_run_signal_lines(self, repo: str, run: dict) -> dict:
    """Inputs: Repo and failed run. Outputs: The failed step and up to 20
    lines: step names, then signature and error lines from the failed log.
    Errors: API errors propagate to collect(); an unreadable log leaves the
    step names only."""
    options = self._cross(repo)
    result = self.github.api(f"repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100",
                             **options)
    step, names = _failed_steps(result)
    log = ""
    if hasattr(self.github, "gh") and callable(self.github.gh):
        try:
            log = self.github.gh("run", "view", str(run.get("id")), "--repo", repo,
                                 "--log-failed", **options)
        except Exception:  # expired logs are common; keep the step names
            log = ""
    found = _signal_lines(log) if log else []
    return {"step": step, "error_lines": ([redact(line) for line in names] + found)[:20]}


def _github_run_signal_lines(self, repo: str, run: dict) -> dict:
    """Inputs: Repo and failed run. Outputs: The failed step and up to 20
    lines: step names, then signature and error lines from each failed job.
    Errors: HTTP errors on the job list propagate to collect()."""
    result = self._api(f"repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100")
    step, names = _failed_steps(result)
    found: list[str] = []
    for job in (result.get("jobs", []) if isinstance(result, dict) else []):
        if job.get("conclusion") in FAILED_CONCLUSIONS:
            log = _github_job_log(self, repo, job.get("id"))
            found += _signal_lines(log) if log else []
    return {"step": step, "error_lines": ([redact(line) for line in names] + found)[:20]}


ConductorClient.run_error_lines = _conductor_run_signal_lines
GitHubClient.run_error_lines = _github_run_signal_lines
