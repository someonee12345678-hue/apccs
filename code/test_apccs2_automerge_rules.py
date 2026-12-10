"""Inputs: Made-up GitHub PRs, checks and responses.
Outputs: Auto-merge test results and the batch canary.
Errors: The test runner exits nonzero on mismatched behavior.
"""

import copy
import unittest
from unittest.mock import patch

import apccs2_automerge_rules as rules


REPO = "example/project"
HEAD = "a" * 40
SQUASH = "b" * 40
PULL = {
    "number": 42, "title": "Build feature", "body": "This replaces #23, #25.",
    "state": "open", "base": {"ref": "main"},
    "head": {"ref": "codex-ci/sample", "sha": HEAD, "repo": {"full_name": REPO}},
    "draft": False, "labels": [], "mergeable": True, "mergeable_state": "clean",
    "changed_files": 1,
}


def check(name: str, conclusion: str = "success", status: str = "completed", title: str = "") -> dict:
    """Inputs: A check name, conclusion, status and optional verdict title.
    Outputs: A made-up GitHub Actions check.
    Errors: None.
    """
    return {"name": name, "status": status, "conclusion": conclusion, "output": {"title": title},
            "app": {"slug": "github-actions"}}


class TestAutoMerge(unittest.TestCase):
    def __init__(self, method_name: str = "runTest") -> None:
        super().__init__(method_name)
        self.pull = copy.deepcopy(PULL)
        self.tests = check(rules.TEST_CHECK)
        self.guard = check(rules.GUARD_CHECK)

    def metadata(self, **kwargs: str | int | None) -> str | None:
        """Inputs: Repository control overrides for the default PR fixture.
        Outputs: A blocking reason or None.
        Errors: None for the fixture.
        """
        return rules.pull_problem(self.pull, REPO, **(
            {"stop": None, "profile": "owner", "merged_today": 0} | kwargs))

    def test_339_builder_branch_and_fork(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for allowed builder branches and fork rejection.
        Errors: Assertions fail on a regression.
        """
        print("Canary check: Auto-merge v2")
        for prefix in rules.BUILDERS:
            self.pull["head"]["ref"] = prefix + "sample"
            self.assertIsNone(self.metadata())
        self.pull["head"]["ref"] = "feature/sample"
        self.assertIn("outside", self.metadata())
        self.pull["head"]["ref"] = "codex-ci/sample"
        self.pull["head"]["repo"]["full_name"] = "example/fork"
        self.assertIn("fork", self.metadata())

    def test_339_required_checks_green_missing_or_red(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for green, absent and failed required checks.
        Errors: Assertions fail on a regression.
        """
        self.assertIsNone(rules.check_problem([self.tests], self.guard))
        self.assertIn("has not run", rules.check_problem([], self.guard))
        self.assertIn("has not run", rules.check_problem([self.tests], None))
        self.tests["conclusion"] = "failure"
        self.assertIn("failure", rules.check_problem([self.tests], self.guard))
        self.tests["conclusion"] = "success"
        self.guard["conclusion"] = "startup_failure"
        self.assertIn("startup_failure", rules.check_problem([self.tests], self.guard))

    def test_339_other_checks_finished(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for completion and accepted conclusions for other checks.
        Errors: Assertions fail on a regression.
        """
        for conclusion in ("success", "neutral", "skipped"):
            self.assertIsNone(rules.check_problem([self.tests, check("Lint", conclusion)], self.guard))
        for conclusion in ("failure", "cancelled", "timed_out", "action_required"):
            self.assertEqual(f"Lint concluded {conclusion}",
                             rules.check_problem([self.tests, check("Lint", conclusion)], self.guard))
        self.assertEqual("Lint is in_progress", rules.check_problem(
            [self.tests, check("Lint", status="in_progress")], self.guard))

    def test_339_fix_it_verdict(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for optional Fix-it verification and recognized verdicts.
        Errors: Assertions fail on a regression.
        """
        self.assertIsNone(rules.check_problem(
            [self.tests, check("Fix-it verification", "skipped")], self.guard))
        for title in ("fixed", "Nothing to fix"):
            self.assertIsNone(rules.check_problem(
                [self.tests, check("Fix-it verification", title=title)], self.guard))
        for title in ("", "still broken"):
            self.assertIn("Fix-it verification", rules.check_problem(
                [self.tests, check("Fix-it verification", title=title)], self.guard))

    def test_339_protected_paths(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for protected locations and sensitive path names.
        Errors: Assertions fail on a regression.
        """
        self.assertFalse(rules.protected_path("code/apccs2_feature.py"))
        for path in (".github/workflows/test.yml", "runner/deploy.yml", "AGENTS.md", "CLAUDE.md",
                     "code/apccs_core.py", "code/test_apccs_core.py", "code/apccs_q1_part2.py",
                     "code/apccs_q1_part3.py", "code/apccs2_automerge_rules.py", "code/Secrets.py",
                     "data/apiToken.txt", "docs/auth/guide.md"):
            with self.subTest(path=path):
                self.assertTrue(rules.protected_path(path))

    def test_339_rename_out_of_protected_path_is_blocked(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for protection for a renamed file's previous path.
        Errors: Assertions fail on a regression.
        """
        github = unittest.mock.Mock()
        github.pages.return_value = [{"filename": "docs/renamed.yml",
                                      "previous_filename": "runner/old.yml"}]
        self.assertEqual("protected path `runner/old.yml`", rules.merge_problem(github, self.pull))

    def test_339_draft_and_hold(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for draft and hold-label decisions.
        Errors: Assertions fail on a regression.
        """
        self.assertIsNone(self.metadata())
        self.pull["draft"] = True
        self.assertIn("draft", self.metadata())
        self.pull["draft"] = False
        self.pull["labels"] = [{"name": "Hold"}]
        self.assertIn("Hold label", self.metadata())

    def test_339_stop_kid_and_cap(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for STOP, kid profile and the daily cap.
        Errors: Assertions fail on a regression.
        """
        self.assertIsNone(self.metadata(merged_today=14))
        self.assertEqual("STOP issue #9 is open", self.metadata(stop="STOP issue #9 is open"))
        self.assertIn("profile is kid", self.metadata(profile="kid"))
        self.assertIn("cap of 15", self.metadata(merged_today=15))
        self.assertIn("cap of 2", self.metadata(merged_today=2, cap=2))

    def test_339_stop_issue_and_file(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for STOP issue and STOP file lookup.
        Errors: Assertions fail on a regression.
        """
        github = unittest.mock.Mock()
        github.pages.return_value = [{"title": "STOP", "number": 9}]
        self.assertEqual("STOP issue #9 is open", rules.stop_reason(github))
        github.pages.return_value = [{"title": "STOP", "number": 9, "pull_request": {}}]
        github.request.return_value = {"path": "STOP"}
        self.assertEqual("a STOP file is on main", rules.stop_reason(github))
        github.request.return_value = None
        self.assertIsNone(rules.stop_reason(github))

    def test_339_replaced_prs_parse_close_and_skip(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for replacement declarations and closing comments.
        Errors: Assertions fail on a regression.
        """
        self.pull["title"] = "Replaces #22"
        self.pull["body"] = "replaces #23, #25, #25, #42, #27, #28"
        self.assertEqual([22, 23, 25, 27, 28], rules.replaced_prs(self.pull))
        writes = []

        def request(method: str, path: str, body: dict | None = None, **options: bool) -> dict | None:
            """Inputs: A request method, path and optional JSON fixture.
            Outputs: A made-up issue or a recorded write.
            Errors: Unknown fixture paths raise KeyError.
            """
            if method == "GET":
                return {
                    "issues/22": None, "issues/23": {"state": "open", "pull_request": {}},
                    "issues/25": {"state": "open"}, "issues/27": {"state": "closed", "pull_request": {}},
                    "issues/28": {"state": "open", "pull_request": {}},
                }[path]
            writes.append((method, path, body))
            return None

        github = unittest.mock.Mock()
        github.request.side_effect = request
        rules.close_replaced(self.pull, github)
        for index, number in enumerate((23, 28)):
            method, path, body = writes[2 * index]
            self.assertEqual(("POST", f"issues/{number}/comments"), (method, path))
            self.assertIn("merged PR #42", body["body"])
            self.assertEqual(("PATCH", f"pulls/{number}", {"state": "closed"}), writes[2 * index + 1])
        self.assertEqual(4, len(writes))

    def test_339_guard_ignores_stale_heads_and_other_prs(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for guard binding to the current head and PR.
        Errors: Assertions fail on a regression.
        """
        github = unittest.mock.Mock()
        github.pages.return_value = [
            {"id": 3, "display_title": f"APCCS guard for PR #42 at {SQUASH}"},
            {"id": 4, "display_title": f"APCCS guard for PR #99 at {HEAD}"},
        ]
        self.assertIsNone(rules.guard_check(github, self.pull))
        github.pages.return_value.append(
            {"id": 1, "display_title": f"APCCS guard for PR #42 at {HEAD}", "conclusion": "success"})
        self.assertEqual("success", rules.guard_check(github, self.pull)["conclusion"])

    def test_339_gate_squashes_only_after_checks_and_comments(self) -> None:
        """Inputs: Made-up PR and GitHub state.
        Outputs: Assertions for waiting cards, dry runs, squash merges and follow-ups.
        Errors: Assertions fail on a regression.
        """
        class FakeGitHub:
            def __init__(self):
                self.writes = []

            def pages(self, path: str, key: str | None = None) -> list[dict]:
                """Inputs: A listing path and optional response key.
                Outputs: Fixture pages for the gate.
                Errors: None.
                """
                if path.startswith("pulls?"):
                    return [PULL]
                if path.startswith("actions/workflows/apccs-guard"):
                    return [{"id": 1, "display_title": f"APCCS guard for PR #42 at {HEAD}",
                             "status": "completed", "conclusion": "success"}]
                if path.startswith("pulls/42/files"):
                    return [{"filename": "code/apccs2_feature.py"}]
                if "/check-runs" in path:
                    return [self.test_result]
                return []

            def request(self, method: str, path: str, body: dict | None = None,
                        **options: bool) -> dict | None:
                """Inputs: A request method, path and optional JSON fixture.
                Outputs: Fixture reads and a merge receipt, with writes recorded.
                Errors: None.
                """
                if method == "GET":
                    if path == "pulls/42":
                        return copy.deepcopy(PULL)
                    if path in {"issues/23", "issues/25"}:
                        return {"state": "open", "pull_request": {}}
                    return None
                self.writes.append((method, path, body))
                if method == "PUT":
                    return {"merged": True, "sha": SQUASH}
                return None

        for conclusion, dry_run in (("failure", "no"), ("success", "yes"), ("success", "no")):
            github = FakeGitHub()
            github.test_result = check(rules.TEST_CHECK, conclusion)
            with patch.object(rules, "GitHub", return_value=github), patch.dict(
                rules.os.environ, {"GITHUB_REPOSITORY": REPO, "DRY_RUN": dry_run,
                                   "APCCS_PROFILE": "owner", "APCCS_AUTO_MERGE_CAP": "15"},
            ):
                rules.main()
            if dry_run == "yes":
                self.assertEqual([], github.writes)
            elif conclusion == "failure":
                self.assertEqual(1, len(github.writes))
                self.assertIn("Waiting for you", github.writes[0][2]["body"])
                self.assertIn("concluded failure", github.writes[0][2]["body"])
            else:
                self.assertEqual(("PUT", "pulls/42/merge"), github.writes[0][:2])
                self.assertEqual("squash", github.writes[0][2]["merge_method"])
                self.assertEqual(HEAD, github.writes[0][2]["sha"])
                self.assertIn(f"git revert {SQUASH}", github.writes[1][2]["body"])
                self.assertIn(("PATCH", "pulls/23", {"state": "closed"}), github.writes)
                self.assertIn(("PATCH", "pulls/25", {"state": "closed"}), github.writes)


if __name__ == "__main__":
    unittest.main()
