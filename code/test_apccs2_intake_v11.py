"""Inputs: Synthetic projects, receipts and PR checks.
Outputs: Intake v1.1 behavior and runner integration assertions.
Errors: Failed assertions or execution errors fail the suite.
"""

from base64 import b64decode, b64encode
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
from apccs_q1_part3 import _b31_write_atomic as atomic_replace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from apccs2_automerge_rules import FIX_CHECK
from apccs2_intake import interview
from apccs2_intake_ci import daily_cards
from apccs2_intake_gate import decide
from apccs2_intake_projects import Projects
from apccs2_kid_budget import MonthlyBudget, workspace_budget
from apccs2_kid_merge import kid_merge_problem
from apccs2_project_updates import (
    PNG, capture_html, daily_summary, digest_card, picture_card_html, render_picture,
    accept_shared_picture,
)
from apccs2_roblox_harness import detect_stack
from apccs_mission_server import MissionScreens, handle_mission_request

DAY = date(2026, 2, 1)
NOW = datetime(2026, 2, 1, tzinfo=timezone.utc)
IDEA = "make a Roblox game where things explode"


class IntakeV11Tests(unittest.TestCase):
    def __init__(self, method_name: str) -> None:
        super().__init__(method_name)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.projects = Projects(self.root)

    def test_1_budget_pacing_carry_over_and_reset(self) -> None:
        """Inputs: Calendar dates and settled receipts.
        Outputs: Soft pacing, carry-over and reset assertions.
        Errors: An assertion failure fails the test.
        """
        print("Canary check: Project Intake v1.1 -> kid projects")
        budget = MonthlyBudget(self.root / "usage.sqlite3", 280)
        self.assertEqual(budget.status(DAY, "kid")["soft_daily_share"], 10)
        day = DAY.replace(day=3)
        self.assertEqual(budget.status(day, "kid")["soft_daily_share"], 10)
        last = DAY.replace(day=28)
        self.assertEqual(budget.status(last, "kid")["soft_daily_share"], 280)
        budget.record("codex-ci", "one", day, "Tokens: 50")
        self.assertTrue(budget.status(day, "kid")["above_daily_share"])
        self.assertFalse(budget.status(day, "kid")["paused"])
        self.assertEqual(budget.status(day.replace(day=4), "kid")["soft_daily_share"], 9)
        self.assertEqual(budget.status(date(2026, 3, 1), "kid")["used"], 0)

    def test_1_budget_receipts_cards_and_owner_action(self) -> None:
        """Inputs: Provider receipts and owner and kid profiles.
        Outputs: Threshold, pause, cost and permission assertions.
        Errors: An assertion failure fails the test.
        """
        budget = MonthlyBudget(self.root / "usage.sqlite3", 100)
        self.assertTrue(budget.record("omniroute", "a", DAY, {"total_tokens": 80}))
        self.assertFalse(budget.record("omniroute", "a", DAY, {"total_tokens": 80}))
        self.assertIn("80%", budget.status(DAY, "owner")["owner_card"]["title"])
        self.assertNotIn("owner_card", budget.status(DAY, "kid"))
        budget.record("local", "b", DAY, 20, cost=99)
        with budget.transaction() as db:
            self.assertEqual(db.execute("SELECT cost FROM usage WHERE source='local'").fetchone(), (0,))
        self.assertIn("2026-03-01", budget.status(DAY, "kid")["message"])
        with self.assertRaises(PermissionError):
            budget.require_available(DAY)
        with self.assertRaises(PermissionError):
            budget.add_more(DAY, "kid")
        self.assertFalse(budget.add_more(DAY, "owner")["paused"])
        with self.assertRaises(ValueError):
            budget.add_more(DAY, "owner")
        with self.assertRaises(ValueError):
            budget.record("omniroute", "a", DAY, {"total_tokens": -1})

    def test_2_merge_only_owned_folder_and_passing_checks(self) -> None:
        """Inputs: Changed paths and GitHub check receipts.
        Outputs: Scope, required-check and STOP assertions.
        Errors: An assertion failure fails the test.
        """
        repo = "example/apccs"
        head = "abc"
        pull = {"head": {"ref": "codex-ci/100", "repo": {"full_name": repo}, "sha": head},
                "draft": False, "labels": [], "changed_files": 1}
        checks = [
            {"name": name, "head_sha": head, "app": {"slug": "github-actions"},
             "status": "completed", "conclusion": "success", "output": {"title": "Fixed"}}
            for name in ("Project acceptance", FIX_CHECK, "Content safety")
        ]
        inside = {"filename": "projects/moon-garden/game.luau"}
        def gate(item: dict, receipts: list[dict] = checks, stop: str | None = None) -> str | None:
            """Inputs: Changed paths, check results and optional STOP reason.
            Outputs: Gate reason for the fixture.
            Errors: Invalid PR metadata raises.
            """
            return kid_merge_problem(pull, repo, stop, [item], {"moon-garden"}, receipts)

        self.assertIsNone(gate(inside))
        self.assertIn("Owner review", gate({"filename": "code/file.py"}))
        self.assertIn("Owner review", gate(dict(inside, previous_filename="projects/other/game.luau")))
        self.assertIn("content safety", gate(inside, checks[:-1]))
        self.assertEqual(gate(inside, stop="STOP open"), "STOP open")

    def test_3_milestone_and_daily_digest(self) -> None:
        """Inputs: A completed milestone with a recovered failure.
        Outputs: Daily digest contents and retry assertions.
        Errors: An assertion failure fails the test.
        """
        brief, _ = interview([IDEA], "kid")
        slug = self.projects.create(brief, "kid", NOW)["slug"]
        workspace_budget(self.root).record("local", "local-run", DAY, 18)
        state = self.projects.milestone_result(slug, 1, "A block was missing", lambda _: True,
                                               NOW, changes="Added the first level.")
        cards = daily_cards(self.projects, DAY, 18)
        card, = cards
        self.assertEqual(card["project"], state["name"])
        self.assertEqual(card["percent_done"], 50)
        self.assertEqual(card["monthly_tokens_used"], 18)
        self.assertEqual(card["problem"], "A block was missing")
        self.assertIn("passed", card["response"])
        self.assertEqual(card["changes"], "Added the first level.")
        with self.assertRaises(ValueError):
            digest_card(state, 18, changes="Some work", problem="Missing response")
        github = Mock()
        github.request.return_value = {"title": "Kid projects (auto)", "state": "open"}
        github.pages.return_value = []
        self.assertTrue(daily_summary(github, DAY, cards, issue_number=123))
        body = github.request.call_args.args[2]["body"]
        self.assertIn("50% done", body)
        self.assertIn("18 tokens", body)
        self.assertIn("first level", body)
        github.pages.return_value = [{"body": body, "user": {"login": "github-actions[bot]"}}]
        self.assertFalse(daily_summary(github, DAY, cards, issue_number=123))

    def test_3_fallback_card_and_invalid_picture(self) -> None:
        """Inputs: Fallback card state and invalid picture data.
        Outputs: Escaped markup and bad-input assertions.
        Errors: An assertion failure fails the test.
        """
        state = {"name": "Moon <Garden>", "goal": "Grow seeds", "milestones": ["Plant", "Harvest"],
                 "features": ["Try the first level", "Grow seeds", "Find tools"]}
        card = picture_card_html(state)
        self.assertIn("<h1>Moon &lt;Garden&gt;</h1>", card)
        self.assertEqual(card.count("<li>"), 3)
        self.assertIn("<figure", card)
        self.assertIn("&lt;ready&gt;", picture_card_html(state, "<ready>"))
        with self.assertRaises(ValueError):
            accept_shared_picture(self.root, b"<svg></svg>")
        with self.assertRaises(ValueError):
            capture_html(self.root / "missing.html", self.root / "preview.png", browser="unused")

    @unittest.skipUnless(os.environ.get("APCCS_TEST_BROWSER"), "Chromium runner not enabled")
    def test_3_chromium_html_fixture_and_fallback_png(self) -> None:
        """Inputs: A temporary HTML fixture and configured Chromium.
        Outputs: PNG screenshot and fallback rendering assertions.
        Errors: An assertion failure fails the test.
        """
        browser = os.environ["APCCS_TEST_BROWSER"]
        entry = self.root / "index.html"
        atomic_replace(entry, "<!doctype html><h1>Moon Garden</h1>")
        screenshot = capture_html(entry, self.root / "index.png", browser)
        self.assertEqual(screenshot.read_bytes()[:8], PNG)
        state = {"name": "Moon Garden", "stack": "game", "goal": "Grow seeds",
                 "milestones": ["Plant", "Harvest"]}
        picture = render_picture(self.root, state, browser=browser)
        self.assertEqual(picture.parent.name, "updates")
        self.assertEqual(picture.read_bytes()[:8], PNG)
        self.assertNotEqual(picture.read_bytes(), screenshot.read_bytes())

    def test_3_picture_api_and_owner_budget_permissions(self) -> None:
        """Inputs: A game project and Mission Control requests.
        Outputs: Authenticated picture and owner-only budget assertions.
        Errors: An assertion failure fails the test.
        """
        brief, _ = interview([IDEA], "kid")
        slug = self.projects.create(brief, "kid", NOW)["slug"]
        config = {"profile": "kid", "intake_root": self.root}
        config["screens"] = MissionScreens(config)
        image = b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
        request = {"path": f"/api/mission/project-picture/{slug}", "method": "POST",
                   "client_ip": "127.0.0.1", "headers": {"host": "localhost"},
                   "body": b64encode(image).decode("ascii")}
        self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 403)
        request["headers"]["X-Mission-Session"] = config["screens"].issue_session(NOW)
        self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 200)
        result = handle_mission_request(config, dict(request, method="GET"), NOW)
        self.assertEqual(result["body"], image)
        budget_request = dict(request, path="/api/mission/kid-budget", body="")
        self.assertEqual(handle_mission_request(config, budget_request, NOW)["http_status"], 403)
        status = handle_mission_request(config, dict(budget_request, method="GET"), NOW)
        self.assertEqual(status["body"]["limit"], 200_000_000)
        self.assertNotIn("owner_card", status["body"])

    def test_4_roblox_chat_and_harness(self) -> None:
        """Inputs: A natural-language Roblox request.
        Outputs: Rojo structure and lint harness assertions.
        Errors: An assertion failure fails the test.
        """
        self.assertEqual(decide(IDEA), "intake")
        brief, _ = interview([IDEA], "kid")
        result = self.projects.create(brief, "kid", NOW)
        self.assertEqual(result["stack"], "roblox")
        project = self.projects.path(result["slug"])
        config = json.loads((project / "default.project.json").read_text())
        self.assertEqual(config["tree"]["ServerScriptService"]["Server"]["$path"], "src/server")
        self.assertTrue((project / "src/shared").is_dir())
        self.assertIn("MPL-2.0", (project / "HARNESS.md").read_text())
        harness = (project / "acceptance/check_luau.py").read_text()
        self.assertIn('"selene"', harness)
        self.assertIn('"stylua", "--check"', harness)
        self.assertEqual(detect_stack("make an HTML website"), "web")
        with self.assertRaises(ValueError):
            detect_stack(" ")


if __name__ == "__main__":
    unittest.main()
