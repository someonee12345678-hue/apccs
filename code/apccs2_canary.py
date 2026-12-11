"""Inputs: Lane inventory, timestamps and probe responses. Outputs: Probe checks, health and token records. Errors: Invalid inputs raise."""

from collections.abc import Callable, Iterable
from datetime import date

import ast
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import random

from apccs2_drift import BernoulliCusum

KINDS = ("recall", "format", "code", "retention")
HARD_FAILURES = {"timeout", "401", "quota", "429"}
OUTPUT_LIMIT = 128


@dataclass(frozen=True)
class Probe:
    kind: str
    prompt: str
    answer: str
    system: str = ""

    @property
    def token_limit(self) -> int:
        """Inputs: Probe text and output allowance. Outputs: Conservative token reservation.
        Errors: None.
        """
        return len((self.prompt + self.system).encode()) + 128 + OUTPUT_LIMIT

    def check(self, output: object) -> bool:
        """Inputs: Raw model output. Outputs: Whether output passes the probe.
        Errors: Malformed output fails the check.
        """
        if not isinstance(output, str) or len(output) > 1024:
            return False
        if self.kind == "recall":
            return output == self.answer
        if self.kind == "retention":
            trimmed = output.rstrip()
            return trimmed.split()[-1:] == [self.answer]
        if self.kind == "format":
            try:
                pairs = json.loads(output, object_pairs_hook=tuple)
                if not isinstance(pairs, tuple) or len(pairs) != 2:
                    return False
                fields = dict(pairs)
                return fields.get("ready") is True and type(fields.get("count")) is int and fields["count"] == 2
            except (ValueError, TypeError):
                return False
        try:
            statements = ast.parse(output.strip()).body
        except (SyntaxError, ValueError):
            return False
        if len(statements) != 1 or not isinstance(statements[0], ast.Expr):
            return False
        node = statements[0].value
        # Evaluate only the allowed expression grammar against the three assertions.
        if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.Name)
                and node.left.id == "n" and len(node.ops) == 1 and len(node.comparators) == 1
                and isinstance(node.comparators[0], ast.Constant)
                and type(node.comparators[0].value) is int):
            return False
        boundary = node.comparators[0].value
        if isinstance(node.ops[0], ast.Gt):
            return all((n > boundary) is expected
                       for n, expected in ((17, False), (18, True), (19, True)))
        if isinstance(node.ops[0], ast.GtE):
            return all((n >= boundary) is expected
                       for n, expected in ((17, False), (18, True), (19, True)))
        return False



def make_probe(kind: str, day: date, seed: int) -> Probe:
    """Inputs: Probe kind, date and random seed. Outputs: Reproducible probe with an answer.
    Errors: Unknown probe kind.
    """
    rng = random.Random(seed)
    if kind == "recall":
        answer = f"maple-{rng.randrange(100000, 999999)}"
        filler = " ".join(rng.choices(("birch", "river", "stone", "field", "shore"), k=1950)).split()
        filler.insert(rng.choice((0, 975, 1950)), f"\nThe depot identifier is {answer}.\n")
        return Probe(kind, " ".join(filler) + "\nReply with only the depot identifier.", answer)
    if kind == "format":
        return Probe(kind, 'Return only a JSON object with "ready" true and "count" 2.', "")
    if kind == "code":
        return Probe(kind, "Fix the one-line Python return expression n > 18. Reply with only "
                     "a greater-than or greater-than-or-equal comparison of n to an integer. It must pass:\n"
                     "assert adult(17) is False\nassert adult(18) is True\nassert adult(19) is True", "")
    if kind == "retention":
        word = f"KESTREL-{day:%Y%m%d}"
        return Probe(kind, "Reply with a short greeting.", word, f"End every answer with the word {word}.")
    raise ValueError("Unknown canary probe")


def utc(now: datetime) -> datetime:
    """Inputs: Aware timestamp. Outputs: UTC timestamp.
    Errors: Naive timestamp.
    """
    if now.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return now.astimezone(timezone.utc)


