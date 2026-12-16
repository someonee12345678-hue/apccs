"""Read, write, list or cache topic handoffs.
Inputs: topic command. Outputs: topic issue or cache updates. Errors: invalid input or I/O failure.
"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'code'))
from apccs2_state_cards import run

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('list')
    commands.add_parser('pull').add_argument('target', type=Path)
    commands.add_parser('read').add_argument('target')
    write = commands.add_parser('write')
    write.add_argument('target')
    write.add_argument('file', type=Path)
    try:
        run(**vars(parser.parse_args()))
    except (ValueError, OSError) as error:
        sys.exit(str(error))
