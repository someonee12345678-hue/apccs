"""Self-building harness, capability, routing and trace behavior.

Inputs: Temporary project fixtures and made-up measurements.
Outputs: Unittest results and a canary line.
Errors: Failed assertions produce a nonzero exit.
"""

from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from apccs2_build_events import task_completed
from apccs2_capability import build_profiles, fixit_receipts
from apccs2_intake_projects import Projects
from apccs2_harness import refresh
from apccs2_route_ladder import route_job
from apccs2_stack import inspect_project
from apccs2_traces import record_completion
from apccs_mission_server import MissionScreens, handle_mission_request
from test_apccs2_route_ladder import NOW, _budget_settings, _job, _ladder


class SelfBuildingTests(unittest.TestCase):
    print("Canary check: dependencies + acceptance -> harness")

    def test_1_detects_each_stack_and_mixed_projects(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies detects each stack and mixed projects. Errors: assertions."""
        examples = {"python": "src/main.py", "node": "tsconfig.json", "web": "src/page.html",
                    "roblox": "default.project.json", "android": "app/Main.kt",
                    "shell": "bin/tool.sh", "markdown": "guide.markdown"}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for stack, filename in examples.items():
                project = root / stack
                path = project / filename
                path.parent.mkdir(parents=True)
                path.write_text("{}", encoding="utf-8")
                if stack == "roblox":
                    (project / "game.luau").write_text("return true", encoding="utf-8")
                self.assertEqual(set(inspect_project(project)["stacks"]), {stack})
            (root / "src").mkdir()
            (root / "src" / "Main.java").touch()
            self.assertEqual(set(inspect_project(root)["stacks"]), set(examples) - {"markdown"})

    def test_1_missing_project_and_vendored_sources(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies missing project and vendored sources. Errors: assertions."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                inspect_project(root / "missing")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "package.json").write_text("{}", encoding="utf-8")
            (root / "README.md").touch()
            self.assertEqual(set(inspect_project(root)["stacks"]), {"markdown"})

    def test_2_generates_and_refreshes_on_manifest_changes(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies generates and refreshes on manifest changes. Errors: assertions."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "projects" / "sample"
            project.mkdir(parents=True)
            (project / "main.py").touch()
            (project / "AGENTS.md").write_bytes(b"# Existing rules\r\nKeep this byte for byte.\r\n")
            acceptance = (sys.executable, "-c", "from pathlib import Path; "
                          "assert 'unittest discover' in Path('HARNESS.md').read_text()")
            options = {"runner": root / "runner"}
            self.assertEqual(refresh(project, "sample", acceptance, **options), "applied")
            ci = json.loads((root / "runner/sample-ci.yml").read_text())
            steps = ci["jobs"]["acceptance"]["steps"]
            self.assertEqual(steps[-1]["working-directory"], "projects/sample")
            self.assertEqual(steps[-1]["name"], "Project acceptance")
            self.assertEqual(refresh(project, "sample", acceptance, **options), "unchanged")
            (project / "package.json").write_text('{"dependencies":{"sample":"1.0"}}', encoding="utf-8")
            self.assertEqual(refresh(project, "sample", acceptance, **options), "applied")
            rules = (project / "AGENTS.md").read_bytes()
            self.assertTrue(rules.startswith(b"# Existing rules\r\nKeep this byte for byte.\r\n"))
            self.assertEqual(rules.count(b"## Build and test"), 1)
            self.assertIn(b"npm test", rules)
            (project / "package.json").write_text('{"dependencies":{"sample":"2.0"}}', encoding="utf-8")
            self.assertEqual(refresh(project, "sample", acceptance, **options), "applied")
            self.assertNotEqual(rules, (project / "AGENTS.md").read_bytes())

    def test_2_rejects_failed_acceptance_and_invalid_slug(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies rejects failed acceptance and invalid slug. Errors: assertions."""
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "main.py").touch()
            success = (sys.executable, "-c", "raise SystemExit(0)")
            self.assertEqual(refresh(project, "sample", success), "applied")
            outputs = [project / name for name in ("AGENTS.md", "HARNESS.md", "runner/sample-ci.yml")]
            original = [path.read_bytes() for path in outputs]
            (project / "package.json").write_text("{}", encoding="utf-8")
            failed = (sys.executable, "-c", "from pathlib import Path; "
                      "raise SystemExit(5 if 'npm test' in Path('HARNESS.md').read_text() else 6)")
            self.assertEqual(refresh(project, "sample", failed), "rejected")
            self.assertEqual([path.read_bytes() for path in outputs], original)
            with self.assertRaises(ValueError):
                refresh(project, "../sample", success)

    def test_3_profiles_join_fixture_measurements_and_deduplicate(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies profiles join fixture measurements and deduplicate. Errors: assertions."""
        base = {"route": "codex-ci", "model": "model-a", "run_id": "one",
                "task_kind": "fix", "stack": "python"}
        fix = dict(base, source="fix-it", outcome="OK", minutes=4)
        lines = dict(base, source="codex-ci", comment="Draft PR: sample\nTokens: 1,250")
        cert = dict(base, source="certification", run_id="two", outcome="FAILED", context_limit=8000)
        bench = dict(base, source="bench", run_id="three", tokens=750, minutes=2)
        profile, = build_profiles([fix, fix, lines, cert, bench])
        self.assertEqual(profile["context_limit"], 8000)
        self.assertEqual(profile["scores"], [{"task_kind": "fix", "stack": "python", "attempts": 2,
                                             "success_rate": 0.5, "tokens": 1000, "minutes": 3, "cost": None}])
        with self.assertRaises(ValueError):
            build_profiles([fix, dict(fix, outcome="FAILED")])

    def test_3_joins_native_fixit_ledger_occurrences(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies joins native fixit ledger occurrences. Errors: assertions."""
        ledger = {"failures": {"signature": {"occurrences": [["sample", 123, 1]],
                                             "class": "timeout", "next": "Split the diff"}}}
        attribution = {"route": "local", "model": "sample", "task_kind": "fix", "stack": "python",
                       "run_id": "attempt-one", "occurrence": ["sample", 123, 1],
                       "check": "Run focused tests"}
        profiles = build_profiles(fixit_receipts(ledger, [attribution]))
        self.assertEqual(profiles[0]["scores"][0]["success_rate"], 0)
        self.assertEqual(profiles[0]["failures"][0]["mitigation"], "Split the diff")
        with self.assertRaises(ValueError):
            fixit_receipts(ledger, [dict(attribution, occurrence=["sample", 999, 1])])

    def test_4_routes_and_escalates_without_retrying_tier(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies routes and escalates without retrying tier. Errors: assertions."""
        receipts = []
        for route, cost in (("own-box", 0), ("free-cloud-a", 1), ("phone-local", 0), ("paid-api", 0)):
            for run in range(5):
                receipts.append(dict(source="bench", route=route, model=f"m-{route}", run_id=str(run),
                                     task_kind="fix", stack="python", outcome="OK", cost=cost))
        receipts[0].update(outcome="FAILED", failure_pattern="Large diff times out",
                           mitigation="Split the diff", check="Run the focused tests")
        profiles = build_profiles(receipts)
        ladder = _ladder("own-box", "free-cloud-a", "phone-local", "paid-api")
        with sqlite3.connect(":memory:") as conn:
            def _choose(failed=(), floor=0.8, settings=None):
                return route_job(conn, _job(), ladder, _budget_settings(),
                                 {"router_choice": "ON"} if settings is None else settings, NOW,
                                 measurement={"profiles": profiles, "task_kind": "fix", "stack": "python",
                                              "failed": failed, "floor": floor})

            first = _choose()["chosen"]
            self.assertEqual(first["route"], "own-box")
            self.assertEqual(first["playbook"]["steps"], ["Split the diff"])
            self.assertEqual(first["playbook"]["checks"], ["Run the focused tests"])
            used = (("own-box", "m-own-box"),)
            self.assertEqual(_choose(used)["chosen"]["route"], "free-cloud-a")
            self.assertIsNone(_choose(used + (("free-cloud-a", "m-free-cloud-a"),))["chosen"])
            self.assertIsNone(_choose(settings={})["chosen"])
            self.assertEqual(_choose(floor=0.81)["chosen"]["route"], "free-cloud-a")
            with self.assertRaises(ValueError):
                _choose(used + used)
            with self.assertRaises(ValueError):
                _choose(floor=1.1)

    def test_5_redacts_and_excludes_kid_projects_by_default(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies redacts and excludes kid projects by default. Errors: assertions."""
        task = {"task_text": "Fix login for person@example.com", "stack": "python", "tier": "sample",
                "final_patch": "+password = 'fictional-secret'\n+ # Robin Sample",
                "test_results": {"log": "fictional-secret called 604-555-0182"},
                "outcome": "OK", "tokens": 20}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = date(2026, 12, 10)
            self.assertIsNone(record_completion(root, day, task, project_profile="kid"))
            self.assertFalse((root / "plan").exists())
            path = record_completion(root, day, task, project_profile="owner", private_terms=["Robin Sample"])
            self.assertEqual(path, root / "plan/traces/2026-12.jsonl")
            text = path.read_text()
            self.assertEqual(json.loads(text)["tokens"], 20)
            for private in ("person@example.com", "fictional-secret", "604-555-0182", "Robin Sample"):
                self.assertNotIn(private, text)
            patch = "diff --git a/.env b/.env\n+confidential value"
            record_completion(root, day, dict(task, final_patch=patch), project_profile="kid", owner_allows_kid=True)
            self.assertEqual(len(path.read_text().splitlines()), 2)
            self.assertNotIn("confidential value", path.read_text())
            with self.assertRaises(ValueError):
                record_completion(root, day, dict(task, tokens=-1), project_profile="owner")

    def test_5_intake_completion_refreshes_harness_and_uses_registered_profile(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies intake completion refreshes harness and uses registered profile. Errors: assertions."""
        with TemporaryDirectory() as tmp:
            projects = Projects(Path(tmp))
            folder = projects.path("sample")
            folder.mkdir(parents=True)
            (folder / "state.json").write_text('{"stack":"terminal","profile":"kid"}', encoding="utf-8")
            (folder / "main.py").touch()
            task = {"task_text": "Add a helper", "stack": "python", "tier": "local",
                    "final_patch": "+return 1", "test_results": "passed", "outcome": "OK", "tokens": 3}
            acceptance = (sys.executable, "-c", "raise SystemExit(0)")
            result = task_completed(projects, "sample", date(2026, 12, 10), task, acceptance)
            self.assertEqual(result, {"harness": "applied", "trace": None})
            self.assertTrue((projects.root / "runner/sample-ci.yml").is_file())
            (folder / "requirements.txt").write_text("sample==1.0", encoding="utf-8")
            result = task_completed(projects, "sample", date(2026, 12, 10), task,
                                    (sys.executable, "-c", "raise SystemExit(1)"), owner_allows_kid=True)
            self.assertEqual(result["harness"], "rejected")
            trace = projects.root / "plan/traces" / result["trace"]
            self.assertEqual(json.loads(trace.read_text())["outcome"], "FAILED")

    def test_6_demo_tiers_show_rates_costs_limits_and_mitigations(self) -> None:
        """Inputs: Local fixtures. Outputs: Verifies demo tiers show rates costs limits and mitigations. Errors: assertions."""
        script = Path(__file__).resolve().parents[1] / "web/mission/dashboard.js"
        tiers = script.read_text().split('if (demo) {\n  const tiers = [')[-1]
        for expected in ("Local Qwen", "OpenCode", "OmniRoute", "Codex CI", "Muse", "illustrative rates",
                         "Cost", "Context", "mitigation"):
            self.assertIn(expected, tiers)


    def test_4_kid_model_allowlist_excludes_owner_only_inventory(self) -> None:
        """Inputs: Fake models.json, allowlist and measured routes.
        Outputs: Kid display and routing include only approved, unrestricted models.
        Errors: Missing model metadata leaves the kid side closed.
        """
        inventory = Path("models.json")
        policy = Path("kid-profile.json")
        allowed = {"route": "free-cloud-a", "model": "m-free-cloud-a"}
        restricted = {"route": "own-box", "model": "m-own-box"}
        documents = {
            inventory: json.dumps({"models": {"m-own-box": {"access": "owner-only"}}}),
            policy: json.dumps({"profiles": {"kid": {"model_allowlist": [allowed, restricted]}}}),
        }
        routes = (restricted, allowed, {"route": "phone-local", "model": "m-phone-local"})
        profiles = build_profiles([
            dict(row, source="bench", run_id="one", task_kind="fix", stack="python",
                 outcome="OK", cost=cost) for cost, row in enumerate(routes)
        ])
        ladder = _ladder("own-box", "free-cloud-a", "phone-local", "paid-api")
        measured = {"profiles": profiles, "task_kind": "fix", "stack": "python"}
        policy_paths = {"models_path": inventory, "policy_path": policy}
        with TemporaryDirectory() as temp, sqlite3.connect(":memory:") as conn:
            config = {"profile": "kid", "intake_root": Path(temp), "kid_models_path": inventory,
                      "kid_model_policy_path": policy}
            config["screens"] = MissionScreens(config)
            request = {"path": "/api/mission/projects", "method": "GET",
                       "client_ip": "127.0.0.1", "headers": {"host": "localhost"}}
            moment = datetime(2026, 12, 10, tzinfo=timezone.utc)
            with patch.object(Path, "read_text", autospec=True, side_effect=lambda path, **options: documents[path]):
                response = handle_mission_request(config, request, moment)
                self.assertEqual(response["http_status"], 200)
                self.assertEqual(response["body"]["models"], [allowed])
                result = route_job(conn, _job(), ladder, _budget_settings(), {"router_choice": "ON"},
                                   NOW, measurement=measured, profile="kid", **policy_paths)
                self.assertEqual(result["chosen"]["model"], allowed["model"])
                self.assertEqual(result["skipped"], [])
                legacy = route_job(conn, _job(), ladder, _budget_settings(), {"router_choice": "ON"},
                                   NOW, profile="kid", **policy_paths)
                self.assertEqual(legacy["chosen"], allowed)
            with patch.object(Path, "read_text", side_effect=FileNotFoundError):
                response = handle_mission_request(config, request, moment)
                self.assertEqual(response["body"]["models"], [])
                result = route_job(conn, _job(), ladder, _budget_settings(), {"router_choice": "ON"},
                                   NOW, measurement=measured, profile="kid", **policy_paths)
                self.assertIsNone(result["chosen"])


if __name__ == "__main__":
    unittest.main()
