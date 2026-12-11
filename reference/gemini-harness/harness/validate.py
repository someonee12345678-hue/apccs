"""Deterministic checks on every answer before anyone sees it. No model calls here."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError


@dataclass
class Check:
    ok: bool
    problem: str = ""
    parsed: BaseModel | None = None


_WS = re.compile(r"\s+")


def looks_repetitive(text: str) -> str:
    """Catch the looping failure Google documents (repeated lines, tokens, newlines)."""
    if re.search(r"(\n\s*){12,}", text):
        return "long run of blank lines"
    if re.search(r"(.{1,8})\1{25,}", text, flags=re.S):
        return "a short token repeated many times"
    lines = [l.strip() for l in text.splitlines() if len(l.strip()) > 20]
    if lines:
        line, n = Counter(lines).most_common(1)[0]
        if n >= 5:
            return f"the same line repeated {n} times"
    return ""


def check_text(text: str, *, min_chars: int = 1) -> Check:
    if not text or not text.strip():
        return Check(False, "empty answer")
    if len(text.strip()) < min_chars:
        return Check(False, f"answer too short ({len(text.strip())} < {min_chars} characters)")
    rep = looks_repetitive(text)
    if rep:
        return Check(False, f"repetitive output: {rep}")
    return Check(True)


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t


def check_json(text: str, model: type[BaseModel]) -> Check:
    base = check_text(text)
    if not base.ok:
        return base
    try:
        data = json.loads(_strip_fences(text))
    except json.JSONDecodeError as e:
        return Check(False, f"not valid JSON ({e.msg} at char {e.pos}); output may be truncated")
    try:
        return Check(True, parsed=model.model_validate(data))
    except ValidationError as e:
        errs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:12])
        return Check(False, f"schema check failed: {errs}")


def repair_prompt(original_prompt: str, bad_output: str, problem: str) -> str:
    """Second pass that shows the model its own mistake. Bounded by max_repair_passes in config."""
    clipped = bad_output if len(bad_output) < 20000 else bad_output[:20000] + "\n...[cut]"
    return (
        f"{original_prompt}\n\n---\nYour previous answer failed an automatic check.\n"
        f"Problem: {problem}\nPrevious answer:\n{clipped}\n\n"
        "Return the corrected answer only. Keep every field the schema requires. "
        "Do not invent sources or quotes to fill a field: if you cannot support a claim, remove it and list it under gaps."
    )
