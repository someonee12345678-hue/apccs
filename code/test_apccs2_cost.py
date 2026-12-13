"""Offline acceptance tests for job cost (#424).

Inputs: Fabricated comments, PRs, usage records, logs and clocks.
Outputs: Assertions about evidence, reporting and fallback order.
Errors: A failed assertion exits non-zero.
"""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, patch

import apccs2_capability as capability
import apccs2_conductor as conductor
import apccs2_cost as cost
import apccs2_fit_scan as scan
import apccs2_job_fit as fit

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
AT = NOW.isoformat()
NEEDS = {"task_kind": "code", "stack": "python"}
BOT = {"login": "github-actions[bot]"}
USAGE = "Tokens: 12,000 in (3,500 cached), 417 out"


def _jobs(lane, count=10, tokens=100, failures=1, at=NOW):
    return [capability.job_receipt(
        lane, str(index), NEEDS, "FAILED" if index < failures else "OK",
        at.isoformat(), usage=f"Tokens: {tokens}" if tokens is not None else "")
        for index in range(count)]


class JobCostTests(unittest.TestCase):
    print("Canary check: COST = measured tokens -> pass")

    def test_424_codex_tokens_and_unknown(self) -> None:
        """Inputs: Codex receipts. Outputs: Cached input counted once. Errors: Assertions."""
        self.assertEqual(capability.parse_usage("Draft PR: #1\n" + USAGE),
                         dict(tokens=12417, tokens_in=12000, cached_in=3500, tokens_out=417))
        job = _jobs("muse", 1, None, 0)[0]
        self.assertEqual(job["tokens"], "unknown")
        self.assertIsNone(capability.build_profiles([job])[0]["scores"][0]["tokens"])
        self.assertEqual(capability.parse_usage("Tokens: not recorded")["tokens"], "unknown")
        with self.assertRaises(ValueError):
            capability.parse_usage(None)
        with self.assertRaises(ValueError):
            capability.job_receipt("pi", "1", NEEDS, "pending", AT)

    def test_424_measured_budget_records_only(self) -> None:
        """Inputs: Budget records. Outputs: Matching measurements only. Errors: Assertions."""
        event = dict(event="record", run_id="1", tokens=21, lane="pi")
        for change, expected in (({}, 21), ({"estimated": True}, "unknown"),
                                 ({"run_id": "2"}, "unknown"), ({"jobs": 2}, "unknown"),
                                 ({"lane": "other"}, "unknown")):
            receipt = capability.job_receipt("pi", "1", NEEDS, "OK", AT, budget=event | change)
            self.assertEqual(receipt["tokens"], expected)
        measured = capability.job_receipt("pi", "1", NEEDS, "OK", AT, usage=USAGE, budget=event)
        self.assertEqual(measured["tokens"], 12417)
        self.assertEqual(capability.parse_usage("lane_budget.py record --lane pi --tokens 82")["tokens"], 82)
        self.assertEqual(capability.parse_usage('{"jobs": 10, "tokens": 5432}')["tokens"], "unknown")

    def test_424_budget_records_do_not_cross_jobs_or_lanes(self) -> None:
        """Inputs: Mixed logs. Outputs: Only attributable observations. Errors: Assertions."""
        lines = ('{"event":"record","run_id":"1","lane":"pi","tokens":300}\n'
                 '{"event":"record","run_id":"2","lane":"pi","tokens":800}\n'
                 "lane_budget.py record --lane other --tokens 900")
        row = capability.job_receipt("pi", "1", NEEDS, "OK", AT, usage=lines)
        self.assertEqual(row["tokens"], 300)
        self.assertEqual(capability.parse_usage("Usage: 25 input, 9 output")["tokens"], 34)

    def test_424_windows_median_and_failed_spend(self) -> None:
        """Inputs: Mixed job history. Outputs: Exact pass denominators. Errors: Assertions."""
        jobs = _jobs("codex", count=2)
        jobs[0]["tokens"] = 50
        jobs += [dict(jobs[0], run_id="old", at=(NOW - timedelta(days=8)).isoformat()),
                 dict(jobs[0], run_id="expired", at=(NOW - timedelta(days=31)).isoformat()),
                 dict(jobs[1], run_id="missing", tokens="unknown")]
        week, month = fit.cost_table(jobs + [jobs[0]], NOW)
        self.assertEqual((week["jobs"], week["measured"], week["median"], week["per_pass"]),
                         (3, 2, 75, 150))
        self.assertEqual(week["pass_rate"], 2 / 3)
        self.assertEqual((month["jobs"], month["per_pass"]), (4, 200))
        self.assertEqual(fit.cost_table(_jobs("pi", 2, None), NOW)[0]["per_pass"], "unknown")
        with self.assertRaises(ValueError):
            fit.cost_table(jobs + [dict(jobs[0], tokens=123)], NOW)

    def test_424_costly_lane_weekly_ranking_preserves_fallback(self) -> None:
        """Inputs: Two 90% lanes at 3x cost. Outputs: Lower rank for one kind. Errors: Assertions."""
        rows = fit.cost_table(_jobs("codex", tokens=300) + _jobs("muse"), NOW)
        ledger = {}
        client = Mock()
        client.preflight.return_value = None
        client.cost_flags = fit.weekly_cost_review(ledger, rows, NOW)
        self.assertEqual([flag["lane"] for flag in client.cost_flags], ["codex"])
        self.assertIn("passes but costly", fit.render_costs(rows, client.cost_flags))
        self.assertEqual(len(ledger["cost_log"]), 1)
        self.assertEqual(fit.weekly_cost_review(ledger, [], NOW + timedelta(days=6)), client.cost_flags)
        self.assertEqual(len(ledger["cost_log"]), 1)
        lanes = {name: conductor.lane(state) for name, state in (
            ("codex", "ready"), ("muse", "ready"), ("opencode", "blocked"), ("phone", "blocked"))}
        settings = conductor.registry()

        def _choose(body, excluded=()):
            return conductor.choose_route(client, {"body": body}, lanes, NOW, "owner",
                                           settings, excluded)[0]

        self.assertEqual(_choose("code job"), "muse")
        self.assertEqual(_choose("code job", {"muse"}), "codex")
        self.assertEqual(_choose("web/panel.js"), "codex")
        client.preflight.side_effect = lambda lane, issue: "busy" if lane == "muse" else None
        self.assertEqual(_choose("code job"), "codex")
        client.preflight.side_effect = None
        client.cost_flags = fit.weekly_cost_review(ledger, [], NOW + timedelta(days=7))
        self.assertEqual(client.cost_flags, [])
        self.assertEqual(_choose("code job"), "codex")

    def test_424_minimum_sample_and_exact_thresholds(self) -> None:
        """Inputs: Boundary rates and costs. Outputs: No weak comparisons. Errors: Assertions."""
        cheap = _jobs("muse", 5, 100, 1)
        expensive = _jobs("codex", 5, 300, 1)
        for jobs in (cheap + _jobs("codex", 4, 300, 0), _jobs("muse", 4, 100, 0) + expensive,
                     cheap + _jobs("codex", 5, 200), cheap + _jobs("codex", 5, 300, 2),
                     _jobs("muse", 5, 100, 2) + expensive, cheap + _jobs("pi", 5, None),
                     cheap + [dict(job, task_kind="research") for job in expensive]):
            self.assertEqual(fit.costly_lanes(fit.cost_table(jobs, NOW)), [])
        self.assertEqual(len(fit.costly_lanes(fit.cost_table(cheap + expensive, NOW))), 1)


