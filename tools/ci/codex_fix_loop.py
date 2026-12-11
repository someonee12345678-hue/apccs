"""Run a bounded CI test-and-repair loop for a checked-out repository.

Inputs: Command-line options and the CODEX_TASK environment variable.
Outputs: A JSON report and, when needed, BLOCKED.md in the target checkout.
Errors: Report operational failures as blocked results.
"""

import argparse
from collections.abc import Callable
from contextlib import chdir
import glob
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import NoReturn


DEFAULT_CODEX = 'codex --ask-for-approval never exec --json --sandbox workspace-write'
NO_CHANGES = ('You made no changes. Build what you can, or write BLOCKED.md saying '
              'exactly what blocks you (missing file, branch, network…).')
FIX_FAILURES = 'Fix these test failures without weakening any test.'


def detect_tests(repo_dir: Path, repo_name: str) -> list[str] | None:
    """Choose the test command for the target.

    Inputs: Checkout path and owner/name.
    Outputs: Argument list, or None when tests should be skipped.
    Errors: Invalid quoting or unreadable repository instructions.
    """
    name = repo_name.rsplit('/', 1)[-1].lower()
    if name == 'apccs':
        return ['python3', '-I', 'tools/run_all_tests.py']
    if name == 'deepseek-phone-bridge':
        matches = sorted(glob.glob('test_*.py', root_dir=repo_dir))
        return ['python3', '-m', 'pytest', '-q', *(matches or ['test_*.py'])]
    try:
        instructions = (repo_dir / 'AGENTS.md').read_text(encoding='utf-8')
    except FileNotFoundError:
        instructions = ''
    match = re.search(r'^[ \t]*Tests:[ \t]*(\S[^\n]*)', instructions, re.MULTILINE)
    if match:
        return shlex.split(match[1])
    if name == 'opencode-':
        return ['python3', '-m', 'unittest', 'discover', '-s', 'phone', '-p', 'test_*.py']
    return None


def run_command(command: list[str], repo_dir: Path) -> subprocess.CompletedProcess[str]:
    """Capture a child process in the target checkout.

    Inputs: Argument list and working directory.
    Outputs: Completed process with combined standard output and standard error.
    Errors: A launch failure is returned as exit status 127 with a diagnostic.
    """
    try:
        return subprocess.run(command, cwd=repo_dir, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              encoding='utf-8', errors='replace', check=False)
    except OSError as error:
        return subprocess.CompletedProcess(command, 127, str(error))


def last_lines(output: str, count: int) -> str:
    """Keep the end of captured output.

    Inputs: Output text and a positive line count.
    Outputs: At most that many lines joined by newlines.
    Errors: None.
    """
    return '\n'.join(output.splitlines()[-count:])


def tests_passed(result: subprocess.CompletedProcess[str], repo_name: str) -> bool:
    """Evaluate a test run using the target's success criteria.

    Inputs: Completed process and owner/name.
    Outputs: True when the test command passed.
    Errors: None.
    """
    if repo_name.rsplit('/', 1)[-1].lower() == 'apccs':
        return result.returncode == 0 and 'SAFE TO MERGE' in result.stdout
    return result.returncode == 0


