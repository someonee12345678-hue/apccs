"""Inputs: Candidate diff and pinned production Python source.
Outputs: Admitted change and fingerprint of the updated source.
Errors: Unsafe or unsupported edits raise ValueError.
"""

import ast
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath
import re

# Sutura: core/engine/repair-budget.ts and core/engine/patch-rules.ts.
MAX_DIFF_BYTES = 65_536
HEADER = re.compile(r"@@ -(\d{1,8})(?:,(\d{1,8}))? \+(\d{1,8})(?:,(\d{1,8}))? @@.*")
BYPASS = re.compile(
    r"skip(?:if|unless|test)?\s*\(|\bxfail\s*\(|--pass[-Ww]ith[-Nn]o[-Tt]ests|"
    r"#\s*(?:noqa|type:\s*ignore)\b|except[^:\n]*:\s*(?:\n\s*)?(?:pass|return\b)",
    re.I,
)
CONTROL = re.compile(r"tests?|tests?\.py|test_.*|.*_tests?\.py|conftest\.py|.*(?:config|settings)\.py", re.I)
PROTECTED = {"apccs_core.py", "apccs2_fixit.py", "apccs_mission_server.py"}


@dataclass(frozen=True)
class Change:
    path: str
    start: int
    before: tuple[str, ...]
    after: tuple[str, ...]


def parse_patch(diff: str) -> Change:
    """Inputs: Unified diff with one production Python hunk.
    Outputs: Path, line range and replacement.
    Errors: Invalid or unsafe changes raise ValueError.
    """
    if not diff or len(diff.encode()) > MAX_DIFF_BYTES or "\x00" in diff:
        raise ValueError("Empty or oversized repair")
    lines = diff.splitlines()
    if lines[0].startswith("diff --git "):
        git_header = lines.pop(0)
        if lines and re.fullmatch(r"index [a-f0-9]+\.\.[a-f0-9]+(?: 100644)?", lines[0]):
            lines.pop(0)
    else:
        git_header = None
    if len(lines) < 5 or not lines[0].startswith("--- a/"):
        raise ValueError("Expected one complete file update")
    path = lines[0][6:]
    parts = PurePosixPath(path).parts
    if (lines[1] != "+++ b/" + path or not re.fullmatch(r"code/(?:[\w-]+/)*[\w-]+\.py", path)
            or any(CONTROL.fullmatch(part) or part in PROTECTED for part in parts)
            or parts[-1].startswith("apccs2_fixit")
            or git_header not in (None, f"diff --git a/{path} b/{path}")):
        raise ValueError("Protected, deleted, renamed or unsupported file")
    hunk = HEADER.fullmatch(lines[2])
    if not hunk or any(line[:1] not in {" ", "-", "+"} for line in lines[3:]):
        raise ValueError("Expected one valid repair hunk")
    body = lines[3:]
    before = tuple(line[1:] for line in body if line[0] != "+")
    after = tuple(line[1:] for line in body if line[0] != "-")
    start = int(hunk[1])
    if (start < 1 or start != int(hunk[3]) or len(before) != int(hunk[2] or 1)
            or len(after) != int(hunk[4] or 1) or not before or before == after
            or any("```" in line for line in after)
            or BYPASS.search("\n".join(after))):
        raise ValueError("Invalid repair range or unsafe shortcut")
    return Change(path, start, before, after)


# Sutura: core/engine/repair-authorization.ts and repair-authorization-syntax.ts.
def authorize_patch(change: Change, source: str) -> str:
    """Inputs: Admitted change and complete pinned source.
    Outputs: SHA-256 digest of patched source.
    Errors: Invalid context, Python syntax, or embedded test change raises ValueError.
    """
    if len(source.encode()) > 1_000_000:
        raise ValueError("Baseline source exceeds the repair limit")
    lines = source.splitlines()
    offset = change.start - 1
    old_end = offset + len(change.before)
    if tuple(lines[offset:old_end]) != change.before:
        raise ValueError("Patch does not match the selected baseline")
    updated = "\n".join([*lines[:offset], *change.after, *lines[old_end:]])
    if source.endswith("\n"):
        updated += "\n"
    try:
        old_tree = ast.parse(source)
        new_tree = ast.parse(updated)
    except SyntaxError as error:
        raise ValueError("Invalid Python repair") from error

    def _tests(tree, text):
        return [(ast.get_source_segment(text, node),
                 tuple(ast.get_source_segment(text, decorator) for decorator in node.decorator_list))
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name.lower().startswith("test")]

    if _tests(old_tree, source) != _tests(new_tree, updated):
        raise ValueError("Repair modifies an embedded test")
    return sha256(updated.encode()).hexdigest()
