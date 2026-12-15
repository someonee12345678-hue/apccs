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
        # apccs #417 supersedes the old expectation: Codex out routes to
        # Muse instead of waiting for opencode.
        self.assertIsNone(self.ledger.data["wake"])
        self.assertIn("Dispatched #10 on muse", self.ledger.data["message"])
        self.assertEqual(self.github.calls, [("muse", 10)])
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


class AutoMergeV3RecoveryTests(unittest.TestCase):
    def recovery_fixture(self) -> None:
        """Inputs: A new test instance.
        Outputs: Fake builder PR and failed run metadata.
        Errors: None.
        """
        self.repo = "example/apccs"
        self.pull = {"number": 17, "node_id": "example-id", "merged_at": "2026-12-10T20:00:00Z",
                     "base": {"ref": "main"}, "merge_commit_sha": "example-merge",
                     "head": {"ref": "opencode/example", "repo": {"full_name": self.repo}}}
        self.run = {"id": 41, "head_sha": "example-merge", "head_branch": "main",
                    "event": "workflow_dispatch", "status": "completed", "conclusion": "failure"}

    def test_354_revert_window_and_exact_main_commit(self) -> None:
        """Inputs: Test receipts with varying SHAs, outcomes and times.
        Outputs: Only a failure for the merged SHA within 30 minutes qualifies.
        Errors: Assertions on a policy regression.
        """
        from apccs2_conductor import regression_run

        self.recovery_fixture()
        failed = "2026-12-10T20:30:00Z"
        self.assertTrue(regression_run(self.pull, self.run, failed, self.repo))
        for override in ({"head_sha": "other"}, {"head_branch": "feature"},
                         {"conclusion": "success"}, {"event": "pull_request"}):
            self.assertFalse(regression_run(self.pull, {**self.run, **override}, failed, self.repo))
        for outside in ("2026-12-10T19:59:59Z", "2026-12-10T20:30:01Z", None):
            self.assertFalse(regression_run(self.pull, self.run, outside, self.repo))

    def test_354_red_main_creates_one_revert_dispatches_proof_and_posts_card(self) -> None:
        """Inputs: Two ticks with the same red main receipt.
        Outputs: One revert, test dispatch, auto-merge mutation and card.
        Errors: Assertions on a policy regression.
        """
        from unittest.mock import Mock
        from apccs2_conductor import main_test_state, REVERT_MARKER, REVERT_CARD

        self.recovery_fixture()
        github = Mock()
        branch = {"ref": "revert-example", "sha": "revert-sha", "repo": {"full_name": self.repo}}
        revert = {"number": 18, "node_id": "revert-id", "state": "open", "draft": False,
                  "base": {"ref": "main"}, "user": {"login": "github-actions[bot]"},
                  "body": f"{REVERT_MARKER}\nOriginal PR #17, commit example-merge.",
                  "head": branch, "labels": []}
        card = []
        mutations = []

        def request(method: str, path: str, body: dict | None = None, **kwargs: object) -> dict | list | None:
            """Inputs: A fake REST call.
            Outputs: The canned response or recorded card.
            Errors: Unknown paths raise AssertionError.
            """
            if method == "POST":
                if path == "issues/17/comments":
                    card.append({"id": 19, "body": body["body"], "user": {"login": "github-actions[bot]"}})
                return None
            if path == "commits/main":
                return {"sha": "example-merge"}
            if "runs?branch=main" in path:
                return {"workflow_runs": [self.run]}
            if "runs?head_sha=" in path:
                return {"workflow_runs": []}
            if path == "pulls/17":
                return self.pull
            if path == "pulls/18":
                return revert
            if path.startswith("pulls?state=all"):
                return [revert] if mutations else []
            if path == "contents/STOP?ref=main":
                return None
            raise AssertionError(path)

        def pages(path: str, key: str | None = None) -> list[dict]:
            """Inputs: A fake paginated REST path.
            Outputs: Failed jobs, associated PRs, or comments.
            Errors: Unknown paths raise AssertionError.
            """
            if "/jobs?" in path:
                return [{"name": "Frozen files and all tests", "conclusion": "failure",
                         "completed_at": "2026-12-10T20:06:00Z"}]
            if path.startswith("commits/example-merge/pulls"):
                return [{"number": 17}]
            if path.startswith("issues/17/comments"):
                return card
            if path.startswith("issues?state=open"):
                return []
            raise AssertionError(path)

        def graphql(path: str, method: str | None = None, data: dict | None = None) -> dict:
            """Inputs: A fake repository read or GraphQL mutation.
            Outputs: Settings, a created revert, or a recorded auto-merge.
            Errors: An incorrect rollback SHA fails the assertion.
            """
            if path == f"repos/{self.repo}":
                return {"allow_auto_merge": True}
            mutations.append(data)
            if "revertPullRequest" in data["query"]:
                return {"data": {"revertPullRequest": {"revertPullRequest": {"number": 18}}}}
            self.assertEqual(data["variables"]["input"]["expectedHeadOid"], "revert-sha")
            revert["auto_merge"] = {"merge_method": "squash"}
            return {"data": {"enablePullRequestAutoMerge": {"pullRequest": {"number": 18}}}}

        github.request.side_effect = request
        github.pages.side_effect = pages
        self.assertFalse(main_test_state(github, graphql, self.repo, "owner"))
        self.assertFalse(main_test_state(github, graphql, self.repo, "owner"))
        self.assertEqual(len(mutations), 2)
        github.request.assert_any_call("POST", "actions/workflows/apccs-tests.yml/dispatches",
                                       {"ref": "revert-example"})
        self.assertEqual(len(card), 1)
        self.assertTrue(card[0]["body"].startswith(REVERT_CARD))
        self.assertIn("Auto-merge is enabled", card[0]["body"])


    def test_354_conductor_merges_only_a_tested_exact_rollback(self) -> None:
        """Inputs: A rollback tree matching or differing from the original parent.
        Outputs: Only the exact tested rollback is merged.
        Errors: Assertions on a policy regression.
        """
        from unittest.mock import Mock
        from apccs2_conductor import merge_tested_revert

        github = Mock()
        revert = {"number": 18, "head": {"sha": "revert-sha"},
                  "mergeable": True, "mergeable_state": "clean"}
        self.recovery_fixture()
        rollback = {"parents": [{"sha": "example-merge"}], "tree": {"sha": "before-tree"}}
        rows = {
            ("GET", "commits/main"): {"sha": "example-merge"},
            ("GET", "contents/STOP?ref=main"): None,
            ("GET", "git/commits/example-merge"): {"parents": [{"sha": "before-merge"}]},
            ("GET", "git/commits/before-merge"): {"tree": {"sha": "before-tree"}},
            ("GET", "git/commits/revert-sha"): rollback,
            ("PUT", "pulls/18/merge"): {"merged": True, "sha": "restored"},
            ("POST", "actions/workflows/apccs-tests.yml/dispatches"): None,
        }
        github.pages.return_value = []
        github.request.side_effect = lambda method, path, *args, **kwargs: rows[method, path]
        self.assertIn("merged the tested revert", merge_tested_revert(github, revert, self.pull))
        github.request.assert_any_call("PUT", "pulls/18/merge",
                                       {"sha": "revert-sha", "merge_method": "squash"})
        github.request.reset_mock()
        rollback["tree"]["sha"] = "different-tree"
        self.assertIn("differs", merge_tested_revert(github, revert, self.pull))
        self.assertTrue(all(call.args[0] == "GET" for call in github.request.call_args_list))



