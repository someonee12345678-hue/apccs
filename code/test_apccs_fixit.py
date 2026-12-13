"""Inputs: Synthetic workflow logs and in-memory GitHub fixtures.

Outputs: Results for the deterministic Fix-it sweep.
Errors: Failed assertions report the broken behaviour.
"""

from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import Mock

import apccs2_fixit as fixit
from apccs2_mission_bots import load_workers, route_task

NOW = datetime(2026, 12, 10, 15, tzinfo=timezone.utc)


class FakeGitHub:
    def __init__(self):
        self.issues = {}
        self.comments = {}
        self.commands = []
        self.branch = False
        self.write_access = True
        self.pulls = []
        self.labels = set()

    def can_mutate(self, repo: str) -> bool:
        """Inputs: Repository name. Outputs: Whether this client can attempt a mutation.
        Errors: none.
        """
        return self.write_access

    def access(self, repo: str) -> tuple[dict, None]:
        """Inputs: Repository name. Outputs: Metadata and read credential for private repos.
        Errors: API errors propagate.
        """
        return {"private": False, "default_branch": "main"}, None

    def pages(self, path: str, *args: str, **kwargs: object) -> object:
        """Inputs: REST path and optional array key. Outputs: Items from all response pages.
        Errors: API or JSON errors propagate.
        """
        if "/pulls?" in path:
            return iter(self.pulls)
        if path.endswith("issues?state=all"):
            return iter(self.issues.values())
        if path.endswith("/comments"):
            return iter(self.comments.values())
        raise AssertionError(path)

    def api(self, path: str, *, method: str="GET", data: dict | None=None) -> dict:
        """Inputs: REST path, method and optional payload. Outputs: Decoded response.
        Errors: GitHubError or invalid JSON.
        """
        if path.endswith("/labels") and method == "POST":
            self.labels.add(data["name"])
            return data
        if "/labels/" in path:
            if path.rsplit("/", 1)[1] not in self.labels:
                raise fixit.GitHubError("404")
            return {}
        if path.endswith("/issues") and method == "POST":
            number = len(self.issues) + 1
            issue = dict(data, number=number, html_url=f"https://github.com/{fixit.HOME_REPO}/issues/{number}")
            self.issues[number] = issue
            return issue
        if "/git/ref/heads/" in path:
            if not self.branch:
                raise fixit.GitHubError("404")
            return {}
        if path.endswith("/pulls") and method == "POST":
            pull = dict(data, html_url="https://github.com/example/demo/pull/9")
            self.pulls.append(pull)
            return pull
        if "/issues/comments/" in path and method == "PATCH":
            comment = self.comments[int(path.rsplit("/", 1)[1])]
            comment.update(data)
            return comment
        if path.endswith("/comments") and method == "POST":
            number = len(self.comments) + 1
            comment = dict(data, id=number)
            self.comments[number] = comment
            return comment
        if path.endswith("/issues/42"):
            return {"body": f"Repository: {fixit.HOME_REPO}"}
        raise AssertionError((path, method))

    def gh(self, *args: str) -> None:
        """Inputs: GitHub CLI arguments and optional request data. Outputs: Command output.
        Errors: GitHubError on rejection or timeout.
        """
        self.commands.append(args)


def failure(ident: int | None, text: str, *, conclusion: str="failure", branch: str="", pull: int | None=None, issue: int | None=None, repo: str="apccs") -> dict:
    """Inputs: Synthetic run and log evidence. Outputs: Classified failure fixture.
    Errors: Invalid fixture fields raise.
    """
    run = {"id": ident, "name": "CI", "html_url": f"https://github.com/example/demo/actions/runs/{ident}",
           "updated_at": NOW.isoformat(), "conclusion": conclusion}
    return fixit.entry(repo, run, "Tests", fixit.log_lines(text), branch=branch, pull=pull, issue=issue)


