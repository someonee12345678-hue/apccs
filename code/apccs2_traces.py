"""Append redacted completion receipts for local distillation.

Inputs: Finished-task receipts, a project profile and owner policy.
Outputs: One redacted JSONL row when included.
Errors: Invalid input and filesystem failures raise.
"""

import argparse
from datetime import date
import json
import fcntl
from pathlib import Path
import re

from apccs_core import redact_personal_identifiers
from apccs_q1_part3 import _b31_write_atomic as atomic_replace

FIELDS = frozenset({"task_text", "stack", "tier", "final_patch", "test_results", "outcome", "tokens"})
SECRET = re.compile(
    r"""(?ix)
    \b(?:password|passwd|secret|(?:api|private|client|access|auth|refresh)[_-]?(?:key|token|secret)|token|authorization)
    ["']?\s*[:=]\s*["']?(?:bearer\s+)?([^\s"'\x60,;}{]+)
    |\bbearer\s+([^\s"'\x60,;}{]+)
    """
)
PRIVATE_KEY = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)")
PROVIDER_SECRET = re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|xox[baprs]-|AKIA)[A-Za-z0-9_-]{10,}\b")
PRIVATE_FILE = re.compile(
    r"(?im)^diff --git .*?(?:[/\\](?:\.env(?:\.\S*)?|auth\.json|credentials(?:\.\S*)?|[^\s]+\.(?:pem|p12|pfx|jks|keystore)))(?:\s|\"|$)"
)
PERSON = re.compile(r"""(?im)\b(?:full[_ ]?name|first[_ ]?name|last[_ ]?name|name)["']?\s*[:=]\s*["']?([^\n"'\x60,;}{]+)""")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)


def _redact(value, terms: set) -> object:
    if isinstance(value, str):
        value = PRIVATE_KEY.sub("[REDACTED]", value)
        value = PROVIDER_SECRET.sub("[REDACTED]", value)
        return redact_personal_identifiers(value, terms)
    if isinstance(value, list):
        return [_redact(item, terms) for item in value]
    if isinstance(value, dict):
        return {_redact(key, terms): _redact(item, terms) for key, item in value.items()}
    return value


def record_completion(workspace: Path, day: date, task: dict, *, project_profile: str,
                      owner_allows_kid: bool = False, private_terms: tuple[str, ...] | list[str] = ()) -> Path | None:
    """Append one finished-task row. The project profile and opt-in come from the caller.

    Inputs: Workspace, date, task and trusted project policy.
    Outputs: Monthly JSONL path or None when excluded.
    Errors: Invalid input or filesystem errors raise.
    """
    if project_profile not in {"owner", "kid"} or type(owner_allows_kid) is not bool:
        raise ValueError("A trusted project profile and explicit opt-in flag are required.")
    if project_profile == "kid" and not owner_allows_kid:
        return None
    if type(day) is not date or not isinstance(task, dict) or set(task) != FIELDS:
        raise ValueError("Supply a date and all completion fields.")
    if (task["outcome"] not in ("OK", "FAILED") or type(task["tokens"]) is not int or task["tokens"] < 0
        or any(not isinstance(task[key], str) or not task[key].strip() for key in ("task_text", "stack", "tier"))
        or not isinstance(task["final_patch"], str) or not isinstance(task["test_results"], (str, list, dict))):
        raise ValueError("Invalid finished task.")
    if not isinstance(private_terms, (list, tuple, set, frozenset)) or any(
        not isinstance(term, str) or not term for term in private_terms
    ):
        raise ValueError("Private terms must be nonempty strings in a sequence.")
    terms = set(private_terms)
    for text in _strings(task):
        terms.update(value for match in SECRET.finditer(text) for value in match.groups()
                     if value and value != "[REDACTED]")
        terms.update(match[1].strip() for match in PERSON.finditer(text) if match[1].strip())
    sanitized = dict(task)
    if PRIVATE_FILE.search(task["final_patch"]):
        sanitized["final_patch"] = "[REDACTED: credential file in patch]"
    row = {field: _redact(sanitized[field], terms) for field in sorted(FIELDS)}
    line = json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n"
    folder = Path(workspace) / "plan" / "traces"
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("Trace directories must be local.")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day:%Y-%m}.jsonl"
    append_text(path, line)
    return path


def append_text(path: Path, text: str) -> None:
    """Inputs: A local text file and UTF-8 text to append.
    Outputs: Atomically adds the text while preserving existing bytes.
    Errors: Symbolic or nonregular files and filesystem errors raise.
    """
    lock_path = path.with_name(path.name + ".lock")
    if lock_path.is_symlink() or (lock_path.exists() and not lock_path.is_file()):
        raise ValueError("The append lock must be a regular local file.")
    lock_path.touch(mode=0o600, exist_ok=True)
    lock_file = Path(lock_path)
    with lock_file.open("r", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("The append destination must be a regular local file.")
        previous = path.read_bytes() if path.exists() else b""
        atomic_replace(path, previous + text.encode("utf-8"))


def main() -> None:
    """Inputs: CLI completion receipt and owner policy.
    Outputs: Appends an allowed completion row.
    Errors: Invalid input or file errors fail.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--profile", choices=("owner", "kid"), required=True)
    parser.add_argument("--owner-allows-kid", action="store_true")
    args = parser.parse_args()
    receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
    record_completion(args.workspace, args.day, receipt, project_profile=args.profile,
                      owner_allows_kid=args.owner_allows_kid)


if __name__ == "__main__":
    main()
