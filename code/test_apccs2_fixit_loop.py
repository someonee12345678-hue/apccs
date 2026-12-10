"""Inputs: Fixture CI logs, workflow YAML and GitHub responses.
Outputs: Assertions for bounded repair and Mission Control display.
Errors: Assertion failures exit nonzero.
"""

from base64 import b64encode
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import Mock

from apccs2_fixit_ci import Job, Step, filter_jobs, parse_workflow, parse_workflow_text
from apccs2_fixit_diagnosis import diagnose, flake_confidence, incident_disposition, reproduces
from apccs2_fixit_loop import (publish_suggestion, queue_attempt, queue_opencode,
                               receive_candidates, snapshot)
from apccs2_fixit_patch import parse_patch
from apccs2_fixit_repair import FreeProvider, Probe, diagnosis_text, repair_routes, verify_repair
import apccs2_fixit as legacy

COMMAND = "python3 tools/run_all_tests.py"
LOG = (
    "test\tverify\t2026-12-10T01:02:03Z ##[group]Run " + COMMAND + "\n"
    "test\tverify\t2026-12-10T01:02:03Z ##[endgroup]\n"
    "test\tverify\t2026-12-10T01:02:04Z FAIL: test_total (test_math.Total)\n"
    "test\tverify\t2026-12-10T01:02:04Z AssertionError: 1 != 2"
)
PATCH = "--- a/code/math_demo.py\n+++ b/code/math_demo.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
JOB = Job("tests", "apccs-tests.yml", (Step(COMMAND, None, None, False),))


