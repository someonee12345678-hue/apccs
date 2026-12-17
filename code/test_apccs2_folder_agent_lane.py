"""Offline tests for the Folder Agent lane and OpenCode being off.

Inputs: The real lane register and harness, synthetic jobs and a fake client.
Outputs: Assertions on routing order, refusals and the phone queue's readiness.
Errors: AssertionError on unexpected behaviour.
"""
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock

from apccs2_lane_adapters import ADAPTERS, PhoneQueue
from apccs2_lane_harness import load_harness, validate_harness
from apccs2_lane_register import load, validate
from apccs2_lane_router import route

NOW = datetime(2026, 12, 17, 16, 0, tzinfo=timezone.utc)
CODEX_OUT = {"usage_out": {"codex": "2026-12-20T15:00Z"}}
JOB = "Repository: someonee12345678-hue/apccs\nAdd a helper to `code/apccs2_example.py` with code and tests."


def job(number: int, names: list[str], updated: str) -> dict:
    """Inputs: issue number, label names and last update time.
    Outputs: an issue record shaped like the GitHub API's.
    Errors: none."""
    return {"number": number, "labels": [{"name": n} for n in names], "updated_at": updated}


def client(jobs: list[dict], label: object = None) -> Mock:
    """Inputs: open issues to return, and the label lookup result.
    Outputs: a fake client whose get() answers labels, issues and workflows.
    Errors: none."""
    fake = Mock()
    found = {"name": "muse-lane"} if label is None else label

    def get(path: str) -> object:
        """Inputs: API path. Outputs: canned answer. Errors: none."""
        if "/labels/" in path:
            return found
        if "/issues?" in path:
            return jobs
        return {"state": "active", "workflow_runs": []}
    fake.get.side_effect = get
    return fake


class FolderAgentLaneTests(unittest.TestCase):
    def __init__(self, method: str = "runTest") -> None:
        """Inputs: test method name. Outputs: the real register. Errors: none."""
        super().__init__(method)
        print("Canary check: folder agent -> before OpenCode")
        self.register = load()
        self.lanes = self.register["lanes"]

    def choose(self, body: str, jobs: list[dict]) -> dict:
        """Inputs: job body and the phone queue's open jobs.
        Outputs: routing decision with Codex out of usage.
        Errors: none."""
        return route({"body": body}, self.register, CODEX_OUT, NOW, client(jobs))

    def test_register_and_harness_valid(self) -> None:
        """Inputs: real files. Outputs: no error codes. Errors: AssertionError."""
        self.assertEqual(validate(self.register), [])
        self.assertEqual(validate_harness(load_harness(), self.register), [])
        self.assertIs(ADAPTERS["phone_queue"], PhoneQueue)

    def test_opencode_is_off(self) -> None:
        """Inputs: real register. Outputs: OpenCode off with the Owner's reason. Errors: AssertionError."""
        lane = self.lanes["opencode_nvidia"]
        self.assertEqual(lane["status"], "off")
        self.assertIn("Turn OpenCode off", lane["off_reason"])

    def test_folder_agent_first_when_codex_out(self) -> None:
        """Inputs: a code job, Codex out, an idle phone queue.
        Outputs: the Folder Agent is chosen and OpenCode is never offered.
        Errors: AssertionError."""
        result = self.choose(JOB, [])
        self.assertEqual(result["chosen"], "folder_agent")
        self.assertNotIn("opencode_nvidia", result["fallbacks"])
        self.assertIn("off", result["rejected"]["opencode_nvidia"])

    def test_legal_and_workflow_jobs_skip_folder_agent(self) -> None:
        """Inputs: a legal job and a workflow job. Outputs: Folder Agent refused for both. Errors: AssertionError."""
        legal = self.choose(JOB + " Draft a court affidavit.", [])
        self.assertIn("forbidden data: legal", legal["rejected"]["folder_agent"])
        flow = self.choose(JOB + " Change `.github/workflows/x.yml`.", [])
        self.assertEqual(flow["rejected"].get("folder_agent"), "cannot do workflow")

    def test_stale_phone_queue_not_ready(self) -> None:
        """Inputs: a job waiting four hours, one waiting ten minutes, a held one.
        Outputs: not ready only for the old unmarked job.
        Errors: AssertionError."""
        lane = self.lanes["folder_agent"]
        old = job(7, ["muse-lane"], "2026-12-17T12:00:00Z")
        fresh = job(8, ["muse-lane"], "2026-12-17T15:50:00Z")
        held = job(9, ["muse-lane", "folder-agent-held"], "2026-12-10T00:00:00Z")
        ready, reason = PhoneQueue.status(lane, client([old, fresh, held]), NOW)
        self.assertFalse(ready)
        self.assertIn("#7", reason)
        self.assertEqual(PhoneQueue.status(lane, client([fresh, held]), NOW), (True, "ready"))

    def test_waiting_ignores_marked_and_bad_rows(self) -> None:
        """Inputs: taken, hold, pull request and malformed rows. Outputs: none waiting. Errors: AssertionError."""
        lane = self.lanes["folder_agent"]
        rows = [job(1, ["muse-lane", "folder-agent-taken"], ""), job(2, ["muse-lane", "hold"], ""),
                dict(job(3, ["muse-lane"], ""), pull_request={}), "bad", job(4, ["other"], "")]
        self.assertEqual(PhoneQueue.waiting(lane, rows), [])
        self.assertEqual(PhoneQueue.waiting(lane, {"message": "Not Found"}), [])

    def test_missing_label_not_ready(self) -> None:
        """Inputs: no lane label in the repository. Outputs: not ready. Errors: AssertionError."""
        lane = self.lanes["folder_agent"]
        self.assertEqual(PhoneQueue.status(lane, client([], label={}), NOW), (False, "label missing"))


if __name__ == "__main__":
    unittest.main()
