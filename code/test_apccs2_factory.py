"""Tests for the software factory (apccs2_factory).

Inputs: temporary repositories with factory.json specs and a fake process runner;
    a real Docker run when a Docker engine is reachable.
Outputs: unittest results for spec checks, failure sorting, digests, signatures,
    registry retries, flaky reruns and the repair loop.
Errors: any failed assertion fails the file (exit code 1).
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import apccs2_factory as factory

_PINNED = "python@sha256:" + "a" * 64
_SPEC = {
    "image": {"dockerfile": "factory/Dockerfile.txt", "context": "factory"},
    "steps": [{"name": "unit tests", "run": ["python3", "-m", "unittest"]},
              {"name": "build", "run": ["bash", "build.sh"], "network": True}],
}


def _repo(root: Path, spec: dict | None = None) -> Path:
    """Inputs: temp root and spec. Outputs: repository folder. Errors: OSError."""
    repo = root / "demo-repo"
    (repo / "factory").mkdir(parents=True)
    with contextlib.chdir(repo):
        Path("factory/Dockerfile.txt").write_text(f"FROM {_PINNED}\nRUN true\n", encoding="utf-8")
    _save_spec(repo, spec or _SPEC)
    return repo


def _save_spec(repo: Path, spec: dict) -> None:
    """Inputs: repository and spec. Outputs: factory.json written. Errors: OSError."""
    with contextlib.chdir(repo):
        Path("factory.json").write_text(json.dumps(spec), encoding="utf-8")


class FakeRunner:
    """Inputs: scripted answers by command prefix. Outputs: StepResults. Errors: none."""

    def __init__(self, answers: dict[str, list[tuple[int, str]]]) -> None:
        """Inputs: prefix -> list of (exit code, output). Outputs: none. Errors: none."""
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], cwd: Path, timeout: int) -> factory.StepResult:
        """Inputs: command, folder, timeout. Outputs: next scripted result. Errors: none."""
        self.calls.append(command)
        text = " ".join(command)
        for prefix, queue in self.answers.items():
            if prefix in text:
                code, output = queue.pop(0) if len(queue) > 1 else queue[0]
                return factory.StepResult(command[0], code, output)
        return factory.StepResult(command[0], 0, "")


class FactoryBatchFac1Tests(unittest.TestCase):
    """Inputs: synthetic repos. Outputs: FAC1 behaviour checks. Errors: assertions."""

    print("Canary check: FACTORY = PINNED -> repaired", flush=True)

    @property
    def root(self) -> Path:
        """Inputs: none. Outputs: this test's temporary folder (removed afterwards). Errors: OSError."""
        if not hasattr(self, "_temp_root"):
            self._temp_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return self._temp_root

    def _factory(self, runner: FakeRunner, spec: dict | None = None, environ: dict | None = None) -> factory.Factory:
        """Inputs: runner, spec, environment. Outputs: Factory. Errors: ValueError."""
        repo = _repo(self.root, spec)
        return factory.Factory(repo, factory.load_spec(repo), self.root / "cache", runner,
                               sleeper=lambda seconds: None, environ=environ or {})

    def test_fac1_01_spec_loads_and_rejects_bad_specs(self) -> None:
        """Inputs: good and broken specs. Outputs: spec or ValueError. Errors: assertions."""
        repo = _repo(self.root)
        self.assertEqual(factory.load_spec(repo)["steps"][0]["name"], "unit tests")
        bad_specs = [{"steps": _SPEC["steps"]},
                     {"image": _SPEC["image"], "steps": []},
                     {"image": _SPEC["image"], "steps": [{"name": "x", "run": "make"}]},
                     {"image": {"dockerfile": "../outside"}, "steps": _SPEC["steps"]},
                     {**_SPEC, "mounts": [{"env": "ANDROID_HOME", "target": "relative"}]},
                     [], None]
        for spec in bad_specs:
            _save_spec(repo, spec)
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                factory.load_spec(repo)
        (repo / "factory.json").unlink()
        with self.assertRaises(ValueError):
            factory.load_spec(repo)

    def test_fac1_02_image_tag_follows_content_only(self) -> None:
        """Inputs: same and changed Dockerfile. Outputs: stable then new tag. Errors: assertions."""
        repo = _repo(self.root)
        spec = factory.load_spec(repo)
        first = factory.image_tag(repo, spec)
        self.assertRegex(first, r"^factory-demo-repo:[0-9a-f]{12}$")
        self.assertEqual(first, factory.image_tag(repo, spec))
        with contextlib.chdir(repo):
            Path("factory/Dockerfile.txt").write_text(f"FROM {_PINNED}\nRUN echo changed\n", encoding="utf-8")
        self.assertNotEqual(first, factory.image_tag(repo, spec))

    def test_fac1_03_classify_sorts_failures_without_a_model(self) -> None:
        """Inputs: typical outputs. Outputs: kinds. Errors: assertions."""
        cases = [(0, "OK", "pass"), (124, "slow", "timeout"),
                 (1, "error: toomanyrequests: You have reached your pull rate limit", "infra"),
                 (1, "Could not GET 'https://dl.google.com/x.pom'. Received status code 502", "infra"),
                 (127, "bash: gradle: command not found", "environment"),
                 (1, "SDK location not found. Define ANDROID_HOME", "environment"),
                 (1, "FAILED (failures=1)\nAssertionError: 2 != 3", "code")]
        for code, output, kind in cases:
            with self.subTest(output=output):
                self.assertEqual(factory.classify(factory.StepResult("s", code, output)), kind)
        self.assertEqual(factory.classify(factory.StepResult("s", 0, "BLOCKED"), "SAFE TO MERGE"), "code")

    def test_fac1_04_digest_is_short_and_redacted(self) -> None:
        """Inputs: long log with a token. Outputs: small digest. Errors: assertions."""
        noise = [f"step {number} fine" for number in range(5000)]
        log = "\n".join(noise[:2500] + ["Traceback (most recent call last):",
                                         "AssertionError: wanted 3 got 2",
                                         "token=ghp_" + "x" * 30] + noise[2500:])
        digest = factory.digest_output(log)
        self.assertLessEqual(len(digest.splitlines()), factory.DIGEST_LINES + 1)
        self.assertLessEqual(len(digest), factory.DIGEST_CHARS)
        self.assertIn("AssertionError: wanted 3 got 2", digest)
        self.assertNotIn("ghp_", digest)
        self.assertEqual(factory.digest_output(""), "")

    def test_fac1_05_signature_ignores_times_and_paths(self) -> None:
        """Inputs: same error at two times. Outputs: equal signatures. Errors: assertions."""
        one = "2026-12-11T10:00:00Z ERROR in /tmp/abc123/x.py line 40: boom"
        two = "2026-12-12T11:30:05Z ERROR in /tmp/zzz999/x.py line 41: boom"
        self.assertEqual(factory.failure_signature("code", "s", one), factory.failure_signature("code", "s", two))
        self.assertNotEqual(factory.failure_signature("code", "s", one),
                            factory.failure_signature("code", "s", "ERROR: other"))

    def test_fac1_06_pinned_bases_and_mirror(self) -> None:
        """Inputs: Dockerfile text and references. Outputs: pins and mirror names. Errors: assertions."""
        text = f"FROM {_PINNED} AS one\nFROM ubuntu:24.04\nFROM --platform=linux/amd64 {_PINNED}\n"
        self.assertEqual(factory.base_images(text), [_PINNED])
        self.assertEqual(factory.mirror_reference(_PINNED), "mirror.gcr.io/library/python@sha256:" + "a" * 64)
        self.assertEqual(factory.mirror_reference("ghcr.io/x/y@sha256:" + "b" * 64), "")

    def test_fac1_07_registry_limit_falls_back_to_mirror(self) -> None:
        """Inputs: Docker Hub 429 on every try. Outputs: mirror pull and tag. Errors: assertions."""
        runner = FakeRunner({"image inspect": [(1, "No such image")],
                             f"pull -q {_PINNED}": [(1, "429 Too Many Requests")],
                             "pull -q mirror.gcr.io": [(0, "ok")]})
        built = self._factory(runner).build_image()
        self.assertEqual(built.code, 0)
        pulls = [call for call in runner.calls if call[1] == "pull"]
        self.assertEqual(len(pulls), factory.INFRA_RETRIES + 2)
        self.assertIn(["docker", "tag", factory.mirror_reference(_PINNED), _PINNED], runner.calls)

    def test_fac1_08_check_green_reuses_image_and_isolates_network(self) -> None:
        """Inputs: passing steps. Outputs: green verdict. Errors: assertions."""
        runner = FakeRunner({})
        verdict = self._factory(runner).check()
        self.assertEqual(verdict.result, "green")
        runs = [call for call in runner.calls if call[1] == "run"]
        self.assertEqual(runs[0][runs[0].index("--network") + 1], "none")
        self.assertEqual(runs[1][runs[1].index("--network") + 1], "bridge")
        self.assertFalse(any(call[1] == "build" for call in runner.calls))

    def test_fac1_09_flaky_step_is_rerun_once_and_reported(self) -> None:
        """Inputs: test fails then passes. Outputs: green with flaky list. Errors: assertions."""
        runner = FakeRunner({"unittest": [(1, "FAILED (failures=1)"), (0, "OK")]})
        verdict = self._factory(runner).check()
        self.assertEqual((verdict.result, verdict.flaky), ("green", ["unit tests"]))

    def test_fac1_18_rerun_keeps_its_own_failure_kind(self) -> None:
        """Inputs: test fails, then the rerun cannot start. Outputs: environment verdict. Errors: assertions."""
        runner = FakeRunner({"unittest": [(1, "FAILED (failures=1)"), (127, "bash: python3: command not found")]})
        verdict = self._factory(runner).check()
        self.assertEqual((verdict.result, verdict.kind), ("red", "environment"))

    def test_fac1_19_root_context_hashes_copied_files(self) -> None:
        """Inputs: Dockerfile at the repo root copying app.txt. Outputs: tag follows app.txt only. Errors: assertions."""
        repo = _repo(self.root, {**_SPEC, "image": {"dockerfile": "factory/Dockerfile.txt", "context": "."}})
        with contextlib.chdir(repo):
            Path("factory/Dockerfile.txt").write_text(f"FROM {_PINNED}\nCOPY app.txt /app.txt\n"
                                                      f"COPY --from={_PINNED} /x /x\n", encoding="utf-8")
            Path("app.txt").write_text("one", encoding="utf-8")
            Path("other.py").write_text("print(1)", encoding="utf-8")
        spec = factory.load_spec(repo)
        first = factory.image_tag(repo, spec)
        with contextlib.chdir(repo):
            Path("other.py").write_text("print(2)", encoding="utf-8")
        self.assertEqual(first, factory.image_tag(repo, spec))
        with contextlib.chdir(repo):
            Path("app.txt").write_text("two", encoding="utf-8")
        self.assertNotEqual(first, factory.image_tag(repo, spec))

    def test_fac1_10_missing_host_folder_is_environment_not_code(self) -> None:
        """Inputs: spec needing ANDROID_HOME that is unset. Outputs: environment. Errors: assertions."""
        spec = {**_SPEC, "mounts": [{"env": "ANDROID_HOME", "target": "/opt/sdk", "steps": ["build"]}]}
        verdict = self._factory(FakeRunner({}), spec).check()
        self.assertEqual((verdict.result, verdict.kind, verdict.step), ("red", "environment", "build"))
        sdk = self.root / "sdk"
        sdk.mkdir()
        shutil.rmtree(self.root / "demo-repo")
        runner = FakeRunner({})
        self.assertEqual(self._factory(runner, spec, {"ANDROID_HOME": str(sdk)}).check().result, "green")
        build = [call for call in runner.calls if call[1] == "run"][1]
        self.assertIn(f"{sdk}:/opt/sdk:ro", build)

    def test_fac1_11_repair_loop_fixes_code_with_short_resumed_prompt(self) -> None:
        """Inputs: one code failure then green. Outputs: green after 1 round. Errors: assertions."""
        runner = FakeRunner({"exec --help": [(0, "Commands:\n  resume  Resume a session")],
                             "unittest": [(1, "FAILED\nAssertionError: 1 != 2"), (1, "FAILED\nAssertionError: 1 != 2"),
                                          (0, "OK")]})
        built = self._factory(runner)
        outcome = factory.repair_loop(built, ["codex", "exec", "--json"], "Build the widget.")
        self.assertEqual((outcome["result"], outcome["rounds"]), ("green", 1))
        repair = next(call for call in runner.calls if "resume" in call and "--help" not in call)
        self.assertEqual(repair[:5], ["codex", "exec", "--json", "resume", "--last"])
        self.assertNotIn("Build the widget.", repair[-1])
        self.assertIn("AssertionError: 1 != 2", repair[-1])

    def test_fac1_12_repair_loop_stops_on_repeat_and_skips_non_code(self) -> None:
        """Inputs: unchanged failure; infra failure. Outputs: red without waste. Errors: assertions."""
        runner = FakeRunner({"unittest": [(1, "FAILED\nAssertionError: same")]})
        outcome = factory.repair_loop(self._factory(runner), ["codex", "exec"], "task", max_rounds=5)
        self.assertEqual((outcome["result"], outcome["rounds"]), ("red", 1))
        shutil.rmtree(self.root / "demo-repo")
        runner = FakeRunner({"unittest": [(1, "Could not resolve host: pypi.org")]})
        outcome = factory.repair_loop(self._factory(runner), ["codex", "exec"], "task")
        self.assertEqual((outcome["result"], outcome["rounds"], outcome["verdict"]["kind"]), ("red", 0, "infra"))
        self.assertFalse(any(call[0] == "codex" and "--help" not in call for call in runner.calls))

    def test_fac1_13_repeated_failure_escalates_and_blocked_stops(self) -> None:
        """Inputs: history with 2 earlier hits; BLOCKED.md. Outputs: escalate, blocked. Errors: assertions."""
        runner = FakeRunner({"unittest": [(1, "FAILED\nAssertionError: same")]})
        built = self._factory(runner)
        signature = built.check().signature
        outcome = factory.repair_loop(built, ["codex", "exec"], "task", seen={signature: 2})
        self.assertEqual(outcome["result"], "escalate")
        with contextlib.chdir(built.repo_dir):
            Path("BLOCKED.md").write_text("# Blocked\nerror: needs the Owner's key\n", encoding="utf-8")
        self.assertEqual(factory.repair_loop(built, ["codex", "exec"], "task")["result"], "blocked")

    def test_fac1_16_down_lane_hands_over_to_the_backup(self) -> None:
        """Inputs: Codex out of usage, OpenCode lane fixes it. Outputs: green by backup. Errors: assertions."""
        runner = FakeRunner({"exec --help": [(0, "Commands:\n  resume  Resume a session")],
                             "codex exec": [(1, "error: usage_limit reached, resets Dec 17")],
                             "unittest": [(1, "FAILED\nAssertionError: 1 != 2")] * 4 + [(0, "OK")]})
        built = self._factory(runner)
        lanes = [["codex", "exec", "--json"], ["opencode", "run", "-m", "nvidia/model"]]
        outcome = factory.repair_loop(built, lanes, "Build the widget.")
        self.assertEqual((outcome["result"], outcome["lane"], outcome["rounds"]), ("green", "opencode", 1))
        self.assertEqual(outcome["lanes_down"], ["codex exec --json"])
        backup = next(call for call in runner.calls if call[0] == "opencode")
        self.assertIn("Build the widget.", backup[-1])
        self.assertTrue(factory.lane_down(factory.StepResult("x", 127, "")))
        self.assertTrue(factory.lane_down(factory.StepResult("x", 1, "HTTP 429 Too Many Requests")))
        self.assertFalse(factory.lane_down(factory.StepResult("x", 1, "SyntaxError in widget.py")))
        self.assertFalse(factory.lane_down(factory.StepResult("x", 0, "quota notes")))

    def test_fac1_17_stuck_lane_hands_over_and_all_lanes_down_stays_red(self) -> None:
        """Inputs: a lane that changes nothing; every lane down. Outputs: next lane; red. Errors: assertions."""
        runner = FakeRunner({"unittest": [(1, "FAILED\nAssertionError: same")]})
        lanes = [["codex", "exec"], ["opencode", "run", "-m", "groq/model"]]
        outcome = factory.repair_loop(self._factory(runner), lanes, "task", max_rounds=5)
        self.assertEqual(outcome["result"], "red")
        self.assertEqual(outcome["lanes_tried"], ["codex exec", "opencode run -m groq/model"])
        self.assertEqual(sum(1 for call in runner.calls if call[0] in ("codex", "opencode") and "--help" not in call), 2)
        shutil.rmtree(self.root / "demo-repo")
        runner = FakeRunner({"unittest": [(1, "FAILED\nAssertionError: same")],
                             "codex": [(1, "401 Unauthorized")], "opencode": [(127, "")]})
        outcome = factory.repair_loop(self._factory(runner), lanes, "task")
        self.assertEqual((outcome["result"], outcome["rounds"]), ("red", 0))
        self.assertEqual(outcome["lanes_down"], ["codex exec", "opencode run -m groq/model"])

    def test_fac1_14_history_counts_and_cli_reports_setup(self) -> None:
        """Inputs: history lines and a repo without a spec. Outputs: counts and JSON. Errors: assertions."""
        history = self.root / "history.jsonl"
        with contextlib.chdir(self.root):
            Path("history.jsonl").write_text('{"signature": "abc"}\nnot json\n{"signature": "abc"}\n{}\n'
                                             '{"result": "red", "verdict": {"signature": "abc"}}\n',
                                             encoding="utf-8")
        self.assertEqual(factory.read_history(history), {"abc": 3})
        self.assertEqual(factory.read_history(self.root / "missing.jsonl"), {})
        empty = self.root / "empty"
        empty.mkdir()
        proc = subprocess.run(["python3", "-I", factory.__file__, "check", "--repo-dir", str(empty)],
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["kind"], "setup")


