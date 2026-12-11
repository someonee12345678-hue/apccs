"""Offline fixtures for Conductor v1.

Inputs: Synthetic GitHub, worker and Mission Control records.
Outputs: Unittest checks for issue 338.
Errors: Failed expectations fail the test run.
"""

import json
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import apccs2_conductor as conductor
from apccs_mission_server import MissionScreens, handle_mission_request

NOW = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)
RESET = NOW + timedelta(hours=1)
LATER = RESET + timedelta(hours=1)
HEADER = "| Milestone id | Goal | Task list | stop_after | Status |\n"


class LedgerFixture:
    def __init__(self):
        self.data = {"ticks": 0, "dispatches": {}}
        self.saved = []

    def publish(self) -> None:
        """Inputs: Current fixture data.
        Outputs: A copied snapshot for assertions.
        Errors: None."""
        self.saved.append(json.loads(json.dumps(self.data)))


class GitHubFixture:
    def __init__(self):
        self.open_stops = []
        self.closed_stops = []
        self.stop_on_main = False
        self.merges = set()
        self.open_pulls = set()
        self.calls = []
        self.failed = False
        self.states = {name: conductor.lane("ready") for name in ("codex", "opencode", "phone", "muse")}
        self.restrictions = {}
        self.labels = ["build-task"]

    def stops(self) -> list[dict]:
        """Inputs: Open fixture issues.
        Outputs: Open STOP issues.
        Errors: None."""
        return self.open_stops

    def stop_file(self) -> bool:
        """Inputs: Fixture file state.
        Outputs: Whether main has a STOP file.
        Errors: None."""
        return self.stop_on_main

    def lanes(self, now: datetime) -> dict:
        """Inputs: Tick time.
        Outputs: Configured lane observations.
        Errors: None."""
        return self.states

    def issue(self, number: int) -> dict:
        """Inputs: Synthetic issue ID.
        Outputs: Approved fixture issue.
        Errors: None."""
        return {"number": number, "title": f"Task {number}", "author_association": "OWNER", "state": "open",
                "labels": [{"name": label} for label in self.labels]}

    def pull_state(self, issue: dict) -> str | None:
        """Inputs: Fixture task issue.
        Outputs: Its linked pull request state.
        Errors: None."""
        if issue["number"] in self.merges:
            return "merged"
        if issue["number"] in self.open_pulls:
            return "open"
        return None

    def pause(self, title: str=conductor.STOP, body: str="") -> None:
        """Inputs: STOP title and message.
        Outputs: One newly opened fixture issue.
        Errors: None."""
        self.open_stops.append({"title": title, "author_association": "OWNER"})

    def resume(self) -> None:
        """Inputs: Fixture STOP issues.
        Outputs: Existing stops moved to closed fixtures.
        Errors: None."""
        self.closed_stops = self.open_stops
        self.open_stops = []

    def pages(self, path: str) -> list[dict]:
        """Inputs: Mock endpoint.
        Outputs: Fixture rows for the endpoint.
        Errors: None."""
        return self.closed_stops if path.endswith("state=closed") else []

    def preflight(self, worker: str, issue: dict) -> str | None:
        """Inputs: Candidate worker and task.
        Outputs: The configured restriction if any.
        Errors: None."""
        return self.restrictions.get(worker)

    def dispatch(self, worker: str, issue: dict, claim: dict, publish: Callable[[], None]) -> None:
        """Inputs: Worker, issue and reservation.
        Outputs: One recorded fixture dispatch.
        Errors: None."""
        self.calls.append((worker, issue["number"]))

    def failed_attempt(self, number: int, claim: dict, issue: dict) -> bool:
        """Inputs: Task ID, prior reservation and fixture issue.
        Outputs: Whether the fixture marks the attempt failed.
        Errors: None."""
        return self.failed


