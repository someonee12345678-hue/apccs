"""Inputs: fake GitHub data and a local git repository. Outputs: checks of the OpenCode intake.
Errors: assertions."""
import os
import subprocess
import tempfile
import unittest

import apccs2_opencode_intake as oi

BODY = ("Repository: someonee12345678-hue/apccs\n\nDo a thing.\n\n"
        "Open a pull request (not a draft) titled \"Do the thing\".\n\n---\nfooter")


def job(n: int, names: list, state: str = "open") -> dict:
    """Inputs: number, labels, state. Outputs: a fake job issue. Errors: none."""
    return {"number": n, "title": f"Job {n}", "body": BODY, "state": state,
            "labels": [{"name": x} for x in names]}


def built(n: int, **extra: object) -> dict:
    """Inputs: number and changed fields. Outputs: a fake built record. Errors: none."""
    return dict({"job": n, "status": "built", "at": 5, "lane": "nvidia", "base": "a" * 40,
                 "files": ["code/x.py"], "workflow_files": False, "run": "https://github.com/o/r/actions/runs/1"}, **extra)


def no_push(*args: object) -> str:
    """Inputs: anything. Outputs: never returns. Errors: raises AssertionError when called."""
    raise AssertionError("must not push")


def git(*args: str, cwd: str | None = None) -> str:
    """Inputs: git arguments and folder. Outputs: its output. Errors: CalledProcessError."""
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class Fake:
    """Inputs: jobs, records, comments, branches. Outputs: what the intake asked for. Errors: none."""

    def __init__(self, issues: list, records: dict, threads: dict | None = None, branches: tuple = ()) -> None:
        """Inputs: fake data. Outputs: an empty log. Errors: none."""
        self.issues, self.records, self.threads = issues, records, threads or {}
        self.branches, self.posted, self.labels, self.calls = set(branches), [], [], []

    def jobs(self) -> list:
        """Inputs: none. Outputs: jobs. Errors: none."""
        return self.issues

    def record(self, n: int) -> dict | None:
        """Inputs: number. Outputs: record. Errors: none."""
        return self.records.get(n)

    def patch(self, n: int) -> bytes:
        """Inputs: number. Outputs: a patch. Errors: none."""
        return b"patch"

    def comments(self, n: int) -> list:
        """Inputs: number. Outputs: comments. Errors: none."""
        return self.threads.get(n, [])

    def branch_exists(self, name: str) -> bool:
        """Inputs: branch. Outputs: whether it exists. Errors: none."""
        return name in self.branches

    def comment(self, n: int, text: str) -> None:
        """Inputs: number, text. Outputs: logged comment. Errors: none."""
        self.posted.append((n, text))

    def label(self, n: int, name: str, on: bool) -> None:
        """Inputs: number, label, add or remove. Outputs: logged change. Errors: none."""
        self.labels.append((n, name, on))

    def call(self, path: str, method: str = "GET", payload: dict | None = None, raw: bool = False) -> dict:
        """Inputs: request. Outputs: a fake pull request. Errors: none."""
        self.calls.append((path, method, payload))
        return {"number": 900}


class Decide(unittest.TestCase):
    """Inputs: records and jobs. Outputs: the chosen action. Errors: assertions."""

    def test_each_record_state(self) -> None:
        """Inputs: one record per state. Outputs: matching actions. Errors: assertion failure."""
        issue = job(7, ["muse-lane"])
        self.assertEqual(oi.decide(built(7), issue, [], False), "open")
        self.assertEqual(oi.decide(built(7), issue, [], True), "skip")
        self.assertEqual(oi.decide(dict(built(7), status="taken"), issue, [], False), "taken")
        self.assertEqual(oi.decide(dict(built(7), status="failed"), issue, [], False), "failed")
        self.assertEqual(oi.decide(built(7, files=[".github/workflows/a.yml"]), issue, [], False), "workflow")

    def test_left_alone(self) -> None:
        """Inputs: no record, wrong job, closed, held, back on Codex. Outputs: skip. Errors: assertion failure."""
        self.assertEqual(oi.decide(None, job(7, ["muse-lane"]), [], False), "skip")
        self.assertEqual(oi.decide(built(8), job(7, ["muse-lane"]), [], False), "skip")
        self.assertEqual(oi.decide(built(7), job(7, ["muse-lane"], "closed"), [], False), "skip")
        self.assertEqual(oi.decide(built(7), job(7, ["muse-lane", "hold"]), [], False), "skip")
        self.assertEqual(oi.decide(built(7), job(7, ["codex-ci"]), [], False), "skip")

    def test_each_record_is_handled_once(self) -> None:
        """Inputs: a record whose marker is already posted, and a newer one. Outputs: skip, then act.
        Errors: assertion failure."""
        record = dict(built(7), status="failed")
        self.assertEqual(oi.decide(record, job(7, ["muse-lane"]), [{"body": "x " + oi.marker(record)}], False), "skip")
        self.assertEqual(oi.decide(dict(record, at=9), job(7, ["muse-lane"]), [{"body": oi.marker(record)}], False),
                         "failed")


