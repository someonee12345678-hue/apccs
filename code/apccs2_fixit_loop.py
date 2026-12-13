"""Inputs: GitHub CI failures and the Fix-it ledger.
Outputs: Queued repair tasks, verified suggestions and dashboard attempts.
Errors: GitHub and configuration failures propagate to the caller.
"""

from base64 import b64decode
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import quote

import apccs2_fixit as legacy
from apccs2_fixit_ci import Job, parse_workflow_text
from apccs2_fixit_diagnosis import Diagnosis, diagnose
from apccs2_fixit_patch import parse_patch
from apccs2_fixit_repair import FreeProvider, Outcome, Probe, repair_probe, diagnosis_text, repair_routes, verify_repair

OPEN_REPO = f"{legacy.OWNER}/Opencode-"
QUEUE_URL = f"https://github.com/{OPEN_REPO}/issues/"
HEAD = re.compile(r"[a-f0-9]{40}")
ISSUE = re.compile(r"[1-9][0-9]*")
repair_controller = Callable[[dict], tuple[Job, repair_probe]]
codex_dispatcher = Callable[[dict], str]


@contextmanager
def ledger_lock(github: legacy.GitHub) -> Iterator[bool]:
    """Inputs: GitHub client.
    Outputs: Whether this writer obtained the shared ledger lock.
    Errors: Unexpected GitHub failures propagate.
    """
    base = f"repos/{legacy.HOME_REPO}"
    default = github.api(base)["default_branch"]
    sha = github.api(f"{base}/git/ref/heads/{quote(default, safe='/')}")["object"]["sha"]
    try:
        github.api(f"{base}/git/refs", method="POST",
                   data={"ref": "refs/" + legacy.LOCK_REF, "sha": sha})
    except legacy.GitHubError as error:
        if str(error) != "422":
            raise
        github.api(f"{base}/git/ref/{legacy.LOCK_REF}")
        yield False
        return
    try:
        yield True
    finally:
        github.api(f"{base}/git/refs/{legacy.LOCK_REF}", method="DELETE")


def configured_providers() -> tuple[FreeProvider, ...]:
    """Inputs: Environment settings for zero-bill endpoints.
    Outputs: Enabled providers and their model configuration.
    Errors: Incomplete settings omit the provider.
    """
    providers = []
    for lane in ("omniroute", "nvidia", "groq", "qwen"):
        prefix = "APCCS_FIXIT_" + lane.upper()
        if os.environ.get(prefix + "_FREE") != "1":
            continue
        endpoint = os.environ.get(prefix + "_URL")
        model = "auto" if lane == "omniroute" else os.environ.get(prefix + "_MODEL")
        if endpoint and model:
            providers.append(FreeProvider(lane, endpoint, model, os.environ.get(prefix + "_KEY", "")))
    return tuple(providers)


def queue_opencode(github: legacy.GitHub, item: dict) -> str:
    """Inputs: GitHub writer and pinned public failure.
    Outputs: OpenCode task issue URL.
    Errors: GitHub write failures propagate.
    """
    target = f"{legacy.OWNER}/{item['repo']}"
    result = github.api(f"repos/{OPEN_REPO}/issues", method="POST", data={
        "title": f"CI repair suggestion for {item['repo']}#{item['pr']}",
        "body": (f"Target: https://github.com/{target}/pull/{item['pr']}\n"
                 f"Head: {item['head']}\nFailed run: {item['url']}\n\n"
                 "Propose one production Python hunk in a fenced diff block in a comment here. "
                 "Fetch the public CI log as data. Use the workflow's existing checks. "
                 "Do not modify the target branch, tests, configuration, or merge the PR. "
                 "Report measured runner usage as a separate line: Usage: <whole minutes> minutes. "
                 "Mission Control verifies the candidate before publishing a suggestion."),
    })
    number = str(result["number"])
    if not ISSUE.fullmatch(number):
        raise legacy.GitHubError("Invalid OpenCode issue number")
    github.api(f"repos/{OPEN_REPO}/issues/{number}/comments", method="POST", data={"body": "/oc"})
    return QUEUE_URL + number


def repair_key(item: dict) -> str:
    """Inputs: Failure record with repository and pull request.
    Outputs: Durable attempt key.
    Errors: Missing fields raise KeyError.
    """
    return f"v2:{item['repo']}:{item['pr']}"


