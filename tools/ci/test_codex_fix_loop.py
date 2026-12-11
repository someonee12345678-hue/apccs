"""Exercise the CI repair loop with temporary checkouts and fake processes.

Inputs: Made-up test commands, process output, and repository names.
Outputs: Unittest results.
Errors: Assertions fail on incorrect routing or reporting.
"""

from collections import deque
from contextlib import chdir
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


TEST_DIR = Path(__file__).resolve().parent
with patch.object(sys, 'path', [str(TEST_DIR), *sys.path]), patch.object(sys, 'dont_write_bytecode', True):
    import codex_fix_loop as loop


class FixLoopTests(unittest.TestCase):
    """Check command selection, retries, and workflow reports.

    Inputs: Fake child process results and temporary repository files.
    Outputs: Assertions about selected commands and results.
    Errors: Unexpected calls and incorrect reports fail the test.
    """

    def run(self, result: unittest.TestResult | None = None) -> unittest.TestResult | None:
        """Create a checkout for the duration of one test.

        Inputs: Optional unittest result collector.
        Outputs: Unittest result with the outcome of this test.
        Errors: Temporary directory creation failures fail the run.
        """
        with TemporaryDirectory() as directory:
            self.repo = Path(directory)
            self.responses: deque[tuple[int, str]] = deque()
            self.calls: list[list[str]] = []
            return super().run(result)

    def fake_runner(self, command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        """Return the next queued process result.

        Inputs: Command arguments and working directory.
        Outputs: Scripted completed process.
        Errors: Unexpected directory or extra calls fail the test.
        """
        self.assertEqual(cwd, self.repo)
        self.calls.append(command)
        status, output = self.responses.popleft()
        return subprocess.CompletedProcess(command, status, output)

    def attempt(self, *responses: tuple[int, str], rounds: int = 2) -> dict[str, str | int]:
        """Run the repair loop with scripted results.

        Inputs: Ordered status/output pairs and optional repair limit.
        Outputs: Workflow report.
        Errors: Unused or unexpected fake responses fail the test.
        """
        self.responses.extend(responses)
        result = loop.fix_loop(self.repo, 'example/apccs', rounds, ['codex', 'exec'],
                               'Original task', self.fake_runner)
        self.assertFalse(self.responses)
        return result

    def test_detect_builtin_commands(self) -> None:
        """Inputs: The three built-in targets. Outputs: Their commands. Errors: AssertionError."""
        (self.repo / 'test_sample.py').touch()
        cases = {
            'apccs': ['python3', '-I', 'tools/run_all_tests.py'],
            'Opencode-': ['python3', '-m', 'unittest', 'discover', '-s', 'phone', '-p', 'test_*.py'],
            'deepseek-phone-bridge': ['python3', '-m', 'pytest', '-q', 'test_sample.py'],
            'uclrcde': None,
        }
        for name, command in cases.items():
            with self.subTest(name=name):
                self.assertEqual(loop.detect_tests(self.repo, f'example/{name}'), command)

    def test_detect_agents_command(self) -> None:
        """Inputs: AGENTS.md with a Tests line. Outputs: Parsed arguments. Errors: AssertionError."""
        with chdir(self.repo):
            Path('AGENTS.md').write_text('Tests: python3 "test sample.py"\n', encoding='utf-8')
        for name in ('Opencode-', 'uclrcde'):
            self.assertEqual(loop.detect_tests(self.repo, f'example/{name}'), ['python3', 'test sample.py'])

    def test_merge_marker_required(self) -> None:
        """Inputs: Exit zero without marker. Outputs: Red. Errors: AssertionError."""
        report = self.attempt((0, ' M code.py'), (0, 'Summary only'), rounds=0)
        self.assertEqual(report, {'result': 'red', 'rounds': 0, 'tail': 'Summary only'})

    def test_resume_fixes_failure(self) -> None:
        """Inputs: Failed tests and resume help. Outputs: Green after one repair. Errors: AssertionError."""
        failures = '\n'.join(f'line {number}' for number in range(100))
        report = self.attempt((0, ' M code.py'), (1, failures), (0, 'Commands:\n  resume  Continue'),
                              (0, 'repaired'), (0, 'SAFE TO MERGE'))
        self.assertEqual(report, {'result': 'green', 'rounds': 1, 'tail': 'SAFE TO MERGE'})
        self.assertEqual(self.calls[2], ['codex', 'exec', '--help'])
        self.assertEqual(self.calls[3][:-1], ['codex', 'exec', 'resume', '--last'])
        self.assertEqual(self.calls[3][-1].splitlines()[2:], failures.splitlines()[-80:])

    def test_fresh_exec_stops_at_limit(self) -> None:
        """Inputs: Two failed repairs. Outputs: Red and fresh prompts. Errors: AssertionError."""
        report = self.attempt((0, ' M code.py'), (1, 'first failure'), (0, 'Commands:\n  review'),
                              (0, 'repair one'), (1, 'second failure'), (0, 'repair two'), (1, 'final failure'))
        self.assertEqual(report, {'result': 'red', 'rounds': 2, 'tail': 'final failure'})
        for index, failure in ((3, 'first failure'), (5, 'second failure')):
            self.assertEqual(self.calls[index][:-1], ['codex', 'exec'])
            self.assertEqual(self.calls[index][-1], f'Original task\n\n{loop.FIX_FAILURES}\n\n{failure}')

    def test_failed_resume_uses_next_round_for_fresh_exec(self) -> None:
        """Inputs: Resume cannot start. Outputs: A fresh second repair. Errors: AssertionError."""
        report = self.attempt((0, ' M code.py'), (1, 'first failure'), (0, '  resume  Continue'),
                              (1, 'session unavailable'), (1, 'still failing'),
                              (0, 'repaired'), (0, 'SAFE TO MERGE'))
        self.assertEqual(report, {'result': 'green', 'rounds': 2, 'tail': 'SAFE TO MERGE'})
        self.assertEqual(self.calls[5][:-1], ['codex', 'exec'])

    def test_clean_checkout_gets_blocked_report(self) -> None:
        """Inputs: Clean status after retry. Outputs: Blocked report and file. Errors: AssertionError."""
        output = '\n'.join(f'output {number}' for number in range(55))
        report = self.attempt((0, ''), (0, output), (0, ''))
        self.assertIn(loop.NO_CHANGES, self.calls[1][-1])
        self.assertEqual(report, {'result': 'blocked', 'rounds': 0,
                                  'tail': '\n'.join(output.splitlines()[-40:])})
        blocker = (self.repo / 'BLOCKED.md').read_text(encoding='utf-8')
        self.assertTrue(blocker.endswith(report['tail'] + '\n'))
        self.assertNotIn('output 14\n', blocker)

    def test_clean_checkout_can_recover(self) -> None:
        """Inputs: A retry produces changes. Outputs: Green after testing. Errors: AssertionError."""
        report = self.attempt((0, ''), (0, 'changes made'), (0, '?? code.py'), (0, 'SAFE TO MERGE'))
        self.assertEqual(report, {'result': 'green', 'rounds': 0, 'tail': 'SAFE TO MERGE'})
        self.assertFalse((self.repo / 'BLOCKED.md').exists())

    def test_codex_blocked_report_is_preserved(self) -> None:
        """Inputs: Codex creates a blocker. Outputs: Its diagnosis. Errors: AssertionError."""
        blocker = self.repo / 'BLOCKED.md'
        with chdir(self.repo):
            Path('BLOCKED.md').write_text('Required branch is missing.\n', encoding='utf-8')
        report = self.attempt((0, ''), (0, 'diagnosis recorded'), (0, '?? BLOCKED.md'))
        self.assertEqual(report, {'result': 'blocked', 'rounds': 0, 'tail': 'Required branch is missing.'})
        self.assertEqual(blocker.read_text(encoding='utf-8'), 'Required branch is missing.\n')

    def test_cli_prints_one_json_line(self) -> None:
        """Inputs: Valid CLI options. Outputs: One JSON line and zero. Errors: AssertionError."""
        report = {'result': 'red', 'rounds': 2, 'tail': 'line one\nline two'}
        with patch.object(loop, 'fix_loop', return_value=report), patch('builtins.print') as output:
            status = loop.main(['--repo-dir', str(self.repo), '--repo-name', 'example/apccs'])
        self.assertEqual(status, 0)
        output.assert_called_once()
        self.assertEqual(len(output.call_args.args[0].splitlines()), 1)
        self.assertEqual(json.loads(output.call_args.args[0]), report)

    def test_invalid_cli_prints_blocked_json(self) -> None:
        """Inputs: Missing required flags. Outputs: Blocked JSON and zero. Errors: AssertionError."""
        with patch('builtins.print') as output:
            self.assertEqual(loop.main([]), 0)
        output.assert_called_once()
        self.assertEqual(json.loads(output.call_args.args[0])['result'], 'blocked')


if __name__ == '__main__':
    unittest.main()
