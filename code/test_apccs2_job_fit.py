"""Job-fit tests use in-memory GitHub responses and temporary projects.
Inputs: Issue records and worker configuration. Outputs: Job fit decisions and checks.
Errors: Invalid configuration or unavailable data.
"""
import base64
from collections import defaultdict
from datetime import datetime, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from apccs_q1_part3 import _b31_write_atomic as atomic_text
import apccs2_conductor as conductor
import apccs2_fit_scan as scan
import apccs2_job_fit as fit

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
BOT = {"login": "github-actions[bot]"}


def task(text: str="", *tags: object) -> dict:
    """Inputs: text, tags. Outputs: Synthetic issue.
    Errors: Assertion failures."""
    return dict(body=f"Repository: {fit.HOME_REPO}\n{text}", number=1, user=BOT,
                title="Build", labels=[{"name": tag} for tag in tags], state="open")


class Fake:
    cross_token = True

    def __init__(self, issue: dict) -> None:
        self.home = [issue]
        self.oc = []
        self.notes = defaultdict(list)
        self.csv = "full_name,license,decision,reason\n"
        self.secret_names = []
        self.labels = set(scan.LABELS)
        self.writes = []

    def issue(self, number: int) -> dict:
        """Inputs: number. Outputs: Fixture issue by number.
        Errors: Assertion failures."""
        return self.home[number - 1]

    def cross(self, repo: str) -> dict:
        """Inputs: repo. Outputs: Fake routing options.
        Errors: Assertion failures."""
        return {}

    def comments(self, repo: str, number: int) -> list:
        """Inputs: repo, number. Outputs: Stored comment list.
        Errors: Assertion failures."""
        return self.notes[repo, number]

    def pages(self, path: str, *args: object, **kwargs: object) -> list:
        """Inputs: path, args, kwargs. Outputs: In-memory response rows.
        Errors: Assertion failures."""
        if path.endswith("/actions/secrets"):
            if self.secret_names is None:
                raise scan.GitHubError("403")
            return [{"name": name} for name in self.secret_names]
        if path.endswith("/labels"):
            return [{"name": name} for name in self.labels]
        if path.endswith("/issues/comments"):
            return self.comments(scan.HOME_REPO, 1)
        if path.endswith("?state=all"):
            return self.oc if path.startswith(scan.SWEEP) else self.home
        if "labels=codex-ci" in path:
            return [row for row in self.home if "codex-ci" in scan.labels(row)]
        if "labels=muse" in path:
            return [row for row in self.home if "muse" in scan.labels(row)]
        raise AssertionError(path)

    def api(self, path: str, method: str="GET", data: dict | None=None, **kwargs: object) -> dict | None:
        """Inputs: path, method, data, kwargs. Outputs: Recorded issue mutation or fixture response.
        Errors: Assertion failures."""
        if path.endswith("/solutions"):
            return []
        if path.endswith(".csv"):
            return {"content": base64.b64encode(self.csv.encode())}
        if "/pulls/" in path:
            return {"merged": path.endswith("/2"), "state": "closed"}
        if path.endswith("/runs?per_page=10"):
            return {"workflow_runs": []}
        self.writes.append((method, path, data))
        if path == scan.HOME + "/labels":
            self.labels.add(data["name"])
            return data
        if path.endswith("/issues"):
            dest = self.oc if path == scan.SWEEP else self.home
            dest.append(dict(data, user=BOT, number=len(dest)+1, state="open", created_at=NOW.isoformat()))
            return dest[-1]
        if path.endswith("/comments"):
            repo = scan.OC if path.startswith(scan.SWEEP) else scan.HOME_REPO
            rows = self.comments(repo, int(path.split("/")[-2]))
            rows.append(dict(data, id=len(rows), user=BOT, issue_url=path.rsplit("/", 1)[0]))
        elif "/issues/comments/" in path:
            self.comments(scan.HOME_REPO, 1)[int(path.split("/")[-1])].update(data)
        elif path.endswith("/labels"):
            self.home[0]["labels"].extend({"name": t} for t in data["labels"])
        elif "/labels/" in path:
            self.home[0]["labels"].remove({"name": path.split("/")[-1]})
        elif method == "PATCH":
            self.issue(int(path.split("/")[-1])).update(data)
        elif path.endswith("/dispatches"):
            return {}
        else:
            raise AssertionError(path)

    def run(self, **tools: object) -> None:
        """Inputs: tools. Outputs: One simulated scan.
        Errors: Assertion failures."""
        with patch.object(fit, "inventory", return_value={"tools": tools, "date": "2026-12-11"}):
            scan.scan(self, NOW, conductor.trusted, conductor.fit_setup)


