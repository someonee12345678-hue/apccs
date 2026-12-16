"""GitHub observations and idempotent issue updates for the Conductor fit check.
Inputs: Issue records and worker configuration. Outputs: Job fit decisions and checks.
Errors: Invalid configuration or unavailable data.
"""

import base64
from collections import defaultdict
from collections.abc import Callable, Iterable
import csv
from datetime import datetime
from hashlib import sha256
import json
import re
from urllib.parse import quote

import apccs2_job_fit as fit
from apccs2_fixit import GitHubError, HOME_REPO, OWNER

HOME = "repos/" + HOME_REPO
OC = OWNER + "/Opencode-"
SWEEP = f"repos/{OC}/issues"
LABELS = {"fit-check": "0969da", "fit-gap": "cf222e", "fit-owner": "bf8700"}
MARK = "<!-- apccs-job-fit -->"
FILES = "research/solutions"


def labels(row: dict) -> set[str]:
    """Inputs: row. Outputs: Names on the issue.
    Errors: None."""
    return {item if isinstance(item, str) else item["name"] for item in row.get("labels", [])}


def contents(client: object, repo: str, path: str) -> str:
    """Inputs: client, repo, path. Outputs: Decoded repository text.
    Errors: Invalid inputs or unavailable GitHub data."""
    data = client.api(f"repos/{repo}/contents/{quote(path)}", **client.cross(repo))
    return base64.b64decode(data["content"]).decode("utf-8-sig")


def picks(client: object) -> Iterable[tuple]:
    """Inputs: client. Outputs: Reusable candidates with licences and supporting text.
    Errors: Invalid inputs or unavailable GitHub data."""
    files = client.api(f"repos/{OC}/contents/{FILES}", **client.cross(OC))
    ledger = contents(client, OC, FILES + "/REPO_LEDGER_2026-12.csv")
    for row in csv.DictReader(ledger.splitlines(keepends=True)):
        if row["decision"].strip().lower() in {"reuse code", "copy idea"}:
            yield row["full_name"], row["license"], row["full_name"] + " " + row["reason"]
    for entry in files:
        if entry["name"].endswith(".md"):
            for line in contents(client, OC, entry["path"]).splitlines():
                repo = re.search(r"github\.com/([\w.-]+/[\w.-]+)", line)
                licence = re.search(r"\b(?:MIT|Apache-2.0|BSD[\w.-]*|MPL[\w.-]*|ISC|A?GPL[\w.-]*)\b", line, re.I)
                if repo and re.search(r"\b(?:reuse code|copy idea)\b", line, re.I):
                    yield repo[1], licence[0] if licence else "licence unknown", line


def covers(text: str, need: str) -> bool:
    """Inputs: text, need. Outputs: Whether all need words occur in the pick.
    Errors: None."""
    return all(re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text, re.I)
               for word in need.split())