class FixitTests(unittest.TestCase):
    def __init__(self, method_name: str) -> None:
        super().__init__(method_name)
        self.github = FakeGitHub()
        self.ledger = fixit.Ledger(self.github).load(create=True)
        self.settings = fixit.registry()

    def apply(self, *items: dict, now: datetime=NOW, totals: dict | None=None, profile: str="owner") -> dict:
        """Inputs: Fixture failures and optional lane totals. Outputs: Updated fixture ledger.
        Errors: Test fails on unexpected action.
        """
        return fixit.apply_sweep(self.github, self.ledger, now, profile, self.settings,
                                 (items, {"apccs": "checked"}, totals or {}, []))

    def test_1_signature_strips_timestamp_hash_and_ids(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 1 signature strips timestamp hash and ids verification.
        Errors: Failed assertions.
        """
        print("Canary check: Fix-it")
        before = fixit.log_lines("tests\tstep\t2026-12-10T15:02:09Z HTTP 502 request ID abc-123 hash 1234abcd after 8 seconds")
        after = fixit.log_lines("tests\tstep\t2026-12-10T16:11:35Z HTTP 502 request ID def-456 hash 9876abcd after 12 seconds")
        self.assertEqual(fixit.signature("CI", "Tests", before), fixit.signature("CI", "Tests", after))
        self.assertNotEqual(fixit.signature("CI", "Other job", before), fixit.signature("CI", "Tests", before))
        self.assertNotEqual(fixit.signature("CI", "Tests", ["HTTP 502"]), fixit.signature("CI", "Tests", ["HTTP 503"]))

    def test_2_fixture_classes(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 2 fixture classes verification.
        Errors: Failed assertions.
        """
        fixtures = (
            ("failure", "HTTP 503", "transient"),
            ("failure", "Server Error", "transient"),
            ("failure", "connection reset by peer", "transient"),
            ("failure", "USAGE: Codex OUT · resets 2026-12-10T16:30:00Z", "usage"),
            ("failure", "Codex sign-in expired", "sign-in"),
            ("failure", "Phone job refused", "phone-refused"),
            ("failure", "Termux switch off", "termux-off"),
            ("timed_out", "AI review timed out", "review-timeout"),
            ("startup_failure", "", "startup_failure"),
            ("failure", "FAIL: test_demo (test_module.Case.test_demo)", "test-failure"),
            ("failure", "FAILED code/test_one.py::Case::test_demo", "test-failure"),
            ("failure", "could not find fixture", "unknown"),
        )
        for conclusion, log, expected in fixtures:
            with self.subTest(log=log):
                self.assertEqual(fixit.classify(conclusion, fixit.log_lines(log))[0], expected)
        self.assertEqual(fixit.classify("failure", ["HTTP 403", "test logs"])[0], "unknown")

    def test_2_one_rerun_per_signature_across_runs_and_reloads(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 2 one rerun per signature across runs and reloads verification.
        Errors: Failed assertions.
        """
        one = failure(9001, "HTTP 502 request id xyz")
        two = failure(9002, "HTTP 502 request id abc")
        self.apply(one)
        self.ledger = fixit.Ledger(self.github).load()
        data = self.apply(one, two)
        self.assertEqual(len(self.github.commands), 1)
        self.assertIn("--failed", self.github.commands[0])
        card = next(iter(data["failures"].values()))
        self.assertEqual(card["count"], 2)
        self.assertIn("already attempted", card["result"])

    def test_2_no_rerun_for_mixed_job_failures(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 2 no rerun for mixed job failures verification.
        Errors: Failed assertions.
        """
        self.apply(failure(9001, "HTTP 502"), failure(9001, "Phone job refused"))
        self.assertEqual(self.github.commands, [])

    def test_2_cap_and_usage_prevent_auto_fixes(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 2 cap and usage prevent auto fixes verification.
        Errors: Failed assertions.
        """
        transient = failure(9001, "HTTP 502", repo="Opencode-")
        data = self.apply(transient, totals={"opencode": 60})
        self.assertFalse(self.github.commands)
        self.assertIn("cap reached", next(iter(data["failures"].values()))["result"])
        self.assertIn("daily-cap", [card["class"] for card in fixit.snapshot(
            data, NOW, "owner", self.settings)["failures"]])
        codex = failure(9002, "HTTP 503", branch="codex-ci/5")
        usage = failure(9003, "USAGE: Codex OUT · resets 2026-12-10T16:30:00Z")
        self.apply(codex, usage)
        self.assertFalse(self.github.commands)
        self.apply(codex, now=NOW + timedelta(hours=2))
        self.assertEqual(len(self.github.commands), 1)

    def test_2_one_test_fix_per_pr_then_owner_card(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 2 one test fix per pr then owner card verification.
        Errors: Failed assertions.
        """
        item = failure(9001, "FAILED code/test_demo.py::test_demo", branch="opencode/101", pull=5)
        self.apply(item)
        issue = self.github.issues[2]
        self.assertEqual(issue["title"], "Fix: apccs#5 code/test_demo.py::test_demo")
        self.assertIn("Branch: ", issue["body"])
        self.apply(item)
        self.assertEqual(len(self.github.issues), 2)
        head = "a" * 40
        again = dict(item, run=9002, head=head)
        self.apply(again)
        self.assertEqual(len(self.github.issues), 2)
        self.github.comments[2] = {"id": 2, "body": f"Fix complete: {head}",
                                   "created_at": NOW.isoformat(), "user": {"type": "Bot"}}
        data = self.apply(again)
        self.assertEqual(len(self.github.issues), 2)
        self.assertIn("same tests failed again", next(iter(data["failures"].values()))["result"])
        self.apply(dict(again, pr=6))
        self.assertEqual(len(self.github.issues), 3)

    def test_2_recovers_existing_branch_as_draft_only_once(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 2 recovers existing branch as draft only once verification.
        Errors: Failed assertions.
        """
        item = failure(None, "Issue #42 failed", issue=42)
        self.apply(item)
        self.assertEqual(self.github.pulls, [])
        self.github.branch = True
        self.apply(item)
        self.apply(item)
        self.assertEqual(len(self.github.pulls), 1)
        self.assertTrue(self.github.pulls[0]["draft"])
        self.assertIn("Draft PR:", self.github.comments[2]["body"])

    def test_2_unknown_card_limits_logs_and_redacts(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 2 unknown card limits logs and redacts verification.
        Errors: Failed assertions.
        """
        item = failure(1234, "token=example-fake\n" + "\n".join(f"line {i}" for i in range(60)))
        data = self.apply(item)
        logs = next(iter(data["failures"].values()))["logs"].splitlines()
        self.assertEqual(len(logs), 30)
        self.assertNotIn("example-fake", logs[0])

    def test_3_single_comment_updated_and_bad_data_fails_closed(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 3 single comment updated and bad data fails closed verification.
        Errors: Failed assertions.
        """
        self.apply(failure(1, "HTTP 503"))
        self.ledger = fixit.Ledger(self.github).load()
        self.apply(failure(2, "AI review timed out"))
        self.assertEqual(len(self.github.comments), 1)
        body = self.github.comments[1]["body"]
        self.assertEqual(len(json.loads(body[len(fixit.MARKER):])["failures"]), 2)
        self.github.comments[1]["body"] = fixit.MARKER + "broken"
        with self.assertRaises(ValueError):
            fixit.Ledger(self.github).load()

    def test_4_kid_profile_excludes_plan_lanes_and_rejects_unknown_profile(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 4 kid profile excludes plan lanes and rejects unknown profile verification.
        Errors: Failed assertions.
        """
        workers = [worker for worker in load_workers() if worker["id"] == "codex"]
        self.assertEqual(route_task(workers, "test", NOW)["worker"], "codex")
        self.assertIsNone(route_task(workers, "test", NOW, profile="kid")["worker"])
        self.assertFalse(fixit.profile_settings("kid", self.settings)["allow_merges"])
        with self.assertRaises(ValueError):
            route_task(workers, "test", NOW, profile="unknown")

    def test_4_cost_parser_counts_total_and_rejects_unrelated_comments(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 4 cost parser counts total and rejects unrelated comments verification.
        Errors: Failed assertions.
        """
        self.assertEqual(fixit.tokens("Draft PR: demo\nTokens: 1,200"), 1200)
        self.assertEqual(fixit.tokens("Draft PR: demo\nTokens: input=100 output=40"), 140)
        self.assertEqual(fixit.tokens("Draft PR: demo\nTokens: input=100 output=40 total=140"), 140)
        self.assertIsNone(fixit.tokens("Tokens: 900"))

    def test_5_hosted_writer_defers_cross_repo_rerun(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 5 hosted writer defers cross repo rerun verification.
        Errors: Failed assertions.
        """
        item = failure(9001, "HTTP 502", repo="Opencode-")
        self.github.write_access = False
        self.apply(item)
        self.assertFalse(self.github.commands)
        self.github.write_access = True
        self.apply(item)
        self.assertEqual(len(self.github.commands), 1)

    def test_5_private_repo_access_is_optional(self) -> None:
        """Inputs: Synthetic GitHub fixtures. Outputs: In-memory 5 private repo access is optional verification.
        Errors: Failed assertions.
        """
        github = fixit.GitHub(scheduled=True)
        github.private_token = None
        github.api = Mock(side_effect=fixit.GitHubError("404"))
        self.assertEqual(github.access("uclrcde"), (None, None))
        github.private_token = "fake"
        metadata = {"private": True}
        github.api.side_effect = [fixit.GitHubError("404"), metadata]
        self.assertEqual(github.access("uclrcde"), (metadata, "fake"))
        self.assertEqual(github.api.call_args.kwargs, {"token": "fake"})



class GitHubDiagnosticsTests(unittest.TestCase):
    def test_396_cli_diagnostics(self) -> None:
        """Inputs: Offline fixtures. Outputs: Checks cli diagnostics. Errors: Assertion failures."""
        from unittest.mock import patch
        client = fixit.GitHub()
        with patch("apccs2_fixit.subprocess.run") as run:
            run.return_value = Mock(returncode=0, stdout="ok")
            self.assertEqual(client.gh("api", "graphql"), "ok")
            message = "revert refused " + "x" * 310
            run.return_value = Mock(returncode=1, stderr=message, stdout="")
            with self.assertRaises(fixit.GitHubError) as caught:
                client.api("graphql")
            self.assertEqual(str(caught.exception), message[:300])
            run.return_value.stderr = "missing (HTTP 404)"
            with self.assertRaisesRegex(fixit.GitHubError, "^404$"):
                client.api("repos/example/repo")

if __name__ == "__main__":
    unittest.main()
