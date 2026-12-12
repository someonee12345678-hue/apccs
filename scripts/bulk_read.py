"""Ask a focused question about local text files.

Inputs: question and file paths. Outputs: structured text. Errors: invalid inputs exit with usage.
"""
import argparse
from pathlib import Path
from collections.abc import Callable, Iterable
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))
from apccs2_bulk_reader import bulk_read


def main() -> None:
    """Inputs: question and file paths. Outputs: structured text. Errors: invalid inputs exit with usage."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ask", required=True)
    parser.add_argument("files", nargs="+")
    args = parser.parse_args()
    try:
        print(bulk_read(args.ask, args.files))
    except (OSError, ValueError, sqlite3.Error):
        parser.error("Check the question, input files and local cache access.")


if __name__ == "__main__":
    main()
