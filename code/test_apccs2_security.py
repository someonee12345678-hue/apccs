"""Tests for apccs2_security (apccs #421). Made-up keys only, fakes,
no network: every client, live check, model check and OSV query here is
a fake, and key-shaped strings are built by joining pieces so no real
or real-looking literal sits in this file. Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""

import json
import unittest

import apccs2_security as security

FAKE_GITHUB = "ghp_" + "Ab3dEf6h" * 5          # 40 chars after the prefix
FAKE_GROQ = "gsk_" + "Zx9Qw8Er" * 6
FAKE_OPENAI = "sk-" + "Mn7Bv6Cx" * 5


class FakeClient:
    def __init__(self, alerts=None, unreadable=()):
        self._alerts = alerts or {}
        self.unreadable = set(unreadable)
        self.dismissed = []
        self.issues = []
        self.closed = []
        self.report = None

    def alerts(self, repo: str, kind: str) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        if (repo, kind) in self.unreadable:
            raise RuntimeError("403")
        return self._alerts.get((repo, kind), [])

    def dismiss_alert(self, repo: str, kind: str, number: int, reason: str) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        self.dismissed.append((repo, kind, number, reason))

    def create_issue(self, repo: str, title: str, body: str, labels: list) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        self.issues.append({"repo": repo, "title": title, "body": body,
                            "labels": labels, "number": 900 + len(self.issues)})
        return {"number": self.issues[-1]["number"]}

    def close_issue(self, repo: str, number: int) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        self.closed.append((repo, number))

    def publish_report(self, title: str, body: str) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        self.report = (title, body)
        return 901


class SecurityTests(unittest.TestCase):
    def test_fake_key_in_test_fixture_is_test_only(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        findings = security.scan_text(
            "someonee12345678-hue/apccs", "code/test_example.py",
            f'TOKEN = "{FAKE_GITHUB}"  # person@example.com', "scan")
        self.assertEqual(len(findings), 1)
        result = security.triage(findings[0])
        self.assertEqual(result["verdict"], "test_only")

    def test_real_shaped_key_in_workflow_log_rests_lane_and_opens_one_card(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        client = FakeClient()
        resting, cards, failure, ledger = {}, {}, [], []
        outcome = security.daily_pass(
            client=client,
            texts=[("someonee12345678-hue/Opencode-", "run.log",
                    f"debug GROQ key {FAKE_GROQ} leaked", "log")],
            resting=resting, cards=cards, failure_log=failure,
            ledger=ledger, publish=False)
        self.assertIn("groq", resting)
        self.assertEqual(resting["groq"]["secret"], "GROQ_API_KEY")
        self.assertEqual(resting["groq"]["last4"], FAKE_GROQ[-4:])
        self.assertEqual(len(failure), 1)
        self.assertEqual(len(ledger), 1)
        self.assertEqual(len(client.issues), 1)
        card = client.issues[0]
        self.assertIn("https://console.groq.com/keys", card["body"])
        self.assertIn("https://github.com/someonee12345678-hue/Workflows"
                      "/settings/secrets/actions/GROQ_API_KEY", card["body"])
        self.assertEqual(outcome["leaked_keys"][0]["card"], card["number"])
        # A second pass opens no second card.
        security.daily_pass(
            client=client,
            texts=[("someonee12345678-hue/Opencode-", "run.log",
                    f"debug GROQ key {FAKE_GROQ} leaked", "log")],
            resting=resting, cards=cards, publish=False)
        self.assertEqual(len(client.issues), 1)

    def test_package_imported_only_by_a_test_is_not_reachable(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        finding = {"repo": "r", "kind": "dependency", "package": "made-up-lib",
                   "path": "requirements.txt", "detail": "", "secret": ""}
        sources = {"code/test_x.py": "import made_up_lib\n",
                   "code/app.py": "import json\n"}
        result = security.triage(finding, sources=sources)
        self.assertEqual(result["verdict"], "not_reachable")
        sources["code/app.py"] = "import made_up_lib\n"
        result = security.triage(finding, sources=sources)
        self.assertEqual(result["verdict"], "real")

    def test_pull_request_target_head_checkout_is_real(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        workflow = ("on: pull_request_target\njobs:\n  x:\n    steps:\n"
                    "      - uses: actions/checkout@"
                    + "a" * 40 + "\n        with:\n"
                    "          ref: ${{ github.event.pull_request.head.sha }}\n")
        findings = security.scan_workflow(
            "someonee12345678-hue/apccs", ".github/workflows/x.yml", workflow)
        rules = [f["rule"] for f in findings]
        self.assertIn("pull_request_target_head_checkout", rules)
        result = security.triage(findings[0])
        self.assertEqual(result["verdict"], "real")
        owner_only = security.triage(findings[0], owner_only=True)
        self.assertEqual(owner_only["verdict"], "not_reachable")

    def test_workflow_checks_event_unpinned_and_echoed_secret(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        workflow = ("on: pull_request\njobs:\n  x:\n    steps:\n"
                    "      - uses: actions/checkout@v4\n"
                    "      - run: echo ${{ github.event.issue.title }}\n"
                    "      - run: echo ${{ secrets.MADE_UP }}\n")
        rules = [f["rule"] for f in security.scan_workflow("r", "w.yml", workflow)]
        self.assertIn("action_not_pinned", rules)
        self.assertIn("event_in_run", rules)
        self.assertIn("secret_echoed", rules)

    def test_unreadable_alerts_api_is_not_checked_not_a_failure(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        client = FakeClient(unreadable={
            ("someonee12345678-hue/Opencode-", "secret-scanning")})
        gathered = security.collect(client=client)
        self.assertIn("NOT CHECKED: someonee12345678-hue/Opencode- "
                      "secret-scanning", gathered["not_checked"])
        outcome = security.daily_pass(client=client, publish=False)
        self.assertTrue(any("NOT CHECKED" in line
                            for line in outcome["not_checked"]))

    def test_nothing_in_any_output_has_more_than_last4_of_a_key(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        client = FakeClient()
        outcome = security.daily_pass(
            client=client,
            texts=[("someonee12345678-hue/apccs", "run.log",
                    f"{FAKE_GITHUB} {FAKE_GROQ} {FAKE_OPENAI}", "log")],
            resting={}, cards={})
        blob = json.dumps(outcome, default=str) + json.dumps(client.issues)
        for secret in (FAKE_GITHUB, FAKE_GROQ, FAKE_OPENAI):
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret[:-4], blob)
        self.assertEqual(security.redact(f"key {FAKE_GITHUB} end"),
                         f"key ...{FAKE_GITHUB[-4:]} end")

    def test_false_alarms_dismissed_real_findings_get_one_fix_job(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        client = FakeClient(alerts={
            ("someonee12345678-hue/apccs", "dependabot"): [
                {"number": 7, "dependency": {"package": {"name": "test-only-lib"}}},
                {"number": 8, "dependency": {"package": {"name": "running-lib"}}},
            ]})
        sources = {"code/app.py": "import running_lib\n",
                   "code/test_app.py": "import test_only_lib\n"}
        outcome = security.daily_pass(
            client=client, repos=("someonee12345678-hue/apccs",),
            sources=sources, job_fit=lambda finding: True)
        self.assertEqual([d[2] for d in client.dismissed], [7])
        self.assertIn("not_reachable", client.dismissed[0][3]
                      + outcome["dismissed"][0]["verdict"])
        fix = [i for i in client.issues if "codex-ci" in i["labels"]]
        self.assertEqual(len(fix), 1)
        self.assertIn("running-lib", fix[0]["title"])
        self.assertEqual(client.report[0], "Security (auto)")
        self.assertIn("Dismissed with reasons (1)", client.report[1])

    def test_unsure_goes_to_model_only_after_budget_and_lane_fallback(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        finding = {"repo": "r", "kind": "code", "path": "code/app.py",
                   "detail": "rule x", "secret": ""}
        tried = []

        def model(_finding: object, lane: str) -> object:
            """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
            tried.append(lane)
            if lane == "muse":
                raise RuntimeError("lane down")
            return False

        result = security.triage(
            finding, model_check=model,
            budget=lambda lane: lane != "codex")
        self.assertEqual(tried, ["muse", "gemini-api"])
        self.assertEqual(result["verdict"], "false_positive")
        result = security.triage(finding, model_check=model,
                                 budget=lambda lane: False)
        self.assertEqual(result["verdict"], "unsure")
        self.assertIn("every free model lane is out", result["reason"])

    def test_dead_key_is_false_positive_live_key_is_real(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        finding = security.scan_text("r", "notes.txt",
                                     f"key {FAKE_OPENAI}", "scan")[0]
        self.assertEqual(security.triage(
            finding, live_check=lambda p, s: False)["verdict"],
            "false_positive")
        self.assertEqual(security.triage(
            finding, live_check=lambda p, s: True)["verdict"], "real")

    def test_auto_rotate_key_needs_no_card(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        client = FakeClient()
        resting = {}
        outcome = security.daily_pass(
            client=client,
            texts=[("someonee12345678-hue/apccs", "run.log",
                    f"openai {FAKE_OPENAI}", "log")],
            resting=resting, cards={}, publish=False)
        self.assertIn("codex", resting)
        self.assertTrue(outcome["leaked_keys"][0]["auto_rotate"])
        self.assertEqual(client.issues, [])

    def test_rotation_check_unrests_and_closes_card(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        client = FakeClient()
        resting = {"groq": {"secret": "GROQ_API_KEY", "last4": "1234",
                            "repo": "r", "reason": "leaked"}}
        same = security.check_rotation(
            "GROQ_API_KEY", "2026-12-12T00:00:00Z", "2026-12-12T00:00:00Z",
            lambda name: True, resting, client, 42)
        self.assertTrue(same["resting"])
        done = security.check_rotation(
            "GROQ_API_KEY", "2026-12-13T00:00:00Z", "2026-12-12T00:00:00Z",
            lambda name: True, resting, client, 42)
        self.assertFalse(done["resting"])
        self.assertEqual(resting, {})
        self.assertEqual(client.closed,
                         [("someonee12345678-hue/apccs", 42)])

    def test_osv_and_dependency_parsing_with_fake_query(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        deps = security.parse_dependencies(
            "requirements.txt", "made-up-lib==1.2.3\n# comment\n")
        self.assertEqual(deps, [{"package": "made-up-lib",
                                 "version": "1.2.3", "ecosystem": "PyPI"}])
        gathered = security.collect(
            dependency_files=[("r", "requirements.txt",
                               "made-up-lib==1.2.3\n")],
            osv=lambda package, version, ecosystem: [
                {"id": "OSV-FAKE-1", "summary": "made-up advisory"}])
        self.assertEqual(gathered["findings"][0]["kind"], "dependency")
        broken = security.collect(
            dependency_files=[("r", "requirements.txt",
                               "made-up-lib==1.2.3\n")],
            osv=lambda *args: (_ for _ in ()).throw(RuntimeError("down")))
        self.assertTrue(any("NOT CHECKED" in line
                            for line in broken["not_checked"]))

    def test_security_links_table_parses(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        table = ("| Secret | Provider | Secret page |\n"
                 "| GROQ_API_KEY | https://console.groq.com/keys | "
                 "https://example.invalid/secret |\n"
                 "| junk | x | y |\n")
        links = security.parse_security_links(table)
        self.assertEqual(links["GROQ_API_KEY"][0],
                         "https://console.groq.com/keys")
        self.assertNotIn("junk", links)

    def test_unchanged_dismissal_not_repeated_changed_retriaged(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        client = FakeClient(alerts={
            ("someonee12345678-hue/apccs", "dependabot"): [
                {"number": 7, "dependency": {"package": {"name": "test-only-lib"}}}]})
        sources = {"code/test_app.py": "import test_only_lib\n"}
        first = security.daily_pass(
            client=client, repos=("someonee12345678-hue/apccs",),
            sources=sources, publish=False)
        second = security.daily_pass(
            client=client, repos=("someonee12345678-hue/apccs",),
            sources=sources, previous=first["state"], publish=False)
        self.assertEqual(len(client.dismissed), 1)
        self.assertEqual(second["dismissed"], [])

    def test_bad_input_is_safe(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        self.assertEqual(security.scan_text("r", "x", "", "scan"), [])
        self.assertEqual(security.scan_workflow("r", "x", ""), [])
        self.assertEqual(security.parse_dependencies("package.json", "{"), [])
        self.assertEqual(security.last4(""), "")


if __name__ == "__main__":
    unittest.main()
