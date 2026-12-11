"""Inputs: Provider receipts and a calendar date.
Outputs: Monthly budget and usage records.
Errors: Invalid receipts and database errors raise.
"""

import calendar
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3

from apccs2_fixit import registry as load_worker_registry, tokens
from apccs_genesis import _connect as connect_database

SOURCES = {"codex-ci", "omniroute", "local"}
DEFAULT_TOP_UP = 20_000_000


class MonthlyBudget:
    def __init__(self, path, limit):
        if type(limit) is not int or not 0 < limit < 10**15:
            raise ValueError("Set a positive monthly token budget.")
        self.path = path
        self.limit = limit

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Inputs: Ledger path.
        Outputs: An atomic database transaction.
        Errors: SQLite errors roll back the transaction.
        """
        with closing(connect_database(self.path)) as db, db:
            db.row_factory = None
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS usage (
                source TEXT, event TEXT, day TEXT, tokens INTEGER, cost INTEGER,
                PRIMARY KEY (source, event))""")
            db.execute("""CREATE TABLE IF NOT EXISTS topups (
                month TEXT PRIMARY KEY, tokens INTEGER)""")
            yield db

    def record(self, source: str, event: str, day: date, usage: str | dict | int,
               *, cost: int = 0) -> bool:
        """Inputs: Provider receipt, stable event ID, calendar day and optional microdollar cost.
        Outputs: True for a newly recorded receipt.
        Errors: Conflicting or invalid receipts raise ValueError.
        """
        if source not in SOURCES or not isinstance(event, str) or not event.strip():
            raise ValueError("A provider and stable receipt ID are required.")
        if source == "codex-ci":
            if not isinstance(usage, str):
                raise ValueError("Expected the codex-ci comment.")
            # The existing parser expects a PR comment. CI may supply its token lines alone.
            reported = tokens(usage)
            usage = reported if reported is not None else tokens("Draft PR:\n" + usage)
        elif source == "omniroute":
            if not isinstance(usage, dict):
                raise ValueError("Expected OmniRoute usage.")
            receipt = usage.get("usage", usage)
            if not isinstance(receipt, dict):
                raise ValueError("Expected OmniRoute usage.")
            usage = receipt.get("totalTokens", receipt.get("total_tokens"))
        if any(type(value) is not int or not 0 <= value < 10**15 for value in (usage, cost)):
            raise ValueError("Invalid provider usage.")
        row = (source, event, day.isoformat(), usage, 0 if source == "local" else cost)
        with self.transaction() as db:
            result = db.execute("INSERT OR IGNORE INTO usage VALUES (?, ?, ?, ?, ?)", row)
            if result.rowcount == 0:
                old = db.execute("SELECT * FROM usage WHERE source=? AND event=?", row[:2]).fetchone()
                if old != row:
                    raise ValueError("This receipt was already recorded with different values.")
            return bool(result.rowcount)

    def status(self, day: date, profile: str) -> dict:
        """Inputs: Calendar day and caller profile.
        Outputs: Usage, daily share, reset date and any visible card.
        Errors: Database errors propagate.
        """
        with self.transaction() as db:
            return self._status(db, day, profile)

    def _status(self, db, day, profile):
        first = date(day.year, day.month, 1)
        reset = first + timedelta(days=calendar.monthrange(day.year, day.month)[1])
        added = db.execute("SELECT tokens FROM topups WHERE month=?", (first.isoformat(),)).fetchone()
        limit = self.limit + (added[0] if added else 0)
        prior, today = db.execute(
            """SELECT COALESCE(SUM(CASE WHEN day < ? THEN tokens ELSE 0 END), 0),
                      COALESCE(SUM(CASE WHEN day = ? THEN tokens ELSE 0 END), 0)
               FROM usage WHERE day >= ? AND day <= ?""",
            (day.isoformat(), day.isoformat(), first.isoformat(), day.isoformat()),
        ).fetchone()
        used = prior + today
        share = max(0, limit - prior) // (reset - day).days
        paused = used >= limit
        snapshot = {"used": used, "limit": limit, "soft_daily_share": share,
                    "today_used": today, "above_daily_share": today > share,
                    "paused": paused, "reset": reset.isoformat()}
        if paused:
            snapshot["message"] = f"We've used this month's building power; it comes back on {reset:%Y-%m-%d}."
        if profile == "owner" and used * 5 >= limit * 4:
            snapshot["owner_card"] = {
                "title": "Kid monthly budget used up" if paused else "Kid monthly budget at 80% or more",
                "add_more": DEFAULT_TOP_UP if paused else None,
            }
        return snapshot

    def add_more(self, day: date, profile: str) -> dict:
        """Inputs: Calendar day and caller profile.
        Outputs: Budget after an Owner top-up.
        Errors: Unauthorized callers and a budget with capacity raise.
        """
        if profile != "owner":
            raise PermissionError("Only the Owner can add building power.")
        with self.transaction() as db:
            if not self._status(db, day, profile)["paused"]:
                raise ValueError("The monthly budget still has building power.")
            db.execute("""INSERT INTO topups VALUES (?, ?) ON CONFLICT(month)
                          DO UPDATE SET tokens = tokens + excluded.tokens""",
                       (day.replace(day=1).isoformat(), DEFAULT_TOP_UP))
            return self._status(db, day, profile)

    def require_available(self, day: date) -> None:
        """Inputs: Calendar day.
        Outputs: Allows the caller to continue if budget remains.
        Errors: PermissionError with the reset message when paused.
        """
        status = self.status(day, "kid")
        if status["paused"]:
            raise PermissionError(status["message"])


def workspace_budget(root: str | Path, settings: dict | None = None) -> MonthlyBudget:
    """Inputs: Workspace and optional worker registry.
    Outputs: Budget configured for the kid profile.
    Errors: Invalid configuration or unreadable overlay raises.
    """
    profile = (load_worker_registry() if settings is None else settings)["profiles"]["kid"]
    limit = profile.get("monthly_tokens")
    if limit is None:
        overlay = Path(__file__).with_name("apccs2_kid_profile.json")
        limit = json.loads(overlay.read_text(encoding="utf-8"))["profiles"]["kid"]["monthly_tokens"]
    return MonthlyBudget(Path(root) / ".apccs-kid-usage.sqlite3", limit)
