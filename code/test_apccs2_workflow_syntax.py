"""Every GitHub workflow file must be syntactically loadable by GitHub.

Why this file exists (18 Dec 2026). .github/workflows/usage-view.yml carried
this line:

    if: github.event_name != 'issue_comment' || ... || contains(body, 'USAGE: Codex OUT')

The value after "if:" is a plain YAML scalar. The single quotes inside it are
ordinary characters, not YAML quoting, because the scalar does not begin with
one. A colon followed by a space ends a plain scalar, so "USAGE: Codex OUT"
made the whole file invalid. GitHub could not read it: every run failed at
startup with zero jobs, the workflow was listed by its path instead of its
name, and the Owner's usage view never ran once. Nothing in the test suite
looked at these files, so nothing said so.

PyYAML is not available here (this suite is standard library only), so this
checks the specific mistake that is easy to make and silent when made: an
unquoted value that contains a colon-space, or that ends in a colon. Block
scalar bodies (run: | and friends) are skipped, because their contents are
text and may hold anything.

Inputs: the workflow files in .github/workflows.
Outputs: a failure naming any line GitHub would refuse to read.
Errors: assertion failures; a missing workflow folder.
"""

from __future__ import annotations

import pathlib
import re
import unittest

WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"

KEY_LINE = re.compile(r"^(?P<indent>\s*)(?:- )?(?P<key>[A-Za-z_][\w .@/-]*)\s*:(?P<rest>.*)$")
BLOCK_SCALAR = re.compile(r"^[|>][+-]?\d*$")
QUOTED_OR_STRUCTURAL = ("'", '"', "|", ">", "&", "*", "[", "{", "#", "!")


def offending_lines(text: str) -> list[tuple[int, str]]:
    """Inputs: a workflow file's text. Outputs: (line number, line) for each
    plain scalar that YAML would cut short. Errors: none."""
    bad: list[tuple[int, str]] = []
    skip_deeper_than: int | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if skip_deeper_than is not None:
            if not stripped or len(line) - len(line.lstrip()) > skip_deeper_than:
                continue
            skip_deeper_than = None
        if not stripped or stripped.startswith("#"):
            continue
        match = KEY_LINE.match(line)
        if not match:
            continue
        value = match["rest"].strip()
        if BLOCK_SCALAR.match(value):
            skip_deeper_than = len(match["indent"])
            continue
        if not value or value.startswith(QUOTED_OR_STRUCTURAL):
            continue
        value = value.split(" #", 1)[0].rstrip()
        if ": " in value or value.endswith(":"):
            bad.append((number, line.rstrip()))
    return bad


class WorkflowSyntaxTest(unittest.TestCase):
    def test_wf_1_the_workflow_folder_is_where_we_think_it_is(self) -> None:
        """Inputs: the repository layout. Outputs: proof the folder this test
        guards actually exists. Errors: assertion failures."""
        self.assertTrue(WORKFLOWS.is_dir(), f"no workflow folder at {WORKFLOWS}")
        self.assertTrue(sorted(WORKFLOWS.glob("*.yml")), "no workflow files found")

    def test_wf_2_no_workflow_has_an_unquoted_value_holding_a_colon(self) -> None:
        """Inputs: every workflow file. Outputs: a failure naming each line YAML
        would cut short. Errors: assertion failures."""
        complaints: list[str] = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for number, line in offending_lines(path.read_text()):
                complaints.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(
            [], complaints,
            "A colon followed by a space ends an unquoted YAML value, which makes "
            "the whole file unreadable and every run fail at startup with no job. "
            "Quote the value or use a block scalar (if: >-).\n  "
            + "\n  ".join(complaints))

    def test_wf_3_the_check_catches_the_mistake_it_was_written_for(self) -> None:
        """Inputs: the exact line that broke usage-view.yml. Outputs: proof the
        check still reports it. Errors: assertion failures."""
        broken = (
            "jobs:\n"
            "  refresh:\n"
            "    if: github.event_name != 'x' || contains(body, 'USAGE: Codex OUT')\n")
        self.assertEqual(1, len(offending_lines(broken)))

    def test_wf_4_the_check_leaves_correct_files_alone(self) -> None:
        """Inputs: a correct workflow, block scalars included. Outputs: proof the
        check stays quiet. Errors: assertion failures."""
        fine = (
            "name: Usage view\n"
            "on:\n"
            "  schedule:\n"
            "    - cron: '*/30 * * * *'\n"
            "jobs:\n"
            "  refresh:\n"
            "    if: >-\n"
            "      contains(body, 'USAGE: Codex OUT')\n"
            "    steps:\n"
            "      - run: |\n"
            "          echo \"note: a colon in a script is fine\"\n"
            "      - name: Done\n"
            "        run: echo ok\n")
        self.assertEqual([], offending_lines(fine))


if __name__ == "__main__":
    unittest.main()