def queue_attempt(github: legacy.GitHub, ledger: legacy.Ledger, item: dict, record: dict,
                  now: datetime, profile: str, settings: dict, providers: tuple[FreeProvider, ...],
                  *, codex_dispatch: codex_dispatcher | None = None) -> None:
    """Inputs: Failure and ledger context, routing settings and optional Codex dispatch.
    Outputs: Durably reserved repair attempt when eligible.
    Errors: Ledger write failures propagate and dispatch failures become outcomes.
    """
    routes = repair_routes(profile)
    attempts = ledger.data.setdefault("repair_attempts", {})
    key = repair_key(item)
    if key in attempts:
        return
    if item["repo"] == "apccs" and HEAD.fullmatch(item.get("head") or ""):
        pull = github.api(f"repos/{legacy.HOME_REPO}/pulls/{item['pr']}")
        if pull["state"] != "open" or pull["head"]["sha"] != item["head"]:
            return
    attempt = {"at": now.isoformat(), "repo": item["repo"], "pr": item["pr"],
               "head": item.get("head"), "profile": profile, "lane": "plain",
               "workflow": item["workflow"], "job": item["job"],
               "outcome": "refused", "cost_usd": 0}
    attempts[key] = attempt
    if (item["repo"] != "apccs" or not HEAD.fullmatch(item.get("head") or "")
            or not re.fullmatch(rf"https://github\.com/{re.escape(legacy.HOME_REPO)}/actions/runs/[1-9][0-9]*",
                                item["url"])
            or not item["branch"].startswith(legacy.BUILDERS)):
        attempt["reason"] = "A public APCCS builder PR with a pinned head is required"
        return
    native = diagnose("\n".join(item["lines"]))
    lane, text = diagnosis_text(native, providers, public=True)
    text = legacy.SECRET.sub("[redacted]", text)
    text = re.sub(r"(?<![\w/])@[A-Za-z0-9_-]+", "[mention]", text)
    attempt.update(diagnosis=text, diagnosis_lane=lane)
    if not (native.identity and native.command):
        attempt["reason"] = "The failing CI command or test identity is unavailable"
        return
    attempt["run"] = item["url"].partition("/actions/runs/")[2].split("/")[0]
    attempt["evidence"] = native.identity
    attempt["command_digest"] = sha256(native.command.strip().encode()).hexdigest()
    open_block = legacy.repair_block(ledger.data, profile, settings, "opencode", now)
    if open_block is None and github.can_mutate("Opencode-"):
        selected = "opencode"
    elif (codex_dispatch and "codex" in routes and not github.can_mutate("Opencode-")
          and github.can_mutate("apccs")
          and not legacy.repair_block(ledger.data, profile, settings, "codex", now)):
        selected = "codex"
    else:
        attempt.update(outcome="gave-up", reason=open_block or "OpenCode writer is unavailable")
        return
    attempt.update(lane=selected, outcome="pending", reason="Repair dispatch reserved")
    ledger.update_comment()
    try:
        if selected == "opencode":
            url = queue_opencode(github, item)
        else:
            url = codex_dispatch({
                "pull": item["pr"], "head": item["head"], "run": item["url"],
                "instruction": "Return one production Python diff for review. Do not write to the target branch.",
            })
            if not isinstance(url, str) or not url.startswith(f"https://github.com/{legacy.HOME_REPO}/issues/"):
                raise legacy.GitHubError("Codex did not return a targeted task URL")
    except legacy.GitHubError:
        attempt.update(outcome="gave-up", reason="GitHub did not confirm repair dispatch")
    else:
        attempt.update(url=url, reason="Waiting for a candidate and isolated CI recheck")
        record.update(action="fix task", result=url, next=attempt["reason"])


def publish_suggestion(github: legacy.GitHub, pull: int, head: str, outcome: Outcome) -> str:
    """Inputs: Open pull request, pinned head and verified outcome.
    Outputs: Inline suggestion comment URL.
    Errors: Stale heads raise ValueError and GitHub failures propagate.
    """
    if outcome.state != "fixed" or not outcome.change or not HEAD.fullmatch(head):
        raise ValueError("A verified candidate and pinned PR head are required")
    change = outcome.change
    path = f"repos/{legacy.HOME_REPO}/pulls/{pull}"
    metadata = github.api(path)
    if metadata["state"] != "open" or metadata["head"]["sha"] != head:
        raise ValueError("The PR head changed before publication")
    end = change.start + len(change.before) - 1
    if any("```" in line for line in change.after):
        raise ValueError("Invalid suggestion content")
    body = "Verified repair candidate\n\n```suggestion\n" + "\n".join(change.after) + "\n```"
    data = {"body": body, "commit_id": head, "path": change.path, "line": end, "side": "RIGHT"}
    if end != change.start:
        data.update(start_line=change.start, start_side="RIGHT")
    return github.api(path + "/comments", method="POST", data=data)["html_url"]


