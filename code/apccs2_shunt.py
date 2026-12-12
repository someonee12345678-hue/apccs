"""Recognize simple whole-file reads. Uncertain commands pass through.

Inputs: tool event and cwd. Outputs: permission and reason. Errors: uncertain reads pass through.
"""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess

CONFIG = Path(__file__).resolve().parents[1] / "plan/claude_shunt.json"
ALLOW = True, ""


def _bash(command, limit):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words = list(lexer)
    if not words or "\n" in command or any(w in ";&|()<>" or w in ("&&", "||", ">>") for w in words):
        return []
    tool, *args = words
    if tool == "git" and len(args) == 2 and args[0] == "show":
        if re.fullmatch(r"[\w./][\w./~^-]*:.+", args[1]):
            return [(args[1].split(":", 1)[1], args[1])]
        return []
    if tool in ("head", "tail"):
        if args[:1] == ["-n"] and len(args) >= 2:
            count, args = args[1], args[2:]
        elif args and (match := re.fullmatch(r"(?:-n?|--lines=)(\d+)", args[0])):
            count, args = match[1], args[1:]
        else:
            return []
        if not count.isdecimal() or int(count) <= limit:
            return []
    elif tool == "sed" and args[:1] == ["-n"] and len(args) >= 2:
        match = re.fullmatch(r"(\d+),(\d+|\$)p", args[1])
        if not match or (match[2] == "$" and match[1] != "1"):
            return []
        if match[2] != "$" and int(match[2]) - int(match[1]) < limit:
            return []
        args = args[2:]
    elif tool in ("cat", "less", "more", "nl"):
        if tool == "cat" and args[:1] == ["-n"]:
            args = args[1:]
    else:
        return []
    if args[:1] == ["--"]:
        args = args[1:]
    return [] if any(a.startswith("-") for a in args) else [(a, None) for a in args]


def decide(tool_name: str, tool_input: dict, cwd: str | Path) -> tuple[bool, str]:
    """Inputs: tool event and cwd. Outputs: permission and reason. Errors: uncertain reads pass through."""
    if os.getenv("APCCS_SHUNT") == "off":
        return ALLOW
    try:
        cfg = json.loads(CONFIG.read_text())
        limit = cfg["range_lines"]
        if not cfg["enabled"]:
            return ALLOW
        if tool_name == "Read":
            if "limit" in tool_input or "offset" in tool_input:
                if tool_input.get("limit", limit) <= limit:
                    return ALLOW
            targets = [(tool_input["file_path"], None)]
        elif tool_name == "Bash":
            targets = _bash(tool_input["command"], limit)
        else:
            return ALLOW
        for name, revision in targets:
            path = Path(cwd) / Path(name).expanduser()
            if path.suffix.lower() in cfg["media"]:
                continue
            if revision:
                data = subprocess.check_output(
                    ["git", "cat-file", "blob", revision], cwd=cwd, timeout=3,
                    stderr=subprocess.DEVNULL, env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
            elif path.is_file():
                data = path.read_bytes()
            else:
                continue
            if b"\0" in data:
                continue
            n = len(data.decode("utf-8").splitlines())
            if n > cfg["max_lines"]:
                return False, (
                    f'This file has {n} lines. Ask the cheap reader instead: python3 scripts/bulk_read.py '
                    '--ask "<your question>" <file> [more files]. For a lookup use python3 scripts/ask.py '
                    f'"<terms>". For exact text before an edit, Read with offset and limit (at most {limit} lines).')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    return ALLOW
