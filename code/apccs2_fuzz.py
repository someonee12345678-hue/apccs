"""A small fuzzer: throws damaged text at every function that reads something from outside.

It changes good examples at random, keeps the ones that reach new lines of
code, and cuts each input that breaks something down to the smallest one
that still breaks it. Python's standard library only, no AI.

Inputs: the table of readers below.
Outputs: what broke, where, and the smallest text that does it.
Errors: a fuzzer that can't run ends red.
"""
import random
import signal
import sys
import time
from pathlib import Path

import apccs2_capability
import apccs2_conductor
import apccs2_donecheck
import apccs2_failure_modes
import apccs2_fixit_diagnosis
import apccs2_fixit_patch
import apccs2_mission_bots
import apccs2_prompt_brief
import apccs2_security
import apccs2_state_cards
import apccs2_tool_rules

CODE = str(Path(__file__).resolve().parent)
TOO_SLOW = 2.0
NASTY = ("\0", "\ud83d", "\u2028", "\r", "\t", "{", "}", "[" * 1500, "'", '"', "\\", "%s", "<!--", "-->", "```", "@", "#", ": ", "==",
         "9" * 400, "-1", "1e999", "null", "None", "NaN", "\u202e", "é", "\n---\n", "https://", "://[", " " * 3000, "a" * 5000)
# function, what stands before the damaged text, good examples, errors that are a proper answer
TARGETS = (
    (apccs2_security.scan_text, ("repo", "notes.md"), ("api_key = 'q8Zt4LmX2vB7nR5k'\n", "token: none\n"), ()),
    (apccs2_security.scan_workflow, ("repo", ".github/workflows/x.yml"), ("on: push\njobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n      - run: echo hi\n",), ()),
    (apccs2_security.parse_dependencies, ("package.json",), ('{"dependencies": {"left-pad": "^1.3.0"}}',), ()),
    (apccs2_security.parse_dependencies, ("requirements.txt",), ("torch==2.4.0\nspaces>=0.30\n",), ()),
    (apccs2_security.parse_dependencies, ("pyproject.toml",), ('dependencies = ["requests==2.32.0"]\n',), ()),
    (apccs2_security.parse_security_links, (), ("| Key | New key | Old key |\n|---|---|---|\n| A_KEY | https://a.example/new | https://a.example/old |\n",), ()),
    (apccs2_security.redact, (), ("nothing here", "sk-abcdefghijklmnopqrstuvwxyz0123456789"), ()),
    (apccs2_capability.parse_usage, (), ("USAGE: codex 40% left, resets 2026-12-29 13:00\n", "Tokens: 1,234 in (1,000 cached), 56 out"), (ValueError,)),
    (apccs2_donecheck.parse_items, (), ("## Done\n- [ ] one\n- [x] two\n1. three\n",), (ValueError,)),
    (apccs2_fixit_diagnosis.diagnose, (), ("FAIL: test_a (test_x.X.test_a)\nTraceback (most recent call last):\n  File \"code/test_x.py\", line 3, in test_a\nAssertionError: 1 != 2\n",), (ValueError,)),
    (apccs2_fixit_patch.parse_patch, (), ("--- a/code/x.py\n+++ b/code/x.py\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n",), (ValueError,)),
    (apccs2_mission_bots.classify_failure, (), ("HTTP 429: rate limit, try again in 3 hours", "timed out after 600s"), (ValueError,)),
    (apccs2_state_cards.parse_time, (), ("2026-12-27T20:00:00Z", "2026-12-27"), (ValueError,)),
    (apccs2_tool_rules.parse_opencode, (), ('{"permission": {"bash": "deny"}}',), (ValueError,)),
    (apccs2_failure_modes.sparse_checkout_paths, (), ("with:\n  sparse-checkout: |\n    code\n    plan\n",), (ValueError,)),
    (apccs2_conductor.parse_milestones, (), ("## Milestone 1: First\n- item\n",), (ValueError,)),
    (apccs2_prompt_brief.split_rough_request, (), ("fix the app and then test it. also the law",), (ValueError,)),
)


class Slow(Exception):
    """One input took longer than it may."""


def _ring(*_ignored: object) -> None:
    """Inputs: whatever the alarm hands over. Outputs: none. Errors: always Slow."""
    raise Slow()


def attempt(call: object, text: str, allowed: tuple = (), watching: bool = True) -> tuple:
    """Inputs: a function, one text and the errors that count as an answer. Outputs: (lines reached, fault or None). Errors: none, they are the result."""
    reached, fault = set(), None

    def watch(frame: object, event: str, _arg: object) -> object:
        """Inputs: what Python tells about each line. Outputs: itself, to go on watching. Errors: None."""
        if not frame.f_code.co_filename.startswith(CODE):
            return None
        if event == "line":
            reached.add((frame.f_code.co_filename, frame.f_lineno))
        return watch

    before = signal.signal(signal.SIGALRM, _ring)
    signal.setitimer(signal.ITIMER_REAL, TOO_SLOW)
    sys.settrace(watch if watching else None)
    try:
        call(text)
    except allowed:
        pass
    except Exception as error:
        spot = error.__traceback__
        while spot.tb_next is not None and spot.tb_next.tb_frame.f_code.co_filename.startswith(CODE):
            spot = spot.tb_next
        fault = (type(error).__name__, Path(spot.tb_frame.f_code.co_filename).name, spot.tb_lineno)
    finally:
        sys.settrace(None)
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
    if watching and fault and fault[0] == "Slow":  # watching every line makes it slower, so ask again without
        fault = attempt(call, text, allowed, watching=False)[1]
    return reached, fault


