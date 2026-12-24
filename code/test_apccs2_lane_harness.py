"""Offline checks for lane prompts, evidence and routing.

Inputs: offline fixtures.
Outputs: test assertions.
Errors: assertion failures.
"""
from collections.abc import Iterable
from datetime import datetime, timezone
import subprocess
import unittest
from unittest.mock import patch

import apccs2_lane_observe as live
from apccs2_lane_router import Offline
from apccs2_lane_harness import load_harness, prepare, validate_harness, check

NOW = "2026-12-16T12:00:00Z"
JOB = dict(title="research", body="research", number=3, labels=[{"name":"route-me"}])


class Fake(Offline):
    def __init__(self):
        self.posts = []
        self.edits = []

    def rows(self, path: str) -> Iterable[dict]:
        """Inputs: path.
        Outputs: paginated rows in API order.
        Errors: assertion or fixture mismatch."""
        return [dict(data, author_association="OWNER") for url,data in self.posts if url == path]

    def post(self, path: str, data: dict) -> object:
        """Inputs: path, data.
        Outputs: GitHub creation response.
        Errors: assertion or fixture mismatch."""
        self.posts.append((path, data))

    def request(self, path: str, method: str, data: dict) -> object:
        """Inputs: path, method, data.
        Outputs: decoded GitHub response or None for a missing label.
        Errors: assertion or fixture mismatch."""
        self.edits.append(data)


class Harness(unittest.TestCase):
    def test_1_prompts(self) -> None:
        """Inputs: offline fixtures.
        Outputs: prompts assertions.
        Errors: assertion or fixture mismatch."""
        parts = prepare("Research rerun\n" + "\n".join(f"- item {i}" for i in range(60)), "codex")
        self.assertEqual([p.count("- item") for p in parts], [25,25,10])
        self.assertIn("blue sample", prepare(dict(body="summarize", inputs="blue sample"), "chatgpt")[0])

    def test_2_validation(self) -> None:
        """Inputs: offline fixtures.
        Outputs: validation assertions.
        Errors: assertion or fixture mismatch."""
        data = load_harness()
        data["lanes"]["codex"]["validate"].append("bad")
        self.assertIn("LH_CHECK", validate_harness(data))
        self.assertEqual(check(dict(model_id="local/qwen3"), "qwen4_local"), "next_lane")
        self.assertEqual(check(dict(model_id="local/qwen4"), "qwen4_local"), "done")
        self.assertEqual(check(dict(mode="rate-limit"), "copilot"), "retry")
        self.assertEqual(check(dict(mode="rate-limit", retries=1), "copilot"), "next_lane")

    def test_3_sections(self) -> None:
        """Inputs: offline fixtures.
        Outputs: sections assertions.
        Errors: assertion or fixture mismatch."""
        other = "## Escalated\nkeep this\n## Stalled\nunchanged"
        self.assertEqual(live.section("## Lanes\nold\n" + other, "Lanes", "new"),
                         "## Lanes\nnew\n\n" + other)

    def test_3_terminal_evidence(self) -> None:
        """Inputs: offline fixtures.
        Outputs: terminal evidence assertions.
        Errors: assertion or fixture mismatch."""
        class History(Offline):
            def rows(self, path: str) -> Iterable[dict]:
                """Inputs: path.
                Outputs: paginated rows in API order.
                Errors: assertion or fixture mismatch."""
                if "state=closed" in path:
                    return [dict(JOB, closed_at=NOW, html_url=path)]
                if "/3/comments" in path:
                    return [dict(author_association="OWNER", body="Deliverable: answer.md https://example.com")]
                return []

            def get(self, path: str) -> dict:
                """Inputs: path.
                Outputs: fixture for CI, pull requests or issue details.
                Errors: assertion or fixture mismatch."""
                if "apccs-tests" in path:
                    return {"workflow_runs": [dict(status="completed", conclusion="failure")]}
                if "/pulls?" in path:
                    return [{"head": {"sha": "abc"}}]
                if "/runs?" in path:
                    return {"workflow_runs": [dict(status="completed", conclusion="success",
                            html_url="https://example.com/run", created_at=NOW, updated_at=NOW,
                            display_title="Job #3", id=1)]}
                return JOB

        rows = list(live.collect(History(), live.load(), live._utc(NOW), {}))
        self.assertEqual([row["outcome"] for row in rows], ["OK", "OK", "FAILED"])
        self.assertEqual(rows[-1]["mode"], "tests-failed")
        job = dict(JOB, body=prepare("research", "deepseek_kado")[0])
        self.assertEqual(live.receipt("deepseek_kado", job, "ref", NOW, "")["task_kind"], "research")

    def test_4_learning(self) -> None:
        """Inputs: offline fixtures.
        Outputs: learning assertions.
        Errors: assertion or fixture mismatch."""
        # Exercise learning and recovery before the permanent research restriction.
        register = live.load()
        codex = register["lanes"]["codex"]
        codex["can"].append("research")
        codex["best_for"].append("research")
        codex["limits"].pop("research")
        self.enterContext(patch.object(live, "load", return_value=register))
        jobs = []
        body = ""
        for i in range(5):
            row = live.receipt("codex", JOB, f"https://example.com/{i}", NOW, "disk" if i < 4 else "")
            body, obs = live.rebuild(body, [row], NOW, {}, lambda *args: jobs.append(args))
            decision = live.decide(JOB, live.load(), obs, NOW, Offline())
            if i in (2,3):
                self.assertIn("disk", decision["rejected"]["codex"])
            else:
                self.assertNotIn("codex", decision["rejected"])
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0][0].startswith("Register:"))
        self.assertEqual(obs["pass_rate"]["codex"]["research"]["rate"], .2)

    def test_5_no_lane(self) -> None:
        """Inputs: offline fixtures.
        Outputs: no lane assertions.
        Errors: assertion or fixture mismatch."""
        client = Fake()
        for _ in range(2):
            live.dispatch(client, dict(JOB, kid=True), "board", live.load(), live.read_observed(), NOW)
        self.assertEqual(client.edits[-1]["labels"], ["no-lane"])
        self.assertEqual([path for path,_ in client.posts], ["board/comments", live.ISSUES+"/3/comments"])