class InstantPickup417Tests(unittest.TestCase):
    print("Canary check: Instant pickup -> Muse")

    def fake_github(self, issues: list, runs: list) -> Mock:
        """Inputs: Synthetic issues and runs. Outputs: A fake GitHub client.
        Errors: None."""
        github = Mock()
        github.cross_token = "made-up-token"
        github.cross.return_value = {}
        github.pages.return_value = issues
        github.runs.return_value = runs
        github.api.return_value = {"number": 900}
        return github

    def queued_issue(self) -> dict:
        """Inputs: None. Outputs: One eligible codex-ci issue.
        Errors: None."""
        return {"number": 417, "title": "Instant pickup", "body": "Do it.",
                "created_at": NOW.isoformat(),
                "labels": [{"name": "codex-ci"}]}

    def test_417_issue_opened_dispatches_once_after_delay(self) -> None:
        """Inputs: An opened-issue event and one queued codex-ci issue.
        Outputs: One dispatch, after the 20 second label-index wait.
        Errors: Assertion failures fail the test."""
        github = self.fake_github([self.queued_issue()], [])
        waits = []
        result = conductor.instant_codex_dispatch(
            github, "issues", "opened", sleep=waits.append)
        self.assertEqual(result, 417)
        self.assertEqual(waits, [20])
        github.api.assert_called_once_with(
            f"repos/{conductor.WORKFLOWS}/actions/workflows/codex-ci.yml/dispatches",
            method="POST", token="made-up-token",
            data={"ref": "main", "inputs": {"dry_run": "false"}})

    def test_417_already_queued_dispatches_nothing(self) -> None:
        """Inputs: A queued codex-ci run. Outputs: No second dispatch.
        Errors: Assertion failures fail the test."""
        github = self.fake_github([self.queued_issue()], [{"status": "queued"}])
        self.assertIsNone(conductor.instant_codex_dispatch(github))
        github.api.assert_not_called()
        taken = dict(self.queued_issue(),
                     labels=[{"name": "codex-ci"}, {"name": "codex-taken"}])
        github = self.fake_github([taken], [])
        self.assertIsNone(conductor.instant_codex_dispatch(github))
        github.api.assert_not_called()

    def test_417_stall_over_ten_minutes_cards_and_notifies_once(self) -> None:
        """Inputs: Work waiting 11 minutes, checked twice.
        Outputs: One Stalled card and one owner notification, no repeat.
        Errors: Assertion failures fail the test."""
        work = [{"lane": "codex", "issue": 417, "running": False,
                 "since": (NOW - timedelta(minutes=11)).isoformat(),
                 "reason": "codex-ci work is waiting with no run started",
                 "backup": "muse"}]
        cards = conductor.stall_cards(work, NOW)
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0]["title"].startswith("Stalled: codex — "))
        github = self.fake_github([], [])
        ledger = LedgerFixture()
        ledger.issue = 50
        fresh = conductor.publish_stall_cards(github, ledger, cards, NOW)
        self.assertEqual(len(fresh), 1)
        self.assertEqual(ledger.data["waiting_cards"], cards)
        self.assertEqual(github.api.call_count, 1)
        self.assertIn("Backup lane: muse",
                      github.api.call_args.kwargs["data"]["body"])
        again = conductor.publish_stall_cards(
            github, ledger, conductor.stall_cards(work, NOW), NOW)
        self.assertEqual(again, [])
        self.assertEqual(github.api.call_count, 1)
        fresh_work = [dict(work[0], since=(NOW - timedelta(minutes=9)).isoformat())]
        self.assertEqual(conductor.stall_cards(fresh_work, NOW), [])

    def test_417_muse_routed_task_card_and_hook(self) -> None:
        """Inputs: A codex-ci task routed to Muse.
        Outputs: The muse label set, codex-ci removed, card carries the task.
        Errors: Assertion failures fail the test."""
        github = self.fake_github([], [])
        card = conductor.muse_trigger(github, self.queued_issue())
        self.assertEqual(card["body"], "Do it.")
        self.assertIn("Instant pickup", card["title"])
        calls = [(call.args[0], call.kwargs.get("method"),
                  call.kwargs.get("data")) for call in github.api.call_args_list]
        self.assertEqual(calls[0][2], {"labels": ["muse"]})
        self.assertEqual(calls[1][1], "DELETE")
        self.assertTrue(calls[1][0].endswith("/labels/codex-ci"))

    def test_417_codex_out_one_muse_issue_and_no_duplicate(self) -> None:
        """Inputs: Codex out, then a restart with the handoff already open.
        Outputs: Exactly one for-muse issue; muse-lane labelled.
        Errors: Assertion failures fail the test."""
        github = self.fake_github([], [])
        data = {}
        job = conductor.muse_handoff(github, self.queued_issue(), data)
        self.assertEqual(job["number"], 900)
        created = [call for call in github.api.call_args_list
                   if call.args[0].endswith("/issues")
                   and call.kwargs.get("method") == "POST"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].kwargs["data"]["labels"], ["for-muse"])
        self.assertIn("apccs #417", created[0].kwargs["data"]["body"])
        labelled = [call.kwargs.get("data") for call in github.api.call_args_list]
        self.assertIn({"labels": ["muse-lane"]}, labelled)
        self.assertIsNone(conductor.muse_handoff(
            github, self.queued_issue(), data))
        marker = conductor.MUSE_HANDOFF_MARKER.format(number=417)
        restarted = self.fake_github(
            [{"number": 901, "title": "Muse build", "body": marker,
              "labels": [{"name": "for-muse"}]}], [])
        self.assertIsNone(conductor.muse_handoff(
            restarted, self.queued_issue(), {}))
        creates = [call for call in restarted.api.call_args_list
                   if call.args[0].endswith("/issues")
                   and call.kwargs.get("method") == "POST"]
        self.assertEqual(creates, [])

    def test_417_codex_ready_routes_as_before(self) -> None:
        """Inputs: Codex ready and out lane observations.
        Outputs: Ready keeps the old routing; out routes to muse.
        Errors: Assertion failures fail the test."""
        github = GitHubFixture()
        lanes = dict(github.states)
        settings = conductor.registry()
        worker, _reason, _wake = conductor.choose_route(
            github, github.issue(10), lanes, NOW, "owner", settings)
        self.assertNotEqual(worker, "muse")
        lanes["codex"] = conductor.lane("out", RESET)
        worker, _reason, _wake = conductor.choose_route(
            github, github.issue(10), lanes, NOW, "owner", settings)
        self.assertEqual(worker, "muse")


