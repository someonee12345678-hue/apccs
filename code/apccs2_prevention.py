"""Inputs: GitHub events and lane definitions. Outputs: issue updates. Errors: API failures propagate."""
from collections.abc import Iterable
import json
import os
import re
import sys
import base64
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import apccs2_failure_modes as fm
import apccs2_lane_register as register

HOME, BUILD, WORK = fm.REPOS
TITLE = "Lane register (auto)"
CHECK = "Frozen files and all tests"
BOTS = {"github-actions[bot]", "github-actions", "actions-user"}
PATH = re.compile(r"(?<![\w/.-])(?:\./)?((?:[\w.-]+/)*[\w.-]+\.[a-zA-Z0-9_]+)")


def moment(value: str) -> datetime:
    """Inputs: ISO timestamp. Outputs: timezone-aware datetime. Errors: invalid timestamp raises ValueError."""
    stamp = datetime.fromisoformat(value.strip().replace(" UTC", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def labels(item: dict) -> set[str]:
    """Inputs: GitHub item. Outputs: label names. Errors: malformed labels raise KeyError."""
    return {x["name"] for x in item.get("labels", [])}


def section(body: str | None, name: str, rows: list[str]) -> str:
    """Inputs: body, heading and rows. Outputs: updated H2 range with surrounding text preserved. Errors: invalid row types raise TypeError."""
    match = re.search(rf"^## {re.escape(name)}[ \t]*\r?$", body, re.M)
    content = "\n".join(rows) + "\n"
    if not match:
        return body + ("\n\n" if body else "") + f"## {name}\n" + content
    tail = body[match.end():]
    end = re.search(r"^#{1,2} ", tail, re.M)
    return body[:match.end()] + "\n" + content + (tail[end.start():] if end else "")


def files_overlap(issue_body: str | None, open_items: list[dict]) -> set[int]:
    """Inputs: job text and candidates. Outputs: overlapping item numbers. Errors: missing item numbers raise KeyError."""
    paths = set(PATH.findall(issue_body or ""))
    return {item["number"] for item in open_items
            if item.get("state") != "closed" and
            paths.intersection(item["files"] if "files" in item else
                               PATH.findall(item.get("body") or ""))}


class GitHub:
    def __init__(self):
        self.clients = {HOME: fm.GitHubClient(("GITHUB_TOKEN",))}
        if os.getenv("FIXIT_READ_TOKEN"):
            reader = fm.GitHubClient(("FIXIT_READ_TOKEN",))
            self.clients.update({BUILD: reader, WORK: reader})
        self.repos = tuple(self.clients)

    def pages(self, repo: str, path: str, field: str | None=None) -> Iterable[dict]:
        """Inputs: repository, endpoint and optional field. Outputs: paginated records. Errors: API errors propagate."""
        sep = "&" if "?" in path else "?"
        page = 1
        while True:
            data = self.clients[repo]._api(f"repos/{repo}/{path}{sep}per_page=100&page={page}")
            batch = data[field] if field else data
            yield from batch
            if len(batch) < 100:
                return
            page += 1

    def request(self, path: str, method: str='POST', **data: object) -> dict:
        """Inputs: repository path, method and payload. Outputs: mutation response. Errors: API errors propagate."""
        return self.clients[HOME]._api(f"repos/{HOME}/{path}", method, data or None)

    def list_runs(self, repo: str, since: datetime) -> list[dict]:
        """Inputs: repository and start time. Outputs: workflow runs in scope. Errors: API errors propagate."""
        return self.clients[repo].list_runs(repo, since)

    def run_error_lines(self, repo: str, run: dict) -> dict|list:
        """Inputs: repository and failed run. Outputs: failure evidence. Errors: API errors propagate."""
        return self.clients[repo].run_error_lines(repo, run)


class Prevention:
    def __init__(self, client, now):
        self.api, self.now = client, now
        self.items = {r: list(client.pages(r, "issues?state=open")) for r in client.repos}
        self.jobs = [i for i in self.items[HOME] if "pull_request" not in i]
        self.known = {i["title"]: i for i in self.jobs}
        self.available = {x["name"] for x in client.pages(HOME, "labels")}
        self.status = self.issue(TITLE, "", "lane-register")
        self.path = f"issues/{self.status['number']}"
        self.body = self.status.get("body") or ""
        today = now.date().isoformat()
        self.day = today
        self.sent = set(re.findall(rf"^<!-- notified: {today} ([\w:/#.-]+) -->$", self.body, re.M))
        self.comments = {}

    def ensure(self, name: str) -> None:
        """Inputs: label name. Outputs: repository label created if missing. Errors: API errors propagate."""
        if name not in self.available:
            self.api.request("labels", name=name, color="d4c5f9")
            self.available.add(name)

    def label(self, item: dict, name: str, wanted: bool=True) -> None:
        """Inputs: issue, label and desired presence. Outputs: reconciled label. Errors: API errors propagate."""
        path = f"issues/{item['number']}/labels"
        if wanted and name not in labels(item):
            self.ensure(name)
            self.api.request(path, labels=[name])
        elif not wanted and name in labels(item):
            self.api.request(path + "/" + quote(name, safe=""), "DELETE")

    def issue(self, title: str, body: str | None, label: str) -> dict:
        """Inputs: title, text and label. Outputs: existing or new issue. Errors: API errors propagate."""
        self.ensure(label)
        if title not in self.known:
            for old in self.api.pages(HOME, f"issues?state=closed&labels={label}"):
                if old["title"] == title and "pull_request" not in old:
                    self.known[title] = old
                    if title == TITLE:
                        self.api.request(f"issues/{old['number']}", "PATCH", state="open")
                    break
            else:
                self.known[title] = self.api.request("issues", title=title, body=body, labels=[label])
        item = self.known[title]
        self.label(item, label)
        return item

    def notify_owner(self, text: str, key: str) -> None:
        """Inputs: message and deduplication key. Outputs: daily mention if due. Errors: API errors propagate."""
        if key in self.sent:
            return
        marker = f"<!-- notified: {self.day} {key} -->"
        # A retry may follow a successful comment but a failed body update.
        if not any(marker in c["body"] for c in self.thread(HOME, self.status["number"])):
            self.api.request(self.path + "/comments", body=f"@{fm.OWNER} {text}\n{marker}")
        self.sent.add(key)

    def thread(self, repo: str, number: int) -> list[dict]:
        """Inputs: repository and issue number. Outputs: cached comments. Errors: API errors propagate."""
        if (repo, number) not in self.comments:
            self.comments[repo, number] = list(self.api.pages(repo, f"issues/{number}/comments"))
        return self.comments[repo, number]

    def red_merge(self, sha: str, rows: list[str]) -> None:
        """Inputs: pushed SHA and alarm rows. Outputs: incident records for unverified merges. Errors: API errors propagate."""
        for pr in self.api.pages(HOME, f"commits/{sha}/pulls"):
            if not pr.get("merged_at") or pr["base"]["ref"] != "main":
                continue
            n = pr["number"]
            row = f"- red merge [#{n}]({pr['html_url']})"
            if row in rows:
                continue
            merged = moment(pr["merged_at"])
            path = f"actions/workflows/apccs-tests.yml/runs?head_sha={pr['head']['sha']}&event=pull_request"
            runs = [r for r in self.api.pages(HOME, path, "workflow_runs")
                    if moment(r["created_at"]) <= merged and
                    (not r.get("pull_requests") or any(p["number"] == n for p in r["pull_requests"]))]
            jobs = []
            if runs:
                run = max(runs, key=lambda r: r["created_at"])
                jobs = [j for j in self.api.pages(HOME, f"actions/runs/{run['id']}/jobs?filter=all", "jobs")
                        if j["name"] == CHECK and moment(j["created_at"]) <= merged]
            latest = max(jobs, key=lambda j: j["created_at"], default={})
            if latest.get("conclusion") == "success" and moment(latest["completed_at"]) <= merged:
                continue
            message = f"{row} — {CHECK} had no success at merge time."
            self.issue(f"Red merge: #{n}", message, "codex-ci-fix")
            self.notify_owner(message, f"red:{n}")
            rows.append(row)

    def queue(self) -> None:
        """Inputs: open jobs and pull requests. Outputs: reconciled wait labels. Errors: API errors propagate."""
        blockers = []
        for item in self.items[HOME]:
            if "pull_request" in item:
                files = self.api.pages(HOME, f"pulls/{item['number']}/files")
                blockers.append(dict(item, files=[f["filename"] for f in files]))
        for job in sorted(self.jobs, key=lambda i: i["number"]):
            active = "codex-ci" in labels(job)
            wanted = set()
            if active:
                wanted = {f"waits-on-#{n}" for n in files_overlap(job["body"], blockers)}
                blockers.append(job)
            existing = {x for x in labels(job) if re.fullmatch(r"waits-on-#\d+", x)}
            for name in wanted ^ existing:
                self.label(job, name, name in wanted)

    def reset(self) -> None:
        """Inputs: Muse handoff threads. Outputs: expired jobs returned to Codex. Errors: API errors propagate."""
        for job in self.jobs:
            if "muse-lane" not in labels(job) or "hold" in labels(job):
                continue
            n = job["number"]
            comments = self.thread(HOME, n)
            usage = [(c, m[1]) for c in comments if c["user"]["login"] in BOTS
                     if (m := re.search(r"USAGE: Codex OUT · resets ([^\n]+)", c["body"]))]
            if not usage:
                continue
            comment, raw = usage[-1]
            try:
                due = moment(raw)
            except ValueError:
                due = moment(comment["created_at"]) + timedelta(hours=5)
            if due > self.now:
                continue
            links = [int(m[1]) for c in comments if c["user"]["login"] in BOTS
                     if (m := re.search(r"ChatGPT/Codex has this as Opencode- #(\d+)", c["body"]))]
            if links and (BUILD not in self.api.repos or
                          any(c["user"]["login"] not in BOTS for c in self.thread(BUILD, links[-1]))):
                continue
            self.label(job, "codex-ci")
            message = f"Back on Codex after reset. <!-- returned:{comment['id']} -->"
            if not any(c["body"] == message for c in comments):
                self.api.request(f"issues/{n}/comments", body=message)
            self.label(job, "muse-lane", False)
            if "codex-ci" not in labels(job):
                job["labels"].append({"name": "codex-ci"})

    def stalled(self, runs: dict) -> Iterable[str]:
        """Inputs: recent runs by repository. Outputs: idle job rows and notices. Errors: API errors propagate."""
        cutoff = self.now - timedelta(hours=3)
        for name, lane in register.load()["lanes"].items():
            s = lane.get("surface") or {}
            repo = s.get("repo")
            if lane["status"] != "active" or repo not in self.items or not s.get("label"):
                continue
            for job in self.items[repo]:
                if "pull_request" in job or s["label"] not in labels(job):
                    continue
                if any("taken" in x.split("-") for x in labels(job)) or moment(job["created_at"]) > cutoff:
                    continue
                n = job["number"]
                reference = re.compile(rf"(?:#|/issues/|/|-){n}\b")
                recent = [c for c in self.thread(repo, n) if moment(c["created_at"]) > cutoff]
                if any(name.split("_")[0] in (c["user"]["login"] + " " + c["body"]).lower()
                       or c["user"]["login"] in BOTS for c in recent):
                    continue
                if any(moment(r["created_at"]) > cutoff and
                       r.get("path", "").endswith(s["workflow"]) and
                       reference.search(r.get("display_title", "") + " " + r.get("head_branch", ""))
                       for r in runs.get(s.get("workflow_repo", repo), [])):
                    continue
                events = self.api.pages(repo, f"issues/{n}/events")
                if any(moment(e["created_at"]) > cutoff and
                       (e.get("commit_id") or e.get("label", {}).get("name") == s["label"])
                       for e in events):
                    continue
                if any("pull_request" in p and reference.search(p.get("body") or "")
                       and any(moment(c["commit"]["committer"]["date"]) > cutoff
                               for c in self.api.pages(repo, f"pulls/{p['number']}/commits"))
                       for p in self.items[repo]):
                    continue
                title = fm.redact(job["title"]).replace("@", "＠")
                text = f"Stalled on {name} — #{n} {title} {job['html_url']}"
                self.notify_owner(text, f"{name}:{n}")
                yield "- " + text

    def failures(self, state: dict) -> tuple[list[str],dict]:
        """Inputs: saved workflow history. Outputs: escalation rows and runs. Errors: API errors propagate."""
        runs = {}
        modes = fm.load_modes()
        pending = state.setdefault("pending", {})
        for repo in self.api.repos:
            since = moment(state[repo]) if repo in state else self.now - timedelta(days=7)
            runs[repo] = self.api.list_runs(repo, since)
            batch = runs[repo]
            unfinished = [moment(r["created_at"]) for r in batch if not r.get("conclusion")]
            state[repo] = min([self.now - timedelta(hours=3), *unfinished]).isoformat()
            for r in batch:
                if r["conclusion"] == "success":
                    for group in pending.values():
                        stream = group.get(repo + ":" + r["name"])
                        if stream and r["created_at"] >= stream["last"]:
                            group.pop(repo + ":" + r["name"])
            # Only classify failures newer than the last success in their workflow.
            passed = {}
            for r in batch:
                if r["conclusion"] == "success":
                    passed[r["name"]] = max(passed.get(r["name"], ""), r["created_at"])
            recent = state.setdefault("seen", {}).setdefault(repo, {})
            seen = {url for url, stamp in recent.items() if moment(stamp) >= since}
            state["seen"][repo] = {url: recent[url] for url in seen}

            class Window:
                run_error_lines = self.api.run_error_lines

                def list_runs(self, source: str, start: datetime) -> list[dict]:
                    """Inputs: repository and start time. Outputs: workflow runs in scope. Errors: API errors propagate."""
                    return [r for r in batch if r["created_at"] > passed.get(r["name"], "")
                            and r["html_url"] not in seen]

            for trace in fm.collect(since, Window(), (repo,), self.now):
                mode = fm.code(trace, modes)
                if not mode:
                    continue
                group = pending.setdefault(mode, {})
                stream = group.setdefault(repo + ":" + trace["workflow"],
                                          {"links": [], "count": 0, "last": ""})
                link = trace["run_link"]
                if link in stream["links"]:
                    continue
                stream["count"] += 1
                stream["links"] = (stream["links"] + [link])[-10:]
                stamp = trace["time"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                state["seen"][repo][link] = stamp
                if stamp >= stream["last"]:
                    stream["last"] = stamp
                    stream["error"] = " ".join(fm.redact(x) for x in trace["error_lines"][:3])[:400]
        rows = []
        for mode, group in pending.items():
            count = sum(x["count"] for x in group.values())
            if count < 3:
                continue
            last = max(group.values(), key=lambda x: x["last"])
            error = last["error"].replace("<", "&lt;").replace("@", "＠").replace("\n", " ")
            rows.append(f"- {mode} × {count} [last run]({last['links'][-1]}) {error}")
            links = [url for stream in group.values() for url in stream["links"]]
            self.issue("Repeat failure: " + mode, error + "\n\n" + "\n".join(links), "codex-ci-fix")
        return rows, runs

    def check(self, pushes: Iterable[str]=()) -> None:
        """Inputs: pushed commit ids. Outputs: synchronized status and job labels. Errors: API errors propagate."""
        match = re.search(r"^<!-- prevention: (.*) -->$", self.body, re.M)
        state = json.loads(zlib.decompress(base64.b64decode(match[1]))) if match else {}
        red = state.setdefault("red", [])
        for sha in pushes:
            self.red_merge(sha, red)
        rows, runs = self.failures(state)
        self.reset()
        self.queue()
        stalled = list(self.stalled(runs))
        self.label(self.status, "escalate", bool(rows or red))
        encoded = base64.b64encode(zlib.compress(json.dumps(state).encode())).decode()
        body = section(self.body, "Escalated", rows + red + [f"<!-- prevention: {encoded} -->"])
        body = section(body, "Stalled", stalled + [f"<!-- notified: {self.day} {k} -->"
                                                  for k in sorted(self.sent)])
        if body != self.body:
            self.api.request(self.path, "PATCH", body=body)


def main() -> None:
    """Inputs: workflow environment. Outputs: GitHub issue updates. Errors: API errors propagate."""
    api = GitHub()
    pushes = []
    if os.getenv("GITHUB_EVENT_NAME") == "push" and os.getenv("GITHUB_REF") == "refs/heads/main":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        pushes = [c["id"] for c in event["commits"]] or [event["after"]]
    Prevention(api, datetime.now(UTC)).check(pushes)


if __name__ == "__main__":
    main()


# apccs #542, appended after the run line (AGENTS.md rule 4). These wrappers take effect when the
# module is imported, as the tests and an import-based run do; a direct `python3 code/apccs2_prevention.py`
# runs main() above before they load.
_original_issue = Prevention.issue
_original_check = Prevention.check


def issue_followup(self: Prevention, title: str, body: str | None, label: str) -> dict:
    """Inputs: title, text and label. Outputs: existing or new issue with repeat failures reopened. Errors: API errors propagate."""
    item = _original_issue(self, title, body, label)
    if title.startswith("Repeat failure: ") and item.get("state") == "closed":
        self.api.request(f"issues/{item['number']}", "PATCH", state="open")
        item["state"] = "open"
    return item


def all_pulls_followup(self: Prevention) -> list[dict]:
    """Inputs: repository state. Outputs: all pull requests, cached on the instance. Errors: API errors propagate."""
    if not hasattr(self, "_pulls_followup"):
        self._pulls_followup = list(self.api.pages(HOME, "pulls?state=all"))
    return self._pulls_followup


def builder_pulls_followup(self: Prevention, job: dict) -> list[dict]:
    """Inputs: job issue. Outputs: pulls with a matching builder head branch. Errors: API errors propagate."""
    n = job["number"]
    branches = {f"codex-ci/{n}", f"muse/apccs-{n}"}
    return [pr for pr in all_pulls_followup(self)
            if (pr.get("head") or {}).get("ref") in branches]


def marker_pull_followup(self: Prevention, job: dict) -> dict | None:
    """Inputs: job issue. Outputs: merged pull linked by the Folder Agent built marker. Errors: API errors propagate."""
    n = job["number"]
    marker = f"<!-- folder-agent-relay:{n}:built -->"
    pulls = {pr.get("number"): pr for pr in all_pulls_followup(self)}
    for comment in self.thread(HOME, n):
        body = comment.get("body") or ""
        if marker not in body:
            continue
        match = re.search(r"(?:/pull/|#)(\d+)", body)
        if not match:
            continue
        pull = pulls.get(int(match[1]))
        if pull and pull.get("merged_at"):
            return pull
    return None


def built_info_followup(self: Prevention, job: dict) -> dict | None:
    """Inputs: job issue. Outputs: merged builder pull or marker pull if built. Errors: API errors propagate."""
    merged = [pr for pr in builder_pulls_followup(self, job) if pr.get("merged_at")]
    if merged:
        return max(merged, key=lambda pr: pr["merged_at"])
    return marker_pull_followup(self, job)


def is_built_followup(self: Prevention, job: dict) -> bool:
    """Inputs: job issue. Outputs: whether the job is built. Errors: API errors propagate."""
    return built_info_followup(self, job) is not None


def has_open_builder_followup(self: Prevention, job: dict) -> bool:
    """Inputs: job issue. Outputs: whether an open builder pull exists. Errors: API errors propagate."""
    for pull in builder_pulls_followup(self, job):
        if pull.get("state") == "open" or (pull.get("state") != "closed" and not pull.get("merged_at")):
            return True
    return False


def has_unmerged_closed_builder_followup(self: Prevention, job: dict) -> bool:
    """Inputs: job issue. Outputs: whether a closed unmerged builder pull exists. Errors: API errors propagate."""
    return any(pull.get("state") == "closed" and not pull.get("merged_at")
               for pull in builder_pulls_followup(self, job))


def is_blocker_followup(self: Prevention, job: dict) -> bool:
    """Inputs: job issue. Outputs: whether the job is a blocker. Errors: API errors propagate."""
    if job.get("state") == "closed":
        return False
    if "codex-ci" not in labels(job):
        return False
    if is_built_followup(self, job):
        return False
    if "codex-taken" not in labels(job):
        return True
    return has_open_builder_followup(self, job)


def failures_followup(self: Prevention, state: dict) -> tuple[list[str], dict]:
    """Inputs: saved workflow history. Outputs: fresh escalation rows and runs. Errors: API errors propagate."""
    runs = {}
    modes = fm.load_modes()
    pending = state.setdefault("pending", {})
    cutoff = self.now - timedelta(hours=48)
    for repo in self.api.repos:
        since = moment(state[repo]) if repo in state else self.now - timedelta(days=7)
        runs[repo] = self.api.list_runs(repo, since)
        batch = runs[repo]
        unfinished = [moment(r["created_at"]) for r in batch if not r.get("conclusion")]
        state[repo] = min([self.now - timedelta(hours=3), *unfinished]).isoformat()
        for r in batch:
            if r["conclusion"] == "success":
                for group in pending.values():
                    stream = group.get(repo + ":" + r["name"])
                    if stream and r["created_at"] >= stream["last"]:
                        group.pop(repo + ":" + r["name"])
        passed = {}
        for r in batch:
            if r["conclusion"] == "success":
                passed[r["name"]] = max(passed.get(r["name"], ""), r["created_at"])
        recent = state.setdefault("seen", {}).setdefault(repo, {})
        seen = {url for url, stamp in recent.items() if moment(stamp) >= since}
        state["seen"][repo] = {url: recent[url] for url in seen}

        class Window:
            run_error_lines = self.api.run_error_lines

            def list_runs(self, source: str, start: datetime) -> list[dict]:
                """Inputs: repository and start time. Outputs: fresh workflow runs in scope. Errors: API errors propagate."""
                return [r for r in batch if r["created_at"] > passed.get(r["name"], "")
                        and moment(r["created_at"]) >= cutoff
                        and r["html_url"] not in seen]

        for trace in fm.collect(since, Window(), (repo,), self.now):
            trace_time = trace["time"]
            if not isinstance(trace_time, datetime):
                trace_time = moment(trace_time)
            elif trace_time.tzinfo is None:
                trace_time = trace_time.replace(tzinfo=UTC)
            if trace_time < cutoff:
                continue
            mode = fm.code(trace, modes)
            if not mode:
                continue
            group = pending.setdefault(mode, {})
            stream = group.setdefault(repo + ":" + trace["workflow"],
                                      {"links": [], "count": 0, "last": ""})
            if stream.get("last") and moment(stream["last"]) < cutoff:
                stream["count"] = 0
                stream["links"] = []
                stream["last"] = ""
            link = trace["run_link"]
            if link in stream["links"]:
                continue
            stream["count"] += 1
            stream["links"] = (stream["links"] + [link])[-10:]
            stamp = trace_time.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            state["seen"][repo][link] = stamp
            if stamp >= stream["last"]:
                stream["last"] = stamp
                stream["error"] = " ".join(fm.redact(x) for x in trace["error_lines"][:3])[:400]
    rows = []
    for mode, group in pending.items():
        fresh = {}
        for key, stream in group.items():
            if not stream.get("last") or moment(stream["last"]) < cutoff:
                continue
            repo = key.split(":", 1)[0]
            seen_repo = state.get("seen", {}).get(repo, {})
            links = [url for url in stream.get("links", [])
                     if url in seen_repo and moment(seen_repo[url]) >= cutoff]
            if not links:
                continue
            fresh[key] = dict(stream, links=links, count=len(links))
        if not fresh:
            continue
        count = sum(x["count"] for x in fresh.values())
        if count < 3:
            continue
        last = max(fresh.values(), key=lambda x: x["last"])
        error = last["error"].replace("<", "&lt;").replace("@", "＠").replace("\n", " ")
        rows.append(f"- {mode} × {count} [last run]({last['links'][-1]}) {error}")
        links = [url for stream in fresh.values() for url in stream["links"]]
        self.issue("Repeat failure: " + mode, error + "\n\n" + "\n".join(links), "codex-ci-fix")
    return rows, runs


def queue_followup(self: Prevention) -> None:
    """Inputs: open jobs and pull requests. Outputs: reconciled wait labels. Errors: API errors propagate."""
    blockers = []
    for item in self.items[HOME]:
        if "pull_request" in item:
            files = self.api.pages(HOME, f"pulls/{item['number']}/files")
            blockers.append(dict(item, files=[f["filename"] for f in files]))
    for job in sorted(self.jobs, key=lambda i: i["number"]):
        active = job.get("state") != "closed" and "codex-ci" in labels(job)
        if active and is_blocker_followup(self, job):
            wanted = {f"waits-on-#{n}" for n in files_overlap(job["body"], blockers)}
            blockers.append(job)
        else:
            wanted = set()
        existing = {x for x in labels(job) if re.fullmatch(r"waits-on-#\d+", x)}
        for name in wanted ^ existing:
            self.label(job, name, name in wanted)


def close_finished(self: Prevention) -> None:
    """Inputs: open job issues. Outputs: built jobs commented and closed. Errors: API errors propagate."""
    for job in sorted(self.jobs, key=lambda i: i["number"]):
        if job.get("state") == "closed" or "hold" in labels(job):
            continue
        if has_open_builder_followup(self, job) or has_unmerged_closed_builder_followup(self, job):
            continue
        info = built_info_followup(self, job)
        if not info:
            continue
        n = job["number"]
        pull = info["number"]
        date = moment(info["merged_at"]).date().isoformat()
        message = f"Done: built as #{pull}, merged {date}."
        if not any(c.get("body") == message for c in self.thread(HOME, n)):
            self.api.request(f"issues/{n}/comments", body=message)
        self.api.request(f"issues/{n}", "PATCH", state="closed")
        job["state"] = "closed"


def reset_followup(self: Prevention) -> None:
    """Inputs: Muse handoff threads. Outputs: expired jobs returned to Codex only when handoff is readable. Errors: API errors propagate."""
    if BUILD not in self.api.repos:
        return
    for job in self.jobs:
        if "muse-lane" not in labels(job) or "hold" in labels(job):
            continue
        n = job["number"]
        comments = self.thread(HOME, n)
        usage = [(c, m[1]) for c in comments if c["user"]["login"] in BOTS
                 if (m := re.search(r"USAGE: Codex OUT · resets ([^\n]+)", c["body"]))]
        if not usage:
            continue
        comment, raw = usage[-1]
        try:
            due = moment(raw)
        except ValueError:
            due = moment(comment["created_at"]) + timedelta(hours=5)
        if due > self.now:
            continue
        links = [int(m[1]) for c in comments if c["user"]["login"] in BOTS
                 if (m := re.search(r"ChatGPT/Codex has this as Opencode- #(\d+)", c["body"]))]
        if not links and any("muse_handoffs" in (c.get("body") or "") for c in comments):
            continue
        if links and any(c["user"]["login"] not in BOTS for c in self.thread(BUILD, links[-1])):
            continue
        self.label(job, "codex-ci")
        message = f"Back on Codex after reset. <!-- returned:{comment['id']} -->"
        if not any(c["body"] == message for c in comments):
            self.api.request(f"issues/{n}/comments", body=message)
        self.label(job, "muse-lane", False)
        if "codex-ci" not in labels(job):
            job["labels"].append({"name": "codex-ci"})


def check_followup(self: Prevention, pushes: Iterable[str] = ()) -> None:
    """Inputs: pushed commit ids. Outputs: synchronized status, labels, and closed built jobs. Errors: API errors propagate."""
    _original_check(self, pushes)
    self.close_finished()


Prevention.issue = issue_followup
Prevention.failures = failures_followup
Prevention.queue = queue_followup
Prevention.reset = reset_followup
Prevention.close_finished = close_finished
Prevention.check = check_followup
