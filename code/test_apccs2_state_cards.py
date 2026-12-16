"""Inputs: temporary fixtures. Outputs: apccs2_state_cards test results. Errors: assertion failures."""
from datetime import UTC, datetime
from pathlib import Path
import tempfile
from tempfile import NamedTemporaryFile
import unittest
from unittest.mock import Mock
from apccs2_state_cards import describe, run

BODY = '## Decided\n## Open\n## Next step\n## Links\nUpdated: 2026-01-01T12:00Z by demo'


def _fixture(path: Path, body: str) -> None:
    with NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as stream:
        print(body, end='', file=stream)
    Path(stream.name).replace(path)


class Cards(unittest.TestCase):
    def _prepare(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name)/'input'
        self.item = dict(title='State: demo',body=BODY,state='open',number=1,
                         labels=[dict(name='state-card')],html_url='link')

    def test_invalid(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified invalid behavior. Errors: assertion failure."""
        self._prepare()
        github = Mock()
        for body in (BODY.replace('## Next step',''),BODY+' word'*(301-len(BODY.split()))):
            _fixture(self.file, body)
            with self.assertRaisesRegex(ValueError,'SC_'):
                run('write','demo',self.file,github)
        github.assert_not_called()

    def test_upsert_and_pull(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified upsert and pull behavior. Errors: assertion failure."""
        self._prepare()
        _fixture(self.file, BODY)
        github = Mock(side_effect=[[],{},[self.item],{},[self.item,dict(self.item,state='closed',title='State: old')]])
        for _ in range(2):
            run('write','demo',self.file,github)
        self.assertEqual('State: demo',github.call_args_list[1].args[1]['title'])
        self.assertEqual(1,github.call_args.args[2])
        cache = self.file.parent/'cards'
        run('pull',cache,github=github)
        self.assertEqual([BODY],[p.read_text() for p in cache.iterdir()])

    def test_pull_drops_closed(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified cache reconciliation. Errors: assertion failure."""
        self._prepare()
        cache = self.file.parent/'cards'
        cache.mkdir(parents=True, exist_ok=True)
        (cache/'old.md').write_text('retired decision', encoding='utf8')
        (cache/'notes.txt').write_text('kept', encoding='utf8')
        github = Mock(side_effect=[[self.item]])
        run('pull',cache,github=github)
        self.assertEqual(['demo.md','notes.txt'],sorted(p.name for p in cache.iterdir()))

    def test_stale(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified stale behavior. Errors: assertion failure."""
        self._prepare()
        now = datetime(2026,2,1,tzinfo=UTC)
        self.assertNotIn('stale',next(describe([self.item],now,True)))
        self.assertIn('stale',next(describe([self.item,dict(title='Fix demo',labels=[])],now,True)))


if __name__ == "__main__":
    unittest.main()
