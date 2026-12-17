"""OpenCode intake: opens the apccs pull request for a job OpenCode built in Opencode-.

Owner, 17 Dec 2026: "Build that route". OpenCode is Codex's backup. It runs in the public
Opencode- repository (free minutes, model keys there), but Opencode- holds no key that can
write apccs and GitHub doesn't let one repository use another's saved keys. So OpenCode
saves each build in Opencode-'s apccs-builds branch (<job>.patch and a <job>.json record),
and this intake, running in apccs with apccs's own built-in token, turns it into a branch
opencode-ci/<job> and a pull request for the Owner to merge, then starts the APCCS tests
on it (a pull request opened by the built-in token starts no workflow by itself).

The built-in token can't push workflow files, so a build that changes .github/ is reported
on the job and waits for Codex. Each record is handled once: the comment it leaves carries a
hidden marker. Nothing here runs the built code; it only applies the patch and pushes it.

Inputs: GH_TOKEN (apccs's built-in token: contents, issues, pull requests and actions write).
Outputs: labels and comments on handed-off jobs, opencode-ci/<job> branches, pull requests.
Errors: a failed apply or push is reported on the job as failed; API errors propagate.
"""
import base64
from collections.abc import Callable
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

OWNER = "someonee12345678-hue"
HOME = OWNER + "/apccs"
SOURCE = OWNER + "/Opencode-"
BUILDS = "apccs-builds"
HANDOFF, TAKEN, FAILED = "muse-lane", "oc-taken", "oc-failed"
SKIP = {"codex-ci", "codex-taken", "hold", "held", "blocked"}
TESTS = "apccs-tests.yml"


def labels(issue: dict) -> set:
    """Inputs: issue. Outputs: label names. Errors: none."""
    return {x["name"] if isinstance(x, dict) else x for x in issue.get("labels", [])}


def marker(record: dict) -> str:
    """Inputs: a build record. Outputs: the hidden marker for that record. Errors: none."""
    return f"<!-- oc-intake:{record.get('status')}:{record.get('at')} -->"


def task_of(body: str | None) -> str:
    """Inputs: issue body. Outputs: the job text above the first --- line. Errors: none."""
    return re.split(r"^---\s*$", body or "", maxsplit=1, flags=re.M)[0].strip()


def pr_title(issue: dict) -> str:
    """Inputs: job issue. Outputs: the pull request title the job asks for. Errors: none."""
    m = re.search(r'titled\s+"([^"\n]{3,200})"', task_of(issue.get("body")))
    return m[1] if m else issue["title"][:200]


def wants_ready(issue: dict) -> bool:
    """Inputs: job issue. Outputs: True when the job asks for a pull request that is not a draft.
    Errors: none."""
    return bool(re.search(r"not a draft", task_of(issue.get("body")), re.I))


def quoted(lines: list) -> str:
    """Inputs: reasons from a record. Outputs: a fenced block, so no @name in them notifies
    anyone and no markup in them renders. Errors: none."""
    text = "\n".join(str(x).replace("`", "'")[:400] for x in lines[:6])
    return "```\n" + (text or "no reason given") + "\n```"


def decide(record: dict | None, issue: dict, comments: list, branch_exists: bool) -> str:
    """Inputs: the job's build record, the job, its comments, whether opencode-ci/<job> exists.
    Outputs: one of skip, taken, failed, workflow, open. Errors: none."""
    if not record or record.get("job") != issue["number"] or issue.get("state") != "open":
        return "skip"
    if HANDOFF not in labels(issue) or SKIP & labels(issue):
        return "skip"
    if any(marker(record) in (c.get("body") or "") for c in comments):
        return "skip"
    status = record.get("status")
    if status in ("taken", "failed"):
        return status
    if status != "built":
        return "skip"
    if record.get("workflow_files") or any(str(f).startswith(".github/") for f in record.get("files", [])):
        return "workflow"
    return "skip" if branch_exists else "open"