@unittest.skipUnless(shutil.which("docker") and subprocess.run(["docker", "version"], capture_output=True,
                                                               check=False).returncode == 0,
                     "no Docker engine here; GitHub runners run this part")
class FactoryBatchFac1DockerTests(unittest.TestCase):
    """Inputs: a real Docker engine. Outputs: an end-to-end check. Errors: assertions."""

    def test_fac1_15_real_container_check(self) -> None:
        """Inputs: tiny repo on a pinned image. Outputs: green then code red. Errors: assertions."""
        probe = subprocess.run(["docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", "busybox"],
                               capture_output=True, text=True, check=False)
        if probe.returncode != 0 or "@sha256:" not in probe.stdout:
            self.skipTest("busybox image not present locally; skipping the network pull")
        reference = probe.stdout.strip()
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "live"
            (repo / "factory").mkdir(parents=True)
            with contextlib.chdir(repo):
                Path("factory/Dockerfile.txt").write_text(f"FROM {reference}\n", encoding="utf-8")
            spec = {"image": {"dockerfile": "factory/Dockerfile.txt", "context": "factory"},
                    "steps": [{"name": "hello", "run": ["sh", "-c", "test -f /work/factory.json && echo OK"]}]}
            _save_spec(repo, spec)
            live = factory.Factory(repo, factory.load_spec(repo), Path(temp) / "cache")
            self.assertEqual(live.check().result, "green")
            spec["steps"][0]["run"] = ["sh", "-c", "echo 'AssertionError: broken' && exit 1"]
            _save_spec(repo, spec)
            broken = factory.Factory(repo, factory.load_spec(repo), Path(temp) / "cache").check()
            self.assertEqual((broken.result, broken.kind), ("red", "code"))


if __name__ == "__main__":
    unittest.main()
