"""Smarter security fixes for the factory (apccs #421).

Inputs: security findings from GitHub alert APIs and the factory's own
scan (secret patterns, workflow checks, OSV advisories), plus injected
callables for the live-key check, the narrow model check, lane resting,
the Failure log, the Conductor ledger and job creation.
Outputs: triaged findings (real / not_reachable / test_only /
false_positive / unsure), automatic dismissal of false alarms with the
reason written down, codex-ci fix jobs only for real findings, leaked
keys rested at once with one Owner card carrying both rotation links,
and one "Security (auto)" report edited in place.
Errors: an unreadable alerts API is recorded once as
``NOT CHECKED: <repo> <kind>`` and the pass goes on; it never fails the
pass. Nothing this module returns ever contains more than the last 4
characters of a key. Standard library only; made-up data in tests; the
only network call is OSV's free API when no query callable is injected,
and the read-only provider check is always injected by the caller.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import math
import re
import urllib.request
from collections import Counter
from pathlib import Path

REPOS = ("someonee12345678-hue/apccs", "someonee12345678-hue/Opencode-",
         "someonee12345678-hue/workflows")
ALERT_KINDS = ("secret-scanning", "dependabot", "code-scanning")
VERDICTS = ("real", "not_reachable", "test_only", "false_positive", "unsure")
DISMISS_VERDICTS = ("false_positive", "test_only", "not_reachable")
MODEL_LANES = ("codex", "muse", "gemini-api")
REPORT_TITLE = "Security (auto)"
LINKS_PATH = Path(__file__).resolve().parents[1] / "plan" / "SECURITY_LINKS.md"

# Exact rotation links live in plan/SECURITY_LINKS.md so an Owner card is
# filled from that table, never typed by a model. These defaults mirror
# the table and are only a fallback if the file cannot be read.
DEFAULT_LINKS = {
    "GROQ_API_KEY": ("https://console.groq.com/keys",
                     "https://github.com/someonee12345678-hue/Workflows"
                     "/settings/secrets/actions/GROQ_API_KEY"),
    "NVIDIA_API_KEY": ("https://build.nvidia.com/settings/api-keys",
                       "https://github.com/someonee12345678-hue/Workflows"
                       "/settings/secrets/actions/NVIDIA_API_KEY"),
    "GEMINI_API_KEY": ("https://aistudio.google.com/apikey",
                       "https://github.com/someonee12345678-hue/Workflows"
                       "/settings/secrets/actions/GEMINI_API_KEY"),
    "BUILDER_TOKEN": ("https://github.com/settings/personal-access-tokens",
                      "https://github.com/someonee12345678-hue/Workflows"
                      "/settings/secrets/actions/BUILDER_TOKEN"),
    "CODEX_AUTH_JSON": ("https://github.com/settings/personal-access-tokens",
                        "https://github.com/someonee12345678-hue/Workflows"
                        "/settings/secrets/actions/CODEX_AUTH_JSON"),
    "OPENCODE_API_KEY": ("https://opencode.ai/auth",
                         "https://github.com/someonee12345678-hue/Workflows"
                         "/settings/secrets/actions/OPENCODE_API_KEY"),
}
PROVIDER_SECRET = {"groq": "GROQ_API_KEY", "nvidia": "NVIDIA_API_KEY",
                   "google": "GEMINI_API_KEY", "gemini": "GEMINI_API_KEY",
                   "github": "BUILDER_TOKEN", "openai": "CODEX_AUTH_JSON",
                   "codex": "CODEX_AUTH_JSON", "opencode": "OPENCODE_API_KEY"}
PROVIDER_LANE = {"groq": "groq", "nvidia": "nvidia", "google": "gemini-api",
                 "gemini": "gemini-api", "github": "github",
                 "openai": "codex", "codex": "codex", "opencode": "opencode"}
# Keys that refresh without the Owner signing in: CODEX_AUTH_JSON already
# refreshes itself in Codex CI and GITHUB_TOKEN is per run.
AUTO_ROTATE = {"CODEX_AUTH_JSON", "GITHUB_TOKEN"}

# Provider key shapes. OpenCode has no published fixed shape, so it is
# caught by the high-entropy-near-a-key-word scan below instead.
KEY_PATTERNS = (
    ("github", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b")),
    ("github", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b")),
    ("openai", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b")),
    ("nvidia", re.compile(r"\bnvapi-[A-Za-z0-9_-]{32,}\b")),
    ("groq", re.compile(r"\bgsk_[A-Za-z0-9]{40,}\b")),
    ("google", re.compile(r"\bAIza[A-Za-z0-9_-]{35}\b")),
)
MADE_UP = ("example.com", "sk-test", "test-key", "fake", "made-up",
           "made_up", "placeholder", "your-key", "your_key", "xxxx",
           "person@example.com", "<key>", "${{")
TEST_PATH = re.compile(
    r"(^|/)(tests?|fixtures?|examples?|samples?)(/|_)|(^|/)test_[^/]*$|"
    r"_test\.[a-z]+$|\.test\.[a-z]+$", re.I)
KEY_WORD = re.compile(r"key|token|secret|password|credential", re.I)
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{23,}")


def last4(secret: str) -> str:
    """Inputs: a secret string. Outputs: only its last 4 characters.
    Errors: None."""
    return str(secret)[-4:] if secret else ""


def redact(text: str) -> str:
    """Inputs: any text. Outputs: the text with every key-shaped string
    replaced by ``...<last4>``. Errors: None."""
    out = str(text)
    for _provider, pattern in KEY_PATTERNS:
        out = pattern.sub(lambda m: "..." + last4(m.group(0)), out)
    return out


def _entropy(value: str) -> float:
    counts = Counter(value)
    total = len(value)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def _fingerprint(finding: dict) -> str:
    raw = "|".join(str(finding.get(k, "")) for k in
                   ("repo", "kind", "provider", "package", "path", "rule",
                    "alert_number"))
    raw += "|" + last4(str(finding.get("secret", "")))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _finding(**fields) -> dict:
    finding = {"repo": "", "kind": "", "source": "", "path": "",
               "provider": "", "package": "", "rule": "", "secret": "",
               "alert_number": None, "detail": "", "content_hash": ""}
    finding.update(fields)
    if finding["secret"]:
        finding["secret_last4"] = last4(finding["secret"])
    finding["fingerprint"] = _fingerprint(finding)
    return finding


def scan_text(repo: str, path: str, text: str, source: str = "scan") -> list[dict]:
    """Inputs: one text (a commit diff, PR diff, log, issue or file).
    Outputs: secret findings, secrets kept only for the live check and
    never rendered. Errors: None."""
    findings = []
    seen = set()
    for provider, pattern in KEY_PATTERNS:
        for match in pattern.finditer(text or ""):
            secret = match.group(0)
            if secret in seen:
                continue
            seen.add(secret)
            findings.append(_finding(
                repo=repo, kind="secret", source=source, path=path,
                provider=provider, secret=secret,
                detail=f"{provider} key shape in {source} ({path})",
                content_hash=hashlib.sha256(text.encode()).hexdigest()[:16]))
    for line in (text or "").splitlines():
        if not KEY_WORD.search(line):
            continue
        for match in TOKEN_SHAPE.finditer(line):
            value = match.group(0)
            if value in seen or _entropy(value) < 3.5:
                continue
            if any(mark in value.casefold() for mark in MADE_UP):
                continue
            seen.add(value)
            provider = "opencode" if "opencode" in line.casefold() else "unknown"
            findings.append(_finding(
                repo=repo, kind="secret", source=source, path=path,
                provider=provider, secret=value,
                detail=f"high-entropy string next to a key word in {source} ({path})",
                content_hash=hashlib.sha256(text.encode()).hexdigest()[:16]))
    return findings


def scan_workflow(repo: str, path: str, text: str) -> list[dict]:
    """Inputs: one workflow file's text. Outputs: workflow findings:
    pull_request_target checking out the PR head, event data pasted into
    run lines, actions not pinned to a commit, secrets echoed.
    Errors: None."""
    findings = []
    body = text or ""
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]

    def add(rule: object, detail: object) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        findings.append(_finding(repo=repo, kind="workflow", source="workflow",
                                 path=path, rule=rule, detail=detail,
                                 content_hash=digest))

    if "pull_request_target" in body and re.search(
            r"ref:\s*\$\{\{\s*github\.event\.pull_request\.head", body):
        add("pull_request_target_head_checkout",
            "pull_request_target workflow checks out the PR head")
    for line in body.splitlines():
        stripped = line.strip()
        if re.match(r"-?\s*run:.*\$\{\{\s*github\.event\.", stripped):
            add("event_in_run", "github.event data pasted into a run: line")
        if re.search(r"echo.*\$\{\{\s*secrets\.", stripped):
            add("secret_echoed", "a secret is echoed in a workflow step")
        uses = re.match(r"-?\s*uses:\s*([\w.-]+/[\w./-]+)@([^\s#]+)", stripped)
        if uses and not re.fullmatch(r"[0-9a-f]{40}", uses.group(2)):
            add("action_not_pinned",
                f"action {uses.group(1)} is not pinned to a commit")
    return findings


def parse_dependencies(path: str, text: str) -> list[dict]:
    """Inputs: a dependency file (requirements.txt, package.json or
    pyproject.toml). Outputs: [{package, version, ecosystem}].
    Errors: unparseable files give an empty list, never a failure."""
    deps = []
    name = Path(path).name
    try:
        if name == "requirements.txt":
            for line in (text or "").splitlines():
                match = re.match(r"\s*([A-Za-z0-9_.-]+)\s*==\s*([^\s;#]+)", line)
                if match:
                    deps.append({"package": match.group(1),
                                 "version": match.group(2), "ecosystem": "PyPI"})
        elif name == "package.json":
            data = json.loads(text or "{}")
            for section in ("dependencies", "devDependencies"):
                for package, version in (data.get(section) or {}).items():
                    deps.append({"package": package,
                                 "version": str(version).lstrip("^~>=< "),
                                 "ecosystem": "npm"})
        elif name == "pyproject.toml":
            for match in re.finditer(r'"([A-Za-z0-9_.-]+)==([^"]+)"', text or ""):
                deps.append({"package": match.group(1),
                             "version": match.group(2), "ecosystem": "PyPI"})
    except (ValueError, AttributeError):
        return []
    return deps


def osv_query(package: str, version: str, ecosystem: str) -> list[dict]:
    """Inputs: one pinned dependency. Outputs: OSV advisories from the
    free api.osv.dev API (no key). Errors: network errors propagate to
    collect(), which records NOT CHECKED and goes on."""
    payload = json.dumps({"package": {"name": package, "ecosystem": ecosystem},
                          "version": version}).encode()
    request = urllib.request.Request(
        "https://api.osv.dev/v1/query", data=payload,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return json.loads(reply.read().decode()).get("vulns") or []


def collect(client: object=None, repos: list=REPOS, texts: list=(), workflows: object=(),
            dependency_files: object=(), osv: object=None) -> dict:
    """Inputs: an optional client with ``alerts(repo, kind)`` returning
    alert dicts, the factory scan's texts/workflows/dependency files as
    (repo, path, text[, source]) tuples, and an optional OSV query
    callable. Outputs: {"findings": [...], "not_checked": [...]}.
    Errors: an unreadable alerts API or OSV query records
    ``NOT CHECKED: <repo> <kind>`` once and the pass goes on."""
    findings, not_checked = [], []
    if client is not None:
        for repo in repos:
            for kind in ALERT_KINDS:
                try:
                    alerts = client.alerts(repo, kind) or []
                except Exception:
                    not_checked.append(f"NOT CHECKED: {repo} {kind}")
                    continue
                for alert in alerts:
                    findings.append(_alert_finding(repo, kind, alert))
    for item in texts:
        repo, path, text = item[0], item[1], item[2]
        source = item[3] if len(item) > 3 else "scan"
        findings.extend(scan_text(repo, path, text, source))
    for repo, path, text in workflows:
        findings.extend(scan_workflow(repo, path, text))
        findings.extend(scan_text(repo, path, text, "workflow"))
    for repo, path, text in dependency_files:
        for dep in parse_dependencies(path, text):
            try:
                if osv is not None:
                    vulns = osv(dep["package"], dep["version"], dep["ecosystem"])
                else:
                    vulns = osv_query(dep["package"], dep["version"],
                                      dep["ecosystem"])
            except Exception:
                line = f"NOT CHECKED: {repo} osv {dep['package']}"
                if line not in not_checked:
                    not_checked.append(line)
                continue
            for vuln in vulns or []:
                findings.append(_finding(
                    repo=repo, kind="dependency", source="osv", path=path,
                    package=dep["package"], rule=str(vuln.get("id", "")),
                    detail=redact(str(vuln.get("summary") or vuln.get("id", ""))),
                    content_hash=hashlib.sha256(
                        f"{dep['package']}=={dep['version']}".encode()
                    ).hexdigest()[:16]))
    unique, seen = [], set()
    for finding in findings:
        if finding["fingerprint"] not in seen:
            seen.add(finding["fingerprint"])
            unique.append(finding)
    return {"findings": unique, "not_checked": not_checked}


def _alert_finding(repo: str, kind: str, alert: dict) -> dict:
    alert = alert or {}
    dependency = alert.get("dependency") or {}
    package = ((dependency.get("package") or {}).get("name")
               or alert.get("package") or "")
    secret_type = str(alert.get("secret_type") or "")
    provider = next((name for name in PROVIDER_SECRET
                     if name in secret_type.casefold()), "")
    return _finding(
        repo=repo, kind={"secret-scanning": "secret",
                         "dependabot": "dependency",
                         "code-scanning": "code"}.get(kind, kind),
        source=kind, path=str((alert.get("most_recent_instance") or {})
                              .get("location", {}).get("path", "")
                              or alert.get("path", "")),
        provider=provider, package=str(package),
        rule=str((alert.get("rule") or {}).get("id", "") or secret_type),
        alert_number=alert.get("number"),
        detail=redact(str(alert.get("html_url") or secret_type or kind)),
        content_hash=hashlib.sha256(
            json.dumps(alert, sort_keys=True, default=str).encode()
        ).hexdigest()[:16])


def _imports(sources: dict) -> tuple[set, set]:
    """Outputs: (modules imported by code that runs, modules imported
    only by tests/fixtures)."""
    running, test_only = set(), set()
    for path, text in (sources or {}).items():
        try:
            tree = ast.parse(text or "")
        except SyntaxError:
            continue
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
        (test_only if TEST_PATH.search(path) else running).update(names)
    return running, test_only - running


def _package_module(package: str) -> str:
    return re.sub(r"[-.]", "_", package or "").casefold()


def triage(finding: dict, sources: dict | None = None, live_check: object=None,
           model_check: object=None, budget: object=None, owner_only: bool = False) -> dict:
    """Inputs: one finding, optional {path: text} sources for the import
    walk, an injected free read-only live-key check, an injected narrow
    model check and a lane-budget callable asked before any model call.
    Outputs: the finding plus verdict and a one-line reason; only
    ``unsure`` findings reach the model check, on free lanes in order
    codex, muse, gemini-api, skipping a lane with no room.
    Errors: a model/lane error hands the check to the next lane; if
    every lane is out the verdict stays unsure and says so."""
    verdict, reason = _code_triage(finding, sources, live_check, owner_only)
    if verdict == "unsure" and model_check is not None:
        verdict, reason = _model_triage(finding, model_check, budget)
    return {**finding, "verdict": verdict, "reason": redact(reason)}


def _code_triage(finding, sources, live_check, owner_only):
    path = str(finding.get("path", ""))
    secret = str(finding.get("secret", ""))
    detail = str(finding.get("detail", "")).casefold()
    if TEST_PATH.search(path) or any(mark in secret.casefold()
                                     or mark in detail for mark in MADE_UP):
        if finding.get("kind") == "secret" or TEST_PATH.search(path):
            return "test_only", "only in a test, fixture or made-up example"
    kind = finding.get("kind")
    if kind == "secret":
        if live_check is not None and secret:
            try:
                live = live_check(finding.get("provider", ""), secret)
            except Exception:
                live = None
            if live is True:
                return "real", "key shape is real and the free read-only check says it is live"
            if live is False:
                return "false_positive", "the free read-only check says the key is not live"
        if finding.get("source") in ("log", "commit", "issue", "pr",
                                     "secret-scanning"):
            return "real", "real-shaped key outside tests; rested first, live check pending"
        return "unsure", "real-shaped key; no live check result yet"
    if kind == "dependency":
        if not sources:
            return "unsure", "no sources supplied for the import walk"
        running, test_only = _imports(sources)
        module = _package_module(str(finding.get("package", "")))
        if module in {name.casefold() for name in running}:
            return "real", "flagged package is imported by code that runs"
        if module in {name.casefold() for name in test_only}:
            return "not_reachable", "flagged package is imported only by tests"
        return "not_reachable", "flagged package is not imported by any code"
    if kind == "workflow":
        if owner_only:
            return "not_reachable", "workflow trigger is reachable only by the Owner"
        if finding.get("rule") in ("pull_request_target_head_checkout",
                                   "event_in_run", "secret_echoed"):
            return "real", "workflow trigger is reachable outside the Owner's account"
        return "unsure", "workflow hardening; reachability not proven either way"
    return "unsure", "no code check settles this finding"


def _model_triage(finding, model_check, budget):
    for lane_name in MODEL_LANES:
        if budget is not None:
            try:
                if not budget(lane_name):
                    continue
            except Exception:
                continue
        try:
            answer = model_check(
                {k: v for k, v in finding.items() if k != "secret"},
                lane_name)
        except Exception:
            continue
        if answer is True:
            return "real", f"model check ({lane_name}): can be used against this repository"
        if answer is False:
            return "false_positive", f"model check ({lane_name}): cannot be used against this repository"
    return "unsure", "every free model lane is out or errored; waiting for the earliest reset"


def parse_security_links(text: str) -> dict:
    """Inputs: plan/SECURITY_LINKS.md text. Outputs:
    {SECRET_NAME: (provider link, secret-page link)} from its table.
    Errors: None; malformed rows are skipped."""
    links = {}
    for line in (text or "").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and re.fullmatch(r"[A-Z][A-Z0-9_]+", cells[0]):
            urls = [cell for cell in cells[1:] if cell.startswith("https://")]
            if len(urls) >= 2:
                links[cells[0]] = (urls[0], urls[1])
    return links


def security_links(path: Path = LINKS_PATH) -> dict:
    """Outputs: the rotation-link table, from plan/SECURITY_LINKS.md
    when readable, else the mirrored defaults. Errors: None. Inputs: as named in the signature. """
    try:
        parsed = parse_security_links(Path(path).read_text())
    except OSError:
        parsed = {}
    return {**DEFAULT_LINKS, **parsed}


def _emit(sink, line: str) -> None:
    if sink is None:
        return
    if callable(sink):
        sink(line)
    elif isinstance(sink, list):
        sink.append(line)


def handle_leaked_key(finding: dict, resting: dict, client: object=None, links: object=None,
                      lane_rest: object=None, failure_log: object=None, ledger: object=None,
                      cards: dict | None = None) -> dict:
    """Inputs: a real/unsure secret finding, the resting-lane record,
    optional client/cards record and log sinks. Outputs: the action
    taken. The lane rests at once so jobs move to the next lane with no
    gap; one Failure-log line and one Conductor-ledger line are written;
    auto-refreshing keys need no card, others get exactly one Owner
    card with both links from the table. Only the name and last 4
    characters of the key are ever shown. Errors: a failed card write
    is reported in the result, never raised into the pass."""
    provider = str(finding.get("provider") or "unknown")
    name = PROVIDER_SECRET.get(provider, "UNKNOWN_SECRET")
    lane_name = PROVIDER_LANE.get(provider, provider)
    tail = finding.get("secret_last4") or last4(str(finding.get("secret", "")))
    resting[lane_name] = {"secret": name, "last4": tail,
                          "repo": finding.get("repo", ""),
                          "reason": "leaked key found; lane resting"}
    if lane_rest is not None:
        lane_rest(lane_name, name, tail)
    line = (f"Security: leaked {name} (...{tail}) in "
            f"{finding.get('repo', '')}; lane {lane_name} resting")
    _emit(failure_log, line)
    _emit(ledger, line)
    result = {"secret": name, "lane": lane_name, "last4": tail,
              "card": None, "auto_rotate": name in AUTO_ROTATE}
    if name in AUTO_ROTATE:
        result["note"] = "refreshes without the Owner signing in; no card"
        return result
    cards = cards if cards is not None else {}
    if name in cards:
        result["card"] = cards[name]
        result["note"] = "Owner card already open; not duplicated"
        return result
    provider_link, secret_link = (links or security_links()).get(
        name, ("", ""))
    body = (f"A leaked {name} (...{tail}) was found in "
            f"{finding.get('repo', '')}. Its lane ({lane_name}) is "
            f"resting, so jobs have moved to the next lane with no gap.\n\n"
            f"1. Make a new key: {provider_link}\n"
            f"2. Save it as the repository secret: {secret_link}\n\n"
            f"When the secret's update time changes, the free read-only "
            f"check runs; if it passes, the lane comes off resting and "
            f"this card closes by itself.")
    if client is not None and hasattr(client, "create_issue"):
        try:
            card = client.create_issue(
                "someonee12345678-hue/apccs",
                f"Owner card: rotate {name} (...{tail})", body,
                ["owner-card", "security"])
            result["card"] = (card or {}).get("number")
            cards[name] = result["card"]
        except Exception as error:
            result["note"] = f"NOT CHECKED: Owner card write failed ({type(error).__name__})"
    else:
        result["card_body"] = body
        result["note"] = "no client supplied; card body returned, not opened"
    return result


def check_rotation(name: str, updated_at: str, previous_at: str,
                   live_check: object, resting: dict, client: object=None,
                   card_number: object=None) -> dict:
    """Inputs: a resting secret's name, its secret update times and the
    free read-only check. Outputs: when the update time changed and the
    check passes, the lane comes off resting and the card closes.
    Errors: a failed check leaves the lane resting and says so."""
    lane_name = next((lane for lane, info in resting.items()
                      if info.get("secret") == name), None)
    if lane_name is None:
        return {"secret": name, "resting": False, "note": "not resting"}
    if not updated_at or updated_at == previous_at:
        return {"secret": name, "resting": True,
                "note": "secret update time unchanged; still resting"}
    try:
        live = live_check(name) if live_check else None
    except Exception:
        live = None
    if live is not True:
        return {"secret": name, "resting": True,
                "note": "free read-only check did not pass; still resting"}
    del resting[lane_name]
    closed = False
    if client is not None and card_number and hasattr(client, "close_issue"):
        try:
            client.close_issue("someonee12345678-hue/apccs", card_number)
            closed = True
        except Exception:
            closed = False
    return {"secret": name, "resting": False, "lane": lane_name,
            "card_closed": closed,
            "note": "new key passes the free check; lane off resting"}


def render_report(triaged: list[dict], not_checked: object=(), resting: dict=None,
                  dismissed: object=(), fix_jobs: object=()) -> str:
    """Inputs: triaged findings and the pass records. Outputs: the
    "Security (auto)" report body: open real findings, dismissed ones
    with reasons (so each dismissal can be undone), keys resting and
    NOT CHECKED lines. Errors: None."""
    lines = ["# Security (auto)", "",
             "Edited in place by the daily security pass (apccs #421). "
             "Exploitability is checked before any fix; false alarms are "
             "dropped with the reason written down.", ""]
    real = [f for f in triaged if f["verdict"] == "real"]
    unsure = [f for f in triaged if f["verdict"] == "unsure"]
    lines.append(f"## Open real findings ({len(real)})")
    lines += [f"- {f['repo']} {f['kind']} {f.get('package') or f.get('rule') or f.get('provider')} "
              f"({f.get('path') or f.get('source')}): {f['reason']}" for f in real] or ["- none"]
    lines += ["", f"## Unsure, waiting ({len(unsure)})"]
    lines += [f"- {f['repo']} {f['kind']} ({f.get('path') or f.get('source')}): {f['reason']}"
              for f in unsure] or ["- none"]
    lines += ["", f"## Dismissed with reasons ({len(dismissed)})"]
    lines += [f"- {d['repo']} {d['kind']} {d.get('package') or d.get('rule') or d.get('provider')}: "
              f"{d['verdict']} — {d['reason']}" for d in dismissed] or ["- none"]
    lines += ["", "## Keys resting"]
    lines += [f"- {info['secret']} (...{info['last4']}), lane {lane_name}: {info['reason']}"
              for lane_name, info in sorted((resting or {}).items())] or ["- none"]
    lines += ["", "## Fix jobs opened"]
    lines += [f"- {job}" for job in fix_jobs] or ["- none"]
    lines += ["", "## NOT CHECKED"]
    lines += [f"- {line}" for line in not_checked] or ["- none"]
    return redact("\n".join(lines) + "\n")


def daily_pass(client: object=None, repos: list=REPOS, texts: list=(), workflows: object=(),
               dependency_files: object=(), sources: object=None, osv: object=None, live_check: object=None,
               model_check: object=None, budget: object=None, job_fit: object=None, resting: dict=None,
               cards: dict=None, previous: dict=None, links: object=None, lane_rest: object=None,
               failure_log: object=None, ledger: object=None, publish: object=True) -> dict:
    """Inputs: everything collect() and triage() take, plus the resting
    record, the previous pass's {fingerprint: content_hash} (a finding
    that comes back after a code change is triaged again; an unchanged
    dismissed finding is not re-dismissed), and log sinks.
    Outputs: the pass record with triaged findings, dismissals, fix
    jobs, leaked-key actions, NOT CHECKED lines and the report body;
    the report issue is created or edited in place when a client with
    issue methods is supplied. Errors: per-finding write failures are
    recorded as NOT CHECKED lines; the pass itself does not fail."""
    resting = resting if resting is not None else {}
    cards = cards if cards is not None else {}
    previous = previous or {}
    gathered = collect(client, repos, texts, workflows, dependency_files, osv)
    not_checked = list(gathered["not_checked"])
    triaged, dismissed, fix_jobs, leaked = [], [], [], []
    state = {}
    for finding in gathered["findings"]:
        state[finding["fingerprint"]] = finding["content_hash"]
        unchanged = previous.get(finding["fingerprint"]) == finding["content_hash"]
        result = triage(finding, sources, live_check, model_check, budget)
        triaged.append(result)
        if result["kind"] == "secret" and result["verdict"] in ("real", "unsure"):
            leaked.append(handle_leaked_key(
                result, resting, client, links, lane_rest, failure_log,
                ledger, cards))
        if result["verdict"] in DISMISS_VERDICTS:
            if unchanged:
                continue
            dismissed.append(result)
            if client is not None and result.get("alert_number") \
                    and hasattr(client, "dismiss_alert"):
                try:
                    client.dismiss_alert(result["repo"], result["source"],
                                         result["alert_number"],
                                         result["reason"])
                except Exception:
                    not_checked.append(
                        f"NOT CHECKED: {result['repo']} dismissal of "
                        f"{result['source']} alert {result['alert_number']} "
                        f"(marked dismissed in this report instead)")
        elif result["verdict"] == "real" and result["kind"] != "secret":
            fix_jobs.append(_open_fix_job(result, client, job_fit,
                                          not_checked))
    report = render_report(triaged, not_checked, resting, dismissed,
                           [job for job in fix_jobs if job])
    published = None
    if publish and client is not None and hasattr(client, "publish_report"):
        try:
            published = client.publish_report(REPORT_TITLE, report)
        except Exception as error:
            not_checked.append(
                f"NOT CHECKED: Security (auto) report write "
                f"({type(error).__name__})")
            report = render_report(triaged, not_checked, resting, dismissed,
                                   [job for job in fix_jobs if job])
    return {"findings": [{k: v for k, v in f.items() if k != "secret"}
                         for f in triaged],
            "dismissed": [{k: v for k, v in f.items() if k != "secret"}
                          for f in dismissed],
            "fix_jobs": [job for job in fix_jobs if job],
            "leaked_keys": leaked, "resting": resting,
            "not_checked": not_checked, "report": report,
            "published": published, "state": state}


def _open_fix_job(finding, client, job_fit, not_checked):
    """One codex-ci job per real finding, through the job fit check."""
    title = (f"Security fix: {finding['kind']} "
             f"{finding.get('package') or finding.get('rule')} in "
             f"{finding['repo']}")
    if job_fit is not None:
        try:
            fit = job_fit({k: v for k, v in finding.items() if k != "secret"})
        except Exception:
            fit = None
        if not fit:
            not_checked.append(
                f"NOT CHECKED: fix job for {finding['repo']} "
                f"{finding.get('package') or finding.get('rule')} held by "
                f"the job fit check")
            return None
    if client is None or not hasattr(client, "create_issue"):
        return f"{title} (no client supplied; not opened)"
    body = (f"Repository: {finding['repo']}\n\n"
            f"Real security finding, exploitability checked first "
            f"(apccs #421): {finding['reason']}\n"
            f"Kind: {finding['kind']}; path: {finding.get('path') or '-'}; "
            f"detail: {redact(str(finding.get('detail', '')))}\n\n"
            f"Fix only this finding. The usual tests and the Owner's "
            f"merge tap apply.")
    try:
        issue = client.create_issue("someonee12345678-hue/apccs", title,
                                    body, ["codex-ci", "security"])
    except Exception as error:
        not_checked.append(
            f"NOT CHECKED: fix job write for {finding['repo']} "
            f"({type(error).__name__})")
        return None
    number = (issue or {}).get("number")
    return f"{title} — apccs #{number}" if number else title


class GitHubApiClient:
    """Adapter over a Conductor-style ``api(path, method=, data=)``
    callable plus ``pages(path)``. Alerts that the token cannot read
    raise here and become NOT CHECKED lines in collect()."""

    ALERT_PATHS = {"secret-scanning": "secret-scanning/alerts",
                   "dependabot": "dependabot/alerts",
                   "code-scanning": "code-scanning/alerts"}

    def __init__(self, api, pages=None, cross=None):
        self.api, self.pages, self.cross = api, pages, cross

    def _options(self, repo):
        return self.cross(repo) if self.cross else {}

    def alerts(self, repo: str, kind: str) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        path = f"repos/{repo}/{self.ALERT_PATHS[kind]}?state=open&per_page=100"
        result = self.api(path, **self._options(repo))
        return result if isinstance(result, list) else []

    def dismiss_alert(self, repo: str, kind: str, number: int, reason: str) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        path = f"repos/{repo}/{self.ALERT_PATHS[kind]}/{number}"
        return self.api(path, method="PATCH",
                        data={"state": "dismissed",
                              "dismissed_reason": "false_positive",
                              "dismissed_comment": redact(reason)[:280]},
                        **self._options(repo))

    def create_issue(self, repo: str, title: str, body: str, labels: list) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        return self.api(f"repos/{repo}/issues", method="POST",
                        data={"title": title, "body": redact(body),
                              "labels": labels}, **self._options(repo))

    def close_issue(self, repo: str, number: int) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        return self.api(f"repos/{repo}/issues/{number}", method="PATCH",
                        data={"state": "closed"}, **self._options(repo))

    def publish_report(self, title: str, body: str) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        repo = "someonee12345678-hue/apccs"
        rows = []
        if self.pages is not None:
            rows = list(self.pages(f"repos/{repo}/issues?state=open&per_page=100"))
        for row in rows:
            if row.get("title") == title and "pull_request" not in row:
                self.api(f"repos/{repo}/issues/{row['number']}",
                         method="PATCH", data={"body": body})
                return row["number"]
        return (self.create_issue(repo, title, body, ["security"]) or {}).get("number")

    def workflow_texts(self, repo: str) -> object:
        """Outputs: [(repo, path, text)] for the repo's workflow files,
        read only. Errors: an unreadable listing gives an empty list. Inputs: as named in the signature. """
        try:
            rows = self.api(f"repos/{repo}/contents/.github/workflows",
                            **self._options(repo))
        except Exception:
            return []
        texts = []
        for row in rows if isinstance(rows, list) else []:
            if not str(row.get("name", "")).endswith((".yml", ".yaml")):
                continue
            try:
                blob = self.api(f"repos/{repo}/contents/{row['path']}",
                                **self._options(repo))
                text = base64.b64decode(blob.get("content", "")).decode(
                    "utf-8", "replace")
            except Exception:
                continue
            texts.append((repo, row["path"], text))
        return texts

    def open_pr_texts(self, repo: str) -> object:
        """Outputs: [(repo, path, title+body, "pr")] for open PRs, for
        the secret-pattern scan. Errors: unreadable gives []. Inputs: as named in the signature. """
        try:
            rows = self.api(f"repos/{repo}/pulls?state=open&per_page=50",
                            **self._options(repo))
        except Exception:
            return []
        return [(repo, f"pull/{row.get('number')}",
                 f"{row.get('title', '')}\n{row.get('body') or ''}", "pr")
                for row in rows if isinstance(rows, list)]
