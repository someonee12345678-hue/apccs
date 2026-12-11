"""Inputs: Project chat messages and browser session state.
Outputs: Interview, confirmation and project responses.
Errors: Invalid or unsafe requests raise.
"""

from collections.abc import Callable
from datetime import datetime, timedelta

from apccs2_intake import answer, interview
from apccs2_intake_gate import CONFIRM, decide
from apccs2_intake_projects import LOCK, Projects


class IntakeChat:
    def __init__(self):
        self.pending = {}

    def respond(self, projects: Projects, session: str, profile: str, body: dict, now: datetime,
                second_opinion: Callable[[str], str] | None = None) -> dict:
        """Inputs: Workspace, session, profile, chat action, time and optional model opinion.
        Outputs: Next project chat response.
        Errors: Invalid or unsafe requests raise.
        """
        if not isinstance(body, dict):
            raise ValueError("Send a project message.")
        with LOCK:
            for key in list(self.pending):
                if self.pending[key][0] < now - timedelta(minutes=30):
                    del self.pending[key]
            key = (session, profile, body.get("demo") is True)
            return self._respond(projects, key, profile, body, now, second_opinion)

    def _respond(self, projects, key, profile, body, now, second_opinion):
        _, kind, value = self.pending.get(key, (now, None, None))
        action = body.get("action")
        demo = key[2]
        if action == "cancel":
            self.pending.pop(key, None)
            return {"kind": "chat"}
        if action in ("approve", "pause") and not demo:
            return {"kind": "project", "project": projects.update(body.get("slug"), profile, action, now)}
        if action == "resume" and kind == "resume":
            self.pending.pop(key, None)
            return {"kind": "project", "project": projects.update(value["slug"], profile, "resume", now)}
        if action == "finish" and kind == "interview":
            brief = answer(value[0], value[1], body.get("answers", {}))
            result = ({"name": brief.name, "goal": brief.goal, "milestones": brief.milestones,
                       "completed": 0, "status": "preview"} if demo else projects.create(brief, profile, now))
            self.pending.pop(key, None)
            return {"kind": "project", "project": result}
        if action == "confirm" and kind == "confirm":
            return self._interview(key, value, profile, now)
        if action != "message":
            raise ValueError("Send a message or answer the current question.")
        message = body.get("message")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000:
            raise ValueError("Enter a short project idea.")
        if kind == "confirm":
            reply = message.strip().casefold().rstrip(".!")
            if reply in {"yes", "y", "sure", "okay", "ok"}:
                return self._interview(key, value, profile, now)
            self.pending.pop(key, None)
            # A reply to the single question ends this confirmation turn.
            return {"kind": "chat"}
        if kind == "interview":
            messages = value[2] + [message]
            return self._interview(key, messages, profile, now)
        existing = projects.match(message, profile) if not demo else None
        if existing:
            self.pending[key] = (now, "resume", existing)
            return {"kind": "resume", "question": f"Want to keep working on {existing['name']}?"}
        decision = decide(message, second_opinion=second_opinion if profile == "owner" and not demo else None)
        if decision == "intake":
            return self._interview(key, [message], profile, now)
        if decision == "confirm":
            self.pending[key] = (now, "confirm", [message])
            return {"kind": "confirm", "question": CONFIRM}
        return {"kind": "chat"}

    def _interview(self, key, messages, profile, now):
        try:
            brief, questions = interview(messages, profile)
        except PermissionError:
            self.pending.pop(key, None)
            raise
        self.pending[key] = (now, "interview", (brief, questions, messages))
        return {"kind": "interview", "name": brief.name, "goal": brief.goal, "questions": questions}
