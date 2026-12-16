"""Incremental local documentation search.
Inputs: local checkout files. Outputs: searchable chunks. Errors: invalid input or I/O failure.
"""
from collections.abc import Iterator
import ast
import csv
import re
import sqlite3
from pathlib import Path

FILES = 'AGENTS.md CLAUDE.md BUILDER_RUNBOOK.md PROJECTS.md README.md'.split()


def chunks(path: Path) -> Iterator[tuple]:
    """Inputs: source file. Outputs: line ranges, titles and searchable text. Errors: file or CSV errors."""
    text = path.read_text(encoding='utf8', errors='replace')
    lines = text.splitlines()
    if path.suffix == '.csv':
        reader = csv.reader(text.splitlines(keepends=True))
        start = 1
        for row in reader:
            yield start, reader.line_num, (row or [''])[0][:100], ' '.join(row)
            start = reader.line_num + 1
    elif path.suffix == '.py':
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return
        if ast.get_docstring(tree):
            node = tree.body[0]
            yield node.lineno, node.end_lineno, path.stem, ast.get_docstring(tree)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                doc = ast.get_docstring(node) or ''
                end = node.body[0].lineno if doc else node.lineno
                yield node.lineno, end, node.name, lines[node.lineno-1] + '\n' + doc.partition('\n')[0]
    else:
        title, start = path.name, 0
        for i, line in enumerate(lines):
            heading = re.match(r'^ {0,3}#{1,6}\s+(.+)', line)
            if heading or i-start == 120:
                if i > start:
                    yield start+1, i, title, '\n'.join(lines[start:i])
                start = i
                if heading:
                    title = heading[1].strip()
        if start < len(lines):
            yield start+1, len(lines), title, '\n'.join(lines[start:])


def sources(root: Path) -> Iterator[Path]:
    """Inputs: checkout. Outputs: candidate document paths. Errors: filesystem errors."""
    yield from (root / name for name in FILES)
    for pattern in ('plan/**/*.md', 'research/**/*.md', 'plan/*.csv'):
        yield from root.glob(pattern)
    yield from (p for p in root.glob('code/*.py') if not p.name.startswith('test_'))


def refresh(db: sqlite3.Connection, roots: list[Path], cards: Path, fts: bool=True) -> bool:
    """Inputs: database, checkouts and cache. Outputs: whether FTS is active. Errors: SQLite or file errors."""
    db.execute('CREATE TABLE IF NOT EXISTS files(path PRIMARY KEY,size,mtime)')
    if fts:
        try:
            db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(path UNINDEXED,a UNINDEXED,b UNINDEXED,title,body,tokenize="porter unicode61")')
        except sqlite3.OperationalError:
            fts = False
    if not fts:
        db.execute('CREATE TABLE IF NOT EXISTS docs(path,a,b,title,body)')
    old = {p:(s,m) for p,s,m in db.execute('SELECT * FROM files')}
    paths = {str(p.relative_to(root) if i == 0 else p):p
             for i,root in enumerate(roots) for p in sources(root)}
    paths.update({str(p):p for p in cards.glob('*.md')})
    with db:
        for key,p in sorted(paths.items()):
            if p.is_symlink() or not p.is_file():
                continue
            stat = p.stat()
            stamp = stat.st_size, stat.st_mtime_ns
            previous = old.pop(key, None)
            if stamp == previous:
                continue
            if previous:
                db.execute('DELETE FROM docs WHERE path=?',(key,))
            db.executemany('INSERT INTO docs VALUES(?,?,?,?,?)', ((key,*row) for row in chunks(p)))
            db.execute('INSERT OR REPLACE INTO files VALUES(?,?,?)',(key,*stamp))
        for key in old:
            db.execute('DELETE FROM docs WHERE path=?',(key,))
            db.execute('DELETE FROM files WHERE path=?',(key,))
    return 'virtual table' in db.execute("SELECT sql FROM sqlite_master WHERE name='docs'").fetchone()[0].lower()


def search(db: sqlite3.Connection, question: str, fts: bool, k: int=8) -> list[str]:
    """Inputs: query and index settings. Outputs: ranked snippets. Errors: SQLite errors."""
    words = set(re.findall(r'[^\W_]+', question.lower()))
    if not words or k < 1:
        return []
    if fts:
        query = ' OR '.join(f'"{w}"' for w in sorted(words))
        rows = db.execute('SELECT *, -bm25(docs) FROM docs WHERE docs MATCH ?', (query,))
    else:
        def _score(body):
            return sum(w in words for w in re.findall(r'[^\W_]+', body.lower()))
        db.create_function('score', 1, _score)
        rows = db.execute("SELECT *, score(title||' '||body) AS points FROM docs WHERE points>0")
    def _rank(row):
        path,a,b,title,body,points = row
        weight = 4 if path in ('AGENTS.md','plan/RULEBOOK.md') else 1
        coverage = len(words.intersection(re.findall(r'[^\W_]+', body.lower())))
        return -points*weight*(1+coverage), path, a
    results = []
    for path,a,b,title,body,_ in sorted(rows,key=_rank)[:k]:
        lines = body.splitlines() or ['']
        i = max(range(len(lines)), key=lambda j: len(words.intersection(re.findall(r'\w+',lines[j].lower()))))
        snippet = (lines[i:i+2]+[''])[:2]
        results.append(f'{path}:{a}-{b} {title[:120]}\n{snippet[0][:180]}\n{snippet[1][:180]}')
    return results