class FixitV2Tests(TestCase):
    print("Canary check: Fix-it v2")

    def test_1_diagnosis_identity_and_incident(self) -> None:
        """Inputs: A runner log and scoped and unscoped incident evidence.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        native = diagnose(LOG)
        self.assertEqual((native.kind, native.command), ("test", COMMAND))
        self.assertTrue(reproduces(native, COMMAND, LOG, 1, complete=True))
        self.assertFalse(reproduces(native, COMMAND, LOG.replace("test_total", "test_other"), 1,
                                    complete=True))
        self.assertFalse(reproduces(native, COMMAND, LOG, 1, complete=False))
        self.assertIsNone(diagnose("Run actions/checkout@v4").command)
        self.assertEqual(incident_disposition(authenticated=True, complete=True, scope_matches=True,
                                             cause="source-defect", confidence="confirmed",
                                             support="candidate-supported"), "repair-supported")
        self.assertEqual(incident_disposition(authenticated=True, complete=True, scope_matches=False,
                                             cause="source-defect", confidence="confirmed",
                                             support="candidate-supported"), "escalation")

    def test_1_flake_and_bad_evidence(self) -> None:
        """Inputs: Passing, failing, mixed and invalid probe exit codes.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        self.assertEqual(flake_confidence([0, 0, 0], 5).decision, "flaky")
        self.assertEqual(flake_confidence([1, 0, 1, 1, 1], 5).decision, "intermittent")
        self.assertEqual(flake_confidence([1, 1, 1], 5).decision, "real")
        with self.assertRaises(ValueError):
            flake_confidence([False], 2)

    def test_1_refuse_deleting_skipping_or_weakening_checks(self) -> None:
        """Inputs: A production patch and variants that delete, skip or weaken tests.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        self.assertEqual(parse_patch(PATCH).path, "code/math_demo.py")
        for bad in (
            PATCH.replace("math_demo.py", "test_math_demo.py"),
            PATCH.replace("+++ b/code/math_demo.py", "+++ /dev/null"),
            PATCH.replace("+value = 2", "+pytest.skip('fixture')"),
            PATCH.replace("+value = 2", "+value = 2  # noqa"),
            PATCH.replace("@@ -1 +1 @@", "@@ -1 +4 @@"),
            PATCH.replace("math_demo.py", "../tools/runner.py"),
        ):
            with self.subTest(diff=bad), self.assertRaises(ValueError):
                parse_patch(bad)

    def test_1_all_outcomes_and_recheck_same_job(self) -> None:
        """Inputs: A native failure, candidate and isolated probe results.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        native = diagnose(LOG)
        for sequence, expected in (
            ([1, 1, 1, 0], "fixed"),
            ([0, 0, 0], "flaky-no-patch"),
            ([1, 1, 1, 1], "gave-up"),
        ):
            with self.subTest(expected=expected):
                probe = Mock(side_effect=[Probe(code, LOG, True) for code in sequence])
                result = verify_repair(native, JOB, "value = 1\n", PATCH, probe)
                self.assertEqual((result.state, result.cost_usd), (expected, 0))
                self.assertTrue(all(call.args[0] is JOB for call in probe.call_args_list))
                self.assertIsNone(probe.call_args_list[0].args[1])
                if expected == "fixed":
                    self.assertEqual(probe.call_args_list[-1].args[1].path, "code/math_demo.py")
        probe = Mock()
        self.assertEqual(verify_repair(native, JOB, "value = 9\n", PATCH, probe).state, "refused")
        probe.assert_not_called()

    def test_2_repository_workflows_and_filter(self) -> None:
        """Inputs: APCCS workflow files and job filter selections.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        directory = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        jobs = [job for path in sorted(directory.glob("*.yml")) for job in parse_workflow(path)]
        self.assertIn(JOB, jobs)
        self.assertGreater(len(jobs), 1)
        self.assertEqual([job for job in filter_jobs(jobs, only=("tests",))
                          if job.skip_reason is None], [JOB])
        self.assertEqual(filter_jobs([JOB], classifications={"tests": "infra"})[0].skip_reason,
                         "infrastructure job")

    def test_2_workflow_blocks_defaults_and_bad_yaml(self) -> None:
        """Inputs: Inline workflow fixtures with defaults, scripts and unsupported syntax.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        source = ("defaults:\n  run:\n    shell: bash\njobs:\n  sample:\n"
                  "    steps:\n    - run: |-\n        echo first\n        echo second\n"
                  "    - run: echo next # comment\n")
        job, = parse_workflow_text("workflow.yml", source)
        self.assertEqual(job.steps, (Step("echo first\necho second", "bash", None, False),
                                     Step("echo next", "bash", None, False)))
        with self.assertRaises(ValueError):
            parse_workflow_text("workflow.yml", "jobs: {sample: {steps: []}}\n")

    def test_3_provider_order_and_plain_first(self) -> None:
        """Inputs: Mechanical evidence and simulated free-provider responses.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        providers = tuple(FreeProvider(name, "https://example.com/v1",
                                       "auto" if name == "omniroute" else "fixture", "")
                          for name in ("groq", "nvidia", "omniroute"))
        transport = Mock(side_effect=[OSError(), {}, "diagnosis"])
        self.assertEqual(diagnosis_text(diagnose(LOG), providers, public=True, transport=transport),
                         ("plain", "test"))
        transport.assert_not_called()
        self.assertEqual(diagnosis_text(diagnose("unknown"), providers, public=True, transport=transport),
                         ("groq", "diagnosis"))
        self.assertEqual([call.args[0].lane for call in transport.call_args_list],
                         ["omniroute", "nvidia", "groq"])

    def test_4_profile_routing_and_suggestion_only_writes(self) -> None:
        """Inputs: Profile names and mocked GitHub mutations.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        self.assertEqual(repair_routes("kid"), ("plain", "opencode"))
        self.assertEqual(repair_routes("owner"), ("plain", "opencode", "codex"))
        with self.assertRaises(ValueError):
            repair_routes("other")
        github = Mock()
        github.api.side_effect = [{"number": 42}, {}]
        issue = queue_opencode(github, {"repo": "apccs", "pr": 17, "head": "a" * 40,
                                        "url": "https://github.com/example/demo/actions/runs/12"})
        self.assertTrue(issue.endswith("/Opencode-/issues/42"))
        self.assertEqual(github.api.call_args.kwargs["data"], {"body": "/oc"})
        github.reset_mock()
        result = verify_repair(diagnose(LOG), JOB, "value = 1\n", PATCH,
                               Mock(side_effect=[Probe(code, LOG, True) for code in [1, 1, 1, 0]]))
        github.api.side_effect = [{"state": "open", "head": {"sha": "b" * 40}}]
        with self.assertRaises(ValueError):
            publish_suggestion(github, 17, "a" * 40, result)
        self.assertEqual(github.api.call_count, 1)
        github.api.side_effect = [{"state": "open", "head": {"sha": "a" * 40}},
                                  {"html_url": "https://github.com/example/demo/suggestion"}]
        publish_suggestion(github, 17, "a" * 40, result)
        data = github.api.call_args.kwargs["data"]
        self.assertIn("suggestion\nvalue = 2", data["body"])
        self.assertEqual(data["commit_id"], "a" * 40)

    def test_4_kid_cannot_dispatch_codex_and_owner_has_one_targeted_task(self) -> None:
        """Inputs: A pinned failure and a mocked owner Codex dispatcher.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        item = {
            "repo": "apccs", "pr": 17, "head": "a" * 40, "branch": "codex-ci/17",
            "workflow": "APCCS tests", "job": "tests", "lines": LOG.splitlines(),
            "url": f"https://github.com/{legacy.HOME_REPO}/actions/runs/12",
        }
        github = Mock()
        github.can_mutate.side_effect = lambda repo: repo == "apccs"
        github.api.return_value = {"state": "open", "head": {"sha": "a" * 40}}
        codex = Mock(return_value=f"https://github.com/{legacy.HOME_REPO}/issues/23")
        settings = legacy.registry()
        for profile in ("kid", "owner"):
            ledger = Mock(data=legacy.new_ledger())
            for _ in range(2):
                queue_attempt(github, ledger, item, {}, now, profile, settings, (),
                              codex_dispatch=codex)
            self.assertEqual(codex.call_count, int(profile == "owner"))
        self.assertEqual(codex.call_args.args[0]["head"], "a" * 40)

    def test_4_authenticated_candidate_is_verified_then_published(self) -> None:
        """Inputs: Candidate comments from a configured author and an unrelated author.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        github = Mock()
        ledger = Mock(data={"repair_attempts": {"v2:apccs:17": {
            "repo": "apccs", "pr": 17, "head": "a" * 40, "profile": "kid", "lane": "opencode",
            "outcome": "pending", "cost_usd": 0,
            "url": f"https://github.com/{legacy.OWNER}/Opencode-/issues/42",
            "evidence": diagnose(LOG).identity,
            "command_digest": sha256(COMMAND.encode()).hexdigest(),
        }}})
        github.pages.return_value = [
            {"user": {"login": "other"}, "body": ("`" * 3) + "diff\n" + PATCH + ("`" * 3)},
            {"user": {"login": "fixture-bot"},
             "body": ("`" * 3) + "diff\n" + PATCH + ("`" * 3) + "\nUsage: 2 minutes"},
        ]
        github.api.side_effect = [
            {"type": "file", "encoding": "base64", "content": b64encode(b"value = 1\n")},
            {"state": "open", "head": {"sha": "a" * 40}},
            {"html_url": "https://github.com/example/demo/suggestion"},
        ]
        controller = Mock(return_value=(JOB, Mock(side_effect=[
            Probe(code, LOG, True) for code in (1, 1, 1, 0)
        ])))
        receive_candidates(github, ledger, controller, "fixture-bot", "kid")
        controller.assert_called_once()
        attempt = ledger.data["repair_attempts"]["v2:apccs:17"]
        self.assertEqual(attempt["outcome"], "fixed")
        self.assertEqual((attempt["probes"], attempt["reported_usage"], attempt["usage_unit"]),
                         (4, 2, "minutes"))
        self.assertTrue(attempt["suggestion"].endswith("/suggestion"))

    def test_5_attempts_keep_outcome_and_dollar_cost(self) -> None:
        """Inputs: A ledger with current and expired repair attempts.
        Outputs: Assertions for the fixture behavior.
        Errors: Assertion failure.
        """
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        data = legacy.new_ledger()
        data["repair_attempts"] = {"old": {"at": "2026-12-01T00:00:00+00:00"},
                                   "current": {"at": now.isoformat(), "outcome": "refused", "cost_usd": 0}}
        self.assertEqual(snapshot(data, now, "kid", legacy.registry())["attempts"],
                         [data["repair_attempts"]["current"]])


if __name__ == "__main__":
    main()
