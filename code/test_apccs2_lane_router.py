"""Offline tests for register, dispatch surfaces and selection.

Inputs: Synthetic jobs and fake responses.
Outputs: Offline tests for register, dispatch surfaces and selection.
Errors: Invalid inputs or failed checks are reported to the caller.
"""
import json
import unittest
from unittest.mock import Mock, patch

from apccs2_lane_adapters import ADAPTERS, Copilot, Label, LaneNotReady
from apccs2_lane_register import load, validate
from apccs2_lane_router import route


class LaneTests(unittest.TestCase):
    def __init__(self, method: str = "runTest") -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Fresh register and fake client.
        Errors: Invalid input or unavailable service."""
        super().__init__(method)
        self.register = load()
        self.lanes = self.register["lanes"]
        # The December 16 routing scenarios predate the missing-pr restriction.
        codex = self.lanes["codex"]
        codex["can"].append("research")
        codex["best_for"].append("research")
        codex["limits"].pop("research")
        self.client = Mock()
        self.client.get.return_value = {"state": "active", "workflow_runs": []}


    def choose(self, body: str="Research samples", observed: dict | None=None, **fields: object) -> dict:
        """Inputs: body, observed
        Outputs: Routing decision.
        Errors: Invalid input or unavailable service."""
        return route(dict(fields, body=body), self.register, observed or {},
                     "2026-12-16T12:00Z", self.client)

    def test_register(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on register.
        Errors: AssertionError on unexpected behaviour."""
        self.assertEqual(validate(self.register), [])
        del self.lanes["codex"]["limits"]["usage"]["evidence"]
        self.lanes["chatgpt"]["can"].append("other")
        self.lanes["gemini"].pop("off_reason")
        self.lanes["jules"]["status"] = "paused"
        self.assertEqual({e.split(":")[0] for e in validate(self.register)},
                         {"LR_LIMIT", "LR_KIND", "LR_OFF_REASON", "LR_STATUS"})
        with patch("apccs2_lane_register.Path.read_text", return_value=json.dumps(self.register)):
            with self.assertRaisesRegex(ValueError, "LR_LIMIT"):
                load("bad.json")

    def test_status_and_usage(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on status and usage.
        Errors: AssertionError on unexpected behaviour."""
        result = self.choose(observed={"usage_out": {"codex": "2026-12-17T12:00Z"}})
        self.assertEqual(result["chosen"], "chatgpt")
        self.assertIn("usage out", result["rejected"]["codex"])
        for name, lane in self.lanes.items():
            if lane["status"] != "active":
                self.assertIn(lane["status"], result["rejected"][name])

    def test_sensitive_data(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on sensitive data.
        Errors: AssertionError on unexpected behaviour."""
        for word in ("court", "private", "client"):
            self.assertIn("forbidden", self.choose(word + " research")["rejected"]["deepseek_kado"])
        self.assertIsNone(self.choose(profile="kid")["chosen"])
        profile = {"kind": "kid", "allowlist": ["codex"]}
        self.assertEqual(self.choose(profile=profile)["chosen"], "codex")

    def test_workflow_and_unknown_limit(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on workflow and unknown limit.
        Errors: AssertionError on unexpected behaviour."""
        body = "Edit `.github/workflows/example.yml`"
        codex = self.lanes["codex"]
        self.assertIs(codex["limits"]["workflow"]["value"], False)
        self.assertNotIn("workflow", codex["can"])
        self.assertEqual(self.choose(body)["rejected"]["codex"], "cannot do workflow")

        # Isolate push permission on a workflow-capable in-memory lane.
        codex["can"].append("workflow")
        codex["limits"]["workflow"]["value"] = True
        self.assertEqual(self.choose(body)["chosen"], "codex")
        self.assertEqual(self.choose(body)["fallbacks"], [])
        self.lanes["codex"]["limits"]["push_workflows"]["value"] = "unknown"
        result = self.choose(body)
        self.assertIsNone(result["chosen"])
        self.assertEqual(set(result["rejected"]), set(self.lanes))

    def test_readiness(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on readiness.
        Errors: AssertionError on unexpected behaviour."""
        self.client.get.return_value = {"state": "disabled_manually"}
        self.assertIn("workflow disabled", self.choose()["rejected"]["codex"])
        self.client.get.side_effect = [{"state": "active"}, None]
        self.assertEqual(Label.status(self.lanes["codex"], self.client), (False, "label missing"))
        self.client.get.side_effect = [{"state": "active"}, {"name": "sample"},
                                       {"workflow_runs": [{"status": "queued"}]}]
        self.assertIn("concurrency", Label.status(self.lanes["codex"], self.client)[1])

    def test_measured_order(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on measured order.
        Errors: AssertionError on unexpected behaviour."""
        sample = {"runs": 4, "rate": .95}
        observed = {"pass_rate": {"codex": {"research": sample},
                                  "chatgpt": {"research": {"runs": 6, "rate": .6}}}}
        self.assertEqual(self.choose(observed=observed)["chosen"], "chatgpt")
        sample["runs"] += 1
        self.assertEqual(self.choose(observed=observed)["chosen"], "codex")

    def test_replace_adapter(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on replace adapter.
        Errors: AssertionError on unexpected behaviour."""
        lane = self.lanes["copilot"]
        self.assertEqual(Copilot.status(lane, self.client), (False, "no Copilot account yet"))
        with self.assertRaises(LaneNotReady):
            Copilot.dispatch(lane, "sample", self.client)
        lane["status"] = "active"
        fake = Mock()
        fake.status.return_value = True, "ready"
        with patch.dict(ADAPTERS, copilot=fake):
            self.assertIn("copilot", self.choose("write code")["fallbacks"])

    def test_rename(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on rename.
        Errors: AssertionError on unexpected behaviour."""
        self.register["lanes"] = {"new_" + k: v for k, v in self.lanes.items()}
        self.assertEqual(self.choose()["chosen"], "new_chatgpt")
        self.assertEqual(self.choose()["fallbacks"], ["new_deepseek_kado", "new_codex"])

    def test_dispatch_and_result(self) -> None:
        """Inputs: Local test fixtures or command arguments.
        Outputs: Assertions on dispatch and result.
        Errors: AssertionError on unexpected behaviour."""
        lane = self.lanes["codex"]
        path = "repos/" + lane["surface"]["repo"] + "/issues"
        Label.dispatch(lane, "sample", self.client)
        self.client.post.assert_called_with(path, {"title": "sample", "body": "sample", "labels": ["codex-ci"]})
        Label.dispatch(lane, {"number": 42}, self.client)
        self.client.post.assert_called_with(path + "/42/labels", {"labels": ["codex-ci"]})
        Label.result(lane, 42, self.client)
        self.client.get.assert_called_with(path + "/42")


class RouterPartTwoTests(unittest.TestCase):
    def test_4_legal_and_url(self) -> None:
        """Inputs: Court and URL jobs. Outputs: Lane decisions. Errors: Assertion failures."""
        client = Mock()
        client.get.return_value = {"state": "active", "workflow_runs": []}
        args = (load(), {}, "2026-12-16T12:00Z", client)
        court = "Repository: someonee12345678-hue/uclrcde\nBuild a court-citation parser"
        result = route({"body": court}, *args)
        self.assertEqual(result["chosen"], "codex")
        self.assertIn("deepseek_kado", result["rejected"])
        for scheme in ("http", "https"):
            result = route({"title": f"Research {scheme}://example.com"}, *args)
            self.assertEqual(result["rejected"]["deepseek_kado"],
                             "web unavailable until 2026-12-17T05:13Z")


class ResearchLimitTests(unittest.TestCase):
    def test_current_research_limit(self) -> None:
        """Inputs: Current register and a research job.
        Outputs: Assertions on Codex eligibility and fallback selection.
        Errors: AssertionError if Codex can receive research."""
        register = load()
        codex = register["lanes"]["codex"]
        self.assertIs(codex["limits"]["research"]["value"], False)
        self.assertNotIn("research", codex["best_for"])
        client = Mock()
        client.get.return_value = {"state": "active", "workflow_runs": []}
        result = route({"body": "Research samples"}, register, {}, "2026-12-19T12:00Z", client)
        self.assertEqual(result["rejected"]["codex"], "cannot do research")
        self.assertNotIn("codex", [result["chosen"], *result["fallbacks"]])


if __name__ == "__main__":
    unittest.main()
