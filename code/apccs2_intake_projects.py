"""Inputs: A local workspace and project lifecycle events.
Outputs: Project files, milestone registration and Fix-it lessons.
Errors: File and validation errors propagate.
"""

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import RLock
import unicodedata

import apccs2_fixit as fixit
from apccs2_intake import Brief, REFUSAL, UNSAFE
from apccs2_kid_budget import workspace_budget
from apccs2_project_updates import digest_card, latest_picture
from apccs2_roblox_harness import detect_stack, scaffold_roblox

LOCK = RLock()


def slugify(name: str) -> str:
    """Inputs: A project name.
    Outputs: Safe lowercase directory name.
    Errors: TypeError for non-text input.
    """
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")[:60].rstrip("-") or "project"


def bullets(values: Iterable[str]) -> str:
    """Inputs: Plain text items.
    Outputs: Markdown bullet list.
    Errors: TypeError for non-iterable input.
    """
    return "\n".join(f"- {value}" for value in values) or "- None yet"


def json_file(path: Path, data: dict) -> None:
    # Stage on the same filesystem before publishing the updated state.
    """Inputs: Target path and JSON-compatible record.
    Outputs: Atomically replaced UTF-8 JSON.
    Errors: File or JSON errors propagate.
    """
    with TemporaryDirectory(dir=path.parent) as stage:
        candidate = Path(stage) / path.name
        candidate.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        candidate.replace(path)