class TestConductor338(unittest.TestCase):
    print("Canary check: Conductor v1 -> milestone")

    def __init__(self, method_name: str = "runTest") -> None:
        super().__init__(method_name)
        self.github = GitHubFixture()
        self.ledger = LedgerFixture()
        self.plan = conductor.parse_milestones(HEADER + "| first | Build V1 | #10 | no | active |")

    def tick(self, profile: str="owner", now: datetime=NOW) -> dict:
        """Inputs: Test profile and clock.
        Outputs: A real tick run against fixtures.
        Errors: Unexpected errors fail the calling test."""
        return conductor.tick(self.github, self.ledger, self.plan, now, profile)

    def test_338_lane_fixture_real_telemetry_format_and_codex_reset(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Quota parsing, telemetry gaps and Termux off.
        Errors: Assertion failures fail the test."""
        comment = {"body": "USAGE: Codex OUT · resets 2026-12-10T19:00:00Z", "created_at": NOW.isoformat()}
        self.assertEqual(conductor.codex_state([comment], [], NOW), conductor.lane("out", RESET))
        self.assertEqual(conductor.codex_state([comment], [], RESET)["state"], "ready")
        comment["body"] = "USAGE: Codex OUT · resets unknown"
        self.assertEqual(conductor.codex_state([comment], [], NOW)["state"], "unknown")
        snapshot = [{"provider_id": "nvidia", "state": "exhausted", "reset_at": RESET.isoformat()},
                    {"provider_id": "opencode-zen", "state": "unknown"},
                    {"provider_id": "phone-local", "state": "approaching_limit"}]
        body = conductor.TELEMETRY_MARKER + "\n```json\n" + json.dumps(snapshot) + "\n```"
        providers = conductor.parse_telemetry(body, NOW)
        self.assertEqual(providers["nvidia"]["reset"], RESET.isoformat())
        self.assertEqual(providers["opencode-zen"]["state"], "unknown")
        self.assertEqual(providers["phone-local"]["state"], "ready")
        self.assertEqual(conductor.opencode_state([], providers, NOW)["state"], "unknown")
        providers["opencode-zen"] = conductor.lane("out", LATER)
        self.assertEqual(conductor.opencode_state([], providers, NOW)["reset"], RESET.isoformat())
        self.assertEqual(conductor.parse_telemetry("```json\n[broken]\n```", NOW), {})
        self.assertEqual(conductor.phone_state(False, True)["state"], "blocked")
        self.assertEqual(conductor.phone_state(None, True)["state"], "unknown")

    def test_338_opencode_capacity_failures(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: 429, 413 and timeout handling.
        Errors: Assertion failures fail the test."""
        for error in ("HTTP 429", "HTTP 413", "timeout"):
            run = {"name": "OpenCode", "status": "completed", "conclusion": "failure",
                   "updated_at": NOW.isoformat()}
            with self.subTest(error=error):
                self.assertEqual(conductor.opencode_state([run], {}, NOW, error)["state"], "blocked")
        self.assertIsNone(conductor.instant("2026-99-10T19:00:00Z"))

    def test_338_all_automatic_lanes_out_exits_zero(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Zero exit status and earliest wake.
        Errors: Assertion failures fail the test."""
        for name, reset in (("codex", LATER), ("opencode", RESET), ("phone", LATER)):
            self.github.states[name] = conductor.lane("out", reset)
        with patch.object(conductor, "ConductorGitHub", return_value=self.github), \
                patch.object(conductor.ConductorLedger, "load", return_value=self.ledger), \
                patch.object(conductor, "parse_milestones", return_value=self.plan), \
                patch.object(conductor.argparse.ArgumentParser, "parse_args",
                             return_value=conductor.argparse.Namespace(scheduled=True)):
            self.assertEqual(conductor.main(), 0)
        self.assertEqual(self.ledger.data["wake"], RESET.isoformat())
        self.assertIn("waiting for opencode until", self.ledger.data["message"])
        self.assertEqual(self.github.calls, [])
        self.github.states["opencode"] = conductor.lane("unknown")
        self.assertIsNone(self.tick()["wake"])

    def test_338_milestone_stop_then_resume_and_finish(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Owner stop, resume and finish.
        Errors: Assertion failures fail the test."""
        self.plan = conductor.parse_milestones(HEADER + "| first | Ready | #10 | yes | active |\n"
                                              "| second | Done | #20 | no | active |")
        self.github.merges.add(10)
        self.assertIn("Owner review", self.tick()["message"])
        self.assertEqual(self.github.calls, [])
        self.assertTrue(self.tick()["paused"])
        self.github.resume()
        self.assertEqual(self.tick()["next_task"]["number"], 20)
        self.assertEqual(self.github.calls, [("qwen-phone", 20)])
        self.github.merges.add(20)
        self.assertEqual(self.tick()["message"], "finished")

    def test_338_milestone_no_stop_advances(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Automatic milestone progression.
        Errors: Assertion failures fail the test."""
        self.plan.append({"id": "second", "goal": "Next", "tasks": [20], "stop_after": False, "status": "active"})
        self.github.merges.add(10)
        self.assertEqual(self.tick()["next_task"]["number"], 20)
        self.assertFalse(self.github.open_stops)

    def test_338_stop_file_and_stop_issue(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: STOP file and issue handling.
        Errors: Assertion failures fail the test."""
        self.github.stop_on_main = True
        self.assertTrue(self.tick()["paused"])
        self.github.stop_on_main = False
        self.github.pause("STOP for review")
        self.assertEqual(self.tick()["message"], "Paused by STOP issue")
        self.assertFalse(self.github.calls)

    def test_338_kid_never_chooses_codex(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Profile-based routing restrictions.
        Errors: Assertion failures fail the test."""
        self.github.states.update(phone=conductor.lane("blocked"), opencode=conductor.lane("blocked"))
        self.tick("kid")
        self.assertEqual(self.github.calls, [])
        self.github.states["opencode"] = conductor.lane("ready")
        self.tick("kid")
        self.assertEqual(self.github.calls, [("opencode", 10)])
        with self.assertRaises(ValueError):
            self.tick("other")

    def test_338_duplicate_dispatch_prevented_after_restart_and_confirmed_failure_reroutes(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Durable duplicate prevention and failure recovery.
        Errors: Assertion failures fail the test."""
        self.tick()
        self.assertEqual(self.ledger.saved[-2]["dispatches"]["10"][-1]["status"], "reserved")
        previous = self.ledger.saved[-1]
        self.ledger = LedgerFixture()
        self.ledger.data = previous
        self.tick(now=NOW + timedelta(minutes=15))
        self.assertEqual(self.github.calls, [("qwen-phone", 10)])
        self.github.failed = True
        self.tick(now=NOW + timedelta(minutes=16))
        self.assertEqual(self.github.calls, [("qwen-phone", 10), ("opencode", 10)])

    def test_338_open_pull_blocks_a_new_dispatch(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: An existing open pull request prevents redispatch.
        Errors: Assertion failures fail the test."""
        self.github.open_pulls.add(10)
        self.assertIn("pull request for #10 to merge", self.tick()["message"])
        self.assertFalse(self.github.calls)

    def test_338_missing_cross_repository_token_waits(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Waiting when a cross-repository credential is absent.
        Errors: Assertion failures fail the test."""
        self.github.restrictions = {name: "needs CONDUCTOR_TOKEN for example/repo"
                                    for name in ("qwen-phone", "opencode", "codex")}
        self.assertEqual(self.tick()["message"], "needs CONDUCTOR_TOKEN for example/repo")
        self.assertFalse(self.github.calls)

    def test_338_plan_malformed_and_planned_tasks(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Plan validation, placeholders and append-only amendments.
        Errors: Assertion failures fail the test."""
        with self.assertRaises(ValueError):
            conductor.parse_milestones(HEADER + "| first | Goal | #10, #10 | maybe | active |")
        self.plan = conductor.parse_milestones(HEADER + "| first | Goal | planned | no | planned |")
        self.assertEqual(self.tick()["message"], "waiting for planned milestone tasks")
        self.assertFalse(self.github.calls)
        amended = conductor.parse_milestones(HEADER + "| first | Goal | planned | no | planned |\n"
                                             "| first | Goal | #10 | no | active |")
        self.assertEqual(amended[0]["tasks"], [10])

    def test_338_phone_job_matches_runner_format(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Phone job format and model validation.
        Errors: Assertion failures fail the test."""
        with patch.dict("os.environ", {"CONDUCTOR_PHONE_MODEL": "local/qwen"}):
            body = conductor.phone_job(10)
            self.assertTrue(body.startswith("JOB: shell\nWHY:"))
            self.assertEqual(body.count("```"), 2)
            self.assertIn("opencode run --model local/qwen", body)
            self.assertIn("/issues/10", body)
        with patch.dict("os.environ", {"CONDUCTOR_PHONE_MODEL": "local/qwen; invalid"}):
            with self.assertRaises(ValueError):
                conductor.phone_job(10)

    def test_338_ledger_reuses_one_comment(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: One comment created and then edited.
        Errors: Assertion failures fail the test."""
        github = Mock()
        github.pages.side_effect = [
            [{"title": conductor.TITLE, "number": 50, "author_association": "OWNER"}], [],
        ]
        github.api.return_value = {"id": 99}
        ledger = conductor.ConductorLedger(github).load()
        ledger.data["ticks"] = 1
        ledger.publish()
        ledger.data["ticks"] = 2
        ledger.publish()
        create, edit = github.api.call_args_list
        self.assertEqual(create.kwargs["method"], "POST")
        self.assertEqual(edit.kwargs["method"], "PATCH")
        self.assertTrue(edit.args[0].endswith("/comments/99"))
        self.assertIn('"ticks":2', edit.kwargs["data"]["body"])

    def test_338_dispatch_uses_expected_workflow_and_opencode_trigger(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Codex workflow and OpenCode comment submission.
        Errors: Assertion failures fail the test."""
        github = conductor.ConductorGitHub(scheduled=True)
        issue = {"number": 10, "title": "Build example", "body": "Example wording", "labels": []}
        github.api = Mock(return_value={"number": 42})
        github.gh = Mock()
        github.dispatch("codex", issue, {}, Mock())
        self.assertEqual(github.api.call_args.kwargs["data"], {"labels": ["codex-ci"]})
        self.assertEqual(github.gh.call_args.args[:3], ("workflow", "run", "codex-ci.yml"))
        self.assertIn(conductor.HOME_REPO, github.gh.call_args.args)
        github.api.reset_mock()
        attempt = {}
        save = Mock()
        github.dispatch("opencode", issue, attempt, save)
        create, comment = github.api.call_args_list
        self.assertIn(conductor.OPENCODE, create.args[0])
        self.assertEqual(attempt["job"], 42)
        self.assertTrue(comment.kwargs["data"]["body"].startswith("/oc Build "))
        save.assert_called_once_with()

    def test_338_mission_control_uses_session_for_pause_and_resume(self) -> None:
        """Inputs: Synthetic task and lane fixtures.
        Outputs: Authorized pause and resume through Mission Control.
        Errors: Assertion failures fail the test."""
        config = {"screens": MissionScreens({}), "conductor_client": self.github}
        request = {"method": "POST", "path": "/api/mission/conductor", "client_ip": "127.0.0.1",
                   "headers": {"Host": "localhost"}, "body": '{"action":"pause"}'}
        self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 403)
        request["headers"]["X-Mission-Session"] = config["screens"].issue_session(NOW)
        self.assertTrue(handle_mission_request(config, request, NOW)["body"]["paused"])
        request["body"] = '{"action":"resume"}'
        self.assertFalse(handle_mission_request(config, request, NOW)["body"]["paused"])
        config["profile"] = "kid"
        self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 403)


if __name__ == "__main__":
    unittest.main()
