"""Inputs: synthetic fixtures. Outputs: unittest results and canary. Errors: assertion failures."""

import unittest
import sqlite3

import apccs2_review_router as api


class ApccsReviewRouterTests(unittest.TestCase):
    def test_01_fresh_rows(self) -> None:
        """Inputs: fresh rows. Outputs: assertions. Errors: AssertionError on mismatch."""
        print("Canary check: REVIEW = ROUTED -> independent")
        rows = api.reviewer_table({"claude": {"enabled": True, "note": "available"}})
        self.assertEqual([r["id"] for r in rows], ["codex", "deepseek", "muse", "claude"])
        self.assertTrue(rows[-1]["enabled"])
        rows[0]["reachable"] = "no"
        self.assertEqual(api.reviewer_table()[0]["reachable"], "unknown")
        self.assertFalse(api.DEFAULT_REVIEWERS[-1]["enabled"])

    def test_01_invalid_overrides(self) -> None:
        """Inputs: invalid overrides. Outputs: assertions. Errors: AssertionError on mismatch."""
        with self.assertRaisesRegex(ValueError, "^RR_BAD_REVIEWER:"):
            api.reviewer_table({"unknown": {}})
        for change in [{"enabled": 1}, {"reachable": True}, {"note": None}, {"provider": "Meta"}]:
            with self.assertRaisesRegex(ValueError, "^RR_BAD_OVERRIDE:"):
                api.reviewer_table({"codex": change})

    def test_02_provider_aliases(self) -> None:
        """Inputs: provider aliases. Outputs: assertions. Errors: AssertionError on mismatch."""
        names = ["codex", "chatgpt", "deepseek", "deepseek-bridge", "muse", "claude", "jules"]
        self.assertEqual(list(map(api.builder_provider, names)),
                         ["OpenAI", "OpenAI", "DeepSeek", "DeepSeek", "Meta", "Anthropic", "Google"])

    def test_02_unknown_builder(self) -> None:
        """Inputs: unknown builder. Outputs: assertions. Errors: AssertionError on mismatch."""
        with self.assertRaisesRegex(ValueError, "^RR_BAD_BUILDER:"):
            api.builder_provider("other")

    def test_03_independence_and_priority(self) -> None:
        """Inputs: independence and priority. Outputs: assertions. Errors: AssertionError on mismatch."""
        rows = api.reviewer_table()
        choice = api.choose_reviewer("chatgpt", rows, "before merge")
        self.assertEqual(choice["reviewer"], "deepseek")
        self.assertFalse(choice["confirmed"])
        rows[1]["reachable"] = "yes"
        choice = api.choose_reviewer("jules", rows, "before merge")
        self.assertEqual(choice["reviewer"], "deepseek")
        self.assertTrue(choice["confirmed"])
        rows[1]["reachable"] = "no"
        pending = api.choose_reviewer("codex", rows, "before merge")
        self.assertEqual(pending["status"], "AUDIT PENDING")
        self.assertEqual(len(pending["skipped"]), 4)
        for item in pending["skipped"]:
            self.assertIn(item["id"], pending["reason"])
            self.assertIn(item["why"], pending["reason"])
        self.assertEqual(api.choose_reviewer("codex", rows, "after merge")["reviewer"], "muse")

    def test_03_invalid_routing(self) -> None:
        """Inputs: invalid routing. Outputs: assertions. Errors: AssertionError on mismatch."""
        with self.assertRaisesRegex(ValueError, "^RR_BAD_STAGE:"):
            api.choose_reviewer("codex", [], "during merge")
        with self.assertRaisesRegex(ValueError, "^RR_BAD_BUILDER:"):
            api.choose_reviewer("other", [], "after merge")

    def test_04_review_channels(self) -> None:
        """Inputs: review channels. Outputs: assertions. Errors: AssertionError on mismatch."""
        self.assertEqual(api.review_request("codex", "apccs", 1)["body"], "@codex review")
        self.assertEqual(api.review_request("muse", "uclrcde", 2),
                         {"channel": "standing-job", "title": "", "body": ""})
        self.assertEqual(api.review_request("claude", "omniguide", 3)["title"], "Review: omniguide PR #3")
        issue = api.review_request("deepseek", "corolla-obd", 4)
        self.assertEqual(issue["title"], "[DeepSeek] Review corolla-obd PR #4")
        self.assertTrue(issue["body"].startswith("DEEPSEEK-PHONE-BRIDGE/1\n\nPROMPT:\n"))
        for phrase in ("/corolla-obd/pull/4/files", "file and line", "PASS", "FAIL", "NOT CHECKED"):
            self.assertIn(phrase, issue["body"])

    def test_04_invalid_requests(self) -> None:
        """Inputs: invalid requests. Outputs: assertions. Errors: AssertionError on mismatch."""
        with self.assertRaisesRegex(ValueError, "^RR_BAD_REVIEWER:"):
            api.review_request("jules", "apccs", 1)
        with self.assertRaisesRegex(ValueError, "^RR_BAD_REPO:"):
            api.review_request("muse", "demo", 1)
        for number in [0, True, 1.2, "1"]:
            with self.assertRaisesRegex(ValueError, "^RR_BAD_PR:"):
                api.review_request("codex", "apccs", number)

    def test_05_pending_history(self) -> None:
        """Inputs: pending history. Outputs: assertions. Errors: AssertionError on mismatch."""
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.assertEqual(api.pending_reviews(db), [])
        decision = {"status": "AUDIT PENDING", "reason": "Reviewer's offline."}
        late = api.record_review_route(db, "apccs", 1, "codex", decision, "2026-12-02")
        early = api.record_review_route(db, "apccs", 2, "muse", decision, "2026-12-01")
        routed = api.choose_reviewer("jules", api.reviewer_table(), "before merge")
        api.record_review_route(db, "apccs", 3, "jules", routed, "2026-12-03")
        rows = api.pending_reviews(db)
        self.assertEqual([r["id"] for r in rows], [early, late])
        self.assertEqual(rows[0]["reason"], decision["reason"])

    def test_05_invalid_history(self) -> None:
        """Inputs: invalid history. Outputs: assertions. Errors: AssertionError on mismatch."""
        db = sqlite3.connect(":memory:")
        decision = {"status": "ROUTED"}
        for repo, number, value, error in [("demo", 1, decision, "REPO"), ("apccs", False, decision, "PR"),
                                           ("apccs", 1, {"status": "done"}, "DECISION")]:
            with self.assertRaisesRegex(ValueError, "^RR_BAD_" + error + ":"):
                api.record_review_route(db, repo, number, "codex", value, "now")
        db.close()
        with self.assertRaisesRegex(ValueError, "^RR_BAD_DB:"):
            api.pending_reviews(db)