class GitHub:
    """Small REST client. Inputs: token ("" for none). Outputs: decoded JSON or bytes.
    Errors: urllib errors propagate."""

    def __init__(self, token: str):
        self.token = token

    def call(self, path: str, method: str = "GET", payload: dict | None = None, raw: bool = False) -> object:
        """Inputs: API path or full URL, method, JSON payload, whether to return raw bytes.
        Outputs: decoded JSON, or bytes when raw. Errors: urllib errors propagate."""
        url = path if path.startswith("https://") else f"https://api.github.com/repos/{HOME}/{path}"
        headers = {"Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
                   "Content-Type": "application/json", "User-Agent": "apccs-opencode-intake"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read()
        if raw:
            return body
        return json.loads(body) if body else None

    def public(self, path: str, raw: bool = False) -> object:
        """Inputs: a file name in Opencode-'s apccs-builds folder, whether to return raw bytes.
        Outputs: its contents. Opencode- is public, so this falls back to no token if apccs's
        token can't read it. Errors: urllib errors propagate."""
        url = f"https://api.github.com/repos/{SOURCE}/contents/{BUILDS}/{path}?ref={BUILDS}"
        try:
            return self.call(url, raw=raw)
        except urllib.error.HTTPError as err:
            if not self.token or err.code not in (401, 403):
                raise
            return GitHub("").call(url, raw=raw)

    def record(self, n: int) -> dict | None:
        """Inputs: job number. Outputs: its saved build record, or None. Errors: other HTTP errors propagate."""
        try:
            return json.loads(self.public(f"{n}.json", raw=True))
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise

    def patch(self, n: int) -> bytes:
        """Inputs: job number. Outputs: the saved patch. Errors: HTTP errors propagate."""
        return self.public(f"{n}.patch", raw=True)

    def jobs(self) -> list:
        """Inputs: none. Outputs: open handed-off jobs. Errors: HTTP errors propagate."""
        return self.call(f"issues?state=open&labels={HANDOFF}&per_page=100") or []

    def comments(self, n: int) -> list:
        """Inputs: job number. Outputs: its comments. Errors: HTTP errors propagate."""
        return self.call(f"issues/{n}/comments?per_page=100") or []

    def branch_exists(self, name: str) -> bool:
        """Inputs: branch name. Outputs: True when apccs has it. Errors: other HTTP errors propagate."""
        try:
            self.call(f"branches/{name}")
            return True
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return False
            raise

    def comment(self, n: int, text: str) -> None:
        """Inputs: job number, text. Outputs: one comment. Errors: HTTP errors propagate."""
        self.call(f"issues/{n}/comments", "POST", {"body": text})

    def label(self, n: int, name: str, on: bool) -> None:
        """Inputs: job number, label, add or remove. Outputs: the label change; removing a label
        the job doesn't have is fine. Errors: other HTTP errors propagate."""
        try:
            if on:
                self.call(f"issues/{n}/labels", "POST", {"labels": [name]})
            else:
                self.call(f"issues/{n}/labels/{name}", "DELETE")
        except urllib.error.HTTPError as err:
            if on or err.code != 404:
                raise


def push_patch(token: str, base: str, branch: str, patch: bytes, message: str,
               run: Callable = subprocess.run, remote: str = f"https://github.com/{HOME}.git") -> str:
    """Inputs: token, base commit, branch name, patch, commit message.
    Outputs: "" when the branch is pushed, else why it wasn't (token never included).
    Errors: none; every failure is returned as text."""
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    git = ["git", "-c", f"http.extraheader=AUTHORIZATION: basic {auth}"] if token else ["git"]
    with tempfile.TemporaryDirectory() as work:
        repo = os.path.join(work, "apccs")
        steps = [
            (["git", "init", "-q", repo], None, "set up"),
            (git + ["-C", repo, "fetch", "-q", "--depth", "1", remote, base], None, "fetch the base commit"),
            (["git", "-C", repo, "checkout", "-q", "-b", branch, "FETCH_HEAD"], None, "make the branch"),
            (["git", "-C", repo, "apply", "--index", "--whitespace=nowarn", "-"], patch, "apply the build"),
            (["git", "-C", repo, "-c", "user.name=OpenCode lane",
              "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
              "commit", "-q", "-m", message], None, "commit"),
            (git + ["-C", repo, "push", "-q", remote, f"HEAD:refs/heads/{branch}"], None, "push"),
        ]
        for args, given, what in steps:
            done = run(args, input=given if given is not None else b"", capture_output=True, timeout=600)
            if done.returncode:
                said = (done.stderr or b"").decode("utf-8", "replace")
                if token:
                    said = said.replace(token, "***")
                return f"couldn't {what}: " + said[-300:].replace("\n", " ")
    return ""


def handle(gh: "GitHub", issue: dict, record: dict, action: str, token: str,
           pusher: Callable = push_patch) -> str:
    """Inputs: client, job, its record, the decided action, token.
    Outputs: one-line result. Errors: API errors propagate."""
    n, mark, run = issue["number"], marker(record), record.get("run", "")
    seen = f"\n\nRun: {run}" if run.startswith("https://github.com/") else ""
    if action == "taken":
        gh.label(n, FAILED, False)
        gh.label(n, TAKEN, True)
        gh.comment(n, f"Taken by the OpenCode lane (Codex is out of usage).{seen}\n{mark}")
        return "taken"
    if action in ("failed", "workflow"):
        why = (record.get("why") or []) if action == "failed" else [
            "the build changes workflow files, which this route can't push"]
        gh.comment(n, "OpenCode couldn't finish this job, so it waits for Codex's reset or the Owner:\n"
                   + quoted(why) + seen + f"\n{mark}")
        gh.label(n, FAILED, True)
        gh.label(n, TAKEN, False)
        return action
    branch = f"opencode-ci/{n}"
    lane = re.sub(r"[^\w-]", "", str(record.get("lane", "")))[:20]
    base = str(record.get("base", ""))
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        return handle(gh, issue, dict(record, why=["the saved build has no base commit"]), "failed", token, pusher)
    why = pusher(token, base, branch, gh.patch(n), f"{pr_title(issue)} (#{n})\n\nAuthor lane: opencode {lane}")
    if why:
        return handle(gh, issue, dict(record, why=[why]), "failed", token, pusher)
    pull = gh.call("pulls", "POST", {
        "title": pr_title(issue), "head": branch, "base": "main", "draft": not wants_ready(issue),
        "body": f"Builds #{n}.\n\nAuthor lane: opencode {lane} (Codex was out of usage). "
                "Built in Opencode- and opened here by the OpenCode intake; "
                "`python3 -I tools/run_all_tests.py` printed SAFE TO MERGE in the build run, "
                "and the APCCS tests run again on this pull request." + seen})
    gh.call(f"actions/workflows/{TESTS}/dispatches", "POST", {"ref": branch})
    gh.label(n, TAKEN, True)
    gh.comment(n, f"OpenCode ({lane}) built this as #{pull['number']}.\n{mark}")
    return f"opened #{pull['number']}"


def main(env: dict | None = None, gh: "GitHub | None" = None, pusher: Callable = push_patch) -> int:
    """Inputs: environment (GH_TOKEN). Outputs: exit code 0; one line per job handled.
    Errors: a missing token is reported and ends green; API errors propagate."""
    env = dict(os.environ if env is None else env)
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
    if gh is None:
        if not token:
            print("GH_TOKEN is missing, so the OpenCode intake can't run.")
            return 0
        gh = GitHub(token)
    done = 0
    for issue in sorted(gh.jobs(), key=lambda i: i["number"]):
        if "pull_request" in issue or SKIP & labels(issue):
            continue
        n = issue["number"]
        record = gh.record(n)
        if not record:
            continue
        action = decide(record, issue, gh.comments(n), gh.branch_exists(f"opencode-ci/{n}"))
        if action != "skip":
            print(f"#{n}: {handle(gh, issue, record, action, token, pusher)}")
            done += 1
    if not done:
        print("No new OpenCode builds.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
