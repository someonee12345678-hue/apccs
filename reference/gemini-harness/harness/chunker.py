"""Token-math planner ("main brain"): size a job, split it into passes that fit, map then reduce.

Rules:
- Budget per pass = model input window x fill ratio - prompt overhead - reserved output.
  fill_ratio 0.25 is a cautious starting point (smaller passes are easier to check and cheaper to
  retry); tune it from the ledger once real runs exist.
- Split on paragraph/section boundaries, never mid-sentence; keep a small overlap so a rule that
  straddles a boundary is seen whole by at least one pass.
- Each chunk keeps its character offsets so every finding can point back to its exact place.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from .transport import estimate_tokens


@dataclass
class Chunk:
    index: int
    start: int          # character offset in the original text
    end: int
    text: str
    tokens: int


def plan_budget(max_input: int, *, fill_ratio: float = 0.25, overhead_tokens: int = 2000,
                reserve_output: int = 8192) -> int:
    return max(1000, int(max_input * fill_ratio) - overhead_tokens - reserve_output)


_SPLIT = re.compile(r"\n\s*\n")   # blank line = paragraph boundary


def split_text(text: str, budget_tokens: int, *, overlap_paras: int = 1,
               count: Callable[[str], int] = estimate_tokens) -> list[Chunk]:
    paras: list[tuple[int, int]] = []
    pos = 0
    for m in _SPLIT.finditer(text):
        if m.start() > pos:
            paras.append((pos, m.start()))
        pos = m.end()
    if pos < len(text):
        paras.append((pos, len(text)))

    chunks: list[Chunk] = []
    i = 0
    while i < len(paras):
        start_i = i
        tok = 0
        while i < len(paras):
            t = count(text[paras[i][0]:paras[i][1]])
            if tok and tok + t > budget_tokens:
                break
            tok += t
            i += 1
            if tok >= budget_tokens:   # a single huge paragraph becomes its own chunk
                break
        s, e = paras[start_i][0], paras[i - 1][1]
        chunks.append(Chunk(len(chunks), s, e, text[s:e], tok))
        if i < len(paras):
            i = max(start_i + 1, i - overlap_paras)
    return chunks


def map_prompts(task: str, chunks: list[Chunk], doc_name: str) -> list[str]:
    n = len(chunks)
    return [
        f"{c.text}\n\n---\nThis is part {c.index + 1} of {n} of '{doc_name}' "
        f"(characters {c.start}-{c.end}). Based only on the text above: {task}\n"
        "If this part does not contain the answer, say so in the gaps field; do not guess."
        for c in chunks
    ]


def reduce_prompt(task: str, partial_answers: list[str]) -> str:
    joined = "\n\n".join(f"[Part {i + 1}]\n{a}" for i, a in enumerate(partial_answers))
    return (f"{joined}\n\n---\nAbove are answers from separate parts of one document set. "
            f"Combine them into one answer to: {task}\n"
            "Keep every source and quote exactly as given. Where parts disagree, list both and say so in gaps.")