class JobFit(unittest.TestCase):
    print("Canary check: Job fit -> research")

    def test_399_needs_and_rule(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on needs and rule.
        Errors: Assertion failures."""
        needs = fit.job_needs(task("`selene src` `KAGGLE_API_TOKEN` `pip install demo` `python3 -m unittest`"))
        self.assertEqual(needs["repo"], scan.HOME_REPO)
        self.assertEqual(needs["secrets"], ["KAGGLE_API_TOKEN"])
        self.assertEqual(needs["tools"], ["pip", "python3", "selene", "unittest"])
        self.assertTrue(needs["network"] and needs["conflicts"])
        self.assertFalse(fit.job_needs(task("`import json`"))["conflicts"])
        self.assertTrue(fit.job_needs(task("`import requests`"))["conflicts"])
        self.assertEqual(fit.job_needs(task("`tools/run.py`"))["protected"], ["tools/run.py"])

    def test_399_network_and_score_fallback(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on network and score fallback.
        Errors: Assertion failures."""
        github = conductor.ConductorGitHub()
        settings = conductor.registry()
        lanes = {name: conductor.lane("ready") for name in ("codex", "opencode", "phone")}
        for worker in settings["workers"]:
            if worker["id"] == "codex":
                worker["tier"] = "local"
        needs = fit.job_needs(task("download data"))
        for worker, expected in (("codex", "GAP"), ("opencode", "READY")):
            self.assertEqual(fit.check(needs, fit.lane_supply(worker))["verdict"], expected)
        self.assertEqual(fit.check(fit.job_needs(task()), fit.lane_supply("codex"))["verdict"], "READY")
        for body, scores in [("download data", []), ("", [dict(task_kind="code", stack="unknown", success_rate=.5)])]:
            github.fit_scores = scores
            selected = conductor.choose_route(github, task(body), lanes, NOW, "owner", settings, ("qwen-phone",))
            self.assertEqual(selected[0], "opencode")

    def test_399_secrets(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on secrets.
        Errors: Assertion failures."""
        issue = task("Use EXAMPLE_KEY")
        client = Fake(issue)
        for names, expected in [([], "OWNER"), (None, "READY"), (["EXAMPLE_KEY"], "READY")]:
            client.secret_names = names
            result = scan.verdict(client, issue, "codex", [])[1]
            self.assertEqual(result["verdict"], expected)
            self.assertEqual("NOT CHECKED" in result["playbook"], names is None)

    def test_399_research_once_and_recovery(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on research once and recovery.
        Errors: Assertion failures."""
        client = Fake(task("`selene src`", "codex-ci"))
        client.run(selene=False)
        client.run(selene=False)
        self.assertEqual(len(client.oc), 1)
        self.assertEqual(len(client.comments(scan.OC, 327)), 1)
        self.assertIn("fit-gap:tool:selene", client.home[-1]["body"])
        self.assertEqual(scan.labels(client.home[0]), {"fit-gap"})
        client.run(selene=True)
        self.assertEqual(scan.labels(client.home[0]), {"codex-ci"})
        self.assertEqual(len(client.comments(scan.HOME_REPO, 1)), 1)

    def test_399_existing_ledger(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on existing ledger.
        Errors: Assertion failures."""
        client = Fake(task("`selene src`", "fit-check"))
        client.csv += "example/lint,MIT,reuse code,Selene checker\n"
        client.run(selene=False)
        client.run(selene=False)
        self.assertFalse(client.oc)
        self.assertEqual(sum("Adopt it?" in r["title"] for r in client.home), 1)

    def test_399_queue_and_taken(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on queue and taken.
        Errors: Assertion failures."""
        client = Fake(task("`unknown-tool run`", "fit-check"))
        client.run()
        self.assertEqual(scan.labels(client.home[0]), {"codex-ci"})
        self.assertIn("command -v unknown-tool", client.comments(scan.HOME_REPO, 1)[0]["body"])
        client.home[0]["labels"].append({"name": "codex-taken"})
        client.writes.clear()
        client.run()
        self.assertFalse(client.writes)

    def test_399_measured_receipts(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on measured receipts.
        Errors: Assertion failures."""
        client = Fake(task())
        rows = {1: [{"body": f"Draft PR: #{n}\nTokens: 120"} for n in (2, 3)]}
        profiles = fit.capability.build_profiles(scan.receipts(client, client.home, rows))
        self.assertEqual(profiles[0]["scores"][0]["success_rate"], .5)
        self.assertEqual(profiles[0]["scores"][0]["tokens"], 120)

    def test_399_stack_setup_and_missing_tool(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on stack setup and missing tool.
        Errors: Assertion failures."""
        with TemporaryDirectory() as folder:
            atomic_text(Path(folder, "app.py"), "print(1)")
            needs = fit.job_needs(task(), {"project": folder})
            self.assertEqual(needs["stack"], "python")
            self.assertEqual(fit.check(needs, fit.lane_supply("codex"))["verdict"], "SETUP")
        issue = task("`fake-tool run`")
        result = scan.verdict(Fake(issue), issue, "codex", [{"body": "Missing tool: fake-tool"}])[1]
        self.assertEqual(result["verdict"], "GAP")


    def test_399_label_creation_and_owner_recovery(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on label creation and owner recovery.
        Errors: Assertion failures."""
        client = Fake(task("Use EXAMPLE_KEY", "codex-ci"))
        client.labels.clear()
        client.run()
        self.assertEqual(client.labels, set(scan.LABELS))
        self.assertEqual(scan.labels(client.home[0]), {"fit-owner"})
        client.secret_names = ["EXAMPLE_KEY"]
        client.run()
        self.assertEqual(scan.labels(client.home[0]), {"codex-ci"})
        self.assertEqual(len(client.comments(scan.HOME_REPO, 1)), 1)
        self.assertFalse(client.oc)

    def test_399_cap_and_phone_retry(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on cap and phone retry.
        Errors: Assertion failures."""
        client = Fake(task())
        gaps = {name: name for name in ("alpha", "beta", "gamma", "delta")}
        scan.research(client, gaps, client.home, "2026-12-11")
        self.assertEqual(len(client.oc), 3)
        client.comments(scan.OC, 1).append({"body": "oc-queue was not added by the Owner"})
        scan.research(client, gaps, client.home, "2026-12-11")
        scan.research(client, gaps, client.home, "2026-12-11")
        self.assertEqual(len(client.oc), 3)
        replies = client.comments(scan.OC, 1)
        self.assertEqual(sum(c["body"].startswith("/oc ") for c in replies), 1)
        self.assertEqual(len(client.comments(scan.OC, 327)), 3)

    def test_399_phone_and_restricted_models(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on phone and restricted models.
        Errors: Assertion failures."""
        client = Fake(task("`selene src`"))
        client.fit_tools = {"selene": False}
        issue = client.home[0]
        for tools, status in ((None, "READY"), (set(), "GAP"), ({"selene"}, "READY")):
            client.phone_tools = tools
            self.assertEqual(scan.verdict(client, issue, "qwen-phone", [])[1]["verdict"], status)
        needs = fit.job_needs(task("Review legal code"))
        supply = fit.lane_supply("opencode")
        for denied in (dict(model="DeepSeek"), dict(access="owner-only")):
            self.assertEqual(fit.check(needs, {**supply, **denied})["verdict"], "GAP")

    def test_399_inventory_and_playbook(self) -> None:
        """Inputs: Synthetic fixtures. Outputs: Assertions on inventory and playbook.
        Errors: Assertion failures."""
        with TemporaryDirectory() as folder:
            atomic_text(Path(folder, "HARNESS.md"), "`sample-lint src`")
            with patch.object(fit.shutil, "which", return_value=None):
                report = fit.inventory(NOW, Path(folder))
        self.assertFalse(report["tools"]["sample-lint"])
        self.assertIn("selene", report["tools"])
        self.assertEqual(report["date"], "2026-12-11")
        needs = fit.job_needs(task())
        supply = fit.lane_supply("codex")
        supply["failures"] = [dict(task_kind="code", stack="unknown", mitigation="run tests",
                                   check="check exit", problem="test skipped")]
        self.assertIn("check exit", fit.check(needs, supply)["playbook"])


    def test_399_dispatch_playbooks(self) -> None:
        """Inputs: Three fake destinations. Outputs: Preflight instructions on each job.
        Errors: Failed assertions."""
        for worker in ("opencode", "qwen-phone", "codex"):
            issue = dict(task("`not-probed src`"), created_at=NOW.isoformat())
            client = conductor.ConductorGitHub()
            client.issue = Mock(return_value=issue)
            client.pages = Mock(return_value=[])
            client.api = Mock(return_value={"number": 99})
            client.gh = Mock()
            with patch.dict(os.environ, CONDUCTOR_PHONE_MODEL="demo/local"):
                self.assertIsNone(client.preflight(worker, issue))
                client.dispatch(worker, issue, {}, Mock())
            message = client.api.call_args_list[0].kwargs["data"]["body"]
            self.assertIn("command -v not-probed", message)
            self.assertIn("Missing tool: not-probed", message)

    def test_399_tick_respects_stop(self) -> None:
        """Inputs: Paused and resumed ticks. Outputs: Only the resumed tick queues a job.
        Errors: Failed assertions."""
        fake = Fake(task("", "fit-check"))
        client = conductor.ConductorGitHub()
        client.pages = fake.pages
        client.api = fake.api
        client.issue = fake.issue
        client.stops = Mock(side_effect=[[1], [1], [], []])
        client.stop_file = Mock(return_value=False)
        client.telemetry = Mock(return_value=({}, False))
        with patch.object(conductor, "_before_fit_tick", return_value={"paused": False}):
            conductor.tick(client, Mock(), [], NOW)
            self.assertFalse(fake.writes)
            conductor.tick(client, Mock(), [], NOW)
        self.assertEqual(scan.labels(fake.home[0]), {"codex-ci"})


    def test_416_main_reaches_job_fit_tick(self) -> None:
        """Inputs: Faked scheduled main run. Outputs: Job fit scan called once.
        Errors: Failed assertions."""
        client = conductor.ConductorGitHub()
        client.stops = Mock(return_value=[])
        client.stop_file = Mock(return_value=False)
        client.telemetry = Mock(return_value=({}, False))
        ledger = Mock()
        ledger.load.return_value = ledger
        plan = Mock()
        plan.read_text.return_value = ""
        with patch("sys.argv", ["apccs2_conductor.py", "--scheduled"]), \
                patch.object(conductor, "PLAN", plan), \
                patch.object(conductor, "parse_milestones", return_value=[]), \
                patch.object(conductor, "ConductorGitHub", return_value=client) as github_class, \
                patch.object(conductor, "ConductorLedger", return_value=ledger), \
                patch.object(scan, "scan") as fit_scan, \
                patch.object(conductor, "_before_fit_tick",
                             return_value={"paused": True, "message": "Paused"}):
            self.assertEqual(conductor.main(), 0)
        github_class.assert_called_once_with(True)
        fit_scan.assert_called_once()
        self.assertIs(fit_scan.call_args.args[0], client)

    def test_416_main_stopped_skips_job_fit_scan(self) -> None:
        """Inputs: Faked stopped scheduled main run. Outputs: No job fit scan.
        Errors: Failed assertions."""
        client = conductor.ConductorGitHub()
        client.stops = Mock(return_value=[{"title": "STOP"}])
        client.stop_file = Mock(return_value=False)
        client.telemetry = Mock(return_value=({}, False))
        ledger = Mock()
        ledger.load.return_value = ledger
        plan = Mock()
        plan.read_text.return_value = ""
        with patch("sys.argv", ["apccs2_conductor.py", "--scheduled"]), \
                patch.object(conductor, "PLAN", plan), \
                patch.object(conductor, "parse_milestones", return_value=[]), \
                patch.object(conductor, "ConductorGitHub", return_value=client), \
                patch.object(conductor, "ConductorLedger", return_value=ledger), \
                patch.object(scan, "scan") as fit_scan, \
                patch.object(conductor, "_before_fit_tick",
                             return_value={"paused": True, "message": "Paused"}):
            self.assertEqual(conductor.main(), 0)
        fit_scan.assert_not_called()


class OwnerApprovalTests(unittest.TestCase):
    """Inputs: Synthetic held jobs. Outputs: Assertions on the owner-approved
    label. Errors: A failed assertion exits non-zero."""

    def held(self, *tags: str) -> dict:
        """Inputs: tags. Outputs: A job that changes a workflow file.
        Errors: None."""
        return task("Change `.github/workflows/conductor.yml` so the tick runs.", *tags)

    def client(self, issue: dict, events: list) -> Fake:
        """Inputs: issue, events. Outputs: A Fake that serves issue events.
        Errors: None."""
        client = Fake(issue)
        base = client.pages

        def pages(path: str, *args: object, **kwargs: object) -> list:
            """Inputs: path. Outputs: Events or the base fixture rows. Errors: None."""
            return events if path.endswith("/events") else base(path, *args, **kwargs)

        client.pages = pages
        return client

    def event(self, kind: str, login: str, app: object=None) -> dict:
        """Inputs: kind, login, app. Outputs: One label event. Errors: None."""
        return {"event": kind, "label": {"name": scan.OWNER_APPROVED},
                "actor": {"login": login}, "performed_via_github_app": app}

    def test_owner_label_sends_held_workflow_job_to_codex(self) -> None:
        """Inputs: Owner-labelled job. Outputs: READY. Errors: Assertions."""
        plain = self.held()
        result = scan.verdict(self.client(plain, []), plain, "codex", [])[1]
        self.assertNotEqual(result["verdict"], "READY")
        self.assertTrue(any(m["kind"] == "protected" for m in result["missing"]))
        issue = self.held(scan.OWNER_APPROVED)
        client = self.client(issue, [self.event("labeled", scan.OWNER)])
        result = scan.verdict(client, issue, "codex", [])[1]
        self.assertEqual(result["verdict"], "READY")
        self.assertIn("Owner approved", result["line"])

    def test_label_by_anyone_else_or_an_app_does_not_count(self) -> None:
        """Inputs: Labels from a bot, an app and a removed label. Outputs: Not READY.
        Errors: Assertions."""
        issue = self.held(scan.OWNER_APPROVED)
        for events in ([self.event("labeled", "github-actions[bot]")],
                       [self.event("labeled", scan.OWNER, {"slug": "some-app"})],
                       [self.event("labeled", scan.OWNER), self.event("unlabeled", scan.OWNER),
                        self.event("labeled", "someone-else")],
                       []):
            result = scan.verdict(self.client(issue, events), issue, "codex", [])[1]
            self.assertNotEqual(result["verdict"], "READY", events)

    def test_owner_label_never_waives_an_unavailable_lane(self) -> None:
        """Inputs: Owner-labelled job while Codex is out. Outputs: Not READY.
        Errors: Assertions."""
        issue = self.held(scan.OWNER_APPROVED)
        client = self.client(issue, [self.event("labeled", scan.OWNER)])
        out = dict(fit.lane_supply("codex"), status="out")
        with patch.object(fit, "lane_supply", return_value=out):
            result = scan.verdict(client, issue, "codex", [])[1]
        self.assertNotEqual(result["verdict"], "READY")


class CodexRepositoryFit(unittest.TestCase):
    def test_495_repository_labels(self) -> None:
        """Inputs: Parked and queued issues. Outputs: Fit decisions and labels.
        Errors: Unexpected routing fails the test."""
        approved = "Repository: " + scan.OC
        for body, verdict, label in (
            (approved, "READY", "codex-ci"),
            ("Repository: example/other", "GAP", "fit-gap"),
            (approved + "\n" + approved, "GAP", "fit-gap"),
        ):
            with self.subTest(body=body):
                issue = dict(task("", "fit-gap" if verdict == "READY" else "codex-ci"), body=body)
                client = Fake(issue)
                _, result = scan.verdict(client, issue, "codex", [])
                self.assertEqual(result["verdict"], verdict)
                scan.reconcile(client, issue, [], result)
                self.assertEqual(scan.labels(client.home[0]), {label})


if __name__ == "__main__":
    unittest.main()
