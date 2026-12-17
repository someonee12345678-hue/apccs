"""Inputs: Fake GitHub events. Outputs: reconciliation checks. Errors: assertions."""
from collections.abc import Iterable
from datetime import datetime
import unittest
from collections import defaultdict
from copy import deepcopy
from datetime import timedelta
from urllib.parse import unquote

import apccs2_prevention as p

NOW = p.moment("2026-12-16T12:00:00Z")
OLD = "2026-12-16T05:00:00Z"
LATER = "2026-12-16T13:00:00Z"


class Fake:
    repos = (p.HOME, p.BUILD)

    def __init__(self):
        self.items = {}
        self.data = defaultdict(list)
        self.runs = []

    def job(self, title: str, label: str='codex-ci', body: str | None='') -> dict:
        """Inputs: title, label and text. Outputs: in-memory issue. Errors: assertion failure."""
        n = len(self.items) + 1
        item = dict(number=n, title=title, body=body, labels=[dict(name=label)],
                    created_at=OLD, html_url=f"https://example.org/issues/{n}")
        self.items[n] = item
        return item

    def pages(self, repo: str, path: str, field: str | None=None) -> Iterable[dict]:
        """Inputs: repository, endpoint and optional field. Outputs: paginated records. Errors: assertion failure."""
        if path == "issues?state=open" and repo == p.HOME:
            return deepcopy([i for i in self.items.values() if i.get("state") != "closed"])
        if path.startswith("actions/workflows/"):
            path = "checks"
        return deepcopy(self.data[repo, path])

    def request(self, path: str, method: str='POST', **data: object) -> dict | None:
        """Inputs: repository path, method and payload. Outputs: mutation response. Errors: assertion failure."""
        if path == "labels":
            self.data[p.HOME, path].append(data)
        elif path == "issues":
            return self.job(data["title"], data["labels"][0], data["body"])
        elif path.endswith("/comments"):
            self.data[p.HOME, path].append(dict(data, user=dict(login="github-actions[bot]"),
                                                created_at=NOW.isoformat()))
        else:
            item = self.items[int(path.split("/")[1])]
            if method == "DELETE":
                item["labels"].remove(dict(name=unquote(path.split("/")[-1])))
            elif method == "PATCH":
                item.update(data)
            else:
                item["labels"].append(dict(name=data["labels"][0]))

    def list_runs(self, repo: str, since: datetime) -> list[dict]:
        """Inputs: repository and start time. Outputs: workflow runs in scope. Errors: assertion failure."""
        return self.runs if repo == p.HOME else []

    def run_error_lines(self, repo: str, run: dict) -> dict|list:
        """Inputs: repository and failed run. Outputs: failure evidence. Errors: assertion failure."""
        return ["ModuleNotFoundError: No module named 'apccs2_demo'"]


class PreventionTests(unittest.TestCase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.api = Fake()

    def check(self, *pushes: str) -> dict:
        """Inputs: pushed commit ids. Outputs: updated status issue. Errors: assertion failure."""
        p.Prevention(self.api, NOW).check(pushes)
        return next(i for i in self.api.items.values() if i["title"] == p.TITLE)

    def test_sections(self) -> None:
        """Inputs: adjacent headings. Outputs: preserved unowned text. Errors: assertion failure."""
        tail = "## Stalled\nkeep\n## More\nend"
        self.assertEqual(p.section("intro\n## Escalated\nold\n" + tail, "Escalated", ["new"]),
                         "intro\n## Escalated\nnew\n" + tail)
        self.assertEqual(p.section("", "Escalated", []), "## Escalated\n\n")

    def test_repeat_and_recovery(self) -> None:
        """Inputs: failures then success. Outputs: one incident and recovery. Errors: assertion failure."""
        for n in range(5):
            self.api.runs.append(dict(created_at=f"2026-12-16T10:0{n}:00Z", name="Gate",
                                      conclusion="failure" if n < 4 else "success",
                                      html_url=f"https://example.org/run/{n}"))
            status = self.check()
            self.assertEqual("escalate" in p.labels(status), n in (2, 3))
            self.assertEqual("gate-module-not-found" in status["body"], n in (2, 3))
            self.assertEqual(len(self.api.items), 1 if n < 2 else 2)
        self.assertEqual(self.api.items[2]["title"], "Repeat failure: gate-module-not-found")

    def test_stall(self) -> None:
        """Inputs: idle and taken jobs. Outputs: single mention. Errors: assertion failure."""
        self.api.job("Idle")
        self.api.job("Busy")["labels"].append(dict(name="taken"))
        self.check()
        status = self.check()
        self.assertEqual(status["body"].count("Stalled on codex"), 1)
        comments = self.api.data[p.HOME, "issues/3/comments"]
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0]["body"].startswith("@" + p.fm.OWNER))
        self.assertIn("https://example.org/issues/1", comments[0]["body"])

    def test_queue(self) -> None:
        """Inputs: matching paths. Outputs: wait then release. Errors: assertion failure."""
        path = "Edit `code/apccs_mission_server.py`."
        first = self.api.job("First", body=path)
        second = self.api.job("Second", body=path)
        self.check()
        self.assertIn("waits-on-#1", p.labels(second))
        first["state"] = "closed"
        self.check()
        self.assertNotIn("waits-on-#1", p.labels(second))
        self.assertFalse(p.files_overlap(None, [first]))

    def test_merge_time(self) -> None:
        """Inputs: green and red checks. Outputs: one merge incident. Errors: assertion failure."""
        data = self.api.data
        data[p.HOME, "commits/demo/pulls"] = [dict(number=9, base=dict(ref="main"),
            head=dict(sha="head"), merged_at=NOW.isoformat(), html_url="https://example.org/pr/9")]
        data[p.HOME, "checks"] = [dict(id=5, created_at=OLD)]
        job = dict(name=p.CHECK, created_at=OLD, completed_at=OLD, conclusion="success")
        data[p.HOME, "actions/runs/5/jobs?filter=all"] = [job]
        self.assertNotIn("red merge", self.check("demo")["body"])
        job["conclusion"] = "failure"
        self.check("demo")
        job.update(conclusion="success", completed_at=LATER)
        self.assertEqual(self.check("demo")["body"].count("- red merge ["), 1)
        self.assertEqual(len(data[p.HOME, "issues/1/comments"]), 1)
        self.assertEqual(self.api.items[2]["title"], "Red merge: #9")
        self.assertEqual(len(self.api.items), 2)

    def test_reset(self) -> None:
        """Inputs: expired, future and claimed jobs. Outputs: eligible returns only. Errors: assertion failure."""
        for n, raw in enumerate([OLD, LATER, OLD, "unknown", OLD], 1):
            job = self.api.job(f"Job {n}", "muse-lane")
            if n == 5:
                job["labels"].append(dict(name="hold"))
            body = "USAGE: Codex OUT · resets " + raw
            if n == 3:
                body += "\nChatGPT/Codex has this as Opencode- #42"
            self.api.data[p.HOME, f"issues/{n}/comments"].append(
                dict(id=n, created_at=OLD, user=dict(login="github-actions[bot]"), body=body))
        self.api.data[p.BUILD, "issues/42/comments"].append(dict(user=dict(login="worker")))
        self.check()
        self.api.repos = (p.HOME,)
        self.check()
        for n in range(1, 6):
            expected = "codex-ci" if n in (1, 4) else "muse-lane"
            self.assertIn(expected, p.labels(self.api.items[n]))
        self.assertEqual(len(self.api.data[p.HOME, "issues/1/comments"]), 2)


if __name__ == "__main__":
    unittest.main()
