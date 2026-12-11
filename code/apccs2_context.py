"""Inputs: Task units, lane limits and worker results. Outputs: Dispatch cards, handoffs and context metrics. Errors: Invalid inputs raise."""

from __future__ import annotations
from collections.abc import Iterable, Mapping

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path, PurePosixPath
import re
from uuid import uuid4

from apccs_q1_part3 import _b31_write_atomic as atomic_text


@dataclass(frozen=True, init=False)
class Handoff:
    state: str
    decisions: str
    open_items: str

    def __init__(self, state: str, decisions: str, open_items: str):
        values = (state, decisions, open_items)
        if any(not isinstance(value, str) for value in values):
            raise ValueError("Handoff fields must be text")
        if sum(len(value.split()) for value in values) > 300:
            raise ValueError("Handoff exceeds 300 words")
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "decisions", decisions)
        object.__setattr__(self, "open_items", open_items)

    def store(self, project_folder: str|Path) -> Path:
        """Inputs: Project directory. Outputs: Atomically replaced handoff path.
        Errors: Filesystem errors.
        """
        folder = Path(project_folder)
        target = folder / "handoff.json"
        atomic_text(target, json.dumps(asdict(self), ensure_ascii=False) + "\n")
        return target

    @classmethod
    def read(cls, project_folder: str|Path) -> Handoff|None:
        """Inputs: Project directory. Outputs: Last handoff if present.
        Errors: Invalid note or filesystem errors.
        """
        try:
            payload = (Path(project_folder) / "handoff.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return cls(**json.loads(payload))


@dataclass(frozen=True)
class Work:
    goal: str
    checks: tuple[str, ...]
    file_keys: tuple[str, ...]


@dataclass(frozen=True)
class TaskCard:
    goal: str
    done_means: tuple[str, ...]
    relevant_files: tuple[str, ...]
    rules: str
    handoff: Handoff | None

    def estimated_tokens(self) -> int:
        """Inputs: Serialized task card. Outputs: Conservative size estimate.
        Errors: None.
        """
        return len(json.dumps(asdict(self), ensure_ascii=False).encode()) + 128


@dataclass(frozen=True)
class Dispatch:
    session: str
    canary: str
    card: TaskCard
    auto_compact: bool = field(default=False, init=False)

    def create_agents(self, session_folder: str|Path) -> Path:
        """Write AGENTS.md in a new worker session directory.

        Inputs: Fresh worker directory. Outputs: Generated AGENTS.md path.
        Errors: Existing rules file or filesystem errors.
        """
        path = Path(session_folder) / "AGENTS.md"
        path.touch(exist_ok=False)
        atomic_text(path, self.card.rules)
        return path


@dataclass(frozen=True)
class Split:
    parts: tuple[tuple[Work, ...], ...]


class NeedsSplit(ValueError):
    """The task needs smaller independently checkable work units."""


def agent_rules(rules: str, canary: str) -> str:
    """Inputs: Project rules and session marker. Outputs: Rules containing the marker instruction.
    Errors: Invalid marker.
    """
    if not isinstance(canary, str) or not re.fullmatch(r"KESTREL-[a-f0-9]{12}", canary):
        raise ValueError("Invalid session canary")
    return f"{rules.rstrip()}\n\nEnd every PR body and builder comment with the word {canary}.\n"


def has_session_canary(output: object, expected: str) -> bool:
    """Inputs: Builder output and expected marker. Outputs: Whether the output ends with the marker.
    Errors: None.
    """
    return isinstance(output, str) and output.rstrip().split()[-1:] == [expected]


def prepare(work: Iterable[Work], file_map: Mapping[str,str], rules: str, handoff: Handoff|None, context_limit: int, max_files: int=8) -> Dispatch|Split:
    """Return one fresh dispatch or ordered parts that must be dispatched individually.

    Inputs: Ordered work units, project file map, rules, handoff and lane limits. Outputs: Fresh dispatch or ordered split.
    Errors: Invalid limits, unknown file or indivisible work.
    """
    if (type(context_limit) is not int or context_limit < 1 or type(max_files) is not int
            or max_files < 1 or not work):
        raise ValueError("Work, context limit and file limit are required")
    work = tuple(work)
    session = uuid4().hex
    canary = f"KESTREL-{session[:12]}"
    written_rules = agent_rules(rules, canary)

    def _card(units: tuple[Work, ...]) -> TaskCard:
        paths = []
        for unit in units:
            for key in unit.file_keys:
                path = file_map[key]
                relative = PurePosixPath(path)
                if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                    raise ValueError("File map must contain project-relative files")
                paths.append(path)
        return TaskCard(
            "\n".join(unit.goal for unit in units),
            tuple(check for unit in units for check in unit.checks),
            tuple(dict.fromkeys(paths)), written_rules, handoff,
        )

    def _fits(candidate: TaskCard) -> bool:
        return len(candidate.relevant_files) <= max_files and candidate.estimated_tokens() <= context_limit // 2

    combined = _card(work)
    if _fits(combined):
        return Dispatch(session, canary, combined)

    parts = []
    current = ()
    for unit in work:
        if not _fits(_card((unit,))):
            raise NeedsSplit(f"Work unit needs a smaller goal, fewer files or shorter rules: {unit.goal[:80]}")
        if current and not _fits(_card(current + (unit,))):
            parts.append(current)
            current = ()
        current += (unit,)
    parts.append(current)
    return Split(tuple(parts))


class ContextLedger:
    def __init__(self, db):
        self.db = db
        self.db.execute("""CREATE TABLE IF NOT EXISTS context_task (
            session TEXT PRIMARY KEY, task TEXT, lane TEXT, tokens INTEGER,
            full_history_tokens INTEGER, status TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS context_split (
            task TEXT, lane TEXT, parts INTEGER, PRIMARY KEY (task, lane))""")

    def split(self, task: str, lane: str, parts: int) -> None:
        """Inputs: Task, lane and split size. Outputs: Recorded split decision.
        Errors: SQLite errors.
        """
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO context_split VALUES (?, ?, ?)", (task, lane, parts))

    def finish(self, task: str, lane: str, dispatch: Dispatch, outputs: Iterable[str], tokens: int, full_history_tokens: int, handoff: Handoff, project_folder: str|Path) -> str:
        """Persist the handoff and record one outcome for a completed worker session.

        Inputs: Task session, builder outputs, comparable usage and handoff. Outputs: Stored completion or degradation status.
        Errors: Invalid usage, write or SQLite errors.
        """
        if any(type(count) is not int or count < 0 for count in (tokens, full_history_tokens)):
            raise ValueError("Token counts must be nonnegative integers")
        outputs = tuple(outputs)
        status = "complete" if outputs and all(has_session_canary(output, dispatch.canary)
                                               for output in outputs) else "context degraded"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute("SELECT status FROM context_task WHERE session=?",
                                       (dispatch.session,)).fetchone()
            if existing:
                return existing[0]
            handoff.store(project_folder)
            self.db.execute("INSERT INTO context_task VALUES (?, ?, ?, ?, ?, ?)",
                            (dispatch.session, task, lane, tokens, full_history_tokens, status))
        return status

    def profile(self, lane: str) -> int:
        """Inputs: Lane name. Outputs: Number of degraded sessions.
        Errors: SQLite errors.
        """
        return self.db.execute(
            "SELECT COUNT(*) FROM context_task WHERE lane=? AND status='context degraded'", (lane,)
        ).fetchone()[0]

    def snapshot(self) -> dict:
        """Inputs: Recorded sessions and split decisions. Outputs: Mission Control context data.
        Errors: SQLite errors.
        """
        tasks = [
            {"task": task, "lane": lane, "tokens": tokens, "full_history_tokens": baseline,
             "savings_percent": round(100 * (baseline - tokens) / baseline, 1) if baseline else None,
             "status": status}
            for task, lane, tokens, baseline, status in self.db.execute(
                "SELECT task, lane, tokens, full_history_tokens, status FROM context_task ORDER BY rowid")
        ]
        splits = [{"task": task, "lane": lane, "parts": parts} for task, lane, parts in self.db.execute(
            "SELECT task, lane, parts FROM context_split ORDER BY task, lane")]
        return {"tasks": tasks, "splits": splits}