class Main(unittest.TestCase):
    """Inputs: fake jobs and records. Outputs: what the intake does. Errors: assertions."""

    def test_built_job_becomes_a_pull_request_and_tests_start(self) -> None:
        """Inputs: one built record. Outputs: push, pull request, test run, label, marker. Errors: assertion failure."""
        gh = Fake([job(7, ["muse-lane"])], {7: built(7)})
        pushed = []

        def pusher(*args: object) -> str:
            """Inputs: push arguments. Outputs: success. Errors: none."""
            pushed.append(args)
            return ""
        self.assertEqual(oi.main({"GH_TOKEN": "t"}, gh, pusher), 0)
        self.assertEqual(pushed[0][1:4], ("a" * 40, "opencode-ci/7", b"patch"))
        pull = [c for c in gh.calls if c[0] == "pulls"][0][2]
        self.assertEqual((pull["title"], pull["head"], pull["draft"]), ("Do the thing", "opencode-ci/7", False))
        self.assertIn(("actions/workflows/apccs-tests.yml/dispatches", "POST", {"ref": "opencode-ci/7"}), gh.calls)
        self.assertIn((7, "oc-taken", True), gh.labels)
        self.assertIn(oi.marker(built(7)), gh.posted[-1][1])

    def test_failed_push_is_reported_as_failed(self) -> None:
        """Inputs: a push that fails. Outputs: oc-failed, the reason, no pull request. Errors: assertion failure."""
        gh = Fake([job(7, ["muse-lane"])], {7: built(7)})

        def pusher(*args: object) -> str:
            """Inputs: push arguments. Outputs: a failure. Errors: none."""
            return "couldn't push: denied"
        oi.main({"GH_TOKEN": "t"}, gh, pusher)
        self.assertIn((7, "oc-failed", True), gh.labels)
        self.assertIn("couldn't push", gh.posted[-1][1])
        self.assertFalse([c for c in gh.calls if c[0] == "pulls"])

    def test_workflow_changes_wait_for_codex(self) -> None:
        """Inputs: a build that changes workflow files. Outputs: reported, never pushed. Errors: assertion failure."""
        gh = Fake([job(7, ["muse-lane"])], {7: built(7, workflow_files=True)})
        oi.main({"GH_TOKEN": "t"}, gh, no_push)
        self.assertIn("workflow files", gh.posted[-1][1])
        self.assertIn((7, "oc-failed", True), gh.labels)

    def test_bad_base_is_never_pushed(self) -> None:
        """Inputs: a record without a commit id. Outputs: reported as failed. Errors: assertion failure."""
        gh = Fake([job(7, ["muse-lane"])], {7: built(7, base="main; rm")})
        oi.main({"GH_TOKEN": "t"}, gh, no_push)
        self.assertIn((7, "oc-failed", True), gh.labels)

    def test_reasons_cannot_notify_anyone(self) -> None:
        """Inputs: a reason with a mention and backticks. Outputs: quoted in a fenced block. Errors: assertion failure."""
        gh = Fake([job(7, ["muse-lane"])], {7: dict(built(7), status="failed", why=["see @someone ```x```"])})
        oi.main({"GH_TOKEN": "t"}, gh)
        self.assertIn("```\nsee @someone '''x'''\n```", gh.posted[-1][1])

    def test_taken_record_labels_the_job(self) -> None:
        """Inputs: a taken record on a job marked failed before. Outputs: label swap. Errors: assertion failure."""
        gh = Fake([job(7, ["muse-lane", "oc-failed"])], {7: dict(built(7), status="taken")})
        oi.main({"GH_TOKEN": "t"}, gh)
        self.assertEqual(gh.labels, [(7, "oc-failed", False), (7, "oc-taken", True)])

    def test_missing_token_ends_green(self) -> None:
        """Inputs: no token. Outputs: exit 0. Errors: assertion failure."""
        self.assertEqual(oi.main({}), 0)


class Push(unittest.TestCase):
    """Inputs: a local bare repository. Outputs: the pushed branch. Errors: assertions."""

    def test_patch_is_applied_on_the_base_and_pushed(self) -> None:
        """Inputs: a base commit and a patch. Outputs: branch with the change; junk patch refused.
        Errors: assertion failure."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        origin, src = os.path.join(tmp.name, "origin.git"), os.path.join(tmp.name, "src")
        git("init", "-q", "--bare", origin)
        git("init", "-q", src)
        git("config", "user.email", "t@t", cwd=src)
        git("config", "user.name", "t", cwd=src)
        for text in ("one\n", "two\n"):
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=src, input=text, check=True,
                                  capture_output=True, text=True).stdout.strip()
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},a.txt", cwd=src)
            if text == "one\n":
                git("commit", "-qm", "base", cwd=src)
                git("push", "-q", origin, "HEAD:refs/heads/main", cwd=src)
                base = git("rev-parse", "HEAD", cwd=src).strip()
        patch = git("diff", "--cached", "--binary", cwd=src).encode()
        self.assertEqual(oi.push_patch("", base, "opencode-ci/7", patch, "Do it (#7)", remote=origin), "")
        self.assertEqual(git("--git-dir", origin, "show", "opencode-ci/7:a.txt"), "two\n")
        self.assertIn("couldn't apply", oi.push_patch("", base, "opencode-ci/8", b"garbage", "x", remote=origin))


if __name__ == "__main__":
    unittest.main()