class Projects:
    """Manage a local workspace under an operator-configured root."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.folder = self.root / "projects"
        self.registry = self.root / "plan" / "MILESTONES.md"

    def path(self, slug: str) -> Path:
        """Inputs: A project slug.
        Outputs: A local project directory path.
        Errors: ValueError for invalid or symbolic paths.
        """
        if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", slug):
            raise ValueError("Unknown project.")
        path = self.folder / slug
        if path.is_symlink() or self.folder.is_symlink():
            raise ValueError("Unknown project.")
        return path

    def state(self, slug: str) -> dict:
        """Inputs: A project slug.
        Outputs: Durable state record.
        Errors: Missing state or invalid JSON raises.
        """
        file = self.path(slug) / "state.json"
        if not file.is_file() or file.is_symlink():
            raise ValueError("Unknown project.")
        state = json.loads(file.read_text(encoding="utf-8"))
        if "stack" not in state:
            state["stack"] = detect_stack(state["goal"])
        return state

    def list(self, profile: str) -> list[dict]:
        """Inputs: An active profile.
        Outputs: Project records visible to that profile.
        Errors: Invalid state and I/O errors propagate.
        """
        with LOCK:
            if not self.folder.is_dir() or self.folder.is_symlink():
                return []
            states = [self.state(path.name) for path in sorted(self.folder.iterdir())
                      if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", path.name)
                      and not path.is_symlink() and (path / "state.json").is_file()]
            return [self.visible(state, profile) for state in states
                    if profile == "owner" or state["profile"] == profile]

    @staticmethod
    def visible(state: dict, profile: str) -> dict:
        """Inputs: A state record and profile.
        Outputs: A filtered response record.
        Errors: None for valid state.
        """
        return {key: value for key, value in state.items()
                if key != "fixit" and (key not in {"owner_card", "updates"} or profile == "owner")}

    def match(self, text: str, profile: str) -> dict | None:
        """Inputs: Chat text and a profile.
        Outputs: Best unambiguous matching project or None.
        Errors: State reading errors propagate.
        """
        words = re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower())
        best = (0.0, None)
        tied = False
        for project in self.list(profile):
            name = slugify(project["name"])
            size = len(name.split("-"))
            windows = ["-".join(words[index:index + size]) for index in range(len(words) - size + 1)]
            score = max((SequenceMatcher(None, name, part).ratio() for part in windows), default=0)
            if len(name) < 5 and score != 1:
                continue
            if score > best[0]:
                best, tied = (score, project), False
            elif score == best[0]:
                tied = True
        return best[1] if best[0] >= 0.84 and not tied else None

    def create(self, brief: Brief, profile: str, now: datetime) -> dict:
        """Inputs: An inferred brief, active profile and timestamp.
        Outputs: A saved project summary.
        Errors: Invalid data, unsafe goals or I/O errors raise.
        """
        settings = fixit.profile_settings(profile, fixit.registry())
        if profile == "kid" and UNSAFE.search(" ".join((brief.name, brief.goal, *brief.must, *brief.nice))):
            raise PermissionError(REFUSAL)
        if not 2 <= len(brief.milestones) <= 5 or not 1 <= len(brief.must) <= 5 or not brief.checks:
            raise ValueError("The project needs milestones, must-haves and checks.")
        with LOCK:
            found = next((project for project in self.list(profile)
                          if project["name"] == brief.name and project["goal"] == brief.goal
                          and project["profile"] == profile), None)
            if found:
                self.register(found)
                return found
            if profile == "kid":
                workspace_budget(self.root).require_available(now.date())
            base = slugify(brief.name)
            slug = base
            suffix = 2
            while self.path(slug).exists():
                slug = f"{base}-{suffix}"
                suffix += 1
            target = self.path(slug)
            self.folder.mkdir(parents=True, exist_ok=True)
            state = {
                "slug": slug, "name": brief.name, "goal": brief.goal, "profile": profile,
                "current_milestone": 1, "completed": 0, "milestones": list(brief.milestones),
                "last_activity": now.isoformat(), "open_questions": [], "status": "active",
                "fixit": fixit.new_ledger(), "stack": detect_stack(f"{brief.goal} {brief.device}"),
                "features": list(brief.must),
            }
            rules = "# Builder rules\n\nWork in milestone order. Run the acceptance checks before marking work done.\n"
            if profile == "kid":
                state["owner_card"] = {"title": f"New project from {profile}: {brief.name}, {brief.goal}",
                                       "status": "open"}
                rules += (f"Use free or local lanes only ({', '.join(settings['lanes'])}). "
                          "Follow the monthly token budget. Never merge outside this project's folder.\n")
            spec = (f"# {brief.name}\n\n{brief.goal}\n\nFor {brief.audience}. First device: {brief.device}.\n\n"
                    f"## Must-haves\n{bullets(brief.must)}\n\n## Nice-to-haves\n{bullets(brief.nice)}\n\n"
                    f"## Done means…\n{bullets(brief.checks)}\n")
            plan = "# Plan\n\n## Milestones\n" + bullets(brief.milestones)
            plan += "\n\n## Likely problems and fixes\n" + bullets(f"{risk} → {solution}" for risk, solution in brief.problems) + "\n"
            tasks = "# Tasks\n\n" + "\n".join(f"- [ ] {item}" for item in brief.milestones) + "\n"
            with TemporaryDirectory(dir=self.folder) as stage:
                draft = Path(stage) / slug
                (draft / "acceptance").mkdir(parents=True)
                docs = {"PROJECT.md": f"{spec}\n{plan}\n{tasks}", "spec.md": spec, "plan.md": plan,
                        "tasks.md": tasks, "AGENTS.md": rules, "LESSONS.md": "# Milestone lessons\n",
                        "HARNESS.md": ("# Project harness\n\n- Progress and open questions live in state.json.\n"
                                       "- Milestones are listed in plan/MILESTONES.md for Conductor.\n"
                                       "- Acceptance checks live in acceptance/.\n"
                                       "- CI previews use [Chromium](https://github.com/chromium/chromium/blob/main/LICENSE) "
                                       "(BSD-3-Clause with third-party notices).\n"
                                       "- Fix-it records failures. Validated harness changes and lessons go in LESSONS.md.\n"),
                        "acceptance/CHECKLIST.md": ("# Manual acceptance checks\n\n"
                                                   + "\n".join(f"- [ ] {check}" for check in brief.checks) + "\n")}
                for filename, content in docs.items():
                    (draft / filename).write_text(content, encoding="utf-8")
                if state["stack"] == "roblox":
                    scaffold_roblox(draft, brief.name)
                json_file(draft / "state.json", state)
                draft.rename(target)
            self.register(state)
            return self.visible(state, profile)

    def register(self, state: dict) -> None:
        """Inputs: A project state record.
        Outputs: Appends new Conductor rows.
        Errors: I/O errors or symbolic destinations raise.
        """
        if self.registry.is_symlink() or self.registry.parent.is_symlink():
            raise ValueError("The milestone registry must be a local file.")
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        current = self.registry.read_text(encoding="utf-8") if self.registry.exists() else ""
        rows = []
        total = len(state["milestones"])
        for number, milestone in enumerate(state["milestones"], 1):
            stop = "yes" if number == total else "no"
            row = f"| intake-{state['slug']}-{number} | {milestone} | planned | {stop} | planned |"
            if row not in current.splitlines():
                rows.append(row)
        if rows:
            with self.registry.open("a", encoding="utf-8") as handle:
                handle.write("\n" + "\n".join(rows) + "\n")

    def update(self, slug: str, profile: str, action: str, now: datetime) -> dict:
        """Inputs: A slug, profile, action and time.
        Outputs: Changed project summary.
        Errors: Invalid or unauthorized actions raise.
        """
        with LOCK:
            state = self.state(slug)
            if profile not in {"owner", state["profile"]}:
                raise PermissionError("This project is private.")
            if action in {"approve", "pause"}:
                if profile != "owner" or "owner_card" not in state:
                    raise PermissionError("Ask the Owner to use that button.")
                state["owner_card"]["status"] = "approved" if action == "approve" else "paused"
                if state["current_milestone"] is not None:
                    state["status"] = "active" if action == "approve" else "paused"
            elif action == "resume":
                if profile == "kid":
                    workspace_budget(self.root).require_available(now.date())
            else:
                raise ValueError("Unknown project action.")
            state["last_activity"] = now.isoformat()
            json_file(self.path(slug) / "state.json", state)
            return self.visible(state, profile)

    def failures(self, profile: str, now: datetime) -> list[dict]:
        """Inputs: Active profile and timestamp.
        Outputs: Recent observations for the Fix-it panel.
        Errors: Invalid state and I/O errors propagate.
        """
        with LOCK:
            cards = []
            for project in self.list(profile):
                data = self.state(project["slug"])["fixit"]
                for card in fixit.snapshot(data, now, profile, fixit.registry())["failures"]:
                    cards.append(dict(card, repo=project["name"]))
            return cards

    def milestone_result(self, slug: str, number: int, failure: str,
                         validate: Callable[[Path], bool], now: datetime | None = None, *,
                         changes: str | None = None) -> dict:
        """Inputs: A project, active milestone, failure details, trusted staged acceptance runner and time.
        Outputs: Updated state after recording the result.
        Errors: Invalid milestone, file errors and unexpected runner errors propagate.
        """
        from shutil import copytree

        moment = now or datetime.now(timezone.utc)
        with LOCK:
            state = self.state(slug)
            if changes is not None and (not isinstance(changes, str) or not changes.strip()):
                raise ValueError("Describe the milestone changes.")
            if state["status"] != "active" or state["current_milestone"] != number:
                raise ValueError("This milestone is unavailable.")
            target = self.path(slug)
            candidate = None
            if failure:
                rules = (target / "AGENTS.md").read_text(encoding="utf-8")
                guidance = "\nBefore retrying a failed milestone, reproduce the failure and rerun its acceptance checks.\n"
                if guidance not in rules:
                    candidate = rules + guidance
            with TemporaryDirectory(dir=self.folder) as stage:
                staged = Path(stage) / slug
                copytree(target, staged, symlinks=True)
                if candidate:
                    rule_file = staged / "AGENTS.md"
                    if rule_file.is_symlink():
                        raise ValueError("Builder rules must be a local file.")
                    rule_file.write_text(candidate, encoding="utf-8")
                try:
                    passed = validate(staged) is True
                except (OSError, ValueError, RuntimeError):
                    passed = False
            if passed and candidate:
                with TemporaryDirectory(dir=self.folder) as stage:
                    validated = Path(stage) / "AGENTS.md"
                    validated.write_text(candidate, encoding="utf-8")
                    validated.replace(target / "AGENTS.md")
            result = "passed" if passed else "failed"
            edit = ("applied" if passed else "rejected") if candidate else "none"
            details = " ".join(failure.split())[:500]
            if details or not passed:
                details = details or "The acceptance runner did not confirm that its checks passed"
                run = {"id": number, "run_attempt": 1, "name": "Project acceptance",
                       "conclusion": "failure", "updated_at": moment.isoformat()}
                item = fixit.entry(slug, run, "acceptance", [details])
                item["private_event"] = f"{number}:{moment.isoformat()}"
                _, record, _ = fixit.remember(state["fixit"], item, moment)
                record["result"] = f"Acceptance {result}. Harness edit {edit}."
            with (target / "LESSONS.md").open("a", encoding="utf-8") as handle:
                handle.write(f"\n- Milestone {number}, {moment.isoformat()}: "
                             f"{details or 'No failure reported'}. "
                             f"Acceptance {result}. Harness edit {edit}.\n")
            if passed:
                state["completed"] = number
                if number == len(state["milestones"]):
                    state.update(current_milestone=None, status="done")
                else:
                    state["current_milestone"] = number + 1
            if state["profile"] == "kid":
                budget = workspace_budget(self.root).status(moment.date(), "owner")
                picture = latest_picture(target)
                summary = changes or (
                    f"Finished milestone {number}. {state['milestones'][number - 1]}."
                    if passed else f"Tried milestone {number}. {state['milestones'][number - 1]}."
                )
                outcome = ("The acceptance checks passed after updating the harness."
                           if passed else "The milestone is open for another attempt.")
                card = digest_card(state, budget["used"], changes=summary, problem=details,
                                   response=outcome if details else "",
                                   picture=picture.name if picture else None)
                state.setdefault("updates", []).append(dict(card, at=moment.isoformat(), milestone=number))
            state["last_activity"] = moment.isoformat()
            json_file(target / "state.json", state)
            return self.visible(state, "owner")