def research(client: object, gaps: dict, home: list, today: str) -> None:
    """Inputs: client, gaps, home, today. Outputs: Adoption cards or deduplicated sweep batches.
    Errors: Invalid inputs or unavailable GitHub data."""
    if not client.cross_token:
        return
    auth = {"token": client.cross_token}
    rows = [r for r in client.pages(SWEEP + "?state=all", **auth) if "pull_request" not in r]
    batches = {int(m[1]): r for r in rows if (m := re.match(r"Research G(\d+):", r["title"]))}
    count = sum(r["created_at"].startswith(today) for r in batches.values())
    candidates = None
    for key, need in gaps.items():
        marker = "<!-- fit:" + sha256(key.encode()).hexdigest() + " -->"
        if any(marker in (r.get("body") or "") for r in home + rows):
            continue
        if candidates is None:
            candidates = list(picks(client))
        match = next(((repo, lic) for repo, lic, text in candidates if covers(text, need)), None)
        if match:
            title = f"Research already found {match[0]} ({match[1]}) for {need}. Adopt it?"
            client.api(HOME + "/issues", method="POST",
                       data={"title": title, "body": marker, "labels": ["fit-owner"]})
        elif count < 3:
            n = max(batches, default=0) + 1
            body = (f"{marker}\nBatch G{n} for #327. Find GitHub solutions for {need}. "
                    "Read and follow every rule in #327 including 2026 pushes, API evidence, licensing, "
                    "free cost, terms, device fit, candidate table, decisions and Beyond what was asked. "
                    f"Write {FILES}/SOLUTIONS_G{n}_2026-12.md and append every inspected repository to "
                    f"{FILES}/REPO_LEDGER_2026-12.csv. Open a draft PR for Owner review.")
            batches[n] = client.api(SWEEP, method="POST", **auth, data={
                "title": f"Research G{n}: {need}", "body": body, "labels": ["oc-queue"]})
            count += 1
    if not batches:
        return
    notes = client.comments(OC, 327)
    for n, row in batches.items():
        if "<!-- fit:" not in (row.get("body") or ""):
            continue
        number = row["number"]
        line = f"G{n} #{number} — {row['title'].split(': ', 1)[-1]}"
        if not any(line in (c.get("body") or "") for c in notes):
            client.api(SWEEP + "/327/comments", method="POST", data={"body": line}, **auth)
        if row.get("state") == "closed":
            continue
        messages = [c.get("body") or "" for c in client.comments(OC, number)]
        if any("was not added by" in m for m in messages) and not any(m.startswith("/oc ") for m in messages):
            ref = f"https://github.com/{OC}/issues/{number}"
            client.api(f"{SWEEP}/{number}/comments", method="POST", **auth,
                       data={"body": f"/oc Build {ref}. Open a draft pull request that closes {ref}."})


def receipts(client: object, issues: list, comments: dict) -> Iterable[dict]:
    """Inputs: client, issues, comments. Outputs: Codex measurements keyed by pull request.
    Errors: Invalid inputs or unavailable GitHub data."""
    seen = set()
    for issue in issues:
        number = issue["number"]
        failed = "codex-failed" in labels(issue)
        drafts = [c for c in comments[number] if re.search(r"(?m)^Draft PR:", c["body"])]
        for c in drafts or ([{"body": ""}] if failed else []):
            match = re.search(r"(?m)^Draft PR:.*?(?:github\.com/([\w.-]+/[\w.-]+)/pull/|#)(\d+)", c["body"])
            repo = (match and match[1]) or HOME_REPO
            if repo not in {HOME_REPO, OWNER + "/uclrcde"}:
                continue
            run = f"{repo}/{match[2]}" if match else f"failed-{number}"
            if run in seen:
                continue
            seen.add(run)
            pull = client.api(f"repos/{repo}/pulls/{match[2]}", **client.cross(repo)) if match else {}
            outcome = "OK" if pull.get("merged") or pull.get("merged_at") else (
                "FAILED" if failed or pull.get("state") == "closed" else None)
            if outcome:
                needs = fit.job_needs(issue)
                yield dict(route="codex-ci", model="codex-ci", source="codex-ci", run_id=run,
                           task_kind=needs["task_kind"], stack=needs["stack"], outcome=outcome, comment=c["body"])


def update(client: object, issues: list, title: str, body: str) -> None:
    """Inputs: client, issues, title, body. Outputs: One published or updated status issue.
    Errors: Invalid inputs or unavailable GitHub data."""
    old = next((r for r in issues if r["title"] == title and r.get("state") == "open"), None)
    if not old:
        client.api(HOME + "/issues", method="POST", data={"title": title, "body": body})
    elif old["body"] != body:
        client.api(f"{HOME}/issues/{old['number']}", method="PATCH", data={"body": body})


