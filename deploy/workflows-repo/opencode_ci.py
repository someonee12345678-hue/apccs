"""Run the OpenCode issue queue from the private workflows repository.

Inputs: GitHub Actions context, queue issues and configured credentials.
Outputs: Dry-run previews, issue status updates and draft pull requests.
Errors: Operational and provider failures produce a nonzero exit status.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

QUEUE = 'someonee12345678-hue/apccs'
ALLOWED = {QUEUE, 'someonee12345678-hue/uclrcde'}
TAKEN = 'opencode-taken'
IMAGE = 'opencode-ci-runner'
SOURCE = Path(__file__).resolve().parent
PROVIDERS = (
    ('NVIDIA NIM', 'nvidia', 'NVIDIA', 'https://integrate.api.nvidia.com/v1'),
    ('SambaNova Cloud', 'sambanova', 'SAMBANOVA', 'https://api.sambanova.ai/v1'),
    ('Groq', 'groq', 'GROQ', None),
)
KEYS = tuple(prefix + '_API_KEY' for _, _, prefix, _ in PROVIDERS)


class RunnerError(Exception):
    """An operational failure with a message safe to print."""


def invoke(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    """Inputs: Command and subprocess options.

    Outputs: Captured text and exit status.
    Errors: Process launch and timeout errors propagate.
    """
    return subprocess.run(args, capture_output=True, text=True, errors='replace', **kwargs)


def checked(*args: str, **kwargs: object) -> str:
    """Inputs: Command and subprocess options.

    Outputs: Trimmed standard output.
    Errors: A failed command produces a safe runner error.
    """
    result = invoke(*args, **kwargs)
    if result.returncode:
        raise RunnerError(f'{args[0]} command failed')
    return result.stdout.strip()


def pick() -> dict | None:
    """Inputs: Open issues from the queue API.

    Outputs: Oldest unclaimed work order, if any.
    Errors: API and parsing errors propagate.
    """
    endpoint = (f'repos/{QUEUE}/issues?state=open&labels=opencode-ci'
                '&sort=created&direction=asc&per_page=100')
    rows = checked('gh', 'api', '--paginate', '--jq', '.[] | @json', endpoint)
    issues = map(json.loads, rows.splitlines())
    eligible = (issue for issue in issues if 'pull_request' not in issue
                and all(label['name'] != TAKEN for label in issue['labels']))
    return min(eligible, key=lambda issue: (issue['created_at'], issue['number']), default=None)


def task_target(body: str | None) -> tuple[str, str | None]:
    """Inputs: Issue body.

    Outputs: Task header and validated repository.
    Errors: An invalid repository produces an empty target.
    """
    task = re.split(r'^---\r?$', body or '', maxsplit=1, flags=re.MULTILINE)[0]
    lines = re.findall(r'^Repository:([^\r\n]*)', task, flags=re.MULTILINE)
    target = lines[0].strip() if len(lines) == 1 else ''
    return task, target if target in ALLOWED else None


def issue_command(action: str, number: int, *args: str) -> str:
    """Inputs: Issue number, command and options.

    Outputs: Captured GitHub response.
    Errors: GitHub command errors propagate.
    """
    return checked('gh', 'issue', action, str(number), '--repo', QUEUE, *args)


def comment(number: int, message: str) -> str:
    """Inputs: Issue number and comment.

    Outputs: Captured GitHub response.
    Errors: GitHub command errors propagate.
    """
    return issue_command('comment', number, '--body', message)


def claim(number: int) -> None:
    """Inputs: Issue number.

    Outputs: Claim label added, creating it if necessary.
    Errors: Label lookup and mutation failures propagate.
    """
    found = invoke('gh', 'api', f'repos/{QUEUE}/labels/{TAKEN}')
    if found.returncode:
        if 'HTTP 404' not in found.stderr:
            raise RunnerError('Could not check the claim label')
        checked('gh', 'label', 'create', TAKEN, '--repo', QUEUE, '--color', 'E4E669',
                '--description', 'Claimed by OpenCode CI')
    issue_command('edit', number, '--add-label', TAKEN)


def prepare_image(temp: Path) -> None:
    """Inputs: Temporary working directory.

    Outputs: Installed runner image with required CLI flags.
    Errors: Build and help-check errors propagate.
    """
    # An empty build context keeps unrelated workflow files out of the image.
    context = temp / 'build'
    context.mkdir()
    checked('docker', 'build', '--tag', IMAGE, '--file', str(SOURCE / 'opencode.Dockerfile'),
            str(context), timeout=600)
    help_text = checked('docker', 'run', '--rm', IMAGE, 'opencode', 'run', '--help', timeout=60)
    if not all(flag in help_text for flag in ('--model', '--format')):
        raise RunnerError('Installed OpenCode lacks required run flags')


def provider_config(provider: str, model: str, key_name: str, base_url: str | None) -> dict:
    """Inputs: Provider, model, secret name and optional API endpoint.

    Outputs: OpenCode config with an environment reference.
    Errors: None.
    """
    config = {
        'enabled_providers': [provider],
        'model': f'{provider}/{model}',
        'small_model': f'{provider}/{model}',
        'share': 'disabled',
        'autoupdate': False,
        'permission': {'external_directory': 'deny', 'webfetch': 'deny', 'websearch': 'deny'},
    }
    if base_url:
        config['provider'] = {provider: {
            'npm': '@ai-sdk/openai-compatible',
            'options': {'baseURL': base_url, 'apiKey': '{env:' + key_name + '}'},
            'models': {model: {'name': model, 'tool_call': True,
                               'limit': {'context': 32768, 'output': 4096}}},
        }}
    return config


def failure_reason(result: subprocess.CompletedProcess[str]) -> str | None:
    """Inputs: Captured OpenCode result.

    Outputs: Safe failure category or success.
    Errors: None.
    """
    errors = [result.stderr]
    completed = False
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get('type') == 'error':
            errors.append(json.dumps(event))
        if event.get('type') == 'step_finish':
            completed = event.get('part', {}).get('reason') == 'stop'
    diagnostic = '\n'.join(errors)
    if re.search(r'\b429\b|rate.?limit|too many requests', diagnostic, re.I):
        return 'rate limit'
    if re.search(r'quota|credits exhausted|insufficient credits|payment required|\b402\b', diagnostic, re.I):
        return 'quota exhausted'
    if re.search(r'\b50[0-4]\b|overloaded|unavailable|ECONN|ETIMEDOUT|fetch failed', diagnostic, re.I):
        return 'provider unavailable'
    if re.search(r'\b40[13]\b|unauthorized|invalid api key', diagnostic, re.I):
        return 'provider rejected credentials'
    if result.returncode or len(errors) > 1 or not completed:
        return 'OpenCode did not complete the task'
    return None


def attempt(temp: Path, work: Path, task: str, provider: str, model: str,
            key_name: str, base_url: str | None) -> str | None:
    """Inputs: Isolated worktree, issue task and provider settings.

    Outputs: Safe failure category or success.
    Errors: Container launch errors propagate.
    """
    config = json.dumps(provider_config(provider, model, key_name, base_url))
    # The selected key enters the container through stdin rather than Docker
    # metadata. Shell output and model events stay in memory and are never logged.
    launch = ('printf \'%s\\n\' "$3" > /tmp/runner-config.json && '
              'IFS= read -r key && export "$1=$key" && unset key && task=$(cat) && '
              'exec opencode run --format json --model "$2" -- "$task"')
    name = temp.name + '-' + provider
    try:
        result = invoke(
            'docker', 'run', '--rm', '-i', '--name', name, '--log-driver', 'none',
            '--user', f'{os.getuid()}:{os.getgid()}', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--read-only', '--tmpfs', '/tmp:exec',
            '--mount', f'type=bind,source={work},target=/workspace',
            '--workdir', '/workspace', '--env', 'HOME=/tmp',
            '--env', 'OPENCODE_CONFIG=/tmp/runner-config.json',
            '--env', 'OPENCODE_PURE=1',
            '--env', 'OPENCODE_DISABLE_PROJECT_CONFIG=1',
            '--env', 'OPENCODE_DISABLE_EXTERNAL_SKILLS=1',
            '--env', 'OPENCODE_DISABLE_LSP_DOWNLOAD=1',
            IMAGE, 'sh', '-c', launch, 'opencode-ci', key_name, f'{provider}/{model}', config,
            input=os.environ[key_name] + '\n' + task, timeout=13 * 60,
        )
    except subprocess.TimeoutExpired:
        invoke('docker', 'rm', '--force', name, timeout=30)
        return 'provider attempt timed out'
    return failure_reason(result)


def try_providers(temp: Path, checkout: Path, task: str) -> tuple[tuple[Path, str, str] | None, list[str]]:
    """Inputs: Temporary directory, clean source and task.

    Outputs: Successful worktree and model, plus usage lines.
    Errors: Filesystem and container errors propagate.
    """
    failures = []
    for label, provider, prefix, base_url in PROVIDERS:
        key_name = prefix + '_API_KEY'
        if not os.environ.get(key_name):
            failures.append(f'USAGE: {label} OUT · key missing')
            continue
        model = os.environ[prefix + '_MODEL']
        work = temp / provider
        shutil.copytree(checkout, work, symlinks=True, ignore=shutil.ignore_patterns('.git'))
        reason = attempt(temp, work, task, provider, model, key_name, base_url)
        if reason is None:
            return (work, label, model), failures
        failures.append(f'USAGE: {label} OUT · {reason}')
    return None, failures


def open_draft(target: str, base: str, branch: str, number: int, provider: str, model: str) -> None:
    """Inputs: Repository, branch, issue and model details.

    Outputs: A draft PR and linked issue comment.
    Errors: GitHub command errors propagate.
    """
    source = f'https://github.com/{QUEUE}/issues/{number}'
    url = checked('gh', 'pr', 'create', '--repo', target, '--base', base, '--head', branch,
                  '--draft', '--title', f'OpenCode CI for APCCS issue #{number}',
                  '--body', f'Work from {source}\n\nProvider: {provider}\nModel: `{model}`')
    comment(number, 'OpenCode CI draft PR: ' + url)


def resume_publication(checkout: Path, target: str, base: str, branch: str, number: int) -> bool:
    """Inputs: Checkout and issue branch details.

    Outputs: Whether an earlier push or draft was recovered.
    Errors: Missing metadata or Git and GitHub errors propagate.
    """
    prs = json.loads(checked('gh', 'pr', 'list', '--repo', target, '--head', branch,
                             '--state', 'all', '--json', 'url'))
    if prs:
        comment(number, 'OpenCode CI previously opened: ' + prs[0]['url'])
        return True
    ref = f'refs/heads/{branch}'
    if not checked('git', 'ls-remote', 'origin', ref, cwd=checkout):
        return False
    checked('git', 'fetch', '--depth', '1', 'origin', ref, cwd=checkout)
    stamp = checked('git', 'show', '-s', '--format=%b', 'FETCH_HEAD', cwd=checkout).splitlines()
    if len(stamp) != 2 or stamp[0] not in {label for label, *_ in PROVIDERS}:
        raise RunnerError('The remote branch is missing OpenCode publication metadata')
    open_draft(target, base, branch, number, *stamp)
    return True


def publish(checkout: Path, work: Path, target: str, base: str, branch: str,
            number: int, provider: str, model: str) -> None:
    """Inputs: Successful worktree, target, issue and model.

    Outputs: A draft PR for changed files or a no-changes comment.
    Errors: Unsafe changes and publication errors propagate.
    """
    git = ('git', f'--git-dir={checkout / ".git"}', f'--work-tree={work}',
           '-c', 'core.hooksPath=/dev/null')
    checked(*git, 'add', '-A', cwd=work)
    changed = checked(*git, 'diff', '--cached', '--name-only', '--no-renames', '-z', cwd=work)
    if not changed:
        comment(number, 'OpenCode CI finished with no file changes.')
        return
    if any('.github' in Path(filename).parts for filename in changed.split('\0')):
        raise RunnerError('OpenCode proposed changes to GitHub workflows')
    secrets = [os.environ[name].encode() for name in KEYS if os.environ.get(name)]
    files = checked(*git, 'diff', '--cached', '--name-only', '--diff-filter=ACMRT', '-z', cwd=work)
    for filename in filter(None, files.split('\0')):
        blob = subprocess.run((*git, 'cat-file', 'blob', ':' + filename), cwd=work,
                              capture_output=True)
        if blob.returncode:
            raise RunnerError('Could not inspect a staged file')
        if any(secret in blob.stdout or secret in os.fsencode(filename) for secret in secrets):
            raise RunnerError('A proposed change contains a provider credential')
    checked(*git, '-c', 'user.name=OpenCode CI', '-c',
            'user.email=opencode-ci@example.com', 'commit', '-m', f'Build APCCS issue #{number}',
            '-m', f'{provider}\n{model}', cwd=work)
    checked(*git, 'push', 'origin', f'HEAD:refs/heads/{branch}', cwd=work)
    open_draft(target, base, branch, number, provider, model)


def main() -> int:
    """Inputs: Workflow environment and queue.

    Outputs: Runner exit status.
    Errors: Runner errors propagate after releasing a failed claim.
    """
    dry = os.environ['DRY_RUN'] == 'true'
    if not os.environ.get('GH_TOKEN'):
        if dry and os.environ.get('GITHUB_EVENT_NAME') == 'pull_request':
            print('Dry run skipped because this pull request has no BUILDER_TOKEN access.')
            return 0
        raise RunnerError('BUILDER_TOKEN is unavailable')
    issue = pick()
    if issue is None:
        print('No eligible OpenCode CI issue.')
        return 0
    number = issue['number']
    task, target = task_target(issue.get('body'))
    print(f'Picked APCCS issue #{number}.')
    if dry:
        if target:
            print(f'Dry run would claim the issue, branch {target} at opencode-ci/{number}, '
                  'try NVIDIA NIM, SambaNova Cloud and Groq in order, and open a draft if files change.')
        else:
            print('Dry run would claim the issue, comment on the invalid Repository line and stop.')
        return 0

    claim(number)
    run_url = (f'https://github.com/{os.environ["GITHUB_REPOSITORY"]}'
               f'/actions/runs/{os.environ["GITHUB_RUN_ID"]}')
    try:
        comment(number, 'Taken by OpenCode CI: ' + run_url)
        if not target:
            comment(number, 'OpenCode CI stopped. Put exactly one Repository: line above the '
                    'first --- line, naming someonee12345678-hue/apccs or someonee12345678-hue/uclrcde.')
            return 0

        with tempfile.TemporaryDirectory(prefix='opencode-ci-') as directory:
            temp = Path(directory)
            checkout = temp / 'checkout'
            branch = f'opencode-ci/{number}'
            checked('gh', 'auth', 'setup-git', '--hostname', 'github.com')
            checked('git', 'clone', '--depth', '1', f'https://github.com/{target}.git', str(checkout))
            base = checked('git', 'branch', '--show-current', cwd=checkout)
            checked('git', 'switch', '-c', branch, cwd=checkout)
            if resume_publication(checkout, target, base, branch, number):
                return 0
            if any(os.environ.get(name) for name in KEYS):
                prepare_image(temp)
            result, failures = try_providers(temp, checkout, task)
            if result:
                work, provider, model = result
                publish(checkout, work, target, base, branch, number, provider, model)
                return 0
            comment(number, '\n'.join(failures))
    except (RunnerError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        issue_command('edit', number, '--remove-label', TAKEN)
        raise
    issue_command('edit', number, '--remove-label', TAKEN)
    return 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RunnerError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        raise SystemExit('OpenCode CI stopped due to a runner error') from None
