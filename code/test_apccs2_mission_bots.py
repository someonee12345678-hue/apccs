"""Tests for the Mission Control worker panel.

Inputs: synthetic queues, failure evidence, and a fake phone GitHub CLI.
Outputs: assertions on routing, card storage, and the Start request.
Errors: failed assertions fail the test process.
"""
from contextlib import chdir
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from datetime import datetime, timedelta, timezone

from apccs2_mission_bots import (
    DEEPSEEK_UNTIL, classify_failure, load_workers, route_task, suggest_tasks, worker_status,
)
from apccs_mission_server import (
    BOT_MUSE_PATH, BOT_ROUTE_PATH, BOT_START_PATH, BOTS_PATH, MissionScreens, handle_mission_request,
)

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


class FakeGitHub:
    mode = "cli"
    env = os.environ.copy()

    def get(self, endpoint: str) -> dict | list:
        """Inputs: an API path. Outputs: a synthetic response. Errors: unexpected paths fail."""
        if "/apccs/issues/42/comments?" in endpoint:
            return self.comments
        if "issues?state=open&labels=codex-ci" in endpoint:
            return [{"number": 42, "title": "Sample build", "comments": len(self.comments)}]
        if "issues?state=open&labels=oc-queue" in endpoint:
            return [{"number": 8, "title": "Sample research"}]
        if "codex-ci.yml/runs" in endpoint:
            return {"workflow_runs": []}
        raise AssertionError(endpoint)

    def __init__(self, comments=()):
        self.comments = list(comments)

    def clean(self, text: str) -> str:
        """Inputs: fixture text. Outputs: the same text. Errors: none."""
        return text


