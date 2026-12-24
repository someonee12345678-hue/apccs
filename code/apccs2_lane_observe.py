"""Rebuild lane evidence from terminal jobs and route queued issues.

Inputs: lane configuration and job records.
Outputs: live register and routing decisions.
Errors: invalid data or unavailable services.
"""
from collections.abc import Callable, Iterable
from collections import defaultdict
from datetime import datetime, timezone
import base64
import json
import os
import re
import subprocess
import zlib

from apccs2_capability import job_receipt
from apccs2_conductor import codex_state, trusted
from apccs2_job_fit import HOME_REPO, job_needs
from apccs2_lane_adapters import ADAPTERS
from apccs2_lane_harness import prepare, check, load_harness
from apccs2_lane_register import load
from apccs2_lane_router import route
from apccs2_router import _utc, LEGAL_TERMS

HOME = "repos/" + HOME_REPO
ISSUES = HOME + "/issues"
TITLE = "Lane register (auto)"


def section(body: str, name: str, content: str) -> str:
    """Inputs: body, name, content.
    Outputs: issue body with one section replaced.
    Errors: invalid input or API failure."""
    heading = "## " + name
    block = heading + "\n" + content.rstrip() + "\n\n"
    pattern = re.compile("^" + re.escape(heading) + r"[ \t]*\r?$(.*?)(?=^#{1,2} |\Z)", re.M | re.S)
    if pattern.search(body):
        return pattern.sub(lambda m: block, body, count=1)
    return body + ("\n\n" if body else "") + block


def read_observed(receipts: Iterable[dict] = (),
        now: datetime | str | None = None, usage: dict | None = None) -> dict:
    """Inputs: receipts, now, usage.
    Outputs: weekly rates, reset times and repeated failures since the last pass.
    Errors: invalid input or API failure."""
    now = _utc(now or datetime.now(timezone.utc))
    usage = usage or {}
    rates, limits = {}, {}
    evidence = defaultdict(list)
    for row in sorted(receipts, key=lambda r: _utc(r["at"])):
        lane, kind = row["lane"], row["task_kind"]
        sample = rates.setdefault(lane, {}).setdefault(kind, dict(
            runs=0, passes=0, rate=0, last_failure=None))
        ok = row["outcome"] == "OK"
        if _utc(row["at"]).isocalendar()[:2] == now.isocalendar()[:2]:
            sample["runs"] += 1
            sample["passes"] += int(ok)
            sample["rate"] = sample["passes"] / sample["runs"]
        key = lane, kind
        if ok:
            evidence.pop(key, None)
            limits.get(lane, {}).pop(kind, None)
        else:
            mode = sample["last_failure"] = row["mode"]
            links = evidence[key]
            links.append((mode, row["link"]))
            hits = [url for failure, url in links if failure == mode]
            if len(hits) == 3:
                limits.setdefault(lane, {}).setdefault(kind, {})[mode] = hits
    return dict(pass_rate=rates, learned={k:v for k,v in limits.items() if v},
                usage_out={k:v["reset"] for k,v in usage.items() if v["state"] == "out"})


def decide(issue: dict, register: dict, observed: dict, now: datetime | str, client: object) -> dict:
    """Inputs: issue, register, observed, now, client.
    Outputs: routing decision with learned limits applied to this kind only.
    Errors: invalid input or API failure."""
    kind = job_needs(issue)["task_kind"]
    lanes = register["lanes"].copy()
    for name, kinds in observed["learned"].items():
        if kind in kinds:
            lanes[name] = dict(lanes[name], status="learned limit", off_reason=", ".join(kinds[kind]))
    return route(issue, dict(register, lanes=lanes), observed, now, client)