def comment(client: object, number: int, rows: list, body: str) -> None:
    """Inputs: client, number, rows, body. Outputs: One fit comment edited in place.
    Errors: Invalid inputs or unavailable GitHub data."""
    current = next((c for c in rows if (c.get("body") or "").startswith(MARK)
                    and c.get("user", {}).get("login") == "github-actions[bot]"), None)
    data = {"body": MARK + "\n" + body}
    if not current:
        client.api(f"{HOME}/issues/{number}/comments", method="POST", data=data)
    elif current["body"] != data["body"]:
        client.api(f"{HOME}/issues/comments/{current['id']}", method="PATCH", data=data)


def verdict(client: object, issue: dict, worker: str, comments: list) -> tuple:
    """Inputs: client, issue, worker, comments. Outputs: Task requirements and the worker decision.
    Errors: Invalid inputs or unavailable GitHub data."""
    config = {}
    needs = fit.job_needs(issue)
    repo = needs["repo"]
    if repo == OWNER + "/uclrcde":
        try:
            config["rules"] = contents(client, repo, "AGENTS.md")
            needs = fit.job_needs(issue, config)
        except GitHubError:
            pass
    supply = fit.lane_supply(worker)
    if worker == "codex":
        scores = vars(client).get("fit_scores", [])
        supply["scores"] = scores or supply.get("scores", [])
    if worker == "qwen-phone":
        tools = vars(client).get("phone_tools", None)
        if tools is not None:
            supply["tools"] = {tool: tool in tools for tool in needs["tools"]}
    else:
        supply["tools"] = dict(vars(client).get("fit_tools", {}))
    for c in comments:
        for tool in re.findall(r"(?m)^Missing tool: (" + fit.TOOL + r")\s*$", c["body"]):
            if supply["tools"].get(tool) is not True:
                supply["tools"][tool] = False
    if needs["secrets"] and repo in {HOME_REPO, OWNER + "/uclrcde"}:
        try:
            supply["secrets"] = {s["name"] for s in client.pages(
                f"repos/{repo}/actions/secrets", "secrets", **client.cross(repo))}
        except GitHubError:
            pass
    if worker == "codex" and repo not in {HOME_REPO, OWNER + "/uclrcde", OC}:
        needs["conflicts"].append("one approved Repository line")
    return needs, fit.check(needs, supply)


def reconcile(client: object, issue: dict, rows: list, result: dict) -> None:
    """Inputs: client, issue, rows, result. Outputs: Queue labels and the fit comment.
    Errors: Invalid inputs or unavailable GitHub data."""
    status = result["verdict"]
    target = {"READY": "codex-ci", "OWNER": "fit-owner", "GAP": "fit-gap", "SETUP": "fit-check"}[status]
    tags = labels(issue)
    path = f"{HOME}/issues/{issue['number']}/labels"
    next_step = {"READY": result["playbook"], "OWNER": "The Owner can add the secret, then I will check again.",
                 "SETUP": "I will check setup again next tick.", "GAP": "I will check again next tick."}
    latest = client.issue(issue["number"])
    if "codex-taken" in tags | labels(latest) or latest.get("state") == "closed":
        return
    if latest.get("body") != issue.get("body") or labels(latest) != tags:
        return
    if status != "READY" and target not in tags:
        client.api(path, method="POST", data={"labels": [target]})
    if status != "READY" and "codex-ci" in tags:
        client.api(path + "/codex-ci", method="DELETE")
    comment(client, issue["number"], rows, (result["line"] + "\n" + next_step[status]).strip())
    if status == "READY" and target not in tags:
        client.api(path, method="POST", data={"labels": [target]})
    for label in tags.intersection(LABELS) - {target}:
        if "codex-taken" in labels(client.issue(issue["number"])):
            return
        client.api(path + "/" + label, method="DELETE")