class ApccsReviewRouterAskCheckTests(unittest.TestCase):
    def test_06_ask_check_stage(self) -> None:
        """Inputs: ask check routing. Outputs: assertions. Errors: AssertionError on mismatch."""
        print("Canary check: ASK CHECK = ROUTED -> different company")
        rows = api.reviewer_table()
        choice = api.choose_critic("codex", rows)
        self.assertEqual(choice["status"], "ROUTED")
        self.assertNotEqual(choice["provider"], "OpenAI")
        choice = api.choose_critic("muse", rows)
        self.assertEqual(choice["reviewer"], "codex")
        rows = api.reviewer_table({"codex": {"reachable": "no"},
                                   "deepseek": {"reachable": "no"},
                                   "muse": {"reachable": "no"},
                                   "claude": {"enabled": False}})
        self.assertEqual(api.choose_critic("codex", rows)["status"], "AUDIT PENDING")

    def test_06_ask_check_bad_rows(self) -> None:
        """Inputs: bad ask check rows. Outputs: assertions. Errors: AssertionError on mismatch."""
        with self.assertRaisesRegex(ValueError, "^RR_BAD_REVIEWERS:"):
            api.choose_critic("codex", "rows")
        with self.assertRaisesRegex(ValueError, "^RR_BAD_REVIEWERS:"):
            api.choose_critic("codex", ["codex"])
        with self.assertRaisesRegex(ValueError, "^RR_BAD_BUILDER:"):
            api.choose_critic("other", api.reviewer_table())


if __name__ == "__main__":
    unittest.main()