def rebuild(body: str,
        receipts: Iterable[dict], now: datetime | str, usage: dict, create: Callable) -> tuple[str, dict]:
    """Inputs: body, receipts, now, usage, create.
    Outputs: updated Markdown and observations deduplicated by run ID.
    Errors: invalid input or API failure."""
    match = re.search(r"<!-- lane-log ([A-Za-z0-9+/=]+) -->", body)
    records = json.loads(zlib.decompress(base64.b64decode(match[1]))) if match else {}
    previous = read_observed(records.values(), now)["learned"]
    for row in receipts:
        records.setdefault(row["run_id"], row)
    observed = read_observed(records.values(), now, usage)
    lines = ["Lane | Kind | Runs this week | Passes | Rate | Last failure | Usage | Reset",
             "---|---|---|---|---|---|---|---"]
    for lane in sorted(usage.keys() | observed["pass_rate"].keys()):
        state = usage.get(lane, {})
        for kind, stats in observed["pass_rate"].get(lane, {"—": {}}).items():
            lines.append(f"{lane} | {kind} | {stats.get('runs',0)} | {stats.get('passes',0)} | "
                         f"{stats.get('rate',0):.0%} | {stats.get('last_failure') or '—'} | "
                         f"{state.get('state','unknown')} | {state.get('reset') or '—'}")
    log = base64.b64encode(zlib.compress(json.dumps(records).encode())).decode()
    body = section(body, "Lanes", "\n".join(lines)
                   + "\n\n<!-- lane-log " + log + " -->")
    learned = []
    for lane, kinds in observed["learned"].items():
        for kind, modes in kinds.items():
            for mode, links in modes.items():
                title = f"Register: {lane} can't do {kind} ({mode})"
                learned.append("- " + title)
                if previous.get(lane, {}).get(kind, {}).get(mode) == links:
                    continue
                create(title, f"Repository: {HOME_REPO}\nAdd this limit to plan/lane_register.json "
                       f"and open a pull request. {title}\n" + "\n".join(links))
    return section(body, "Learned limits", "\n".join(learned) or "None"), observed


class Client:
    def request(self, path: str, method: str = 'GET', payload: dict | None = None) -> object:
        """Inputs: path, method, payload.
        Outputs: decoded GitHub response or None for a missing label.
        Errors: invalid input or API failure."""
        env = os.environ.copy()
        if not path.startswith(HOME + "/"):
            # Reading another repository. Use a cross-repo token when one is configured, and
            # otherwise leave the default GH_TOKEN alone. Before 18 Dec 2026 this line assigned
            # FIXIT_READ_TOKEN unconditionally; that secret has never existed, so every
            # cross-repo read ran with an empty token, exited 4, and took the whole scheduled
            # run down with it. The router has crashed on every run since. An absent optional
            # secret must not replace a working one.
            # CONDUCTOR_TOKEN is deliberately NOT used: it is a copy of
            # BUILDER_TOKEN, which can write secrets, and this repository is
            # public. Every repository this reads is public, so the run's own
            # token is enough.
            cross = env.get("FIXIT_READ_TOKEN") or ""
            if cross:
                env["GH_TOKEN"] = cross
        args = ["gh", "api", path, "-X", method]
        if payload is not None:
            args.extend(["--input", "-"])
        result = subprocess.run(args, env=env, text=True, capture_output=True,
                                input=json.dumps(payload) if payload is not None else None)
        if result.returncode and "/labels/" in path and "404" in result.stderr:
            return None
        result.check_returncode()
        return json.loads(result.stdout or "null")

    get = request

    def post(self, path: str, payload: dict) -> object:
        """Inputs: path, payload.
        Outputs: GitHub creation response.
        Errors: invalid input or API failure."""
        return self.request(path, "POST", payload)

    def rows(self, path: str, key: str | None = None) -> Iterable[dict]:
        """Inputs: path, key.
        Outputs: paginated rows in API order.
        Errors: invalid input or API failure."""
        sep = "&" if "?" in path else "?"
        page = 1
        while True:
            data = self.get(f"{path}{sep}per_page=100&page={page}")
            rows = data[key] if key else data
            yield from rows
            if len(rows) < 100:
                return
            page += 1