class MissionBotsTests(unittest.TestCase):
    print("Canary check: Mission Control batch 2 · Bots")

    def test_1_loader(self) -> None:
        """Inputs: registry and duplicate IDs. Outputs: behavior assertions. Errors: assertion failure."""
        workers = load_workers()
        self.assertEqual(len(workers), 10)
        self.assertEqual(next(worker["cost"] for worker in workers if worker["id"] == "codex"), "plan")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "workers.json"
            with chdir(directory):
                Path("workers.json").write_text(json.dumps([workers[0], workers[0]]), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_workers(path)

    def test_2_route_order_and_bad_kind(self) -> None:
        """Inputs: worker readiness and an unknown task kind. Outputs: behavior assertions. Errors: assertion failure."""
        workers = load_workers()
        self.assertEqual(route_task(workers, "code", NOW)["worker"], "qwen-laptop")
        for worker in workers:
            if worker["tier"] == "local":
                worker["status"] = "busy"
        self.assertEqual(route_task(workers, "code", NOW)["worker"], "opencode")
        for worker in workers:
            if worker["tier"] == "cloud":
                worker["status"] = "busy"
        self.assertEqual(route_task(workers, "code", NOW)["worker"], "codex")
        with self.assertRaises(ValueError):
            route_task(workers, "invalid", NOW)

    def test_2_never_paid_and_deepseek_cutover(self) -> None:
        """Inputs: a paid route and Vancouver cutoff times. Outputs: behavior assertions. Errors: assertion failure."""
        workers = load_workers()
        deepseek = next(worker for worker in workers if worker["id"] == "deepseek")
        paid = dict(workers[0], id="sample-paid", cost="paid")
        for moment, status in ((DEEPSEEK_UNTIL - timedelta(seconds=1), "blocked"),
                               (DEEPSEEK_UNTIL, "ready"),
                               (DEEPSEEK_UNTIL + timedelta(seconds=1), "ready")):
            self.assertEqual(worker_status(deepseek, moment), status)
            self.assertIsNone(route_task([deepseek, paid], "code", moment)["worker"])

    def test_3_capacity_uses_oldest_compatible_and_skips_busy(self) -> None:
        """Inputs: three queues and a busy worker. Outputs: behavior assertions. Errors: assertion failure."""
        workers = load_workers()
        queues = {
            "codex": [{"number": 5, "kind": "code", "title": "Second"},
                      {"number": 3, "kind": "test", "title": "First"}],
            "opencode": [{"number": 2, "kind": "research", "title": "Research"}],
            "muse": [{"number": 4, "kind": "chat", "title": "Review card"}],
        }
        next(worker for worker in workers if worker["id"] == "opencode")["status"] = "busy"
        capacity = suggest_tasks(workers, queues, NOW)
        self.assertEqual(capacity["depths"], {"codex": 2, "opencode": 1, "muse": 1})
        self.assertEqual([(row["lane"], row["task"]["number"]) for row in capacity["suggestions"]],
                         [("codex", 3), ("muse", 4)])
        with self.assertRaises(ValueError):
            suggest_tasks(workers, {"codex": [{}]}, NOW)

    def test_4_failure_classes_and_bad_input(self) -> None:
        """Inputs: sample failure messages and invalid evidence. Outputs: behavior assertions. Errors: assertion failure."""
        cases = {"usage limit reached": "usage", "Codex sign-in expired": "sign_in",
                 "unit tests failed": "tests", "timed_out": "timeout",
                 'Refused because "Bots can use Termux" is off': "termux_off",
                 "DNS lookup failed": "network", "failure": "unknown"}
        for message, cause in cases.items():
            with self.subTest(cause=cause):
                result = classify_failure(message)
                self.assertEqual(result["cause"], cause)
                self.assertTrue(result["fix"])
        with self.assertRaises(ValueError):
            classify_failure(None)

    def test_5_live_usage_comment_and_route_count(self) -> None:
        """Inputs: a current usage reset comment and route request. Outputs: behavior assertions. Errors: assertion failure."""
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            github = FakeGitHub([{"body": "USAGE: Codex OUT · resets 2026-12-11T00:00:00Z",
                                  "created_at": NOW.isoformat()}])
            screens = MissionScreens({"screens_client_factory": lambda: github,
                                      "actions_path": folder / "actions.jsonl",
                                      "termux_access_path": folder / "access.jsonl"})
            config = {"screens": screens}
            request = {"path": BOTS_PATH, "method": "GET", "client_ip": "127.0.0.1",
                       "headers": {"Host": "localhost"}}
            snapshot = handle_mission_request(config, request, NOW)["body"]
            self.assertEqual(snapshot["depths"], {"codex": 1, "opencode": 1, "muse": 0})
            self.assertEqual(snapshot["workers"][0]["status"], "out")
            self.assertEqual(snapshot["failures"][0]["cause"], "usage")
            self.assertNotIn("codex", [item["lane"] for item in snapshot["suggestions"]])
            request.update(path=BOT_ROUTE_PATH, method="POST", body=json.dumps({"kind": "code"}))
            request["headers"]["X-Mission-Session"] = screens.issue_session(NOW)
            chosen = handle_mission_request(config, request, NOW)["body"]
            self.assertEqual((chosen["worker"], chosen["code_decisions"], chosen["decisions"]),
                             ("qwen-laptop", 1, 1))

    def test_5_start_with_fake_gh_and_request_guards(self) -> None:
        """Inputs: valid and invalid Start requests with a fake CLI. Outputs: behavior assertions. Errors: assertion failure."""
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            gh = folder / "gh"
            with chdir(directory):
                Path("fake-gh.txt").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$APCCS_TEST_ARGUMENTS"\n', encoding="utf-8")
            executable = folder / "fake-gh.txt"
            executable.chmod(0o700)
            gh.symlink_to(executable)
            github = FakeGitHub()
            arguments = folder / "invocation"
            github.env = dict(github.env, PATH=str(folder), APCCS_TEST_ARGUMENTS=str(arguments))
            audit = folder / "actions.jsonl"
            config = {"screens": MissionScreens({"screens_client_factory": lambda: github,
                                                 "actions_path": audit,
                                                 "termux_access_path": folder / "access.jsonl"})}
            request = {"path": BOT_START_PATH, "method": "POST", "client_ip": "127.0.0.1",
                       "headers": {"Host": "localhost"}, "body": json.dumps({"worker": "codex", "number": 42})}
            self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 403)
            request["headers"]["X-Mission-Session"] = config["screens"].issue_session(NOW)
            for invalid in (dict(request, method="GET"), dict(request, client_ip="192.0.2.1"),
                            dict(request, headers=dict(request["headers"], Origin="http://example.com")),
                            dict(request, body=json.dumps({"worker": "unknown", "number": 42}))):
                self.assertGreaterEqual(handle_mission_request(config, invalid, NOW)["http_status"], 400)
            self.assertFalse(arguments.exists())
            self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 200)
            self.assertEqual(arguments.read_text().splitlines(), ["workflow", "run", "codex-ci.yml", "--repo",
                                                                  "someonee12345678-hue/workflows", "-f", "dry_run=false"])
            self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 409)
            results = [json.loads(line)["result"] for line in audit.read_text().splitlines()]
            self.assertEqual(results[:3], ["Start requested", "Codex workflow dispatch accepted", "Start requested"])

    def test_5_muse_card_appears_in_queue(self) -> None:
        """Inputs: valid and invalid Muse cards. Outputs: behavior assertions. Errors: assertion failure."""
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            screens = MissionScreens({"screens_client_factory": FakeGitHub,
                                      "actions_path": folder / "actions.jsonl",
                                      "termux_access_path": folder / "access.jsonl"})
            config = {"screens": screens}
            request = {"path": BOT_MUSE_PATH, "method": "POST", "client_ip": "127.0.0.1",
                       "headers": {"Host": "localhost", "X-Mission-Session": screens.issue_session(NOW)},
                       "body": json.dumps({"title": "Review sample results", "kind": "other"})}
            self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 400)
            request["body"] = json.dumps({"title": "Review sample results", "kind": "research"})
            self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 201)
            request.update(path=BOTS_PATH, method="GET")
            snapshot = handle_mission_request(config, request, NOW)["body"]
            self.assertEqual(snapshot["depths"]["muse"], 1)
            suggestion = next(row for row in snapshot["suggestions"] if row["lane"] == "muse")
            self.assertEqual(suggestion["task"]["title"], "Review sample results")
            self.assertFalse((folder / "actions.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