def fix_loop(
    repo_dir: Path,
    repo_name: str,
    max_rounds: int,
    codex_command: list[str],
    task: str,
    runner: Callable[[list[str], Path], subprocess.CompletedProcess[str]] = run_command,
) -> dict[str, str | int]:
    """Check for changes, test, and retry repairs within the round limit.

    Inputs: Target checkout and name, repair limit, Codex arguments, original task,
        and a runner accepting the argument list and checkout path.
    Outputs: Result, number of test-repair attempts, and a diagnostic tail.
    Errors: Operational errors are reported as blocked results.
    """
    rounds = 0
    try:
        status_command = ['git', 'status', '--porcelain']
        status = runner(status_command, repo_dir)
        if status.returncode:
            raise OSError(status.stdout)
        blocker = repo_dir / 'BLOCKED.md'
        if not status.stdout.strip():
            retry = runner([*codex_command, f'{task}\n\n{NO_CHANGES}'.strip()], repo_dir)
            status = runner(status_command, repo_dir)
            if status.returncode:
                raise OSError(status.stdout)
            if not status.stdout.strip() and not blocker.exists():
                details = last_lines(retry.stdout, 40) or 'Codex produced no output.'
                with chdir(repo_dir), open('BLOCKED.md', 'x', encoding='utf-8') as report:
                    report.write(f'# Blocked\n\nCodex made no changes after a retry.\n\n{details}\n')
                return {'result': 'blocked', 'rounds': rounds, 'tail': details}
        if blocker.is_file():
            return {'result': 'blocked', 'rounds': rounds,
                    'tail': last_lines(blocker.read_text(encoding='utf-8'), 40)}

        command = detect_tests(repo_dir, repo_name)
        if command is None:
            return {'result': 'green', 'rounds': rounds,
                    'tail': 'Tests skipped because AGENTS.md has no Tests: command.'}
        test = runner(command, repo_dir)
        resume_command = None
        if not tests_passed(test, repo_name) and max_rounds > 0:
            exec_index = codex_command.index('exec')
            help_command = [*codex_command[:exec_index + 1], '--help']
            help_result = runner(help_command, repo_dir)
            lists_resume = re.search(r'^\s*resume\b', help_result.stdout, re.MULTILINE)
            if help_result.returncode == 0 and lists_resume:
                prefix = codex_command[:exec_index]
                exec_options = codex_command[exec_index + 1:]
                # Sandbox is an exec option and must precede the resume subcommand.
                resume_command = [*prefix, 'exec', *exec_options, 'resume', '--last']
        while not tests_passed(test, repo_name) and rounds < max_rounds:
            prompt = f'{FIX_FAILURES}\n\n{last_lines(test.stdout, 80)}'
            rounds += 1
            if resume_command is None:
                runner([*codex_command, f'{task}\n\n{prompt}'.strip()], repo_dir)
            elif runner([*resume_command, prompt], repo_dir).returncode:
                resume_command = None
            test = runner(command, repo_dir)
        return {'result': 'green' if tests_passed(test, repo_name) else 'red',
                'rounds': rounds, 'tail': last_lines(test.stdout, 40)}
    except (OSError, ValueError) as error:
        return {'result': 'blocked', 'rounds': rounds, 'tail': last_lines(str(error), 40)}


class ReportParser(argparse.ArgumentParser):
    """Turn usage errors into workflow diagnostics.

    Inputs: The standard argument parser configuration.
    Outputs: A parser that raises on invalid CLI arguments.
    Errors: ValueError on invalid CLI arguments.
    """

    def error(self, message: str) -> NoReturn:
        """Raise a diagnostic for the JSON report.

        Inputs: The parser's error message.
        Outputs: None.
        Errors: ValueError with the parser's message.
        """
        raise ValueError(message)


def main(argv: list[str] | None = None) -> int:
    """Parse options and print the workflow report.

    Inputs: Optional argument list and CODEX_TASK in the environment.
    Outputs: One JSON line and process status zero.
    Errors: Invalid options produce a blocked report. Help prints CLI usage.
    """
    parser = ReportParser()
    parser.add_argument('--repo-dir', required=True, type=Path)
    parser.add_argument('--repo-name', required=True)
    parser.add_argument('--max-rounds', type=int, default=2)
    parser.add_argument('--codex-cmd', default=DEFAULT_CODEX)
    try:
        args = parser.parse_args(argv)
        if args.max_rounds < 0:
            raise ValueError('--max-rounds cannot be negative.')
        command = shlex.split(args.codex_cmd)
        if not command or 'exec' not in command[1:]:
            raise ValueError('--codex-cmd must specify a Codex exec command.')
        report = fix_loop(args.repo_dir.resolve(), args.repo_name, args.max_rounds,
                          command, os.environ.get('CODEX_TASK', ''))
    except (OSError, ValueError) as error:
        report = {'result': 'blocked', 'rounds': 0, 'tail': last_lines(str(error), 40)}
    print(json.dumps(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