def log_gaps(client: object, home: list, gaps: dict, today: str) -> None:
    """Inputs: client, home, gaps, today. Outputs: Daily cause rows in the shared failure table.
    Errors: Invalid inputs or unavailable GitHub data."""
    title = "Failure log (auto)"
    previous = next((r for r in home if r["title"] == title and r["state"] == "open"), {})
    body = previous.get("body") or "| Cause | Count today | Last run | First error lines | Status |\n|---|---|---|---|---|"
    for key, numbers in gaps.items():
        cause = "fit-gap:" + key
        pattern = rf"(?m)^\| {re.escape(cause)} \|.*$"
        existing = re.search(pattern, body)
        today_numbers = set(numbers)
        if existing and today in existing[0]:
            today_numbers.update(map(int, re.findall(r"#(\d+)", existing[0])))
        links = ", ".join(f"#{number}" for number in sorted(today_numbers))
        line = f"| {cause} | {len(today_numbers)} | {links} | {today} | open |"
        body = re.sub(pattern, lambda _: line, body) if re.search(pattern, body) else body.rstrip() + "\n" + line
    if gaps:
        update(client, home, title, body)


def scan(client: object, now: datetime, trusted: Callable, setup: Callable) -> None:
    """Inputs: client, now, trusted, setup. Outputs: Updated inventory, scores and queue state.
    Errors: Invalid inputs or unavailable GitHub data."""
    present = {row["name"] for row in client.pages(HOME + "/labels")}
    for name, color in LABELS.items():
        if name not in present:
            client.api(HOME + "/labels", method="POST", data={"name": name, "color": color})
    home = [r for r in client.pages(HOME + "/issues?state=all") if "pull_request" not in r and trusted(r)]
    comments = defaultdict(list)
    for row in client.pages(HOME + "/issues/comments"):
        if trusted(row) and row.get("body"):
            comments[int(row["issue_url"].split("/")[-1])].append(row)
    client.fit_comments = comments
    report = fit.inventory(now)
    client.fit_tools = report["tools"]
    profiles = fit.capability.build_profiles(receipts(client, home, comments))
    client.fit_scores = profiles[0]["scores"] if profiles else []
    lines = [f"Actions tools on {report['date']}", json.dumps(report["tools"], sort_keys=True),
             "## Codex CI scores"]
    if not client.fit_scores:
        lines.append("No completed runs measured yet.")
    for score in client.fit_scores:
        lines.append("{task_kind} / {stack} — {success_rate:.0%} over {attempts} attempts".format(**score))
    update(client, home, "Job fit (auto)", "\n\n".join(lines))
    gaps, needs_by_key = defaultdict(set), {}
    client.fit_pending = (home, gaps, needs_by_key, report["date"])
    for issue in home:
        tags = labels(issue)
        if (issue["state"] != "open" or "codex-taken" in tags or not tags.intersection({*LABELS, "codex-ci"})
                or (issue.get("body") or "").startswith("<!-- fit:")):
            continue
        rows = comments[issue["number"]]
        needs, result = verdict(client, issue, "codex", rows)
        if result["verdict"] == "SETUP":
            setup(client, "codex", issue, needs, result)
        reconcile(client, issue, rows, result)
        record_gap(client, issue["number"], result)
    if not vars(client).get("defer_fit_log", False):
        publish_gaps(client)


def record_gap(client: object, number: int, result: dict) -> None:
    """Inputs: client, number, result. Outputs: Gap keys grouped by issue.
    Errors: None."""
    if result["verdict"] not in {"OWNER", "GAP"} or not hasattr(client, "fit_pending"):
        return
    _, gaps, needs, _ = client.fit_pending
    for item in result["missing"]:
        if not item["fix"]:
            gaps[item["key"]].add(number)
            needs[item["key"]] = item["need"]


def publish_gaps(client: object) -> None:
    """Inputs: client. Outputs: Failure log rows and research requests.
    Errors: Invalid inputs or unavailable GitHub data."""
    home, gaps, needs, day = client.fit_pending
    log_gaps(client, home, gaps, day)
    research(client, needs, home, day)


# Cost evidence is collected during the existing trusted scan. The original
# Codex-only fit score must never receive observations from another lane.
import apccs2_cost as cost

_codex_receipts = receipts
_update_fit_issue = update