def damage(rng: random.Random, text: str, others: list) -> str:
    """Inputs: a random source, one text and the other texts. Outputs: the text with one to four things wrong. Errors: none."""
    for _ in range(rng.randint(1, 4)):
        at, to = sorted((rng.randint(0, len(text)), rng.randint(0, len(text))))
        way = rng.randrange(6)
        if way == 0:
            text = text[:at] + rng.choice(NASTY) + text[at:]
        elif way == 1:
            text = text[:at] + text[to:]
        elif way == 2:
            text = text[:to] + text[at:to] * rng.randint(1, 30) + text[to:]
        elif way == 3:
            text = text[:at] + rng.choice(others)[rng.randint(0, 20):] + text[to:]
        elif way == 4:
            text = text[:at]
        else:
            text = text[:at] + chr(rng.randint(1, 0x2fff)) + text[at + 1:]
    return text[:200_000]


def smallest(text: str, breaks: object, seconds: float = 20) -> str:
    """Inputs: a text and a check that says if it still breaks. Outputs: a much shorter text that still does. Errors: none."""
    end, size = time.time() + seconds, max(1, len(text) // 2)
    while size and time.time() < end:
        at, shorter = 0, False
        while at < len(text) and time.time() < end:
            less = text[:at] + text[at + size:]
            if less != text and breaks(less):
                text, shorter = less, True
            else:
                at += size
        size = size if shorter and size == 1 else size // 2
    return text


def fuzz(call: object, seeds: tuple, allowed: tuple = (), seconds: float = 10, seed: int = 0) -> dict:
    """Inputs: a function that takes one text, good examples, allowed errors, a time and a number for the dice.
    Outputs: {"tries", "lines", "faults": {fault: smallest input}}. Errors: none."""
    rng, shelf, lines, faults, tries, end = random.Random(seed), [], set(), {}, 0, time.time() + seconds
    waiting = list(seeds) + ["", *NASTY]
    while time.time() < end:
        text = waiting.pop() if waiting else damage(rng, rng.choice(shelf or [""]), shelf or [""])
        reached, fault = attempt(call, text, allowed)
        tries += 1
        if fault and fault not in faults:
            faults[fault] = smallest(text, lambda less, same=fault: attempt(call, less, allowed)[1] == same)
        if reached - lines or not shelf:
            lines |= reached
            shelf.append(text)
    return {"tries": tries, "lines": len(lines), "faults": faults}


def everything(seconds: float, seed: int, targets: tuple = TARGETS) -> object:
    """Inputs: seconds for each function, a number for the dice and the table. Outputs: (name, result) one by one. Errors: none."""
    for function, first, seeds, allowed in targets:
        yield (f"{function.__module__}.{function.__name__}{first or ''}", fuzz(lambda text, f=function, a=first: f(*a, text), seeds, allowed, seconds, seed))


def report(client: object, name: str, fault: tuple, text: str, seed: int) -> object:
    """Inputs: a client with create_issue, what broke, and the smallest input. Outputs: the issue, one for each fault. Errors: HTTP errors propagate."""
    kind, file, line = fault
    body = (f"Repository: someonee12345678-hue/apccs\n\n`{name}` breaks on a text from outside: `{kind}` in `code/{file}`, line {line}.\n\n"
            f"The smallest input that does it:\n\n```text\n{ascii(text)[:700]}\n```\n\nDice number {seed}. Mend it so that the function gives the answer its own docstring "
            f"promises, add this input as a test, and run `python3 code/apccs2_fuzz.py 20 {seed}` again.")
    return client.create_issue("someonee12345678-hue/apccs", f"Fuzzer: {name.split('(')[0]} breaks ({kind})", body, ["security"])


def main(argv: list) -> int:
    """Inputs: [seconds for each function] [number for the dice] [--apply to open issues]. Outputs: 0, or 1 when something broke and no issue was asked for.
    Errors: none caught, so a broken fuzzer shows as red."""
    client, argv = None, list(argv)
    if "--apply" in argv:
        argv.remove("--apply")
        import apccs2_security_daily as daily
        client = daily.QuietClient(daily.security.GitHubApiClient(daily.api, daily.pages))
    seconds, seed = float(argv[0]) if argv else 10, int(argv[1]) if len(argv) > 1 else int(time.time())
    broken = 0
    print(f"Dice number {seed}. The same number throws the same dice again.")
    for name, result in everything(seconds, seed):
        print(f"{name}: {result['tries']} tries, {result['lines']} lines reached, {len(result['faults'])} faults")
        for (kind, file, line), text in result["faults"].items():
            broken += 1
            print(f"  BROKEN: {kind} in {file} line {line}, with {ascii(text)[:300]}")
            if client is not None:
                report(client, name, (kind, file, line), text, seed)
    return 1 if broken and client is None else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