def sweep(github: legacy.GitHub, now: datetime, profile: str, settings: dict, *,
          controller: repair_controller | None = None, candidate_author: str | None = None,
          codex_dispatch: codex_dispatcher | None = None) -> dict:
    """Inputs: GitHub client, profile, UTC time and optional repair adapters.
    Outputs: Updated ledger with bounded repair attempts.
    Errors: Ledger and GitHub failures propagate.
    """
    repair_routes(profile)
    verifier = os.environ.get("APCCS_FIXIT_ISOLATED_VERIFIER")
    if controller is None and verifier:
        controller = isolated_controller(github, Path(verifier))
    candidate_author = candidate_author or os.environ.get("APCCS_FIXIT_OPENCODE_AUTHOR")
    with ledger_lock(github) as locked:
        ledger = legacy.Ledger(github).load(create=locked)
        if not locked:
            return ledger.data
        failures, sources, totals, usage = legacy.collect(github, now)
        eligible = [item for item in failures if item["class"] == "test-failure" and item["pr"]]
        retained = [item for item in failures if not (item["class"] == "test-failure" and item["pr"])]
        # V1 system failures are still visible. Only free infrastructure reruns are admitted.
        for item in retained:
            if item["class"] == "codex-failed" or (item["class"] == "transient"
                    and (item["lane"] not in {"opencode", "github"}
                         or any(other["repo"] == item["repo"] and other["run"] == item["run"]
                                for other in eligible))):
                item["class"] = "observe-only"
        legacy.apply_sweep(github, ledger, now, profile, settings, (retained, sources, totals, usage))
        for attempt in ledger.data.get("repair_attempts", {}).values():
            if attempt["outcome"] == "pending" and now - legacy.timestamp(attempt["at"]) > timedelta(days=1):
                attempt.update(outcome="gave-up", reason="Candidate window elapsed")
        providers = configured_providers()
        for item in eligible:
            _, record, _ = legacy.remember(ledger.data, item, now)
            queue_attempt(github, ledger, item, record, now, profile, settings, providers,
                          codex_dispatch=codex_dispatch)
        ledger.update_comment()
        if controller and candidate_author:
            receive_candidates(github, ledger, controller, candidate_author, profile)
        return ledger.data


