"""Inputs: fake GitHub records. Outputs: meter checks. Errors: assertion failures."""
from collections.abc import Iterable
from datetime import datetime
import unittest
from datetime import timedelta

import apccs2_usage_view as view

NOW = view.instant("2026-12-16T02:00:00Z")
LINE = ("Factory usage\nCodex: 11 jobs, now 5-hour 53.0% used (resets Dec 16 03:07 UTC), "
        "week 72.0% used (resets Dec 20 15:00 UTC)")


def comment(body: str, user: str="github-actions[bot]", time: datetime=NOW) -> dict:
    """Inputs: body, author and time. Outputs: fake issue comment. Errors: invalid clock."""
    return dict(body=body, user=dict(login=user), created_at=time.isoformat())


class Fake:
    def __init__(self) -> None:
        """Inputs: no arguments. Outputs: fresh meter fixtures. Errors: fixture setup failure."""
        self.report = LINE
        self.items = []
        self.alerts = []
        self.comments = []
        self.posts = []

    def pages(self, path: str, field: str | None=None, **kwargs: object) -> Iterable[dict]:
        """Inputs: fake endpoint and options. Outputs: fixture data or recorded write. Errors: simulated access failure."""
        if "/102/comments" in path:
            if not self.report:
                raise PermissionError("denied")
            return [comment(self.report)]
        if path.endswith("/issues/comments"):
            return self.alerts
        if path.endswith("/comments"):
            return self.comments
        if path.endswith("/issues"):
            return self.items
        if path == "/user/repos":
            return [dict(full_name=view.OWNER + "/demo", owner=dict(login=view.OWNER))]
        return [{"id": 1}, {"id": 2}]

    def request(self, path: str, method: str="GET", data: dict | None=None, **kwargs: object) -> dict | list | None:
        """Inputs: fake endpoint and options. Outputs: fixture data or recorded write. Errors: simulated access failure."""
        if method == "GET":
            return {"billable": {"UBUNTU": {"total_ms": 60000}}}
        if method == "PATCH":
            self.items[0].update(data)
        elif path.endswith("/comments"):
            self.posts.append(data["body"])
        else:
            self.items.append(dict(data, number=7))
            return self.items[0]


class Usage(unittest.TestCase):

    def test_1_windows(self) -> None:
        """Inputs: fake client. Outputs: test 1 windows check. Errors: assertion failure."""
        self.client = Fake()
        row = view.read_all(self.client, NOW)["codex"]
        self.assertEqual(row["used"], {"5-hour": 53, "week": 72})
        self.assertEqual(row["resets"], {"5-hour": "2026-12-16T03:07:00+00:00",
                                         "week": "2026-12-20T15:00:00+00:00"})

    def test_2_expiry(self) -> None:
        """Inputs: fake client. Outputs: test 2 expiry check. Errors: assertion failure."""
        self.client = Fake()
        reset = "2026-12-16T21:18:58+00:00"
        self.client.alerts = [comment("USAGE: Codex OUT · resets " + reset)]
        self.assertEqual(view.usage_out(view.read_all(self.client, NOW)), {"codex": reset})
        self.assertFalse(view.usage_out(view.read_all(self.client, view.instant(reset))))

    def test_3_unreadable(self) -> None:
        """Inputs: fake client. Outputs: test 3 unreadable check. Errors: assertion failure."""
        self.client = Fake()
        self.client.report = None
        rows = view.read_all(self.client, NOW)
        self.assertEqual(rows["codex"]["state"], "unknown")
        self.assertIn("denied", rows["codex"]["reason"])
        self.assertEqual(rows["github_actions"]["used"], "2.00 min")
        self.assertEqual(len(rows), 6)

    def test_4_notice(self) -> None:
        """Inputs: fake client. Outputs: test 4 notice check. Errors: assertion failure."""
        self.client = Fake()
        self.client.report = LINE.replace("72.0", "85")
        self.assertEqual(view.refresh(self.client, NOW)["codex"]["state"], "low")
        view.refresh(self.client, NOW + timedelta(minutes=30))
        self.assertEqual(len(self.client.items), 1)
        self.assertEqual(len(self.client.posts), 1)
        self.assertIn("week low · resets " + view.instant("2026-12-20T15:00:00Z").astimezone(view.LOCAL).strftime("%b %d %H:%M"), self.client.posts[0])
        self.assertIn("<!-- notified: week/", self.client.items[0]["body"])

    def test_5_owner(self) -> None:
        """Inputs: fake client. Outputs: test 5 owner check. Errors: assertion failure."""
        self.client = Fake()
        view.refresh(self.client, NOW)
        self.client.comments = [comment("chatgpt 40%", view.OWNER),
                                comment("chatgpt 99%", "other", NOW + timedelta(minutes=1))]
        row = view.read_all(self.client, NOW + timedelta(minutes=2))["chatgpt"]
        self.assertEqual((row["used"], row["read_at"]), (40, NOW.isoformat()))


if __name__ == "__main__":
    unittest.main()
