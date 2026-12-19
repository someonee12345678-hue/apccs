"""Inputs: Fake CLI responses. Outputs: Desk regression checks. Errors: Assertion failures."""

import json
import unittest
from unittest.mock import ANY, Mock, patch

import apccs2_claude_desk as desk


class CompletedMainRunTests(unittest.TestCase):
    run_data = {'createdAt': '2026-12-18T10:00:00Z', 'conclusion': 'failure',
                'url': 'https://example.com/runs/42'}

    def test_7_completed_main_run(self) -> None:
        """Inputs: A failed run. Outputs: Command and result checks. Errors: AssertionError."""
        runner = Mock(return_value=json.dumps([self.run_data]))
        self.assertEqual(desk.latest_completed_main_run(runner), self.run_data)
        runner.assert_called_once_with([
            'gh', 'run', 'list', '--workflow', 'apccs-tests.yml', '--branch', 'main',
            '--status', 'completed', '--limit', '1', '--json', 'createdAt,conclusion,url',
        ], text=True)

    def test_7_no_completed_runs(self) -> None:
        """Inputs: Empty list. Outputs: Checks for None. Errors: AssertionError."""
        self.assertIsNone(desk.latest_completed_main_run(Mock(return_value='[]')))

    def test_7_invalid_json(self) -> None:
        """Inputs: Invalid JSON. Outputs: Checks error propagation. Errors: AssertionError."""
        with self.assertRaises(json.JSONDecodeError):
            desk.latest_completed_main_run(Mock(return_value='invalid'))

    @patch.dict(desk.os.environ, GITHUB_REPOSITORY_OWNER='example')
    @patch.object(desk, 'update')
    def test_7_update_once_with_completed_run(self, update: Mock) -> None:
        """Inputs: Mock update. Outputs: Checks one desk write. Errors: AssertionError."""
        runner = Mock(side_effect=[json.dumps([self.run_data]), '[]'])
        desk.update_completed_desk(runner)
        update.assert_called_once_with('example', [], self.run_data, ANY)


if __name__ == "__main__":
    unittest.main()