def receipts(client: object, issues: list, comments: dict) -> Iterable[dict]:
    """Inputs: Trusted issues and comments in a job-fit scan.
    Outputs: Codex scores for the existing preflight, all jobs on the scan client.
    Errors: Incomplete observations preserve the previous weekly route flags.
    """
    context = vars(client).get("cost_context")
    if context is not None:
        now, ledger, trusted = context
        try:
            jobs = cost.collect_jobs(client, issues, comments, now, trusted)
            rows = fit.cost_table(jobs, now)
            client.cost_flags = fit.weekly_cost_review(ledger, rows, now)
            client.cost_section = fit.render_costs(rows, client.cost_flags)
            client.job_costs = jobs
        except (GitHubError, OSError, ValueError, KeyError) as error:
            print(f"Job costs unavailable ({type(error).__name__}).")
        else:
            for row in jobs:
                if row["lane"] == "codex":
                    yield dict(row, model="codex-ci")
            return
    for row in _codex_receipts(client, issues, comments):
        yield dict(row, lane="codex", harness="codex", minutes=fit.capability.UNKNOWN,
                   **fit.capability.parse_usage(row["comment"]))


def update(client: object, issues: list, title: str, body: str) -> None:
    """Inputs: Job-fit issue and scan results. Outputs: Cost tables in existing reports.
    Errors: A weekly page failure does not interrupt job fit or dispatch.
    """
    if title == "Job fit (auto)" and vars(client).get("cost_context"):
        section = vars(client).get("cost_section")
        if section:
            body += "\n\n" + section
            _, _, trusted = client.cost_context
            try:
                cost.update_weekly(client, issues, section, trusted)
            except (GitHubError, OSError, ValueError) as error:
                print(f"Weekly cost page unavailable ({type(error).__name__}).")
        else:
            body += "\n\n## Job costs\n\nMeasurements unavailable. Previous routing flags retained."
    _update_fit_issue(client, issues, title, body)


# --- Owner approval label (appended 2026-12-13, Owner's request in chat)
# A job held only because it touches owner-only files, names another repository,
# or was scored or classified as a poor fit can still go to Codex when the Owner
# puts the owner-approved label on it. The label counts only when the issue's
# events show the Owner's own account added it, with no app acting for them.
# Lane, network, secret, tool, harness and context gaps are never waived.
OWNER_APPROVED = "owner-approved"
OWNER_WAIVABLE = {"protected", "rule", "skill", "score"}


def approved_by_owner(client: object, number: int) -> bool:
    """Inputs: client, number. Outputs: True when the newest owner-approved
    label event on the issue is the Owner adding it by hand.
    Errors: None; unreadable events count as not approved."""
    try:
        events = client.pages(f"{HOME}/issues/{number}/events")
    except GitHubError:
        return False
    latest = None
    for event in events:
        if (event.get("event") in {"labeled", "unlabeled"}
                and (event.get("label") or {}).get("name") == OWNER_APPROVED):
            latest = event
    return bool(latest and latest.get("event") == "labeled"
                and (latest.get("actor") or {}).get("login") == OWNER
                and not latest.get("performed_via_github_app"))


_verdict_before_owner_label = verdict


def verdict(client: object, issue: dict, worker: str, comments: list) -> tuple:
    """Inputs: client, issue, worker, comments. Outputs: Task requirements and
    the worker decision, READY on Codex when the Owner approved the job and
    every gap is one the Owner can waive.
    Errors: Invalid inputs or unavailable GitHub data."""
    needs, result = _verdict_before_owner_label(client, issue, worker, comments)
    if (worker != "codex" or result["verdict"] == "READY"
            or OWNER_APPROVED not in labels(issue)):
        return needs, result
    if any(item["kind"] not in OWNER_WAIVABLE for item in result["missing"]):
        return needs, result
    if not approved_by_owner(client, issue["number"]):
        return needs, result
    waived = ", ".join(item["need"] for item in result["missing"])
    line = f"Fit check: ready on codex. The Owner approved this job ({waived})."
    return needs, dict(result, verdict="READY", missing=[], line=line)