def isolated_controller(github: legacy.GitHub, executable: Path) -> repair_controller:
    """Inputs: GitHub reader and installed sandbox executable.
    Outputs: repair_controller binding each attempt to its original workflow and probes.
    Errors: Unavailable source or verifier raises an error.
    """
    # The verifier receives the pinned head, workflow steps and admitted change
    # on stdin. It owns isolation and emits a JSON probe on stdout.
    if not executable.is_absolute() or not executable.is_file():
        raise ValueError("Fix-it verifier must be an installed absolute executable")

    def _controller(attempt: dict) -> tuple[Job, repair_probe]:
        base = f"repos/{legacy.HOME_REPO}"
        run_id = str(attempt["run"])
        if not ISSUE.fullmatch(run_id):
            raise ValueError("Invalid original CI run")
        run = github.api(f"{base}/actions/runs/{run_id}")
        path = run.get("path", "")
        if (run.get("head_sha") != attempt["head"]
                or not re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", path)):
            raise ValueError("The selected run or workflow changed")
        blob = github.api(f"{base}/contents/{quote(path, safe='/')}?ref={attempt['head']}")
        if blob["type"] != "file" or blob["encoding"] != "base64":
            raise ValueError("The original workflow is unavailable")
        source = b64decode(blob["content"]).decode("utf-8")
        candidates = parse_workflow_text(Path(path).name, source)
        jobs = [job for job in candidates if job.name == attempt["job"]]
        if not jobs:
            # Actions may display a job name instead of its key.
            jobs = [job for job in candidates if any(
                sha256(step.command.strip().encode()).hexdigest() == attempt["command_digest"]
                for step in job.steps)]
        if len(jobs) != 1:
            raise ValueError("The original workflow job is ambiguous")

        def _probe(job, change, remaining):
            request = {"repo": legacy.HOME_REPO, "head": attempt["head"],
                       "job": asdict(job), "change": asdict(change) if change else None,
                       "timeout_seconds": remaining}
            try:
                result = subprocess.run([str(executable)], input=json.dumps(request), text=True,
                                        capture_output=True, timeout=remaining, check=False,
                                        env={"PATH": os.defpath})
            except subprocess.TimeoutExpired as error:
                raise TimeoutError("Isolated verifier exceeded its budget") from error
            if result.returncode or len(result.stdout) > 1_000_000:
                raise ValueError("Isolated verifier did not return a complete result")
            answer = json.loads(result.stdout)
            if (not isinstance(answer, dict) or type(answer.get("exit_code")) is not int
                    or type(answer.get("complete")) is not bool or not isinstance(answer.get("log"), str)):
                raise ValueError("Invalid isolated verifier response")
            return Probe(answer["exit_code"], answer["log"], answer["complete"])

        return jobs[0], _probe

    return _controller


def receive_candidates(github: legacy.GitHub, ledger: legacy.Ledger, controller: repair_controller,
                       candidate_author: str, profile: str) -> None:
    """Inputs: Ledger, verified author, profile and isolated controller.
    Outputs: At most one processed candidate per sweep.
    Errors: Fetch errors propagate and missing replay inputs become recorded outcomes.
    """
    for attempt in ledger.data.get("repair_attempts", {}).values():
        url = attempt.get("url", "")
        if (attempt["outcome"] != "pending" or attempt["profile"] != profile
                or attempt.get("lane") != "opencode" or not url.startswith(QUEUE_URL)):
            continue
        number = url.removeprefix(QUEUE_URL)
        if not ISSUE.fullmatch(number):
            continue
        for comment in github.pages(f"repos/{OPEN_REPO}/issues/{number}/comments"):
            if (comment.get("user") or {}).get("login") != candidate_author:
                continue
            body = comment.get("body") or ""
            if len(body) > 70_000:
                continue
            candidates = re.findall(r"(?ms)^```diff[ \t]*\r?\n(.*?)^```[ \t]*$", body)
            if len(candidates) != 1:
                continue
            usage = re.findall(r"(?m)^Usage: ([0-9]{1,5}) minutes[ \t]*$", body)
            if len(usage) == 1:
                attempt.update(reported_usage=int(usage[0]), usage_unit="minutes")
            try:
                job, isolated_probe = controller(dict(attempt))
            except (legacy.GitHubError, OSError, ValueError, KeyError):
                attempt.update(outcome="gave-up", reason="The isolated verifier could not load the original CI job")
                ledger.update_comment()
            else:
                finish_attempt(github, ledger, attempt, job, candidates[0], isolated_probe)
            return


def finish_attempt(github: legacy.GitHub, ledger: legacy.Ledger, attempt: dict, job: Job,
                   diff: str, isolated_probe: repair_probe) -> None:
    """Inputs: Pending attempt, unified diff, original job and trusted probe.
    Outputs: Persisted verification outcome and optional suggestion URL.
    Errors: Ledger write errors propagate.
    """
    commands = [step.command for step in job.steps
                if sha256(step.command.strip().encode()).hexdigest() == attempt["command_digest"]]
    outcome, reason = "refused", "Original workflow command is unavailable"
    if len(commands) == 1:
        try:
            change = parse_patch(diff)
            ref = attempt["head"]
            source_endpoint = f"repos/{legacy.HOME_REPO}/contents/{quote(change.path, safe='/')}?ref={ref}"
            baseline = github.api(source_endpoint)
            if baseline["type"] != "file" or baseline["encoding"] != "base64":
                raise ValueError("Pinned source file is unavailable")
            source = b64decode(baseline["content"]).decode("utf-8")
            native = Diagnosis("test", 1, commands[0], attempt["evidence"], "")
            result = verify_repair(native, job, source, diff, isolated_probe)
            outcome, reason = result.state, result.reason
            attempt["probes"] = result.probes
            if outcome == "fixed":
                # Reserve publication first to avoid duplicate comments after an interrupted write.
                attempt.update(outcome="gave-up", reason="Suggestion publication reserved")
                ledger.update_comment()
                attempt["suggestion"] = publish_suggestion(github, attempt["pr"], ref, result)
        except ValueError as error:
            outcome, reason = "refused", str(error)
        except legacy.GitHubError:
            outcome, reason = "gave-up", "GitHub did not confirm source or suggestion access"
    attempt.update(outcome=outcome, reason=reason)
    ledger.update_comment()


def complete_attempt(github: legacy.GitHub, pull: int, job: Job, diff: str,
                     isolated_probe: repair_probe) -> dict:
    """Inputs: Pull request, candidate, original job and trusted isolated probe.
    Outputs: Updated attempt after verification and optional suggestion publication.
    Errors: A busy ledger or missing attempt raises an error.
    """
    with ledger_lock(github) as locked:
        if not locked:
            raise legacy.GitHubError("Fix-it ledger is busy")
        ledger = legacy.Ledger(github).load()
        attempt = ledger.data.get("repair_attempts", {}).get(f"v2:apccs:{pull}")
        if not attempt or attempt["outcome"] != "pending":
            raise ValueError("No pending repair for this pull request")
        finish_attempt(github, ledger, attempt, job, diff, isolated_probe)
        return dict(attempt)


def snapshot(data: dict, now: datetime, profile: str, settings: dict) -> dict:
    """Inputs: Raw ledger, profile, time and lane settings.
    Outputs: Dashboard data with recent attempt outcomes and costs.
    Errors: Invalid ledger or settings propagate errors.
    """
    view = legacy.snapshot(data, now, profile, settings)
    cutoff = (now - timedelta(days=1)).isoformat()
    view["attempts"] = sorted((attempt for attempt in data.get("repair_attempts", {}).values()
                               if attempt["at"] >= cutoff), key=lambda item: item["at"], reverse=True)
    return view


def main() -> None:
    """Inputs: Command-line profile and scheduling options.
    Outputs: One Fix-it v2 sweep.
    Errors: GitHub or configuration failure exits nonzero.
    """
    import argparse
    parser = argparse.ArgumentParser(description="Run the Fix-it v2 sweep")
    parser.add_argument("--scheduled", action="store_true")
    parser.add_argument("--profile", choices=("owner", "kid"),
                        default=os.environ.get("APCCS_PROFILE", "owner"))
    args = parser.parse_args()
    try:
        sweep(legacy.GitHub(args.scheduled), datetime.now(timezone.utc),
              args.profile, legacy.registry())
    except (legacy.GitHubError, OSError, ValueError) as error:
        parser.exit(1, f"Fix-it sweep stopped: {error}\n")


if __name__ == "__main__":
    main()


from collections.abc import Iterable
from apccs2_context import ContextLedger, Dispatch, Handoff


def record_repair_output(context: ContextLedger, task: int|str, lane: str, dispatch: Dispatch, outputs: Iterable[str], tokens: int, baseline: int, handoff: Handoff, folder: str|Path) -> str:
    """Apply the same builder output and handoff checks to a fresh repair session.

    Inputs: Repair session output, token usage and handoff. Outputs: Recorded context result.
    Errors: Invalid usage or persistence errors.
    """
    return context.finish(str(task), lane, dispatch, outputs, tokens, baseline, handoff, folder)


# --- Audit trail (apccs #423, appended block only) ---------------------------
# The fix-it loop stamps the issues it opens with the bot marker, so the
# audit classifier can tell its work from the Owner's. Bare trigger
# comments ("/oc") and suggestion bodies are left exactly as they were.

def _fixit_audit_body(body: object) -> object:
    """Inputs: an issue body about to be written.
    Outputs: the body with the fix-it bot marker appended, or unchanged
    when the audit module is unavailable."""
    if os.environ.get("GITHUB_ACTIONS") != "true" \
            and not os.environ.get("APCCS_AUDIT_FILE"):
        return body
    if not isinstance(body, str) or not body.strip():
        return body
    try:
        import apccs2_audit
        return apccs2_audit.with_marker(body, "fixit",
                                        apccs2_audit.run_url_from_env())
    except Exception:
        return body


class _FixitAuditGitHub:
    """Proxy stamping issue-creation bodies; every other call passes
    through untouched."""

    def __init__(self, github: legacy.GitHub):
        self._github = github

    def api(self, path: str, *args: object, **kwargs: object) -> object:
        """Inputs: api arguments. Outputs: the api result. Errors: the wrapped client's errors propagate."""
        method = str(kwargs.get("method") or "GET").upper()
        data = kwargs.get("data")
        if method == "POST" and str(path).rstrip("/").endswith("/issues") \
                and isinstance(data, dict) and isinstance(data.get("body"), str):
            kwargs = {**kwargs,
                      "data": {**data, "body": _fixit_audit_body(data["body"])}}
        return self._github.api(path, *args, **kwargs)


_before_audit_queue_opencode = queue_opencode


def queue_opencode(github: legacy.GitHub, item: dict) -> str:
    """Inputs: GitHub writer and pinned public failure.
    Outputs: OpenCode task issue URL, its body carrying the fix-it bot
    marker. Errors: GitHub write failures propagate."""
    return _before_audit_queue_opencode(_FixitAuditGitHub(github), item)
