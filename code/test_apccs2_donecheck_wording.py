"""Inputs: Synthetic checks and workflow runs.
Outputs: Assertions about suite evidence.
Errors: Failed assertions.
"""

import unittest
from unittest.mock import Mock, patch

import apccs2_donecheck as donecheck


class SuiteWordingTests(unittest.TestCase):
    items = (
        '`python3 -I tools/run_all_tests.py` prints "SAFE TO MERGE".',
        '`python3 tools/run_all_tests.py` prints "SAFE TO MERGE". Stdlib only.',
        '`python3 tools/run_all_tests.py` prints "SAFE TO MERGE".',
        'Expect SAFE TO MERGE from tools/run_all_tests.py with extra details.',
    )

    def check_run(self, conclusion: str, sha: str, expected: list[str]) -> None:
        """Inputs: Fake run and expected proof. Outputs: Evidence comparisons. Errors: Assertion failures."""
        github = Mock()
        run = {"head_sha": sha, "conclusion": conclusion, "id": 42}
        github.request.return_value = {"workflow_runs": [run]}
        pull = {"head": {"sha": "abc123"}, "changed_files": 1}
        changes = [{"filename": "README.md", "status": "modified"}]
        token = donecheck._assessment.set((github, pull, changes))
        self.addCleanup(donecheck._assessment.reset, token)
        for item in self.items:
            with self.subTest(item=item):
                self.assertEqual(donecheck.evidence_for(item, {}, "", "", set()), expected)

    def test_green_head(self) -> None:
        """Inputs: Matching green run. Outputs: Evidence comparisons. Errors: Assertion failures."""
        self.check_run("success", "abc123", ["APCCS tests run 42 at abc123", "Python import check"])

    def test_red_head(self) -> None:
        """Inputs: Failed run. Outputs: Evidence comparisons. Errors: Assertion failures."""
        self.check_run("failure", "abc123", [])

    def test_stale_green(self) -> None:
        """Inputs: Green run at another commit. Outputs: Evidence comparisons. Errors: Assertion failures."""
        self.check_run("success", "old123", [])

    def test_no_context(self) -> None:
        """Inputs: Check without assessment. Outputs: Evidence comparisons. Errors: Assertion failures."""
        self.assertEqual(donecheck.evidence_for(self.items[0], {}, "", "", set()), [])

    def test_other_items_delegate_unchanged(self) -> None:
        """Inputs: Checks missing one or both markers. Outputs: Evidence comparisons. Errors: Assertion failures."""
        for item in ("Update docs", "Run tools/run_all_tests.py", "Print SAFE TO MERGE"):
            args = (item, {}, "description", "title", {"A"})
            with patch.object(donecheck, "_before_wording_evidence_for") as previous:
                self.assertIs(donecheck.evidence_for(*args), previous.return_value)
                previous.assert_called_once_with(*args)


if __name__ == "__main__":
    unittest.main()
