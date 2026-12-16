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
