"""Inputs: none. Outputs: tests for the apccs #542 prevention follow-up. Errors: unittest failures."""

import unittest
from typing import Any
from datetime import UTC, datetime, timedelta
from unittest import mock

import apccs2_prevention as prevention


class PreventionFollowupTests(unittest.TestCase):
    def test_fresh_failures_only(self) -> None:
        """Inputs: old and fresh runs. Outputs: none. Errors: AssertionError."""
        now = datetime(2026, 12, 17, 12, tzinfo=UTC)

        def fake_collect(since: Any, window: Any, repos: Any, current: Any) -> Any:
            """Inputs: collection window. Outputs: traces. Errors: AssertionError."""
            for repo in repos:
                for run in window.list_runs(repo, since):
                    if run["conclusion"] == "success":
                        continue
                    yield {
                        "workflow": run["name"],
                        "run_link": run["html_url"],
                        "time": prevention.moment(run["created_at"]),
                        "error_lines": ["bad"],
                    }

        class Api:
            repos = (prevention.HOME,)

            def __init__(self, runs: Any) -> Any:
                """Inputs: runs. Outputs: fake API. Errors: none."""
                self.runs = runs

            def list_runs(self, repo: Any, since: Any) -> Any:
                """Inputs: repository and since. Outputs: runs. Errors: none."""
                return list(self.runs)

            def run_error_lines(self, repo: Any, run: Any) -> Any:
                """Inputs: repository and run. Outputs: error lines. Errors: none."""
                return ["bad"]

        def make_api(created: Any) -> Any:
            """Inputs: run time. Outputs: fake API with three failures. Errors: none."""
            stamp = created.isoformat().replace("+00:00", "Z")
            return Api([
                {"name": "wf", "conclusion": "failure", "created_at": stamp,
                 "html_url": f"https://example.test/{created.timestamp()}/{i}"}
                for i in range(3)
            ])

        with mock.patch.object(prevention.fm, "load_modes", return_value={"m": {}}), \
                mock.patch.object(prevention.fm, "collect", side_effect=fake_collect), \
                mock.patch.object(prevention.fm, "code", return_value="m"), \
                mock.patch.object(prevention.fm, "redact", side_effect=lambda x: x):
            issues = []

            def issue(title: Any, body: Any, label: Any) -> Any:
                """Inputs: issue fields. Outputs: fake issue. Errors: none."""
                issues.append((title, body, label))
                return {"number": len(issues), "state": "open", "labels": []}

            old = prevention.Prevention.__new__(prevention.Prevention)
            old.api = make_api(now - timedelta(hours=72))
            old.now = now
            old.issue = issue
            rows, _ = old.failures({})
            self.assertEqual(rows, [])
            self.assertEqual(issues, [])

            fresh = prevention.Prevention.__new__(prevention.Prevention)
            fresh.api = make_api(now - timedelta(hours=1))
            fresh.now = now
            fresh.issue = issue
            rows, _ = fresh.failures({})
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0][0], "Repeat failure: m")

    def test_failure_before_later_success_does_not_count(self) -> None:
        """Inputs: runs around a success. Outputs: none. Errors: AssertionError."""
        now = datetime(2026, 12, 17, 12, tzinfo=UTC)

        def stamp(hours: Any) -> Any:
            """Inputs: hours ago. Outputs: ISO timestamp. Errors: none."""
            return (now - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")

        runs = [
            {"name": "wf", "conclusion": "failure", "created_at": stamp(3),
             "html_url": "https://example.test/f1"},
            {"name": "wf", "conclusion": "success", "created_at": stamp(2),
             "html_url": "https://example.test/s1"},
            {"name": "wf", "conclusion": "failure", "created_at": stamp(1),
             "html_url": "https://example.test/f2"},
        ]

        class Api:
            repos = (prevention.HOME,)

            def list_runs(self, repo: Any, since: Any) -> Any:
                """Inputs: repository and since. Outputs: runs. Errors: none."""
                return list(runs)

            def run_error_lines(self, repo: Any, run: Any) -> Any:
                """Inputs: repository and run. Outputs: errors. Errors: none."""
                return ["bad"]

        def fake_collect(since: Any, window: Any, repos: Any, current: Any) -> Any:
            """Inputs: collection window. Outputs: traces. Errors: none."""
            for repo in repos:
                for run in window.list_runs(repo, since):
                    if run["conclusion"] == "success":
                        continue
                    yield {
                        "workflow": run["name"],
                        "run_link": run["html_url"],
                        "time": prevention.moment(run["created_at"]),
                        "error_lines": ["bad"],
                    }

        issues = []

        def issue(title: Any, body: Any, label: Any) -> Any:
            """Inputs: issue fields. Outputs: fake issue. Errors: none."""
            issues.append((title, body, label))
            return {"number": len(issues), "state": "open", "labels": []}

        with mock.patch.object(prevention.fm, "load_modes", return_value={"m": {}}), \
                mock.patch.object(prevention.fm, "collect", side_effect=fake_collect), \
                mock.patch.object(prevention.fm, "code", return_value="m"), \
                mock.patch.object(prevention.fm, "redact", side_effect=lambda x: x):
            obj = prevention.Prevention.__new__(prevention.Prevention)
            obj.api = Api()
            obj.now = now
            obj.issue = issue
            rows, _ = obj.failures({})
            self.assertEqual(rows, [])
            self.assertEqual(issues, [])

    def test_issue_reopens_repeat_failure_only(self) -> None:
        """Inputs: closed issues. Outputs: none. Errors: AssertionError."""
        requests = []

        class Api:
            def pages(self, repo: Any, path: Any) -> Any:
                """Inputs: repository and path. Outputs: closed issues. Errors: none."""
                return [
                    {"number": 10, "title": "Repeat failure: x", "state": "closed",
                     "labels": [{"name": "codex-ci-fix"}]},
                    {"number": 20, "title": "Red merge: #5", "state": "closed",
                     "labels": [{"name": "codex-ci-fix"}]},
                ]

            def request(self, path: Any, method: Any="POST", **data: Any) -> Any:
                """Inputs: request fields. Outputs: response. Errors: none."""
                requests.append((path, method, data))
                return {}

        obj = prevention.Prevention.__new__(prevention.Prevention)
        obj.api = Api()
        obj.available = {"codex-ci-fix"}
        obj.known = {}
        obj.issue("Repeat failure: x", "", "codex-ci-fix")
        obj.issue("Red merge: #5", "", "codex-ci-fix")
        self.assertIn(("issues/10", "PATCH", {"state": "open"}), requests)
        self.assertFalse(any(path == "issues/20" and method == "PATCH"
                             for path, method, _ in requests))

    def test_queue_ignores_built_taken_job_and_removes_wait(self) -> None:
        """Inputs: built taken job and later waiter. Outputs: none. Errors: AssertionError."""
        merged = {"number": 100, "state": "closed", "merged_at": "2026-12-13T10:00:00Z",
                  "head": {"ref": "codex-ci/10"}}
        requests = []

        class Api:
            def pages(self, repo: Any, path: Any) -> Any:
                """Inputs: repository and path. Outputs: fake records. Errors: none."""
                if path == "pulls?state=all":
                    return [merged]
                if path.endswith("/comments"):
                    return []
                return []

            def request(self, path: Any, method: Any="POST", **data: Any) -> Any:
                """Inputs: request fields. Outputs: response. Errors: none."""
                requests.append((path, method, data))
                return {}

        job10 = {"number": 10, "state": "open", "body": "code/x.py",
                 "labels": [{"name": "codex-ci"}, {"name": "codex-taken"}]}
        job20 = {"number": 20, "state": "open", "body": "code/x.py",
                 "labels": [{"name": "codex-ci"}, {"name": "waits-on-#10"}]}
        obj = prevention.Prevention.__new__(prevention.Prevention)
        obj.api = Api()
        obj.items = {prevention.HOME: []}
        obj.jobs = [job10, job20]
        obj.available = set()
        obj.comments = {}
        obj.queue()
        self.assertTrue(any(path.startswith("issues/20/labels/waits-on-")
                            and method == "DELETE" for path, method, _ in requests))

    def test_close_finished_built_jobs_only(self) -> None:
        """Inputs: built, open, unmerged, and held jobs. Outputs: none. Errors: AssertionError."""
        pulls = [
            {"number": 101, "state": "closed", "merged_at": "2026-12-13T10:00:00Z",
             "head": {"ref": "codex-ci/1"}},
            {"number": 102, "state": "closed", "merged_at": "2026-12-13T10:00:00Z",
             "head": {"ref": "muse/apccs-2"}},
            {"number": 20, "state": "closed", "merged_at": "2026-12-13T10:00:00Z",
             "head": {"ref": "feature"}},
            {"number": 104, "state": "open", "merged_at": None,
             "head": {"ref": "codex-ci/4"}},
            {"number": 105, "state": "closed", "merged_at": None,
             "head": {"ref": "codex-ci/5"}},
            {"number": 106, "state": "closed", "merged_at": "2026-12-13T10:00:00Z",
             "head": {"ref": "codex-ci/6"}},
        ]
        requests = []

        class Api:
            def pages(self, repo: Any, path: Any) -> Any:
                """Inputs: repository and path. Outputs: fake records. Errors: none."""
                if path == "pulls?state=all":
                    return list(pulls)
                if path == "issues/3/comments":
                    return [{"body": "Built <!-- folder-agent-relay:3:built --> in #20"}]
                return []

            def request(self, path: Any, method: Any="POST", **data: Any) -> Any:
                """Inputs: request fields. Outputs: response. Errors: none."""
                requests.append((path, method, data))
                return {}

        jobs = [
            {"number": 1, "state": "open", "labels": [{"name": "codex-ci"}]},
            {"number": 2, "state": "open", "labels": [{"name": "codex-ci"}]},
            {"number": 3, "state": "open", "labels": [{"name": "codex-ci"}]},
            {"number": 4, "state": "open", "labels": [{"name": "codex-ci"}]},
            {"number": 5, "state": "open", "labels": [{"name": "codex-ci"}]},
            {"number": 6, "state": "open", "labels": [{"name": "codex-ci"}, {"name": "hold"}]},
        ]
        obj = prevention.Prevention.__new__(prevention.Prevention)
        obj.api = Api()
        obj.jobs = jobs
        obj.comments = {}
        obj.close_finished()
        comments = [x for x in requests if x[0].endswith("/comments")]
        closed = [x[0] for x in requests if x[1] == "PATCH"]
        self.assertEqual({x[0] for x in comments},
                         {"issues/1/comments", "issues/2/comments", "issues/3/comments"})
        self.assertEqual(set(closed), {"issues/1", "issues/2", "issues/3"})
        self.assertIn({"body": "Done: built as #101, merged 2026-12-13."},
                      [x[2] for x in comments if x[0] == "issues/1/comments"])
        self.assertIn({"body": "Done: built as #102, merged 2026-12-13."},
                      [x[2] for x in comments if x[0] == "issues/2/comments"])
        self.assertIn({"body": "Done: built as #20, merged 2026-12-13."},
                      [x[2] for x in comments if x[0] == "issues/3/comments"])

    def test_reset_keeps_muse_job_without_reader(self) -> None:
        """Inputs: muse job with no reader client. Outputs: none. Errors: AssertionError."""
        requests = []

        class Api:
            repos = (prevention.HOME,)

            def pages(self, repo: Any, path: Any) -> Any:
                """Inputs: repository and path. Outputs: comments. Errors: none."""
                return [{"user": {"login": "github-actions[bot]"},
                         "created_at": "2026-12-17T00:00:00Z",
                         "body": "USAGE: Codex OUT · resets 2026-12-17T01:00:00Z"}]

            def request(self, path: Any, method: Any="POST", **data: Any) -> Any:
                """Inputs: request fields. Outputs: response. Errors: none."""
                requests.append((path, method, data))
                return {}

        obj = prevention.Prevention.__new__(prevention.Prevention)
        obj.api = Api()
        obj.now = datetime(2026, 12, 17, 12, tzinfo=UTC)
        obj.jobs = [{"number": 7, "state": "open", "labels": [{"name": "muse-lane"}]}]
        obj.comments = {}
        obj.reset()
        self.assertEqual(requests, [])