def collect(client: object, register: dict, now: datetime, usage: dict) -> Iterable[dict]:
    """Inputs: client, register, now, usage.
    Outputs: terminal receipts and in-place Codex usage update.
    Errors: invalid input or API failure."""
    for name in ("chatgpt", "deepseek_kado"):
        surface = register["lanes"][name]["surface"]
        path = "repos/" + surface["repo"] + "/issues"
        # A repository this run cannot read must cost its own lane, never the whole run. The
        # Owner's standing rule is that a failure never stalls the program; before 18 Dec 2026
        # one unreadable repository raised here and killed every later lane, the Codex section
        # and the register refresh with it.
        try:
            closed = list(client.rows(path + "?state=closed&labels=" + surface["label"]))
        except subprocess.CalledProcessError:
            usage.setdefault(name, {})["state"] = "unreadable"
            continue
        for job in closed:
            if "pull_request" in job:
                continue
            notes = [c["body"] or "" for c in client.rows(f"{path}/{job['number']}/comments")
                     if trusted(c)]
            answer = "\n".join(notes)
            delivered = bool(re.search(r"(?im)^deliverable:\s*\S|\b\S+\.(md|csv|json|txt)\b", answer))
            result = dict(deliverable_present=delivered, sources_present="https://" in answer,
                          no_legal_text=not LEGAL_TERMS.search(answer))
            mode = "" if delivered and check(result, name) == "done" else (
                "missing-deliverable" if not delivered else "missing-sources" if not result["sources_present"]
                else "legal-text")
            yield receipt(name, job, job["html_url"], job["closed_at"], mode)

    surface = register["lanes"]["codex"]["surface"]
    path = f"repos/{surface['workflow_repo']}/actions/workflows/{surface['workflow']}/runs"
    # The Codex workflow lives in another repository. While that repository is private, this
    # run's own token cannot read it and gh exits non-zero. Before 18 Dec 2026 that exit was
    # raised here and took the whole scheduled run down - the same failure the loop above was
    # hardened against, left standing one block below it. An unreadable repository costs its
    # own lane only; the receipts already yielded stand.
    try:
        runs = client.get(path + "?per_page=100")["workflow_runs"]
    except subprocess.CalledProcessError:
        usage["codex"] = {"state": "unreadable"}
        return
    # Taken issues lose their queue label. Use the repository comment stream.
    since = min((run["created_at"] for run in runs), default=now.isoformat())
    notes = [c for c in client.rows(ISSUES + "/comments?since=" + since)
             if trusted(c) and (c["body"] or "").startswith(("Taken by Codex CI", "USAGE:"))]
    usage["codex"] = codex_state(notes, runs, now)
    for run in runs:
        if run["status"] != "completed":
            continue
        link = run["html_url"]
        attempt = run.get("run_attempt", 1)
        match = re.search(r"#(\d+)", run["display_title"])
        number = match[1] if match else None
        for note in notes:
            if note["body"].startswith("Taken by Codex CI") and (
                    re.search(re.escape(link) + r"(?!\d)", note["body"]) or re.search(rf"\brun #?{run['id']}\b", note["body"])):
                number = note["issue_url"].split("/")[-1]
        if not number:
            continue
        job = client.get(f"{ISSUES}/{number}")
        pulls = client.get(f"{HOME}/pulls?state=all&head={HOME_REPO.split('/')[0]}:codex-ci/{number}")
        mode = run["conclusion"] if run["conclusion"] != "success" else ""
        if not mode and not pulls:
            mode = "missing-pr"
        if not mode:
            sha = pulls[0]["head"]["sha"]
            tests = client.get(f"{HOME}/actions/workflows/apccs-tests.yml/runs?head_sha={sha}")["workflow_runs"]
            if not tests or tests[0]["status"] != "completed":
                continue
            if tests[0]["conclusion"] != "success":
                mode = "tests-failed"
        yield receipt("codex", job, link if attempt == 1 else f"{link}/attempts/{attempt}", run["updated_at"], mode)


def receipt(name: str, job: dict, link: str, at: str, mode: str) -> dict:
    """Inputs: name, job, link, at, mode.
    Outputs: capability receipt with failure evidence.
    Errors: invalid input or API failure."""
    # Instructions such as “never legal” must not reclassify a research job.
    shape = load_harness()["lanes"][name]["prompt_shape"]
    source = dict(job, body=(job.get("body") or "").replace(shape, ""))
    return dict(job_receipt(name, link, job_needs(source), "FAILED" if mode else "OK", at),
                link=link, mode=mode)


