"""Inputs: Synthetic work requests, pull requests and judge replies.
Outputs: Assertions for completion verdicts and integration behavior.
Errors: Failed assertions.
"""

import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from apccs2_donecheck import (
    assess_pull, check, follow_up_body, issue_number, parent_digest, parse_items, summarize_comments,
)


INTAKE = """Why:
The folder watcher sends too many notices.

Do:
1. Add a 60 s gap.
2. Add hourly and daily caps.
3. Add learned caps.
4. Add the counter.
5. Add settings.

Checks:
- Add gap tests.
"""


def pull(*files: dict, body: str = "") -> dict:
    """Inputs: File diffs and description. Outputs: PR fixture. Errors: None."""
    return {"body": body, "title": "Codex: Folder watcher", "files": list(files)}


def changed(path: str, *lines: str) -> dict:
    """Inputs: Path and lines. Outputs: Added diff fixture. Errors: None."""
    return {"filename": path, "patch": "\n".join("+" + line for line in lines)}


GAP = changed("code/folder.py", "gap_60_s = 60")
GAP_TEST = changed("code/test_folder.py", "def test_gap(self):", "    self.assertEqual(gap_60_s, 60)")


class DoneCheckTests(unittest.TestCase):
    def test_1_gap_only(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify gap only.
        Errors: Failed assertions.
        """
        result = check(INTAKE, pull(GAP, GAP_TEST, body="Hourly and daily caps, learned caps, counter and settings"))
        self.assertEqual(result["verdict"], "partial")
        self.assertEqual(result["missing"], parse_items(INTAKE)[1:5])

    def test_1_empty_and_bad_input(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify empty and bad input.
        Errors: Failed assertions.
        """
        self.assertEqual(check(INTAKE, pull())["verdict"], "failed")
        with self.assertRaises(ValueError):
            check(INTAKE, pull("malformed file"))

    def test_1_complete(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify complete.
        Errors: Failed assertions.
        """
        print("Canary check: DONE = EVIDENCE -> compass")
        features = changed("code/limits.py", "hourly_cap = 4", "daily_cap = 20",
                           "learned_cap = 2", "counter = 0", "settings = {}")
        result = check(INTAKE, pull(GAP, GAP_TEST, features))
        self.assertEqual((result["verdict"], result["score"], result["missing"]), ("complete", 1, []))

    def test_1_docs_only(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify docs only.
        Errors: Failed assertions.
        """
        docs = changed("docs/folder.md", *parse_items(INTAKE))
        result = check(INTAKE, pull(docs))
        self.assertEqual(result["verdict"], "partial")
        self.assertIn("Only documentation changed", result["reason"])

    def test_1_requires_real_test_and_version_change(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify requires real test and version change.
        Errors: Failed assertions.
        """
        intake = "Do:\n1. Bump the version to 2.0.\nChecks:\n- Add gap tests."
        version = {"filename": "config.toml", "patch": '-version = "1.9"\n+version = "2.0"'}
        empty_test = changed("test_folder.py", "def test_gap(self):", "    pass")
        self.assertEqual(check(intake, pull(version, GAP_TEST))["verdict"], "complete")
        self.assertEqual(check(intake, pull(version, empty_test))["verdict"], "partial")
        version["patch"] = '+version = "2.0"'
        self.assertEqual(check(intake, pull(version, GAP_TEST))["verdict"], "partial")

    def test_1_paths_title_and_runner_notice(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify paths title and runner notice.
        Errors: Failed assertions.
        """
        intake = 'Do:\n1. Add models.json and runner/build.yml.\nChecks:\n- The title starts with "Codex:".'
        files = (changed("models.json", "{}"), changed("runner/build.yml", "name: Build"))
        self.assertEqual(check(intake, pull(*files))["verdict"], "partial")
        self.assertEqual(check(intake, pull(*files, body="Staged runner/build.yml"))["verdict"], "complete")
        self.assertEqual(check(intake, pull(files[0]))["verdict"], "partial")

    def test_1_judge_can_only_lower_verdict(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify judge can only lower verdict.
        Errors: Failed assertions.
        """
        intake = "Do:\n1. Add a 60 s gap."
        judge = Mock(return_value={"items": ["partial"], "probabilities": {"pass": .1, "partial": .8, "fail": .1}})
        pr = pull(GAP, body="Includes the gap.\npassword = omitted-from-judge")
        self.assertEqual(check(intake, pr)["verdict"], "complete")
        self.assertEqual(check(intake, pr, judge=judge)["missing"], parse_items(intake))
        self.assertEqual(check(intake, pr, judge=judge)["verdict"], "partial")
        self.assertNotIn("omitted-from-judge", str(judge.call_args))
        judge.return_value = {"items": ["done"], "probabilities": {"pass": 1, "partial": 0, "fail": 0}}
        self.assertEqual(check(intake, pull(changed("docs/folder.md")), judge=judge)["verdict"], "partial")
        judge.return_value = {"items": [], "probabilities": {}}
        self.assertEqual(check(intake, pr, judge=judge)["verdict"], "complete")

    def test_2_follow_up_only_has_missing_work(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify follow up only has missing work.
        Errors: Failed assertions.
        """
        result = check(INTAKE, pull(GAP, GAP_TEST))
        body = follow_up_body(result, "codex-ci/12")
        self.assertIn("git merge origin/codex-ci/12", body)
        self.assertEqual(parse_items(body), result["missing"])
        with self.assertRaises(ValueError):
            follow_up_body(result, "branch; invalid")
        self.assertIsNone(issue_number({"head": {"ref": "codex-ci/12"}, "body": "Closes #13"}))

    def test_2_one_comment_and_one_repair(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify one comment and one repair.
        Errors: Failed assertions.
        """
        github = Mock()
        comments, issues = [], []

        def request(method: str, path: str, body: dict | None = None, **kwargs: object) -> dict | None:
            """Inputs: Mock API call. Outputs: An issue or write record. Errors: None."""
            if (method, path) == ("GET", "issues/12"):
                return {"author_association": "OWNER", "body": INTAKE}
            if method == "GET":
                return {"name": "codex-ci-fix"}
            row = dict(body, id=1, user={"login": "github-actions[bot]"})
            (issues if path == "issues" else comments).append(row)

        github.request.side_effect = request
        github.pages.side_effect = lambda path: comments if path.startswith("issues/5/") else issues
        pr = dict(pull(GAP, GAP_TEST), number=5, head={"ref": "codex-ci/12", "sha": "a" * 40})
        for _ in range(2):
            self.assertEqual(assess_pull(github, "example/project", pr, pr["files"])["verdict"], "partial")
        self.assertEqual((len(comments), len(issues)), (1, 1))
        self.assertIn("| Item | Found | Evidence |", comments[0]["body"])
        self.assertEqual(parse_items(issues[0]["body"])[:4], parse_items(INTAKE)[1:5])
        summary = summarize_comments(comments, datetime.now(timezone.utc))
        self.assertEqual(summary["counts"]["partial"], 1)
        self.assertEqual(summarize_comments(comments, datetime.now(timezone.utc), kid=True)["still_to_do"], [])

    def test_2_gate_filters_incomplete_and_refuses_changed_metadata(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify gate filters incomplete and refuses changed metadata.
        Errors: Failed assertions.
        """
        from apccs2_automerge_rules import GitHubError, _DoneCheckMergeClient

        repo = "example/project"
        github = Mock()
        active_pull = {
            "number": 5, "state": "open", "title": "Codex: Example",
            "base": {"ref": "main", "sha": "a" * 40},
            "head": {"ref": "codex-ci/12", "sha": "b" * 40, "repo": {"full_name": repo}},
        }
        github.pages.side_effect = lambda path, *args: (
            [{"number": 5}] if path.startswith("pulls?") else [GAP] if "/files?" in path else [])
        github.request.side_effect = lambda method, path, *args, **kwargs: (
            dict(active_pull) if path == "pulls/5" else None)
        assess = Mock(return_value={"verdict": "partial", "reason": "Missing caps"})
        client = _DoneCheckMergeClient(github, repo, assess, True)
        listing = "pulls?state=open&base=main&per_page=100"
        self.assertEqual(client.pages(listing), [])
        assess.return_value = {"verdict": "complete", "reason": "Found caps"}
        self.assertEqual(client.pages(listing), [{"number": 5}])
        active_pull["body"] = "Edited evidence"
        with self.assertRaises(GitHubError):
            client.request("PUT", "pulls/5/merge", {"sha": "b" * 40})

    def test_1_nested_requirements_keep_the_missing_item(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify nested requirements keep the missing item.
        Errors: Failed assertions.
        """
        intake = "Do:\n1. Implement limits:\n   - Add a 60 s gap.\n   - Add hourly caps."
        self.assertEqual(check(intake, pull(GAP))["missing"], ["Add hourly caps."])


    def test_3_kid_digest(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify kid digest.
        Errors: Failed assertions.
        """
        result = check(INTAKE, pull(GAP, GAP_TEST))
        self.assertEqual(parent_digest(result), "Still to do\n" + "\n".join("- " + item for item in result["missing"]))
        self.assertEqual(parent_digest(check(INTAKE, pull())), "")

    def test_4_partial_work_trips_only_its_lane(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Verify partial work trips only its lane.
        Errors: Failed assertions.
        """
        from apccs2_donecheck import lane_summary

        now = datetime.now(timezone.utc)
        partial = check(INTAKE, pull(GAP, GAP_TEST))
        complete = check("Do:\n1. Add a 60 s gap.", pull(GAP))
        records = [(now, "codex", partial)] * 3 + [(now, "other", complete)]
        summary = lane_summary(records, now)
        self.assertTrue(summary["canary"]["codex"]["alarm"])
        self.assertFalse(summary["canary"]["other"]["alarm"])
        self.assertEqual(summary["counts"], {"failed": 0, "partial": 3, "complete": 1})
        self.assertEqual(summary["latest_partial"], partial["missing"])
        self.assertEqual(lane_summary([], now)["counts"]["partial"], 0)



class MuseBranch417Tests(unittest.TestCase):
    def test_417_muse_branch_names_its_issue(self) -> None:
        """Inputs: Muse branch pull requests.
        Outputs: The source issue number, like a codex-ci branch.
        Errors: Assertion failures fail the test."""
        for ref in ("muse/417", "muse/apccs-417"):
            pull = {"body": "", "head": {"ref": ref}}
            self.assertEqual(issue_number(pull), 417)
        clash = {"body": "Closes #418", "head": {"ref": "muse/apccs-417"}}
        self.assertIsNone(issue_number(clash))


class MetadataEvidenceTests(unittest.TestCase):
    scope = ("Touch nothing under `.github/` or `tools/`, and not `AGENTS.md`. "
             "Conductor changes are an appended block only.")
    suite = '`python3 -I tools/run_all_tests.py` prints "SAFE TO MERGE". Stdlib only.'
    draft = 'One draft PR titled "New report". It waits for the Owner\'s merge tap.'

    def _assess(self, item, changes=None, *, new=b"import os\n", **fields):
        from unittest.mock import patch
        github = Mock()
        changes = changes or [dict(filename="code/apccs2_conductor.py", status="modified")]
        intake = {"author_association": "OWNER", "body": "Checks:\n- " + item}
        run = {"id": 99, "head_sha": fields.pop("run_head", "abcd"),
               "conclusion": fields.pop("conclusion", "success")}
        github.request.side_effect = [intake, {"workflow_runs": [run]}]
        pr = dict(number=2, head={"sha": "abcd", "ref": "muse/1"}, draft=True,
                  title="New report", changed_files=len(changes))
        pr.update(fields)
        with patch("apccs2_automerge_rules.blob_reader",
                   return_value=lambda path, head: new if head else b"import os\n"):
            return assess_pull(github, "example/demo", pr, changes, dry_run=True)["verdict"]

    def test_455_negative_path_scope_requires_complete_diff(self) -> None:
        """Inputs: Full and partial diffs. Outputs: Verified byte prefix only. Errors: Assertions."""
        self.assertEqual(self._assess(self.scope, new=b"import os\nvalue = 2\n"), "complete")
        self.assertEqual(self._assess(self.scope, changed_files=3), "partial")
        self.assertEqual(self._assess(self.scope, new=b"other = 1\n"), "partial")
        for change in (dict(filename="AGENTS.md", status="removed"),
                       dict(filename="code/new.py", previous_filename="tools/old.py", status="renamed"),
                       dict(filename=".github/workflows/job.yml", status="added")):
            self.assertEqual(self._assess(self.scope, [change]), "partial")

    def test_455_check_requires_green_current_revision_and_stdlib(self) -> None:
        """Inputs: CI and import records. Outputs: Verified run only. Errors: Assertions."""
        self.assertEqual(self._assess(self.suite), "complete")
        self.assertEqual(self._assess(self.suite, run_head="old"), "partial")
        self.assertEqual(self._assess(self.suite, conclusion="failure"), "partial")
        self.assertEqual(self._assess(self.suite, new=b"import external_library\n"), "partial")
        self.assertEqual(check("Checks:\n- " + self.suite, pull(
            changed("tools/run_all_tests.py", "SAFE TO MERGE")))["verdict"], "partial")

    def test_455_exact_draft_and_feature_report(self) -> None:
        """Inputs: PR metadata and report code. Outputs: Direct evidence. Errors: Assertions."""
        self.assertEqual(self._assess(self.draft), "complete")
        self.assertEqual(self._assess(self.draft, draft=False), "partial")
        self.assertEqual(self._assess(self.draft, title="New report!"), "partial")
        report = "**Report.** Show missing tests."
        feature = changed("code/report.py", 'def report():', '    return "Show missing tests"')
        tests = changed("code/test_report.py", "def test_report():", '    assert report() == "Show missing tests"')
        self.assertEqual(self._assess(report, [feature]), "partial")
        self.assertEqual(self._assess(report, [feature, tests]), "complete")
        self.assertEqual(self._assess(report, [changed("code/report.py", "pass"), tests]), "partial")


if __name__ == "__main__":
    unittest.main()
