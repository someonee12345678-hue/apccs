"""Find the five strongest local matches in repository source and plan files.

Inputs: search terms. Outputs: ranked local lines. Errors: unreadable sources raise OSError.
"""
import argparse
from collections.abc import Iterator
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
from apccs2_bulk_reader import hits


def sources() -> Iterator[tuple[Path, str]]:
    """Inputs: repository root. Outputs: paths and text. Errors: OSError on read failure."""
    for folder in ("plan", "code", "scripts"):
        for path in sorted((ROOT / folder).glob("*")):
            if path.suffix in {".py", ".md", ".csv", ".json"} and not path.is_symlink():
                yield path.relative_to(ROOT), path.read_text(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("terms")
    print(*hits(parser.parse_args().terms, sources()), sep="\n")
