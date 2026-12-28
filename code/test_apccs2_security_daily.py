"""Tests for the security scan that runs without the Conductor. Made-up keys only, put together while the test runs.

Inputs: small made-up repositories. Outputs: test results. Errors: assertion errors propagate.
"""
import unittest

import apccs2_security as security
import apccs2_security_daily as daily

FAKE = "gh" + "p_" + "Zq7Lm2Xc9Vb4Nt6Rk1Wd8Hs3Jf5Gy0PaTeUi"


class FakeInner:
    """A GitHub that only remembers what it was told."""

    def __init__(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.issues, self.edits = [], []

    def alerts(self, _repo: str, _kind: str) -> list:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        return []

    def close_issue(self, _repo: str, _number: int) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        return None

    def open_pr_texts(self, _repo: str) -> list:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        return []

    def pages(self, _path: str) -> list:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        return self.issues

    def api(self, path: str, **options: object) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.edits.append((path, options))

    def create_issue(self, _repo: str, title: str, body: str, labels: list) -> dict:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.issues.append({"number": len(self.issues) + 1, "title": title, "body": body, "labels": labels})
        return self.issues[-1]


def scan(files: dict, client: object = None) -> tuple:
    """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
    client = client or daily.QuietClient(FakeInner())
    return daily.run(client, {daily.HOME: files}, ["me/private"], True, osv=lambda *_: []), client


class Apccs2SecurityDailyTests(unittest.TestCase):
    """Canary: scan without Conductor -> still scans."""

    def test_a_key_in_a_file_is_found_and_never_shown(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        print("Canary check: scan without Conductor -> still scans")
        got, client = scan({"notes.md": f"use {FAKE} here"})
        self.assertEqual([f["provider"] for f in got["findings"]], ["github"])
        self.assertNotIn(FAKE, str(client.inner.issues) + str(client.inner.edits) + got["summary"])

    def test_random_looking_text_does_not_ring(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.assertEqual(scan({"notes.md": "api_key = q8Zt4LmX2vB7nR5kPw9s"})[0]["findings"], [])

    def test_a_file_made_to_break_the_scan_does_not_switch_it_off(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        got, _client = scan({"package.json": "[" * 100_000, "notes.md": f"use {FAKE} here"})
        self.assertIn("package.json breaks the reader", got["summary"])
        self.assertEqual(len(got["findings"]), 1)

    def test_a_real_hole_opens_one_issue_and_starts_no_paid_builder(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        bad = "on: issue_comment\njobs:\n  a:\n    steps:\n      - run: echo ${{ github.event.comment.body }}\n"
        got, client = scan({".github/workflows/x.yml": bad})
        scan({".github/workflows/x.yml": bad}, client)
        self.assertNotIn("**0 real", got["summary"])
        jobs = [i for i in client.inner.issues if i["title"] != security.REPORT_TITLE]
        self.assertEqual([job["labels"] for job in jobs], [["security", "needs-claude"]])

    def test_it_can_not_dismiss_an_alert(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.assertNotIn("dismiss_alert", dir(scan({})[1]))

    def test_it_says_what_it_could_not_read(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.assertIn("NOT CHECKED: me/private", scan({"a.md": "hello"})[0]["summary"])


if __name__ == "__main__":
    unittest.main()
