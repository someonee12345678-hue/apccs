"""Run ledger: one SQLite file that records every job, every API attempt, quota use and spend.

Why SQLite: it matches UCLRCDE's deterministic core, needs no server, survives restarts, and a
GitHub Actions run can commit it back to the repo. The ledger makes jobs idempotent: a job with
the same idempotency key that already succeeded is returned from the ledger, not re-billed.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id      TEXT PRIMARY KEY,
  idem_key    TEXT UNIQUE,
  kind        TEXT,
  chain       TEXT,
  data_class  TEXT,
  status      TEXT,          -- queued | running | done | failed | blocked
  created_at  REAL,
  updated_at  REAL,
  model_used  TEXT,
  attempts    INTEGER DEFAULT 0,
  cost_usd    REAL DEFAULT 0,
  request     TEXT,          -- JSON (prompt text omitted for private jobs)
  result      TEXT,          -- JSON
  error       TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id         TEXT,
  model          TEXT,
  attempt_no     INTEGER,
  started_at     REAL,
  ended_at       REAL,
  outcome        TEXT,       -- ok | retry | next_model | stop_job | stop_all | invalid | repair
  http_code      INTEGER,
  finish_reason  TEXT,
  prompt_tokens  INTEGER,
  output_tokens  INTEGER,
  thought_tokens INTEGER,
  tool_tokens    INTEGER,
  cost_usd       REAL,
  detail         TEXT
);
CREATE TABLE IF NOT EXISTS quota (
  model         TEXT,
  day_pt        TEXT,        -- YYYY-MM-DD in Pacific time (Google's reset clock)
  requests      INTEGER DEFAULT 0,
  input_tokens  INTEGER DEFAULT 0,
  exhausted     INTEGER DEFAULT 0,
  PRIMARY KEY (model, day_pt)
);
CREATE TABLE IF NOT EXISTS citations (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id       TEXT,
  claim        TEXT,
  url          TEXT,
  final_url    TEXT,
  http_status  INTEGER,
  trusted      INTEGER,
  quote        TEXT,
  status       TEXT,         -- verified | near_match | quote_not_found | fetch_failed | no_quote
  score        REAL,
  support      TEXT,         -- supported | partial | unsupported | unchecked
  checked_at   REAL
);
CREATE INDEX IF NOT EXISTS attempts_job ON attempts(job_id);
"""


class Ledger:
    def __init__(self, path: str | Path, tz: str = "America/Los_Angeles"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.tz = ZoneInfo(tz)

    # ------------------------------------------------------------ time
    def day_pt(self, now: float | None = None) -> str:
        return datetime.fromtimestamp(now or time.time(), self.tz).strftime("%Y-%m-%d")

    # ------------------------------------------------------------ jobs
    def find_done(self, idem_key: str) -> dict | None:
        row = self.db.execute("SELECT * FROM jobs WHERE idem_key=? AND status='done'", (idem_key,)).fetchone()
        return dict(row) if row else None

    def find_by_idem(self, idem_key: str) -> dict | None:
        row = self.db.execute("SELECT * FROM jobs WHERE idem_key=?", (idem_key,)).fetchone()
        return dict(row) if row else None

    def start_job(self, job_id: str, idem_key: str, kind: str, chain: str, data_class: str, request: dict) -> None:
        now = time.time()
        self.db.execute(
            "INSERT INTO jobs(job_id,idem_key,kind,chain,data_class,status,created_at,updated_at,request) "
            "VALUES(?,?,?,?,?,'running',?,?,?) "
            "ON CONFLICT(job_id) DO UPDATE SET status='running', updated_at=excluded.updated_at",
            (job_id, idem_key, kind, chain, data_class, now, now, json.dumps(request)),
        )
        self.db.commit()

    def finish_job(self, job_id: str, status: str, *, model: str | None = None, result: Any = None,
                   error: str | None = None) -> None:
        agg = self.db.execute("SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) c FROM attempts WHERE job_id=?",
                              (job_id,)).fetchone()
        self.db.execute(
            "UPDATE jobs SET status=?, updated_at=?, model_used=?, attempts=?, cost_usd=?, result=?, error=? "
            "WHERE job_id=?",
            (status, time.time(), model, agg["n"], agg["c"],
             json.dumps(result) if result is not None else None, error, job_id),
        )
        self.db.commit()

    def job(self, job_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ attempts
    def log_attempt(self, job_id: str, model: str, attempt_no: int, started: float, outcome: str, *,
                    http_code: int | None = None, finish_reason: str | None = None,
                    usage: dict | None = None, cost: float = 0.0, detail: str = "") -> None:
        u = usage or {}
        self.db.execute(
            "INSERT INTO attempts(job_id,model,attempt_no,started_at,ended_at,outcome,http_code,finish_reason,"
            "prompt_tokens,output_tokens,thought_tokens,tool_tokens,cost_usd,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, model, attempt_no, started, time.time(), outcome, http_code, finish_reason,
             u.get("prompt_tokens", 0), u.get("output_tokens", 0), u.get("thought_tokens", 0),
             u.get("tool_tokens", 0), cost, detail[:2000]),
        )
        self.db.commit()

    def spend_today(self) -> float:
        # Attempts started since midnight Pacific.
        day = self.day_pt()
        midnight = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=self.tz).timestamp()
        row = self.db.execute("SELECT COALESCE(SUM(cost_usd),0) c FROM attempts WHERE started_at>=?",
                              (midnight,)).fetchone()
        return float(row["c"])

    # ------------------------------------------------------------ quota
    def quota_used(self, model: str) -> tuple[int, int, bool]:
        row = self.db.execute("SELECT requests,input_tokens,exhausted FROM quota WHERE model=? AND day_pt=?",
                              (model, self.day_pt())).fetchone()
        return (row["requests"], row["input_tokens"], bool(row["exhausted"])) if row else (0, 0, False)

    def quota_add(self, model: str, requests: int, input_tokens: int) -> None:
        self.db.execute(
            "INSERT INTO quota(model,day_pt,requests,input_tokens) VALUES(?,?,?,?) "
            "ON CONFLICT(model,day_pt) DO UPDATE SET requests=requests+excluded.requests, "
            "input_tokens=input_tokens+excluded.input_tokens",
            (model, self.day_pt(), requests, input_tokens),
        )
        self.db.commit()

    def mark_exhausted(self, model: str) -> None:
        self.db.execute(
            "INSERT INTO quota(model,day_pt,exhausted) VALUES(?,?,1) "
            "ON CONFLICT(model,day_pt) DO UPDATE SET exhausted=1", (model, self.day_pt()))
        self.db.commit()

    # ------------------------------------------------------------ citations
    def log_citation(self, job_id: str, c: dict) -> None:
        self.db.execute(
            "INSERT INTO citations(job_id,claim,url,final_url,http_status,trusted,quote,status,score,support,checked_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, c.get("claim"), c.get("url"), c.get("final_url"), c.get("http_status"),
             int(bool(c.get("trusted"))), c.get("quote"), c.get("status"), c.get("score"),
             c.get("support", "unchecked"), time.time()),
        )
        self.db.commit()

    def status_report(self) -> dict:
        day = self.day_pt()
        q = [dict(r) for r in self.db.execute("SELECT * FROM quota WHERE day_pt=?", (day,))]
        jobs = {r["status"]: r["n"] for r in self.db.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
        return {"day_pt": day, "spend_today_usd": round(self.spend_today(), 4), "quota_today": q, "jobs": jobs}