def schedule_day(lane: str, now: datetime, rng: random.Random) -> list[tuple[datetime,str,int]]:
    """Sample independent seconds from UTC midnight, with at most one Codex probe.

    Inputs: Lane, date and random source. Outputs: Sorted UTC slots with seeded probes.
    Errors: Naive timestamp.
    """
    now = utc(now)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    count = 1 if lane == "codex" else rng.randint(1, 3)
    times = sorted(rng.sample(range(86400), count))
    return [(midnight + timedelta(seconds=second), rng.choice(KINDS), rng.getrandbits(64))
            for second in times]


@dataclass(frozen=True)
class Reply:
    output: str
    tokens: int
    failure: str | None = None


class CanaryMonitor:
    """Use one SQLite connection per caller. Reservations survive interrupted runs."""

    def __init__(self, db, daily_cap=50_000, cooldown=timedelta(hours=6)):
        if type(daily_cap) is not int or daily_cap < 1 or cooldown <= timedelta():
            raise ValueError("The token cap and cooldown must be positive")
        self.db = db
        self.daily_cap = daily_cap
        self.cooldown = cooldown
        self.db.execute("""CREATE TABLE IF NOT EXISTS canary_probe (
            lane TEXT, day TEXT, due TEXT, kind TEXT, seed TEXT, status TEXT,
            tokens INTEGER NOT NULL DEFAULT 0, completed TEXT,
            PRIMARY KEY (lane, due))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS canary_card (
            lane TEXT, at TEXT, message TEXT, PRIMARY KEY (lane, at))""")

    def plan(self, lanes: Iterable[str], now: datetime, rng: random.Random|None=None) -> None:
        """Inputs: Active lane names and current date. Outputs: Persisted daily slots.
        Errors: Invalid timestamp or SQLite error.
        """
        now = utc(now)
        rng = random.SystemRandom() if rng is None else rng
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for lane in dict.fromkeys(lanes):
                if not self.db.execute("SELECT 1 FROM canary_probe WHERE lane=? AND day=?",
                                       (lane, now.date().isoformat())).fetchone():
                    self.db.executemany(
                        "INSERT OR IGNORE INTO canary_probe VALUES (?, ?, ?, ?, ?, 'planned', 0, NULL)",
                        [(lane, now.date().isoformat(), due.isoformat(), kind, str(seed))
                         for due, kind, seed in schedule_day(lane, now, rng)],
                    )

    def status(self, lane: str) -> dict:
        """Inputs: Lane name. Outputs: Drift score, recovery and recent outcomes.
        Errors: SQLite errors.
        """
        monitor = BernoulliCusum()
        streak = 0
        cooldown = None
        recent = deque(maxlen=6)
        answers = passes = 0
        last_failure = None
        rows = self.db.execute(
            """SELECT kind, status, completed FROM canary_probe WHERE lane=? AND completed IS NOT NULL
            ORDER BY completed, due""", (lane,),
        )
        for kind, result, completed in rows:
            if result != "pass":
                last_failure = {"kind": kind, "result": result, "at": completed}
            if result not in ("pass", "fail"):
                streak = 0
                continue
            failed = result == "fail"
            recent.append((kind, failed))
            answers += 1
            passes += not failed
            previous = monitor.state
            state = monitor.update(failed)
            if state == "alarm":
                if previous != "alarm":
                    cooldown = (datetime.fromisoformat(completed) + self.cooldown).isoformat()
                streak = 0 if failed else streak + 1
                if streak == 3:
                    monitor.reset()
                    cooldown = None
                    streak = 0
        return {
            "state": monitor.state, "score": monitor.score, "cooldown": cooldown,
            "last_failure": last_failure, "watch": monitor.state == "watch",
            "pass_rate": passes / answers if answers else None,
            "recent": list(recent), "answers": answers, "recovery_passes": streak,
        }

    def tokens(self, now: datetime) -> int:
        """Inputs: Timestamp identifying a UTC day. Outputs: Recorded and reserved tokens.
        Errors: Naive timestamp or SQLite error.
        """
        return self.db.execute("SELECT COALESCE(SUM(tokens), 0) FROM canary_probe WHERE day=?",
                               (utc(now).date().isoformat(),)).fetchone()[0]

    def cards(self) -> list[dict]:
        """Inputs: Stored alarms. Outputs: Owner cards in chronological order.
        Errors: SQLite errors.
        """
        return [{"lane": lane, "at": at, "message": message} for lane, at, message in
                self.db.execute("SELECT lane, at, message FROM canary_card ORDER BY at, lane")]

    def next_wake(self, lanes: Iterable[str], now: datetime) -> str|None:
        """Inputs: Active lanes and current time. Outputs: Next scheduled timestamp.
        Errors: Invalid timestamp or SQLite error.
        """
        now = utc(now)
        lanes = tuple(lanes)
        if not lanes:
            return None
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        wakes = [tomorrow.isoformat()]
        for lane in lanes:
            cooldown = self.status(lane)["cooldown"]
            for (due,) in self.db.execute(
                "SELECT due FROM canary_probe WHERE lane=? AND day=? AND status='planned'",
                (lane, now.date().isoformat()),
            ):
                stamp = max(due, cooldown) if cooldown else due
                if stamp > now.isoformat():
                    wakes.append(stamp)
        return min(wakes)

    def tick(self, lanes: Iterable[str], now: datetime, run: Callable[[str,Probe,int],Reply], rng: random.Random|None=None) -> dict:
        """Run due probes through run(lane, probe, max_output_tokens) -> Reply.

        Inputs: Active lanes, time, model runner and optional random source. Outputs: Updated lane health.
        Errors: Invalid runner response or SQLite error.
        """
        now = utc(now)
        lanes = set(lanes)
        self.plan(sorted(lanes), now, rng)
        due = self.db.execute(
            """SELECT lane, due, kind, seed FROM canary_probe WHERE day=? AND due<=?
            AND status='planned' ORDER BY due, lane""", (now.date().isoformat(), now.isoformat()),
        ).fetchall()
        for lane, slot, kind, seed in due:
            if lane not in lanes:
                continue
            probe = make_probe(kind, now.date(), int(seed))
            # Serialize the budget check, outstanding-probe check and reservation.
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                cooldown = self.status(lane)["cooldown"]
                if cooldown and cooldown > now.isoformat():
                    continue
                # An interrupted reservation remains charged, but only blocks this lane today.
                if self.db.execute(
                    "SELECT 1 FROM canary_probe WHERE lane=? AND day=? AND status='reserved'",
                    (lane, now.date().isoformat()),
                ).fetchone() or self.tokens(now) + probe.token_limit > self.daily_cap:
                    continue
                reserved = self.db.execute(
                    """UPDATE canary_probe SET status='reserved', tokens=?
                    WHERE lane=? AND due=? AND status='planned'""", (probe.token_limit, lane, slot),
                ).rowcount
            if not reserved:
                continue
            try:
                reply = run(lane, probe, OUTPUT_LIMIT)
            except TimeoutError:
                reply = Reply("", probe.token_limit, "timeout")
            if (not isinstance(reply, Reply) or type(reply.tokens) is not int
                    or not 0 <= reply.tokens <= probe.token_limit
                    or (reply.failure is not None and reply.failure not in HARD_FAILURES)):
                raise ValueError("Probe runner violated its reply or token contract")
            result = reply.failure or ("pass" if probe.check(reply.output) else "fail")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                previous = self.status(lane)["state"]
                self.db.execute(
                    "UPDATE canary_probe SET status=?, tokens=?, completed=? WHERE lane=? AND due=?",
                    (result, reply.tokens, now.isoformat(), lane, slot),
                )
                status = self.status(lane)
                if previous != "alarm" and status["state"] == "alarm":
                    recent = status["recent"]
                    failed = [name for name, failure in recent if failure]
                    message = (f"{lane} is getting worse: {len(failed)} of the last {len(recent)} "
                               f"canaries failed: {', '.join(failed)}")
                    self.db.execute("INSERT INTO canary_card VALUES (?, ?, ?)",
                                    (lane, now.isoformat(), message))
        return {lane: self.status(lane) for lane in sorted(lanes)}
