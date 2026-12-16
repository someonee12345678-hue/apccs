"""Search local documentation and state cards.
Inputs: query and index options. Outputs: ranked snippets. Errors: invalid input or I/O failure.
"""
import argparse
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
from apccs2_doc_index import refresh, search

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("terms")
    parser.add_argument("--root", action="append", type=Path, default=[])
    parser.add_argument("--db", type=Path, default=Path.home()/".apccs/index/docs.db")
    parser.add_argument("--k", type=int, default=8)
    args = parser.parse_args()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.Connection(args.db)
    fts = refresh(db, [ROOT, *(p.resolve() for p in args.root)], Path.home()/".apccs/cards")
    for match in search(db, args.terms, fts, args.k):
        print(match)
