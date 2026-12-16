"""Inputs: temporary fixtures. Outputs: apccs2_doc_index test results. Errors: assertion failures."""
import sqlite3
import tempfile
from tempfile import NamedTemporaryFile
import unittest
from pathlib import Path
from apccs2_doc_index import refresh, search


def _fixture(path: Path, body: str) -> None:
    with NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as stream:
        print(body, end='', file=stream)
    Path(stream.name).replace(path)


class Index(unittest.TestCase):
    def test_ranges_and_refresh(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified ranges and refresh behavior. Errors: assertion failure."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'README.md'
            _fixture(path, '# One\na\n# Two\nneedle\n')
            db = sqlite3.connect(':memory:')
            fts = refresh(db,[root],root/'cards')
            self.assertTrue(search(db,'needle',fts)[0].startswith('README.md:3-4'))
            changes = db.total_changes
            refresh(db,[root],root/'cards')
            self.assertEqual(changes,db.total_changes)
            _fixture(path, '# One\n'+'line\n'*299)
            refresh(db,[root],root/'cards')
            self.assertFalse(search(db,'needle',fts))
            self.assertEqual(3,len(search(db,'line',fts)))
            db.close()

    def test_fallback(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified fallback behavior. Errors: assertion failure."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _fixture(root/'README.md', 'needle')
            db = sqlite3.connect(':memory:')
            self.assertFalse(refresh(db,[root],root/'cards',False))
            self.assertTrue(search(db,'needle',False))
            self.assertFalse(search(db,'!!!',False))
            db.close()


if __name__ == "__main__":
    unittest.main()
