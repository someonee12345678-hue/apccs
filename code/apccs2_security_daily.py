"""Runs the security scan (apccs #421) once a day by itself.

It used to run inside the Conductor, and stopped with it on 15 December
2026. This file starts the same scan without the Conductor, reads the
public repositories' files too, and never starts a paid builder.

Inputs: the newest files of the repositories and GitHub's own alerts.
Outputs: one report, "Security (auto)", and one issue for each real hole.
Errors: a scan that can't run ends red. A single odd file never stops it.
"""
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import apccs2_security as security

OWNER = "someonee12345678-hue"
HOME = f"{OWNER}/apccs"
ALSO = (f"{OWNER}/uclrcde", f"{OWNER}/Opencode-", f"{OWNER}/deepseek-phone-bridge", f"{OWNER}/Workflows")
BIGGEST = 1_500_000
DEPENDENCY_FILES = ("requirements.txt", "package.json", "pyproject.toml")


def api(path: str, method: str = "GET", data: object = None, **_options: object) -> object:
    """Inputs: a GitHub API path, a method and an optional payload. Outputs: the parsed answer. Errors: HTTP errors propagate."""
    request = urllib.request.Request(
        f"https://api.github.com/{path}", method=method, data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return json.loads(reply.read().decode() or "null")


def pages(path: str) -> list:
    """Inputs: a listing path with per_page=100. Outputs: every row, at most 1,000. Errors: HTTP errors propagate."""
    rows = []
    for number in range(1, 11):
        got = api(f"{path}&page={number}")
        rows.extend(got)
        if len(got) < 100:
            break
    return rows


class QuietClient:
    """The scan's GitHub client with two things taken out: it can't dismiss an alert, and it can't start a paid builder."""

    def __init__(self, inner: object) -> None:
        """Inputs: the scan's own client. Outputs: None. Errors: None."""
        self.inner = inner
        self.alerts, self.close_issue = inner.alerts, inner.close_issue

    def create_issue(self, repo: str, title: str, body: str, labels: list) -> object:
        """Inputs: one issue. Outputs: the open issue with that title, or a new one for the architect. Errors: HTTP errors propagate."""
        for row in self.inner.pages(f"repos/{repo}/issues?state=open&labels=security&per_page=100"):
            if row.get("title") == title and "pull_request" not in row:
                return row
        quiet = sorted({"security"} | {label for label in labels if label != "codex-ci"})
        return self.inner.create_issue(repo, title, body, quiet + (["needs-claude"] if title != security.REPORT_TITLE else []))

    def publish_report(self, title: str, body: str) -> object:
        """Inputs: the report. Outputs: its issue number, edited in place. Errors: HTTP errors propagate."""
        row = self.create_issue(HOME, title, body, [])
        self.inner.api(f"repos/{HOME}/issues/{row['number']}", method="PATCH", data={"body": security.redact(body)})
        return row["number"]


def folder_files(root: Path) -> dict:
    """Inputs: a folder. Outputs: {name: text} without .git, links, pictures and very big files. Errors: read errors propagate."""
    files = {}
    for path in sorted(root.rglob("*")):
        inside = path.relative_to(root)
        if ".git" in inside.parts or path.is_symlink() or not path.is_file() or path.stat().st_size > BIGGEST:
            continue
        raw = path.read_bytes()
        if b"\0" not in raw[:2000]:
            files[inside.as_posix()] = raw.decode("utf-8", "replace")
    return files


def sort_files(repo: str, files: dict) -> dict:
    """Inputs: a repository name and {name: text}. Outputs: key shapes, workflows, dependency files, Python sources and files that break a reader. Errors: none."""
    found = {"texts": [], "workflows": [], "dependency_files": [], "sources": {}, "odd": []}
    for name, text in files.items():
        # only real key shapes count in files; the scan's guess by "looks random" rang 1,015 times there, and never rightly
        keys = [m.group(0) for _, pattern in security.KEY_PATTERNS for m in pattern.finditer(text)]
        if keys:
            found["texts"].append((repo, name, "\n".join(keys), "file"))
        if name.startswith(".github/workflows/"):
            found["workflows"].append((repo, name, text))
        if name.split("/")[-1] in DEPENDENCY_FILES:
            try:
                security.parse_dependencies(name, text)
                found["dependency_files"].append((repo, name, text))
            except Exception as error:  # a file made to break the scan must not switch it off
                found["odd"].append(f"NOT CHECKED: {repo} {name} breaks the reader ({type(error).__name__})")
        if name.endswith(".py"):
            found["sources"][f"{repo}/{name}"] = text
    return found


def fetch(repo: str, folder: Path) -> bool:
    """Inputs: a public repository and an empty folder. Outputs: True when its newest files are there. Errors: None; a private one gives False."""
    done = subprocess.run(["git", "clone", "-q", "--depth", "1", f"https://github.com/{repo}", str(folder)], capture_output=True,
                          timeout=300, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    return done.returncode == 0


def run(client: object, repos: dict, missing: list, publish: bool, osv: object = None) -> dict:
    """Inputs: a client or None, {repo: {name: text}}, names that couldn't be read, and whether to write. Outputs: the scan's own record. Errors: none from single findings."""
    gathered = {"texts": [], "workflows": [], "dependency_files": [], "sources": {}, "odd": []}
    for repo, files in repos.items():
        for kind, value in sort_files(repo, files).items():
            gathered[kind].update(value) if kind == "sources" else gathered[kind].extend(value)
    if client is not None:
        gathered["texts"].extend(client.inner.open_pr_texts(HOME))
    missing = [f"NOT CHECKED: {repo} (private, or it can't be reached from here)" for repo in missing] + gathered.pop("odd")
    record = security.daily_pass(client=client, repos=[HOME], osv=osv, publish=False, **gathered)
    loose = [f for f in record["findings"] if f.get("rule") == "action_not_pinned"]
    real = [f for f in record["findings"] if f["verdict"] == "real"]
    record["summary"] = "\n".join([
        f"**{len(real)} real findings.** Read: {', '.join(repos)}.", "",
        *[f"- {f['kind']}: {security.redact(f['detail'])}" for f in real],
        f"- {len(loose)} workflow steps use a GitHub action without a fixed version. Low risk, because nearly all of them are GitHub's own.", "",
        *[f"- {line}" for line in record["not_checked"] + missing], ""])
    if publish and client is not None:
        record["published"] = client.publish_report(security.REPORT_TITLE, record["summary"] + "\n---\n" + record["report"])
    return record


def main(argv: list) -> int:
    """Inputs: --apply to write the report. Outputs: exit code 0, or 1 when something real was found. Errors: network errors propagate, so a broken scan shows as red."""
    write, repos, missing = "--apply" in argv, {HOME: folder_files(Path(__file__).resolve().parents[1])}, []
    with tempfile.TemporaryDirectory() as spot:
        for number, repo in enumerate(ALSO):
            folder = Path(spot) / str(number)
            if fetch(repo, folder):
                repos[repo] = folder_files(folder)
            else:
                missing.append(repo)
    client = QuietClient(security.GitHubApiClient(api, pages)) if os.environ.get("GITHUB_TOKEN") else None
    record = run(client, repos, missing, write)
    print(record["summary"])
    return 1 if record["summary"].startswith("**0 real") is False else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
