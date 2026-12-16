"""Topic handoffs stored in GitHub issues.
Inputs: topic issues. Outputs: validated handoffs. Errors: invalid input or I/O failure.
"""
from collections.abc import Callable, Iterator
from datetime import datetime, UTC, timedelta
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

from apccs2_context import Handoff

TOPIC = r'[a-z]+(?:-[a-z]+)*'


def api(path: str, data: dict | None=None, number: int | None=None) -> list | dict:
    """Inputs: repository endpoint and optional issue payload. Outputs: JSON response. Errors: gh or JSON errors."""
    repo = os.getenv('GITHUB_REPOSITORY', '{owner}/{repo}')
    url = f'repos/{repo}/{path}'
    args = ['gh', 'api']
    if data is not None:
        if number:
            url += f'/{number}'
        args += ['--method', 'PATCH' if number else 'POST', url, '--input', '-']
        return json.loads(subprocess.check_output(args, input=json.dumps(data), text=True))
    url += ('&' if '?' in url else '?') + 'per_page=100'
    pages = json.loads(subprocess.check_output(args + [url, '--paginate', '--slurp'], text=True))
    return [item for page in pages for item in page]


def validate(body: str) -> datetime:
    """Inputs: card Markdown. Outputs: update time. Errors: SC_INVALID on malformed or oversized cards."""
    try:
        Handoff(body, '', '')
        if re.findall(r'^#+[ \t]+.*$', body, re.M) != [
                '## Decided', '## Open', '## Next step', '## Links'] or not body.startswith('## Decided\n'):
            raise ValueError('invalid headings')
        stamp = re.fullmatch(r'Updated: (\S+) by \S.*', body.strip().splitlines()[-1])
        if not stamp:
            raise ValueError('missing update')
        return parse_time(stamp[1])
    except ValueError as error:
        raise ValueError(f'SC_INVALID: {error}') from error


def parse_time(value: str) -> datetime:
    """Inputs: ISO timestamp. Outputs: aware time assuming UTC if omitted. Errors: invalid date."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def cards(issues: list[dict]) -> Iterator[tuple]:
    """Inputs: issue records. Outputs: validated topic names and issues. Errors: missing issue fields."""
    for item in issues:
        match = re.fullmatch('State: (' + TOPIC + ')', item['title'])
        if match and 'pull_request' not in item and any(l['name']=='state-card' for l in item['labels']):
            yield match[1], item


def describe(issues: list[dict], now: datetime, desk: bool=False) -> Iterator[str]:
    """Inputs: issues and reference time. Outputs: linked age or staleness lines. Errors: invalid timestamps."""
    for topic,item in sorted(cards(issues), key=lambda pair: pair[0]):
        try:
            updated = validate(item['body'] or '')
        except ValueError:
            updated = parse_time(item['updated_at'])
        age = now - updated
        pattern = r'\b' + topic.replace('-', '[- ]') + r'\b'
        stale = desk and age > timedelta(days=7) and any(
            other != item and re.search(pattern, other['title'] + ' ' +
                ' '.join(l['name'] for l in other['labels']), re.I) for other in issues)
        when = updated.isoformat() if desk else f'{age.days}d'
        yield f"{topic} {when} {item['html_url']}" + (' stale' if stale else '')


def run(action: str, target: str | Path | None=None, file: Path | None=None, github: Callable=api) -> None:
    """Inputs: card command and GitHub client. Outputs: printed results or issue and cache updates. Errors: SC validation, file or API errors."""
    if action in ('read','write') and not re.fullmatch(TOPIC, target):
        raise ValueError('SC_TOPIC')
    if action == 'write':
        body = file.read_text(encoding='utf8')
        validate(body)
    issues = github('issues?labels=state-card&state=all')
    opened = [i for i in issues if i['state']=='open']
    if action == 'list':
        for line in describe(opened, datetime.now(UTC)):
            print(line)
    elif action == 'pull':
        target.mkdir(parents=True, exist_ok=True)
        live = set()
        for topic,item in cards(opened):
            live.add(topic)
            path = target / (topic+'.md')
            if not path.is_symlink() and (not path.exists() or path.read_text()!=item['body']):
                with NamedTemporaryFile('w', dir=target, encoding='utf-8', delete=False) as stream:
                    print(item['body'], end='', file=stream)
                Path(stream.name).replace(path)
        # A card whose issue is closed must leave the cache: apccs2_doc_index
        # indexes every cached file, so a retired decision would keep coming
        # back from ask_docs.py as current context.
        for path in sorted(target.glob('*.md')):
            if (path.stem not in live and not path.is_symlink()
                    and path.is_file() and re.fullmatch(TOPIC, path.stem)):
                path.unlink()
    else:
        item = dict(cards(issues)).get(target)
        if action == 'read':
            if not item:
                raise ValueError('SC_MISSING')
            print(item['body'])
        elif item:
            github('issues', {'body':body, 'state':'open'}, item['number'])
        else:
            github('issues', {'title':'State: '+target,'body':body,'labels':['state-card']})
