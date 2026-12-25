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


class AutoMergeV3GuardTests(unittest.TestCase):
    def guard(self, files: list[dict], before: bytes = b"x = 1\n", after: bytes = b"x = 2\n",
              branch: str = "codex-ci/354", head_repo: str = "example/apccs") -> tuple[str, list[str]]:
        """Inputs: Changed files, fake blobs and branch identity.
        Outputs: The evaluated rule name and problems.
        Errors: Invalid fixture metadata raises KeyError.
        """
        from apccs2_automerge_rules import guard_problems
        pull = {"head": {"ref": branch, "repo": {"full_name": head_repo}},
                "changed_files": len(files)}
        return guard_problems(pull, "example/apccs", files,
                              lambda path, new: after if new else before)

    def test_354_builder_can_change_existing_code(self) -> None:
        """Inputs: A builder and an edited source file.
        Outputs: The builder rule allows the edit.
        Errors: Assertions on a policy regression.
        """
        print("Canary check: BUILDER = VERIFIED -> conductor")
        self.assertEqual(self.guard([{"filename": "code/feature.py", "status": "modified"}]),
                         ("Builder change rule", []))

    def test_354_deleted_or_renamed_test_file_is_blocked(self) -> None:
        """Inputs: A deleted or renamed test file.
        Outputs: The missing test file is blocked.
        Errors: Assertions on a policy regression.
        """
        for row in ({"filename": "code/test_feature.py", "status": "removed"},
                    {"filename": "code/feature.py", "previous_filename": "code/test_feature.py",
                     "status": "renamed"}):
            with self.subTest(row=row):
                self.assertIn("test file removed", self.guard([row])[1][0])

    def test_354_removed_test_method_is_blocked_even_if_another_class_keeps_its_name(self) -> None:
        """Inputs: Two tests sharing a method name.
        Outputs: The removed method is blocked by class.
        Errors: Assertions on a policy regression.
        """
        old = b"class A:\n async def test_works(self): pass\nclass B:\n def test_works(self): pass\n"
        new = b"class A: pass\nclass B:\n def test_works(self): pass\n"
        files = [{"filename": "code/test_feature.py", "status": "modified"}]
        self.assertEqual(self.guard(files, old, old + b"\n")[1], [])
        self.assertIn("A.test_works", self.guard(files, old, new)[1][0])

    def test_354_protected_path_and_rename_source_are_blocked(self) -> None:
        """Inputs: Renames from protected paths.
        Outputs: All protected source paths are blocked.
        Errors: Assertions on a policy regression.
        """
        for path in (".github/x", "runner/conductor.yml", "tools/x", "AGENTS.md",
                     "CLAUDE.md", "code/apccs_q1_part2.py", "web/Auth/index", "code/apccs2_conductor.py",
                     "projects/secret-notes", "scripts/token-info"):
            with self.subTest(path=path):
                row = {"filename": "web/ordinary", "previous_filename": path, "status": "renamed"}
                self.assertIn("protected path", self.guard([row])[1][0])

    def test_354_non_builder_and_fork_keep_old_rule(self) -> None:
        """Inputs: A fork and a non-builder branch.
        Outputs: Both branches use append-only checks.
        Errors: Assertions on a policy regression.
        """
        files = [{"filename": "code/feature.py", "status": "modified"}]
        for branch, repo in (("feature", "example/apccs"), ("muse/feature", "fork/apccs")):
            with self.subTest(branch=branch):
                rule, problems = self.guard(files, branch=branch, head_repo=repo)
                self.assertEqual(rule, "Legacy append-only rule")
                self.assertIn("may only grow", problems[0])
                self.assertEqual(self.guard(files, before=b"x = 1", after=b"x = 1\ny = 2",
                                            branch=branch, head_repo=repo)[1], [])


class MainAncestryTests(unittest.TestCase):
    def test_2_newest_test_ancestry(self) -> None:
        """Inputs: Fake PR checks. Outputs: Verdict and update request. Errors: Assertion failures."""
        from unittest.mock import Mock

        github = Mock()
        older = dict(check(rules.TEST_CHECK), id=1, head_sha="old")
        newest = dict(check(rules.TEST_CHECK), id=2, head_sha=HEAD)
        github.pages.side_effect = [[{"filename": "code/feature.py"}], [newest, older], [], []]
        github.request.side_effect = [{"sha": SQUASH}, {"status": "diverged"}, {}]
        with patch.object(rules, "guard_check", return_value=check(rules.GUARD_CHECK)):
            reason = rules.merge_problem(github, dict(PULL, merge_commit_sha=None))
        self.assertEqual(reason, "behind main")
        github.request.assert_called_with("GET", f"compare/{SQUASH}...{HEAD}?per_page=1")
        rules.waiting_card(github, 42, reason, True)
        self.assertEqual(github.request.call_count, 2)
        rules.waiting_card(github, 42, reason, False)
        github.request.assert_called_with("PUT", "pulls/42/update-branch", {})
        github.pages.side_effect = [[older, newest], []]
        github.request.side_effect = [{"sha": SQUASH}, {"status": "ahead"}]
        checks = rules.latest_checks(github, dict(PULL, merge_commit_sha=None))
        self.assertIsNone(rules.check_problem(checks, check(rules.GUARD_CHECK)))


class ApprovedBotListTests(unittest.TestCase):
    """Owner, 25 Dec 2026: approved bots merge through the gate."""

    def problem(self, ref: str, draft: bool = False) -> str | None:
        """Inputs: A made-up head branch and draft flag.
        Outputs: The gate's metadata blocker, or None.
        Errors: None.
        """
        pull = copy.deepcopy(PULL)
        pull["head"]["ref"] = ref
        pull["draft"] = draft
        return rules.pull_problem(pull, REPO, stop=None, profile="owner", merged_today=0)

    def test_approved_bots_pass_metadata(self) -> None:
        """Inputs: Each approved bot prefix.
        Outputs: Assertions that the metadata check passes.
        Errors: Assertions fail on a regression.
        """
        for prefix in ("codex-ci/", "codex/", "muse/", "chatgpt/", "copilot/", "hermes/", "factory/", "claude/"):
            self.assertIsNone(self.problem(prefix + "job-1"), prefix)

    def test_unknown_branches_wait(self) -> None:
        """Inputs: Branches outside the approved list.
        Outputs: Assertions that each one waits.
        Errors: Assertions fail on a regression.
        """
        self.assertIsNotNone(self.problem("feature/x"))
        self.assertIsNotNone(self.problem("chatgptx/job"))

    def test_draft_still_waits(self) -> None:
        """Inputs: An approved bot's draft pull request.
        Outputs: An assertion that drafts wait.
        Errors: Assertions fail on a regression.
        """
        self.assertIn("draft", self.problem("muse/job-1", draft=True))

if __name__ == "__main__":
    unittest.main()