class CollectorTests(unittest.TestCase):
    def test_424_scheduled_tick_persists_flags_before_routing(self) -> None:
        """Inputs: Scheduled tick and fake job history. Outputs: Durable ranking. Errors: Assertions."""
        import os
        import runpy
        import sys

        jobs = _jobs("muse") + _jobs("codex", tokens=300)
        published = []

        def _tick(client, ledger, milestones, now, profile, settings):
            self.assertTrue(client.scheduled)
            scores = list(scan.receipts(client, [], {}))
            self.assertEqual({row["lane"] for row in scores}, {"codex"})
            self.assertEqual(client.cost_flags, ledger.data["cost_review"]["flags"])
            published.append(ledger.data)
            return {"message": "Costs checked"}

        path = conductor.__file__
        with (patch.dict(os.environ, APCCS_PROFILE="owner"), patch.dict(sys.modules),
                patch.object(sys, "argv", [path, "--scheduled"]),
                patch.object(conductor.ConductorLedger, "load", autospec=True,
                             side_effect=lambda ledger, create: ledger),
                patch.object(conductor, "_before_cost_tick", side_effect=_tick),
                patch.object(cost, "collect_jobs", return_value=jobs),
                patch.object(conductor, "datetime") as clock,
                patch("subprocess.run", side_effect=AssertionError("external call"))):
            clock.now.return_value = NOW
            sys.modules.pop("apccs2_fixit", None)
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(path, run_name="__main__")
            self.assertEqual(result.exception.code, 0)
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["cost_log"][0]["lane"], "codex")

    def test_424_missing_source_preserves_flags(self) -> None:
        """Inputs: Lost API access. Outputs: No reset on partial evidence. Errors: Assertions."""
        client = Mock()
        flags = [{"lane": "muse", "kind": "code"}]
        ledger = {"cost_review": {"flags": flags}}
        client.cost_context = NOW, ledger, conductor.trusted
        client.cost_flags = flags
        with patch.object(cost, "collect_jobs", side_effect=scan.GitHubError("403")):
            self.assertEqual(list(scan.receipts(client, [], {})), [])
        self.assertEqual(ledger, {"cost_review": {"flags": flags}})
        self.assertEqual(client.cost_flags, flags)

    def test_424_scan_single_receipt_per_job_and_weekly_page(self) -> None:
        """Inputs: In-memory API. Outputs: Counts, outcomes and idempotent reports. Errors: Assertions."""
        client = Mock(cross_token=True)
        client.cross.return_value = {}
        client.cost_context = NOW, {}, conductor.trusted
        issue = dict(number=1, title="build", body="code", user=BOT, labels=[], state="closed")
        failed = dict(issue, number=2, updated_at=AT, labels=["codex-failed"])
        home = [issue, failed]
        comment = dict(body="Draft PR: #3\nModel: demo\n" + USAGE, issue_url=scan.HOME + "/issues/1", user=BOT)
        page = dict(issue, number=7, title="Failure modes (weekly)", body="Keep this", state="open")
        pulls = [dict(issue, number=3, merged_at=AT, head={"ref": "codex-ci/1"}),
                 dict(issue, number=4, closed_at=AT, head={"ref": "muse/apccs-1"}),
                 dict(issue, number=5, state="open", head={"ref": "pi/1", "sha": "a" * 40}, updated_at=AT),
                 dict(issue, number=6, merged_at=AT, head={"ref": "opencode/issue-1"},
                      body=f"Author lane: demo\nhttps://github.com/{scan.OC}/actions/runs/123")]
        client.gh.return_value = ('{"type":"step_finish","part":{"tokens":{"input":55,"output":4}}}\n'
                                  '{"type":"step_finish","part":{"tokens":{"input":10,"output":8}}}')

        def _pages(path, *args, **kwargs):
            if path.endswith("/labels"):
                return [{"name": name} for name in scan.LABELS]
            if path.endswith("issues?state=all"):
                return home
            if path.endswith("issues/comments"):
                return [comment, comment]
            if path.endswith("check-runs"):
                return [{"conclusion": "failure"}]
            if path.endswith("issues?state=open"):
                return [page]
            raise AssertionError(path)

        def _api(path, method="GET", data=None, **kwargs):
            if "/pulls?" in path:
                return pulls if path.startswith(scan.HOME + "/") else []
            if path.endswith("actions/runs/123"):
                return dict(run_started_at=(NOW - timedelta(minutes=2)).isoformat(),
                            updated_at=AT, status="completed")
            if method == "POST" and path == scan.HOME + "/issues":
                home.append(dict(issue, number=8, state="open", **data))
                return home[-1]
            if method == "PATCH" and path.endswith("/issues/7"):
                page.update(data)
                return page
            raise AssertionError(path)

        client.pages.side_effect, client.api.side_effect = _pages, _api
        client.defer_fit_log = True
        with patch.object(fit, "inventory", return_value={"tools": {}, "date": AT[:10]}):
            scan.scan(client, NOW, conductor.trusted, Mock())
        results = {job["lane"]: job for job in client.job_costs if job["outcome"] == "OK"}
        self.assertEqual(len(client.job_costs), 5)
        self.assertEqual(results["codex"]["tokens"], 12417)
        self.assertEqual(results["codex"]["model"], "demo")
        self.assertEqual(results["demo"]["tokens"], 77)
        self.assertEqual(results["demo"]["minutes"], 2)
        self.assertEqual(results["demo"]["harness"], "opencode")
        self.assertEqual(sum(row["outcome"] == "FAILED" for row in client.job_costs), 3)
        self.assertIn("Job costs", home[-1]["body"])
        self.assertIn("Keep this", page["body"])
        self.assertIn("Tokens per passed job", page["body"])
        client.api.reset_mock()
        cost.update_weekly(client, home, client.cost_section, conductor.trusted)
        client.api.assert_not_called()
        client.pages.return_value, client.pages.side_effect = [], None
        cost.update_weekly(client, home, client.cost_section, conductor.trusted)
        client.api.assert_not_called()


    def test_424_failed_retry_after_earlier_pr_is_counted(self) -> None:
        """Inputs: An older codex-ci PR, then a failed retry. Outputs: Both receipts. Errors: Assertions."""
        client = Mock()
        client.cross.return_value = {}
        older = (NOW - timedelta(days=3)).isoformat()
        retry = (NOW - timedelta(days=1)).isoformat()
        issue = dict(number=9, title="build", body="code", user=BOT, state="open",
                     labels=["codex-failed"], updated_at=AT)
        pull = dict(number=10, title="old", body="", user=BOT, state="closed", closed_at=older,
                    created_at=older, updated_at=older, merged_at=None, head={"ref": "codex-ci/9"})
        comments = {9: [dict(body="Taken by Codex CI: run 1", user=BOT, created_at=older),
                        dict(body="Draft PR: #10\nTokens: 100", user=BOT, created_at=older),
                        dict(body="Taken by Codex CI: run 2", user=BOT, created_at=retry),
                        dict(body="Tokens: 300", user=BOT, created_at=retry)]}

        def _api(path, **kwargs):
            if path.startswith(cost.HOME_REPO + "/pulls?") or path.startswith("repos/" + cost.HOME_REPO + "/pulls?"):
                return [pull]
            if "/pulls?" in path:
                return []
            if path.endswith("/pulls/10"):
                return pull
            raise AssertionError(path)

        client.api.side_effect = _api
        jobs = cost.collect_jobs(client, [issue], comments, NOW, conductor.trusted)
        self.assertEqual(sorted(job["tokens"] for job in jobs), [100, 300])
        self.assertTrue(all(job["outcome"] == "FAILED" for job in jobs))

    def test_424_failure_of_the_latest_pr_is_not_counted_twice(self) -> None:
        """Inputs: A codex-ci PR opened by the latest attempt. Outputs: One receipt. Errors: Assertions."""
        client = Mock()
        client.cross.return_value = {}
        taken = (NOW - timedelta(days=2)).isoformat()
        opened = (NOW - timedelta(days=1)).isoformat()
        issue = dict(number=9, title="build", body="code", user=BOT, state="open",
                     labels=["codex-failed"], updated_at=AT)
        pull = dict(number=10, title="pr", body="", user=BOT, state="closed", closed_at=opened,
                    created_at=opened, updated_at=opened, merged_at=None, head={"ref": "codex-ci/9"})
        comments = {9: [dict(body="Taken by Codex CI: run 1", user=BOT, created_at=taken)]}
        client.api.side_effect = lambda path, **kwargs: (
            [pull] if cost.HOME_REPO + "/pulls?" in path else [])
        jobs = cost.collect_jobs(client, [issue], comments, NOW, conductor.trusted)
        self.assertEqual(len(jobs), 1)

    def test_424_phone_build_branch_is_the_qwen_phone_lane(self) -> None:
        """Inputs: A conductor/<n> PR. Outputs: qwen-phone lane, OpenCode harness. Errors: Assertions."""
        client = Mock()
        client.cross.return_value = {}
        issue = dict(number=5, title="build", body="code", labels=[])
        pull = dict(number=6, body="Tokens: 50", head={"ref": "conductor/5"})
        job = cost._receipt(client, issue, pull, "r", "", AT, "OK")
        self.assertEqual(job["lane"], "qwen-phone")
        self.assertEqual(job["harness"], "opencode")
        bad = cost._receipt(client, issue, dict(pull, head={"ref": "nowhere/5"}), "r", "", AT, "OK")
        self.assertNotEqual(bad["lane"], "qwen-phone")


if __name__ == "__main__":
    unittest.main()
