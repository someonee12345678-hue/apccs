"""Exercise the staged OpenCode runner with mocked services.

Inputs: Made-up queue issues and mock command results.
Outputs: Assertions for queue, provider and publication behavior.
Errors: A failed assertion exits with a nonzero status.
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

import opencode_ci as runner


def issue(number: int, date: str, *labels: str, **extra: object) -> dict:
    """Inputs: Mock issue details. Outputs: GitHub issue-shaped data. Errors: None."""
    return dict(number=number, created_at=date, labels=[{'name': name} for name in labels], **extra)


class OpenCodeRunnerTests(unittest.TestCase):
    def test_pick_oldest_unclaimed_issue(self) -> None:
        """Inputs: Mixed issue rows.

        Outputs: Oldest eligible issue chosen with pagination.
        Errors: Assertions.
        """
        entries = [
            issue(8, '2026-12-09'), issue(2, '2026-12-01', runner.TAKEN),
            issue(3, '2026-12-02', pull_request={}), issue(4, '2026-12-03'),
            issue(5, '2026-12-03'),
        ]
        with patch.object(runner, 'checked', return_value='\n'.join(map(json.dumps, entries))) as gh:
            self.assertEqual(runner.pick()['number'], 4)
        self.assertIn('--paginate', gh.call_args.args)
        self.assertIn('labels=opencode-ci', gh.call_args.args[-1])

    def test_pick_empty_queue(self) -> None:
        """Inputs: Empty API response.

        Outputs: No issue selected.
        Errors: Assertions.
        """
        with patch.object(runner, 'checked', return_value=''):
            self.assertIsNone(runner.pick())

    def test_claim_creates_missing_label_before_adding_it(self) -> None:
        """Inputs: Missing label response.

        Outputs: Creation occurs before assignment.
        Errors: Assertions.
        """
        missing = subprocess.CompletedProcess([], 1, '', 'HTTP 404')
        with patch.object(runner, 'invoke', return_value=missing), patch.object(runner, 'checked') as gh:
            runner.claim(4)
        self.assertEqual(gh.call_args_list, [
            call('gh', 'label', 'create', runner.TAKEN, '--repo', runner.QUEUE, '--color',
                 'E4E669', '--description', 'Claimed by OpenCode CI'),
            call('gh', 'issue', 'edit', '4', '--repo', runner.QUEUE, '--add-label', runner.TAKEN),
        ])

    def test_claim_reuses_existing_label_and_stops_on_other_errors(self) -> None:
        """Inputs: Success and permission error responses.

        Outputs: Labels are reused and other errors stop assignment.
        Errors: Assertions.
        """
        with patch.object(runner, 'invoke') as request, patch.object(runner, 'checked') as gh:
            request.return_value = subprocess.CompletedProcess([], 0, '', '')
            runner.claim(4)
            gh.assert_called_once_with('gh', 'issue', 'edit', '4', '--repo', runner.QUEUE,
                                       '--add-label', runner.TAKEN)
            gh.reset_mock()
            request.return_value = subprocess.CompletedProcess([], 1, '', 'HTTP 403')
            with self.assertRaises(runner.RunnerError):
                runner.claim(4)
            gh.assert_not_called()

    def test_target_only_uses_exact_separator_and_one_repository_line(self) -> None:
        """Inputs: Allowed, repeated and malformed repository lines.

        Outputs: Validated header and target.
        Errors: Assertions.
        """
        header = f'Repository: {runner.QUEUE}\r\n--- note\r\nBuild the queue.\r\n'
        self.assertEqual(runner.task_target(header + '---\r\nRepository: someone/else'),
                         (header, runner.QUEUE))
        for body in (None, 'Repository: someone/else', header + 'Repository:',
                     '---\n' + header):
            with self.subTest(body=body):
                self.assertIsNone(runner.task_target(body)[1])

    def test_fallback_gets_clean_files_and_stops_after_success(self) -> None:
        """Inputs: Two mocked provider attempts.

        Outputs: Clean fallback worktree and provider attribution.
        Errors: Assertions.
        """
        env = {name: 'test-only' for name in runner.KEYS}
        env.update(NVIDIA_MODEL='one', SAMBANOVA_MODEL='two', GROQ_MODEL='three')

        def run_attempt(temp: Path, work: Path, task: str, provider: str, *unused: object) -> str | None:
            """Inputs: Attempt details. Outputs: One simulated rate limit. Errors: Assertions."""
            self.assertEqual(task, 'task')
            self.assertTrue((work / 'base.txt').exists())
            self.assertFalse((work / 'nvidia.txt').exists())
            (work / f'{provider}.txt').touch()
            return 'rate limit' if provider == 'nvidia' else None

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env, clear=True), \
                patch.object(runner, 'attempt', side_effect=run_attempt) as run:
            temp = Path(directory)
            checkout = temp / 'checkout'
            checkout.mkdir()
            (checkout / 'base.txt').touch()
            result, failures = runner.try_providers(temp, checkout, 'task')
            self.assertEqual(result[1:], ('SambaNova Cloud', 'two'))
            self.assertTrue((result[0] / 'sambanova.txt').exists())
            self.assertEqual(failures, ['USAGE: NVIDIA NIM OUT · rate limit'])
        self.assertEqual([entry.args[3] for entry in run.call_args_list], ['nvidia', 'sambanova'])

    def test_classifies_errors_even_when_cli_exits_zero(self) -> None:
        """Inputs: Mock OpenCode events and exit codes.

        Outputs: Usage categories and detected success.
        Errors: Assertions.
        """
        for message, reason in [('HTTP 429', 'rate limit'), ('quota_exceeded', 'quota exhausted'),
                                ('HTTP 503', 'provider unavailable')]:
            with self.subTest(message=message):
                event = json.dumps({'type': 'error', 'error': {'message': message}})
                result = subprocess.CompletedProcess([], 0, event, '')
                self.assertEqual(runner.failure_reason(result), reason)
        result = subprocess.CompletedProcess([], 0, '{"type":"step_finish","part":{"reason":"stop"}}', '')
        self.assertIsNone(runner.failure_reason(result))

    def test_all_providers_out_comments_and_releases(self) -> None:
        """Inputs: Live issue with unavailable provider keys.

        Outputs: Usage report and claim released.
        Errors: Assertions.
        """
        env = {'GH_TOKEN': 'test-only', 'DRY_RUN': 'false', 'GITHUB_RUN_ID': '9',
               'GITHUB_REPOSITORY': 'example/workflows'}
        item = issue(4, '2026-12-03', body=f'Repository: {runner.QUEUE}')
        with patch.dict(os.environ, env, clear=True), patch.object(runner, 'pick', return_value=item), \
                patch.object(runner, 'claim'), patch.object(runner, 'comment') as comment, \
                patch.object(runner, 'checked'), patch.object(runner, 'issue_command') as edit, \
                patch.object(runner, 'resume_publication', return_value=False), \
                patch.object(runner, 'attempt') as run, patch('builtins.print'):
            self.assertEqual(runner.main(), 1)
        self.assertEqual(comment.call_args.args[1].splitlines(), [
            f'USAGE: {label} OUT · key missing' for label, *_ in runner.PROVIDERS])
        edit.assert_called_once_with('edit', 4, '--remove-label', runner.TAKEN)
        run.assert_not_called()

    def test_publication_resumes_from_branch_without_rerunning_model(self) -> None:
        """Inputs: Pushed branch with OpenCode metadata.

        Outputs: Draft with the original model attribution.
        Errors: Assertions.
        """
        with patch.object(runner, 'checked', side_effect=[
                '[]', 'remote ref exists', '', 'Groq\nopenai/gpt-oss-120b']), \
                patch.object(runner, 'open_draft') as draft:
            self.assertTrue(runner.resume_publication(Path('.'), runner.QUEUE, 'main',
                                                      'opencode-ci/4', 4))
        draft.assert_called_once_with(runner.QUEUE, 'main', 'opencode-ci/4', 4,
                                      'Groq', 'openai/gpt-oss-120b')

    def test_provider_config_keeps_key_as_environment_reference(self) -> None:
        """Inputs: Compatible provider settings.

        Outputs: Config only references the secret name.
        Errors: Assertions.
        """
        config = runner.provider_config('nvidia', 'example/model', 'NVIDIA_API_KEY',
                                        'https://example.com/v1')
        options = config['provider']['nvidia']['options']
        self.assertEqual(options['apiKey'], '{env:NVIDIA_API_KEY}')
        self.assertEqual(config['enabled_providers'], ['nvidia'])

    def test_dry_run_only_reads_for_allowed_and_invalid_targets(self) -> None:
        """Inputs: Allowed and invalid issues in dry mode.

        Outputs: Preview with no side effects.
        Errors: Assertions.
        """
        for target in (runner.QUEUE, 'someone/else'):
            item = issue(4, '2026-12-03', body=f'Repository: {target}\nprivate task text')
            with self.subTest(target=target), patch.dict(os.environ, {'GH_TOKEN': 'test-only', 'DRY_RUN': 'true'}), \
                    patch.object(runner, 'pick', return_value=item) as pick, \
                    patch.object(runner, 'claim') as claim, patch.object(runner, 'comment') as comment, \
                    patch.object(runner, 'try_providers') as providers, patch.object(runner, 'checked') as command, \
                    patch('builtins.print') as output:
                self.assertEqual(runner.main(), 0)
                messages = ' '.join(entry.args[0] for entry in output.call_args_list)
                self.assertIn('Dry run would claim', messages)
                self.assertNotIn('private task text', messages)
                pick.assert_called_once_with()
                claim.assert_not_called()
                comment.assert_not_called()
                providers.assert_not_called()
                command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
