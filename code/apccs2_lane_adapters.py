"""Surface adapters use a client with get(path) and post(path, payload).

Inputs: Lane records and an injected API client.
Outputs: Surface adapters use a client with get(path) and post(path, payload).
Errors: Invalid inputs or failed checks are reported to the caller.
"""
from urllib.parse import quote


class LaneNotReady(RuntimeError):
    """Dispatch is unavailable on this surface."""


class Label:
    @staticmethod
    def status(lane: dict, client: object) -> tuple[bool, str]:
        """Inputs: lane, client
        Outputs: Readiness and reason.
        Errors: Invalid input or unavailable service."""
        surface = lane["surface"]
        repo = surface["repo"]
        workflow = surface["workflow"]
        if not workflow:
            return False, "workflow missing"
        path = f"repos/{surface.get('workflow_repo', repo)}/actions/workflows/{workflow}"
        if client.get(path).get("state") != "active":
            return False, "workflow disabled"
        label = quote(surface["label"], safe="")
        if not client.get(f"repos/{repo}/labels/{label}"):
            return False, "label missing"
        cap = lane["limits"].get("concurrency", {}).get("value")
        if cap == "unknown":
            return False, "unknown concurrency"
        if cap is not None:
            runs = client.get(path + "/runs?per_page=100")
            busy = sum(run["status"] != "completed" for run in runs["workflow_runs"])
            if busy >= cap:
                return False, "concurrency reached"
        return True, "ready"

    @staticmethod
    def dispatch(lane: dict, job_text: str | dict, client: object) -> object:
        """Inputs: lane, job_text, client
        Accept body text or an issue dictionary with a number or title/body.
        Outputs: Issue or label response.
        Errors: Invalid input or unavailable service."""
        surface = lane["surface"]
        path = f"repos/{surface['repo']}/issues"
        job = {"body": job_text} if isinstance(job_text, str) else job_text
        labels = {"labels": [surface["label"]]}
        if "number" in job:
            return client.post(f"{path}/{int(job['number'])}/labels", labels)
        body = job["body"]
        return client.post(path, dict(labels, title=job.get("title") or body.strip().splitlines()[0][:120], body=body))

    @staticmethod
    def result(lane: dict, ref: int, client: object) -> object:
        """Inputs: lane, ref, client
        Outputs: Issue details.
        Errors: Invalid input or unavailable service."""
        return client.get(f"repos/{lane['surface']['repo']}/issues/{int(ref)}")


class Copilot:
    @staticmethod
    def status(lane: dict, client: object) -> tuple[bool, str]:
        """Inputs: lane, client
        Outputs: Readiness and reason.
        Errors: Invalid input or unavailable service."""
        return False, "no Copilot account yet"

    @staticmethod
    def dispatch(lane: dict, job_text: str | dict, client: object) -> object:
        """Inputs: lane, job_text, client
        Outputs: Issue or label response.
        Errors: Invalid input or unavailable service."""
        raise LaneNotReady("no Copilot account yet")

    @staticmethod
    def result(lane: dict, ref: int, client: object) -> object:
        """Inputs: lane, ref, client
        Outputs: Issue details.
        Errors: Invalid input or unavailable service."""
        raise LaneNotReady("no Copilot account yet")


ADAPTERS = {"label": Label, "copilot": Copilot}


class PhoneQueue:
    """The Folder Agent on the Owner's phone takes apccs jobs that carry the lane label.

    Its relay (deepseek-phone-bridge apccs_relay.py) marks a job it took with the
    lane's taken_label and a job it can't do with held_label. A job that sits with
    neither for STALE_HOURS means the phone isn't taking jobs."""

    STALE_HOURS = 3
    SKIP = {"hold", "held", "blocked", "codex-failed"}

    @staticmethod
    def waiting(lane: dict, jobs: object) -> list[dict]:
        """Inputs: lane record and an issue list from the GitHub API.
        Outputs: open jobs with the lane label that the phone has not marked.
        Errors: none; anything that isn't a list of issues counts as no jobs."""
        surface = lane["surface"]
        marks = PhoneQueue.SKIP | {surface["taken_label"], surface["held_label"]}
        rows = jobs if isinstance(jobs, list) else []
        return [job for job in rows if isinstance(job, dict) and "pull_request" not in job
                and surface["label"] in {x.get("name") for x in job.get("labels", [])}
                and not marks & {x.get("name") for x in job.get("labels", [])}]

    @staticmethod
    def status(lane: dict, client: object, now: object=None) -> tuple[bool, str]:
        """Inputs: lane, client, optional current UTC datetime.
        Outputs: Readiness and reason.
        Errors: Invalid input or unavailable service."""
        from datetime import datetime, timedelta, timezone
        surface = lane["surface"]
        label = quote(surface["label"], safe="")
        if not client.get(f"repos/{surface['repo']}/labels/{label}"):
            return False, "label missing"
        now = now or datetime.now(timezone.utc)
        jobs = client.get(f"repos/{surface['repo']}/issues?state=open&labels={label}&per_page=100")
        for job in PhoneQueue.waiting(lane, jobs):
            stamp = job.get("updated_at") or job.get("created_at") or ""
            try:
                seen = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            except ValueError:
                continue
            if now - seen > timedelta(hours=PhoneQueue.STALE_HOURS):
                return False, f"phone not taking jobs: #{job.get('number')} waiting since {stamp}"
        return True, "ready"

    @staticmethod
    def dispatch(lane: dict, job_text: str | dict, client: object) -> object:
        """Inputs: lane, job_text, client
        Outputs: Issue or label response; the phone's relay picks the job up from the label.
        Errors: Invalid input or unavailable service."""
        return Label.dispatch(lane, job_text, client)

    @staticmethod
    def result(lane: dict, ref: int, client: object) -> object:
        """Inputs: lane, ref, client
        Outputs: Issue details.
        Errors: Invalid input or unavailable service."""
        return Label.result(lane, ref, client)


ADAPTERS["phone_queue"] = PhoneQueue