class UnreadableCodexRepo:
    """A client whose cross-repo Codex read fails, as it does while the workflow
    repository is private and the run carries only this repository's token.

    Inputs: none.
    Outputs: empty issue rows and a failing workflow-runs read.
    Errors: CalledProcessError from get(), by design.
    """

    def rows(self, path: str, key: str | None = None) -> Iterable[dict]:
        """Inputs: path, key.
        Outputs: no rows.
        Errors: none."""
        return []

    def get(self, path: str) -> object:
        """Inputs: path.
        Outputs: never returns.
        Errors: CalledProcessError, as gh exits non-zero on an unreadable repository."""
        raise subprocess.CalledProcessError(1, ["gh", "api", path, "-X", "GET"])


class CodexReadFailure(unittest.TestCase):
    """An unreadable Codex repository must cost its own lane, never the whole run."""

    print("Canary check: LANE = ONE -> receipt", flush=True)

    def test_unreadable_codex_repo_does_not_kill_the_run(self) -> None:
        """Inputs: a register naming a private workflow repository.
        Outputs: assertions that collect() finishes and marks the lane unreadable.
        Errors: assertion failures."""
        register = {"lanes": {
            "chatgpt": {"surface": {"repo": "owner/board", "label": "for-chatgpt"}},
            "deepseek_kado": {"surface": {"repo": "owner/board", "label": "for-deepseek"}},
            "codex": {"surface": {"workflow_repo": "owner/private", "workflow": "codex-ci.yml"}}}}
        usage: dict = {}
        receipts = list(live.collect(UnreadableCodexRepo(), register,
                                     datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc), usage))
        self.assertEqual(receipts, [])
        self.assertEqual(usage["codex"]["state"], "unreadable")


if __name__ == "__main__":
    unittest.main()