class GateRecoveryTests(unittest.TestCase):
    def test_396_refusal_posts_once_with_evidence(self) -> None:
        """Inputs: Offline fixtures. Outputs: Checks refusal posts once with evidence. Errors: Assertion failures."""
        github = Mock()
        issues = []
        github.pages.return_value = issues

        def _request(method, path, body=None):
            if method == "GET":
                return []
            self.assertEqual((method, path), ("POST", "issues"))
            issues.append(body)

        github.request.side_effect = _request
        graphql = Mock(side_effect=conductor.GitHubError("revert denied"))
        lines = ["setup", "FAIL: test_one"] + [str(i) for i in range(25)] + ["ERROR: test_two"]
        with patch("apccs2_fixit.jobs_evidence", return_value=[("Frozen files and all tests", lines)]):
            for _ in range(2):
                conductor.request_revert(github, graphql, {"number": 17, "node_id": "pr",
                                         "merge_commit_sha": "abc"}, {"id": 5}, "example/repo", True)
        issue, = issues
        self.assertEqual(issue["title"], "Main is red after #17")
        self.assertEqual(issue["labels"], ["codex-ci-fix"])
        self.assertIn("test_one, test_two", issue["body"])
        self.assertIn("revert denied", issue["body"])
        self.assertTrue(issue["body"].endswith("    18"))

    def test_396_refused_issue_and_logs_do_not_raise(self) -> None:
        """Inputs: Offline fixtures. Outputs: Checks refused issue and logs do not raise. Errors: Assertion failures."""
        github = Mock()
        github.request.side_effect = [[], conductor.GitHubError("no write")]
        github.pages.return_value = []
        with patch("apccs2_fixit.jobs_evidence", side_effect=OSError()):
            conductor.request_revert(github, Mock(return_value={"errors": ["denied"]}),
                                     {"number": 8, "node_id": "pr", "merge_commit_sha": "abc"},
                                     {"id": 6}, "example/repo", True)
        self.assertEqual(github.request.call_args.args[:2], ("POST", "issues"))

    def test_396_stop_until_named_job_is_green(self) -> None:
        """Inputs: Offline fixtures. Outputs: Checks stop until named job is green. Errors: Assertion failures."""
        import apccs2_automerge_rules as rules
        run = dict(id=5, event="push", status="completed", conclusion="failure")
        with patch.dict("os.environ", GITHUB_REPOSITORY="example/repo"), patch.object(
                rules, "GitHub") as client, patch.object(rules, "run_builder_merges") as merge:
            github = client.return_value
            github.request.side_effect = [{"sha": "abc"}, {"workflow_runs": [run]}] * 3
            conductor.automerge_tick(legacy_gate=True)
            run["conclusion"] = "success"
            github.pages.return_value = [{"name": rules.TEST_CHECK, "conclusion": "skipped"}]
            conductor.automerge_tick(legacy_gate=True)
            merge.assert_not_called()
            github.pages.return_value[0]["conclusion"] = "success"
            conductor.automerge_tick(legacy_gate=True)
            self.assertEqual(merge.call_args.kwargs["verified_main"], "abc")

    def test_396_guard_event(self) -> None:
        """Inputs: Offline fixtures. Outputs: Checks guard event. Errors: Assertion failures."""
        import apccs2_automerge_rules as rules
        github = Mock()
        github.pages.return_value = [{"display_title": "APCCS guard for PR #1 at abc", "id": 3}]
        self.assertEqual(rules.guard_check(github, {"number": 1, "head": {"sha": "abc"}})["id"], 3)
        self.assertIn("event=pull_request&", github.pages.call_args.args[0])

    def test_396_trusted_checkout(self) -> None:
        """Inputs: Offline fixtures. Outputs: Checks trusted checkout. Errors: Assertion failures."""
        from pathlib import Path
        import re
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        gate = (workflows / "auto-merge-gate.yml").read_text()
        paths = re.search(r"(?m)^ +sparse-checkout: \|\n((?: {12}[^\n]+\n)+)", gate)[1]
        self.assertEqual(paths.split(), ["code/", "plan/QUEUE.md"])
        self.assertIn("ref: refs/heads/main", gate)
        for path in workflows.glob("*.y*ml"):
            self.assertNotIn("pull_request_target", path.read_text(), path.name)
        self.assertIn("import apccs2_conductor as c; sys.argv[1:]", (workflows / "conductor.yml").read_text())

class CodexRepositoryClaim(unittest.TestCase):
    def test_495_repository_claim(self) -> None:
        """Inputs: Synthetic Codex claims. Outputs: Readiness and refusal reasons.
        Errors: Unexpected claim decisions fail the test."""
        github = conductor.ConductorGitHub(scheduled=True)
        github.destination = Mock(return_value=None)
        issue = dict(number=1, created_at=NOW.isoformat(), labels=[{"name": "codex-ci"}],
                     title="Build", body="Repository: " + conductor.OPENCODE)
        with patch.object(conductor, "issue_rows", return_value=[]):
            self.assertIsNone(github.preflight("codex", issue))
            self.assertEqual(github.fit_ready[2]["verdict"], "READY")
            with patch.object(conductor.fit_scan, "verdict", return_value=({}, {"verdict": "READY"})):
                for body in ("Repository: example/other", issue["body"] + "\n" + issue["body"]):
                    reason = github.preflight("codex", dict(issue, body=body))
                    self.assertEqual(reason, "Codex requires one approved Repository line")


if __name__ == "__main__":
    unittest.main()