def once(client: object, path: str, marker: str, text: str) -> None:
    """Inputs: client, path, marker, text.
    Outputs: one marked comment unless already present.
    Errors: invalid input or API failure."""
    if not any(marker in (c["body"] or "") and trusted(c) for c in client.rows(path + "/comments")):
        client.post(path + "/comments", {"body": text + "\n" + marker})


def dispatch(client: object,
        job: dict, board: str, register: dict, observed: dict, now: datetime | str) -> None:
    """Inputs: client, job, board, register, observed, now.
    Outputs: queued batches or one escalation and updated labels.
    Errors: invalid input or API failure."""
    decision = decide(job, register, observed, now, client)
    name = decision["chosen"]
    number = job["number"]
    path = f"{ISSUES}/{number}"
    label = "no-lane"
    if name:
        lane = register["lanes"][name]
        surface = lane["surface"]
        label = surface["label"]
        adapter = ADAPTERS[surface["type"]]
        payload = dict(job, task_kind=decision["needs"]["task_kind"])
        if not payload.get("body"):
            payload["body"] = job["title"]
        prompts = prepare(payload, name)
        # Keep the full source intact until the other batches have been queued.
        order = list(range(len(prompts)))
        if surface["repo"] == HOME_REPO:
            order = order[1:] + [0]
        for index in order:
            prompt = prompts[index]
            if surface["repo"] == HOME_REPO and index == 0:
                client.request(path, "PATCH", {"body": prompt})
                adapter.dispatch(lane, {"number": number}, client)
            else:
                title = f"[apccs #{number} batch {index+1}] " + job["title"]
                target = "repos/" + surface["repo"] + "/issues"
                if not any(i["title"] == title for i in client.rows(target + "?state=all&labels=" + label)):
                    adapter.dispatch(lane, dict(title=title, body=prompt), client)
    else:
        once(client, board, f"<!-- no-lane-{number} -->",
             f"@{HOME_REPO.split('/')[0]} No lane available for #{number}.")
    lines = [f"Chosen lane: {name or 'none'}", "Fallbacks: " + (", ".join(decision["fallbacks"]) or "none")]
    lines.extend(f"- {k}: {v}" for k,v in decision["rejected"].items())
    once(client, path, "<!-- lane-decision -->", "\n".join(lines))
    labels = [x["name"] for x in job["labels"] if x["name"] != "route-me"]
    client.request(path, "PATCH", {"labels": sorted(set(labels + [label]))})


def main() -> None:
    """Inputs: workflow environment.
    Outputs: refreshed register issue and dispatch decisions.
    Errors: invalid input or API failure."""
    client = Client()
    register = load()
    now = datetime.now(timezone.utc)
    for label in ("lane-register", "no-lane", "for-chatgpt", "for-deepseek"):
        if not client.get(HOME + "/labels/" + label):
            client.post(HOME + "/labels", {"name": label})
    board = next((i for i in client.rows(ISSUES + "?state=all&labels=lane-register")
                  if i["title"] == TITLE and trusted(i)), None)
    if not board:
        board = client.post(ISSUES, dict(title=TITLE, labels=["lane-register"]))
    path = f"{ISSUES}/{board['number']}"
    usage = {n:dict(state="unknown") for n,l in register["lanes"].items() if l["status"] != "off"}

    def create(title: str, body: str) -> None:
        """Inputs: title, body.
        Outputs: one register change request per evidence set.
        Errors: invalid input or API failure."""
        if not any(i["title"] == title and body == i.get("body") for i in client.rows(ISSUES + "?state=all")):
            client.post(ISSUES, dict(title=title, body=body, labels=["codex-ci"]))

    receipts = list(collect(client, register, now, usage))
    board = client.get(path)
    body, observed = rebuild(board.get("body") or "", receipts, now, usage, create)
    if body != board.get("body"):
        client.request(path, "PATCH", {"body": body})
    for job in list(client.rows(ISSUES + "?state=open&labels=route-me")):
        if "pull_request" not in job and trusted(job):
            dispatch(client, job, path, register, observed, now)


if __name__ == "__main__":
    main()
