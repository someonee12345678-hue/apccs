"""Inputs: synthetic fixtures. Outputs: unittest results and canary. Errors: assertion failures."""

import unittest

import apccs2_bridge_route as api


class ApccsBridgeRouteTests(unittest.TestCase):
    def test_01_route_defaults(self) -> None:
        """Inputs: route defaults. Outputs: assertions. Errors: AssertionError on mismatch."""
        print("Canary check: BRIDGE = ROUTE -> status")
        row = api.route_record("Claude", "demo-1/a.b_c", "2024-02-29")
        self.assertEqual(row["terms_status"], "NOT CHECKED")
        self.assertEqual(row["consumer_limits"], "unknown")
        self.assertEqual(row["runs_tests"], "no")
        self.assertEqual(len(row), 11)

    def test_01_invalid_metadata(self) -> None:
        """Inputs: invalid metadata. Outputs: assertions. Errors: AssertionError on mismatch."""
        for index, error in enumerate(("PROVIDER", "REPO", "DATE")):
            args = ["DeepSeek", "demo/test", "2026-11-28"]
            args[index] = ["other", "a/b/c", "2026-02-29"][index]
            with self.assertRaisesRegex(ValueError, "^BR_BAD_" + error + ":"):
                api.route_record(*args)

    def test_02_mixed_markers(self) -> None:
        """Inputs: mixed markers. Outputs: assertions. Errors: AssertionError on mismatch."""
        text = ("<!-- phone-bridge:8:apk-start:af -->"
                "<!-- deepseek-phone-bridge-result:2:A -->"
                "<!-- deepseek-phone-bridge-code-result:3:0 -->")
        self.assertEqual(api.read_bridge_markers(text), [
            {"issue": 8, "state": "apk-start"}, {"issue": 2, "state": "reply"},
            {"issue": 3, "state": "code-result"}])

    def test_02_invalid_markers(self) -> None:
        """Inputs: invalid markers. Outputs: assertions. Errors: AssertionError on mismatch."""
        self.assertEqual(api.read_bridge_markers(
            "<!-- phone-bridge:1:sent:z --><!-- phone-bridge:2:missing:f -->"), [])
        with self.assertRaisesRegex(ValueError, "^BR_BAD_TEXT:"):
            api.read_bridge_markers(None)

    def test_03_ordered_comments(self) -> None:
        """Inputs: ordered comments. Outputs: assertions. Errors: AssertionError on mismatch."""
        comments = []
        issue = {"open": True, "title": "sent", "comments": comments}
        self.assertEqual(api.job_status(issue)["state"], "queued")
        issue["open"] = False
        self.assertEqual(api.job_status(issue)["state"], "unknown")
        comments.append({"time": "b", "body": "<!-- phone-bridge:2:failed:a -->held"})
        self.assertEqual(api.job_status(issue)["reason"]["kind"], "held for review")
        link = "https://github.com/demo/test/pull/42"
        comments.append({"time": "a", "body": "<!-- phone-bridge:2:sent:a -->"
                         "<!-- deepseek-phone-bridge-code-result:2:f -->" + link + " " + link + "1"})
        comments.append({"time": "c", "body": "done"})
        self.assertEqual(api.job_status(issue), {"state": "pull request created",
                         "time": "a", "pr_link": link, "reason": ""})

    def test_03_invalid_comment(self) -> None:
        """Inputs: invalid comment. Outputs: assertions. Errors: AssertionError on mismatch."""
        with self.assertRaisesRegex(ValueError, "^BR_BAD_EVIDENCE:"):
            api.job_status({"open": True, "title": "job", "comments": [{"body": "missing time"}]})

    def test_04_failure_keywords(self) -> None:
        """Inputs: failure keywords. Outputs: assertions. Errors: AssertionError on mismatch."""
        for line, kind in [("Target checkout has local changes", "dirty checkout"),
                           ("TARGET", "bad target"), ("48,000", "files too large"),
                           ("push", "pull request not created"), ("timeout", "other")]:
            text = "<!-- phone-bridge:2:failed:f -->\n" + line + "\nmore"
            self.assertEqual(api.failure_reason(text), {"detail": line, "kind": kind})

    def test_04_invalid_failure(self) -> None:
        """Inputs: invalid failure. Outputs: assertions. Errors: AssertionError on mismatch."""
        with self.assertRaisesRegex(ValueError, "^BR_BAD_TEXT:"):
            api.failure_reason(1)

    def test_05_issue_previews(self) -> None:
        """Inputs: issue previews. Outputs: assertions. Errors: AssertionError on mismatch."""
        code = api.request_text("code", "Fix", "apccs", ["a", "b"], "Test", True)
        self.assertEqual(code, {"title": "[DeepSeek-Code] Fix", "body":
            "DEEPSEEK-PHONE-BRIDGE/1\nTARGET: someonee12345678-hue/apccs\n"
            "FILES: a, b\nREADY: yes\n\nPROMPT:\nTest"})
        self.assertEqual(api.request_text("text", "Ask", "apccs", [], "Test", False),
                         {"title": "[DeepSeek] Ask", "body": "DEEPSEEK-PHONE-BRIDGE/1\n\nPROMPT:\nTest"})

    def test_05_unsafe_requests(self) -> None:
        """Inputs: unsafe requests. Outputs: assertions. Errors: AssertionError on mismatch."""
        for paths in [["a", "a"], ["../a"], ["/a"], [".git/config"], list(map(str, range(33)))]:
            with self.assertRaisesRegex(ValueError, "^BR_BAD_FILES:"):
                api.request_text("code", "Fix", "apccs", paths, "Test", False)
        for index, value, error in [(0, "apk", "BAD_KIND"), (1, "sk-", "SECRET"),
                                    (2, "demo", "BAD_TARGET"), (4, " ", "EMPTY_PROMPT"),
                                    (4, "-----BEGIN", "SECRET")]:
            args = ["code", "Fix", "apccs", [], "Test", False]
            args[index] = value
            with self.assertRaisesRegex(ValueError, "^BR_" + error + ":"):
                api.request_text(*args)


if __name__ == "__main__":
    unittest.main()
