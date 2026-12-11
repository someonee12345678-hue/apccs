"""Inputs: Example chats and temporary workspaces.
Outputs: Intake behavior assertions.
Errors: Failed assertions fail the suite.
"""

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from apccs2_conductor import parse_milestones
from apccs2_intake import answer, interview
from apccs2_intake_chat import IntakeChat
from apccs2_intake_gate import CONFIRM, decide
from apccs2_intake_projects import Projects
from apccs_mission_server import FIXIT_PATH, INTAKE_PATH, MissionScreens, handle_mission_request

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)
IDEA = "Make a game called Moon Garden for my friends in a browser with seeds. Maybe add music."


class IntakeTests(unittest.TestCase):
    print("Canary check: Project Intake + Harness Kit v1 -> project")

    def _prepare(self) -> None:
        """Inputs: A test method name.
        Outputs: An isolated workspace and chat fixture.
        Errors: Temporary directory errors propagate.
        """
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.workspace = Projects(Path(scratch.name))
        self.brief, self.questions = interview([IDEA], "kid")
        self.chat = IntakeChat()

    def send(self, action: str, **body: object) -> dict:
        """Inputs: A chat action and action fields.
        Outputs: Intake response in the fixture.
        Errors: Invalid or unsafe actions raise.
        """
        return self.chat.respond(self.workspace, "test-session", "kid", dict(body, action=action), NOW)

    def test_1_gate_examples(self) -> None:
        """Inputs: Ordinary, build and ambiguous messages.
        Outputs: Intent decisions.
        Errors: Assertions fail on wrong decisions.
        """
        self._prepare()
        examples = {
            "chat": [
                "Hi", "What is an app?", "How do I build a game?", "Why code?", "I like pizza",
                "My website is blue", "We played a game", "Tell me about robots", "Explain this code",
                "Don't make a game", "Good morning", "That sounds fun", "I like apps", "Thanks!",
                "Can you help with homework?", "I built my website yesterday", "What's up?",
                "What game do you like?", "Do not build a bot", "Nice weather",
            ],
            "intake": [
                "Make a game", "Build a website", "Create a bot", "Code a calculator",
                "Write a script", "Develop an app", "Can you make a game?", "Could you build a dashboard?",
                "Would you create a program?", "Please make a website", "Create me an app",
                "Build me a bot", "Code a little game", "Write a program", "Make a web site",
                "Make a game called Moon Garden", "Will you write a tool?", "Program a game",
                "I want you to create a game", "I need you to build a bot",
            ],
            "confirm": [
                "Maybe we could build an app", "I'd like to make a game", "We should create a website",
                "I want to code a bot", "Thinking about writing code for a game",
            ],
        }
        for expected, messages in examples.items():
            for message in messages:
                with self.subTest(message=message):
                    self.assertEqual(decide(message), expected)
        self.assertEqual(decide("Also add a timer", follow_up=True), "intake")
        self.assertEqual(decide("Maybe we could build an app", second_opinion=lambda _: "intake"), "intake")
        with self.assertRaises(ValueError):
            decide("")

    def test_1_single_confirmation(self) -> None:
        """Inputs: An ambiguous message and a refusal.
        Outputs: Exact prompt followed by chat.
        Errors: Assertions fail on repeated confirmation.
        """
        self._prepare()
        response = self.send("message", message="Maybe we could build an app")
        self.assertEqual(response, {"kind": "confirm", "question": CONFIRM})
        self.assertEqual(self.send("message", message="no"), {"kind": "chat"})
        with self.assertRaises(ValueError):
            self.send("confirm")

    def test_2_interview(self) -> None:
        """Inputs: A short feature conversation and choice answers.
        Outputs: Filled brief and rejected invalid choices.
        Errors: Assertions fail on mismatched fields.
        """
        self._prepare()
        self.assertEqual(self.brief.name, "Moon Garden")
        self.assertTrue(self.brief.goal.startswith("Build a game"))
        self.assertEqual(self.brief.audience, "my friends")
        self.assertIn("browser", self.brief.device)
        self.assertIn("seeds", self.brief.must)
        self.assertIn("add music", self.brief.nice)
        self.assertIn("seeds", self.brief.checks[0])
        self.assertTrue(all(risk and fix for risk, fix in self.brief.problems))
        self.assertIn(len(self.brief.milestones), range(2, 6))
        self.assertEqual(self.questions, [])
        expanded, _ = interview(["Hello!", IDEA, "Also add a timer."], "kid")
        self.assertEqual(expanded.goal, self.brief.goal)
        self.assertIn("a timer", expanded.must)
        draft, questions = interview(["Make a game"], "kid")
        self.assertLessEqual(len(questions), 5)
        self.assertEqual(answer(draft, questions, {"audience": "Anyone"}).audience, "Anyone")
        with self.assertRaises(ValueError):
            answer(draft, questions, {"audience": "unknown"})
        with self.assertRaises(ValueError):
            interview([], "kid")

    def test_3_files_and_conductor_registration(self) -> None:
        """Inputs: A project brief and temporary root.
        Outputs: Files and parsed milestone rows.
        Errors: Assertions fail on missing files or rows.
        """
        self._prepare()
        project = self.workspace.create(self.brief, "kid", NOW)
        path = self.workspace.path(project["slug"])
        for relative in ("PROJECT.md", "spec.md", "plan.md", "tasks.md", "AGENTS.md",
                         "HARNESS.md", "acceptance/CHECKLIST.md", "state.json", "LESSONS.md"):
            self.assertTrue((path / relative).is_file(), relative)
        self.assertIn("seeds", (path / "acceptance/CHECKLIST.md").read_text())
        self.assertIn("Never merge", (path / "AGENTS.md").read_text())
        rows = parse_milestones(self.workspace.registry.read_text())
        self.assertEqual([row["stop_after"] for row in rows], [False, True])
        self.workspace.create(self.brief, "kid", NOW)
        self.assertEqual(len(self.workspace.list_projects("kid")), 1)
        with self.assertRaises(ValueError):
            self.workspace.state("../outside")

    def test_4_resume(self) -> None:
        """Inputs: A stored project and misspelled mention.
        Outputs: A resume prompt and matching project.
        Errors: Assertions fail on an incorrect match.
        """
        self._prepare()
        self.send("message", message=IDEA)
        project = self.send("finish")["project"]
        fresh = IntakeChat()
        found = fresh.respond(self.workspace, "fresh", "kid",
                              {"action": "message", "message": "Can we work on Moon Gardn today?"}, NOW)
        self.assertEqual(found["kind"], "resume")
        result = fresh.respond(self.workspace, "fresh", "kid", {"action": "resume"}, NOW)
        self.assertEqual(result["project"]["slug"], project["slug"])
        self.assertIsNone(self.workspace.match("unknown idea", "kid"))

    def test_5_kid_refusal_and_owner_card(self) -> None:
        """Inputs: Unsafe goals and Owner actions.
        Outputs: Refusals, card, pause and approval.
        Errors: Assertions fail if checks or permissions are bypassed.
        """
        self._prepare()
        for message in ("Build a bot to steal passwords", "Make a program to hurt someone",
                        "Create a tool to bypass parental controls"):
            with self.subTest(message=message), self.assertRaises(PermissionError):
                self.send("message", message=message)
        self.assertEqual(self.workspace.list_projects("owner"), [])
        kid = self.workspace.create(self.brief, "kid", NOW)
        self.assertEqual(kid["status"], "active")
        slug = kid["slug"]
        card = self.workspace.list_projects("owner")[0]["owner_card"]
        self.assertTrue(card["title"].startswith("New project from kid: Moon Garden"))
        with self.assertRaises(PermissionError):
            self.workspace.update(slug, "kid", "pause", NOW)
        self.assertEqual(self.workspace.update(slug, "owner", "pause", NOW)["status"], "paused")
        self.assertEqual(self.workspace.update(slug, "owner", "approve", NOW)["status"], "active")

    def test_6_harness_validation_and_fixit(self) -> None:
        """Inputs: A failed milestone and staged validators.
        Outputs: Fix-it record, rejected edit and validated edit.
        Errors: Assertions fail on an unvalidated change.
        """
        self._prepare()
        slug = self.workspace.create(self.brief, "kid", NOW)["slug"]
        folder = self.workspace.path(slug)
        rules = folder / "AGENTS.md"
        before = rules.read_bytes()

        def reject(candidate: Path) -> bool:
            """Inputs: A staged project path.
            Outputs: A failed acceptance verdict.
            Errors: AssertionError if the proposed edit is absent.
            """
            self.assertIn("reproduce the failure", (candidate / "AGENTS.md").read_text())
            return False

        self.workspace.milestone_result(slug, 1, "The seeds did not appear", reject, NOW)
        self.assertEqual(rules.read_bytes(), before)
        state = self.workspace.state(slug)
        self.assertEqual(state["completed"], 0)
        self.assertEqual(len(state["fixit"]["failures"]), 1)
        self.assertIn("Harness edit rejected", (folder / "LESSONS.md").read_text())
        config = {"profile": "owner", "intake_root": self.workspace.root}
        config["screens"] = MissionScreens(config)
        response = handle_mission_request(config, {"path": FIXIT_PATH, "method": "GET",
                                                   "client_ip": "127.0.0.1",
                                                   "headers": {"host": "localhost"}}, NOW)
        self.assertEqual(response["http_status"], 200)
        self.assertEqual(response["body"]["failures"][0]["repo"], "Moon Garden")

        def accept(candidate: Path) -> bool:
            """Inputs: A staged project path.
            Outputs: Acceptance fixture verdict.
            Errors: File errors propagate.
            """
            return ("reproduce the failure" in (candidate / "AGENTS.md").read_text()
                    and "seeds" in (candidate / "acceptance/CHECKLIST.md").read_text())

        result = self.workspace.milestone_result(slug, 1, "The seeds did not appear before the fix", accept, NOW)
        self.assertEqual(result["completed"], 1)
        self.assertNotEqual(rules.read_bytes(), before)
        with self.assertRaises(ValueError):
            self.workspace.milestone_result(slug, 1, "", accept, NOW)

    def test_7_demo_and_mission_route(self) -> None:
        """Inputs: Simulated Mission Control requests.
        Outputs: Demo preview, refusal and saved project.
        Errors: Assertions fail on wrong responses.
        """
        self._prepare()
        config = {"profile": "kid", "intake_root": self.workspace.root, "intake_chat": self.chat}
        config["screens"] = MissionScreens(config)
        request = {"path": INTAKE_PATH, "client_ip": "127.0.0.1", "method": "POST",
                   "headers": {"host": "localhost"}}
        self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 403)
        request["headers"]["X-Mission-Session"] = config["screens"].issue_session(NOW)

        def post(action: str, **body: object) -> dict:
            """Inputs: A chat action and fields.
            Outputs: Parsed response record.
            Errors: AssertionError on HTTP failure.
            """
            request["body"] = json.dumps(dict(body, action=action))
            response = handle_mission_request(config, request, NOW)
            self.assertEqual(response["http_status"], 200, response)
            return response["body"]

        self.assertEqual(post("message", message=IDEA, demo=True)["kind"], "interview")
        self.assertEqual(post("finish", demo=True)["project"]["status"], "preview")
        self.assertFalse(self.workspace.folder.exists())
        post("message", message=IDEA)
        self.assertEqual(post("finish")["project"]["status"], "active")
        response = handle_mission_request(config, dict(request, method="GET"), NOW)
        self.assertEqual(response["body"]["projects"][0]["completed"], 0)


if __name__ == "__main__":
    unittest.main()
