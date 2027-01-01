"""Inputs: the cache cards in plan/cache_cards.json, the shared file
size, the helper count, and the counts a provider sent back.
Outputs: a start plan for a swarm, one proof row per run, and a
card state that says whether sharing really works for us.
Errors: CacheCardError (a ValueError) with a CC_ code.

This adds a cache check to the router we have. It is not another
router, it calls nobody, and it never stores the text of a file.
"""

import hashlib
import json
from datetime import date
from pathlib import Path

CARDS_PATH = Path(__file__).resolve().parent.parent / "plan" / "cache_cards.json"
RUNS_PATH = CARDS_PATH.with_name("cache_runs.jsonl")
HOWS = ("save_once", "one_first")
WORKED_SHARE = 0.8
MIN_RUNS = 3
STALE_DAYS = 30
FIELDS = ("company", "how", "first", "smallest_tokens", "lasts_minutes",
          "write_price", "read_price", "counter", "source", "read_on", "try_this")


class CacheCardError(ValueError):
    """Inputs: a CC_ coded message. Outputs: the error. Errors: none."""


def _count(value: object, name: str) -> int:
    """Inputs: a value that should be a whole number, and its name.
    Outputs: the number. Errors: CacheCardError for anything else.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CacheCardError(f"CC_BAD_COUNT: {name} must be a whole number, 0 or more")
    return value


def check_cards(payload: dict) -> dict:
    """Inputs: the parsed card file.
    Outputs: cards by company name.
    Errors: CacheCardError for a missing field, an unknown way of
    sharing, a bad price, or the same company twice.
    """
    cards = {}
    for card in payload["cards"]:
        for field in FIELDS:
            if card.get(field) in (None, ""):
                raise CacheCardError(f"CC_MISSING: a card needs {field}")
        if card["how"] not in HOWS:
            raise CacheCardError("CC_BAD_HOW: sharing is save_once or one_first")
        if not 0 <= card["read_price"] < card["write_price"]:
            raise CacheCardError("CC_BAD_PRICE: reading must cost less than writing")
        if card["company"] in cards:
            raise CacheCardError(f"CC_TWICE: two cards for {card['company']}")
        cards[card["company"]] = card
    return cards


def load_cards() -> dict:
    """Inputs: none; reads plan/cache_cards.json.
    Outputs: checked cards by company name.
    Errors: CacheCardError for a bad card, OSError for no file.
    """
    return check_cards(json.loads(CARDS_PATH.read_text(encoding="utf-8")))


def plan_swarm(card: dict | None, shared_text: str, tokens: int, helpers: int,
               state: str = "NOT TESTED", legal: bool = False) -> dict:
    """Inputs: a card (None when a company has none), the shared
    text, its size in tokens, the helper count, the card's state,
    and whether the work is legal work.
    Outputs: how to start, how many go first, what it costs counted
    in whole files, the plain reason, and a fingerprint of the
    text. Every helper must send text with that same fingerprint.
    Errors: CacheCardError for bad counts, or legal work on a card
    that forbids it.
    """
    _count(tokens, "tokens")
    if _count(helpers, "helpers") < 1:
        raise CacheCardError("CC_BAD_COUNT: a swarm needs a helper")
    plan = {"start": "no_cache", "first": helpers, "files_paid": float(helpers),
            "files_without": helpers,
            "fingerprint": hashlib.sha256(shared_text.encode("utf-8")).hexdigest()}
    if card is None:
        return dict(plan, reason="No card for this company, so every helper pays in full.")
    if legal and card.get("never_legal"):
        raise CacheCardError("CC_NO_LEGAL: legal work never goes to this company")
    if state == "STOPPED WORKING":
        return dict(plan, reason="Our last runs missed the cache, so it is switched off.")
    if tokens < card["smallest_tokens"]:
        return dict(plan, reason="The shared file is too small for this company's cache.")
    writes = 1 if card["how"] == "save_once" else min(card["first"], helpers)
    reads = helpers if card["how"] == "save_once" else helpers - writes
    paid = round(writes * card["write_price"] + reads * card["read_price"], 2)
    if paid >= helpers:
        return dict(plan, reason="Too few helpers for sharing to save anything.")
    return dict(plan, start=card["how"], first=min(card["first"], helpers),
                files_paid=paid, reason=card["try_this"])


def proof_row(company: str, when: str, route: str, runs: list, proof: str) -> dict:
    """Inputs: the company, the date, the route the calls took, one
    record per helper that should have hit the cache (tokens in,
    tokens from cache, answer right), and a link that proves it.
    Outputs: one row of counts and its result. A missing counter is
    NOT REPORTED, never a hit and never a zero.
    Errors: CacheCardError for no helpers, no proof or bad counts.
    """
    if not runs or not proof:
        raise CacheCardError("CC_NO_PROOF: a row needs helpers and a proof link")
    date.fromisoformat(when)
    row = {"company": company, "date": when, "route": route, "helpers": len(runs),
           "right": sum(1 for run in runs if run.get("right") is True), "proof": proof}
    if any(run.get("cached") is None for run in runs):
        return dict(row, tokens_in=None, cached=None, result="NOT REPORTED")
    sent = sum(_count(run["tokens_in"], "tokens_in") for run in runs)
    hit = sum(_count(run["cached"], "cached") for run in runs)
    if hit > sent:
        raise CacheCardError("CC_BAD_COUNT: more came from the cache than was sent")
    worked = sent > 0 and all(run["cached"] >= WORKED_SHARE * run["tokens_in"] for run in runs)
    return dict(row, tokens_in=sent, cached=hit, result="WORKED" if worked else "MISSED")


def card_state(rows: list, company: str, route: str, today: str) -> str:
    """Inputs: proof rows in time order, a company, a route, today.
    Outputs: NOT TESTED, TOO FEW RUNS, WORKS, STOPPED WORKING, MIXED
    or TEST AGAIN when the last proof is over 30 days old. One
    route never proves another.
    Errors: ValueError for a date that is not a date.
    """
    mine = [row for row in rows if row["company"] == company and row["route"] == route]
    if not mine:
        return "NOT TESTED"
    last = [row["result"] for row in mine[-MIN_RUNS:]]
    if last[-1] == "MISSED" and last[-2:].count("MISSED") == 2:
        return "STOPPED WORKING"
    if len(last) < MIN_RUNS:
        return "TOO FEW RUNS"
    if last.count("WORKED") < MIN_RUNS:
        return "MIXED"
    age = (date.fromisoformat(today) - date.fromisoformat(mine[-1]["date"])).days
    return "TEST AGAIN" if age > STALE_DAYS else "WORKS"


def rows_from_text(text: str) -> list:
    """Inputs: the text of the record, one JSON row per line.
    Outputs: the rows in order; an empty list for an empty record.
    Errors: json.JSONDecodeError for a damaged line.
    """
    return [json.loads(line) for line in text.splitlines() if line]


def row_line(row: dict) -> str:
    """Inputs: a proof row.
    Outputs: the line the caller adds at the end of the record.
    Errors: none.
    """
    return json.dumps(row, sort_keys=True) + "\n"
