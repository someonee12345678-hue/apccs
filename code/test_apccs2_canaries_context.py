"""Inputs: Seeded fixtures and an in-memory ledger. Outputs: Canary and context assertions. Errors: Assertions fail the suite."""

from apccs2_canary import Probe
import random
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from apccs2_canary import CanaryMonitor, Reply, make_probe, schedule_day
from apccs2_conductor import MonitoredConductor
from apccs2_context import ContextLedger, Dispatch, Handoff, NeedsSplit, Split, Work, prepare
from apccs2_drift import BernoulliCusum, DriftMonitor


NOW = datetime(2026, 12, 11, 23, 59, 59, tzinfo=timezone.utc)


class CanaryContextTests(unittest.TestCase):
    def test_1_recall(self) -> None:
        """Inputs: Local fixtures. Outputs: Exact planted-fact matching and coverage of all three positions.
        Errors: Assertion failures.
        """
        positions = set()
        for seed in range(20):
            probe = make_probe("recall", NOW.date(), seed)
            self.assertTrue(probe.check(probe.answer))
            self.assertFalse(probe.check(probe.answer + "\n"))
            positions.add(round(probe.prompt.index("The depot") / len(probe.prompt), 1))
        self.assertEqual(positions, {0.0, 0.5, 1.0})

    def test_1_format(self) -> None:
        """Inputs: Local fixtures. Outputs: JSON types, field order and invalid payloads.
        Errors: Assertion failures.
        """
        probe = make_probe("format", NOW.date(), 1)
        self.assertTrue(probe.check('{"count":2,"ready":true}'))
        for bad in ('{"ready":1,"count":2}', '{"ready":true,"count":2.0}', '[]',
                    '{"ready":true,"count":2,"count":2}', '{"ready":true,"count":2,"other":0}'):
            self.assertFalse(probe.check(bad))

    def test_1_code(self) -> None:
        """Inputs: Local fixtures. Outputs: Safe comparisons and invalid or incorrect answers.
        Errors: Assertion failures.
        """
        probe = make_probe("code", NOW.date(), 1)
        for answer in ("n >= 18", "n > 17"):
            self.assertTrue(probe.check(answer))
        for answer in ("n > 18", "n >= 17", "call()", "n >= 18\npass"):
            self.assertFalse(probe.check(answer))

    def test_1_retention(self) -> None:
        """Inputs: Local fixtures. Outputs: Exact final marker matching.
        Errors: Assertion failures.
        """
        probe = make_probe("retention", NOW.date(), 1)
        self.assertIn("KESTREL-20261211", probe.system)
        self.assertTrue(probe.check("Hello KESTREL-20261211\n"))
        self.assertFalse(probe.check("Hello NOT-KESTREL-20261211"))
        self.assertFalse(probe.check("KESTREL-20261211 hello"))

    def test_1_schedule_and_cap(self) -> None:
        """Inputs: Local fixtures. Outputs: Seeded jitter, Codex frequency and daily token budget.
        Errors: Assertion failures.
        """
        a = schedule_day("opencode/model", NOW, random.Random(11))
        b = schedule_day("opencode/model", NOW, random.Random(12))
        self.assertNotEqual(a, b)
        self.assertTrue(1 <= len(a) <= 3)
        self.assertTrue(all(due.date() == NOW.date() for due, _, _ in a))
        self.assertEqual(len(schedule_day("codex", NOW, random.Random(11))), 1)
        with sqlite3.connect(":memory:") as db:
            monitor = CanaryMonitor(db, daily_cap=15000)
            called = []

            def run(lane: str, probe: Probe, maximum: int) -> Reply:
                """Inputs: Fixture lane, probe and reply bound. Outputs: Scripted model response.
                Errors: None.
                """
                called.append(lane)
                return Reply("", probe.token_limit)

            lanes = ["codex"] + [f"route/{i}" for i in range(60)]
            monitor.tick(lanes, NOW, run, random.Random(1))
            self.assertGreater(monitor.tokens(NOW), 0)
            self.assertLessEqual(monitor.tokens(NOW), 15000)
            self.assertLess(len(called), len(lanes))
            self.assertLessEqual(called.count("codex"), 1)
        with self.assertRaises(ValueError):
            schedule_day("codex", NOW.replace(tzinfo=None), random.Random(1))

    def test_2_alarm_cooldown_and_recovery(self) -> None:
        """Inputs: Local fixtures. Outputs: Watch, alarm, cooldown and recertification transitions.
        Errors: Assertion failures.
        """
        with sqlite3.connect(":memory:") as db:
            monitor = CanaryMonitor(db, cooldown=timedelta(days=2))
            pass_answer = {
                "format": '{"ready":true,"count":2}', "code": "n >= 18",
            }

            def run(lane: str, probe: Probe, maximum: int) -> Reply:
                """Inputs: Fixture lane, probe and reply bound. Outputs: Scripted model response.
                Errors: None.
                """
                return Reply(pass_answer.get(probe.kind, probe.answer) if good else "", 50)

            good = False
            states = []
            for day in range(5):
                now = NOW + timedelta(days=day)
                states.append(monitor.tick(["codex"], now, run, random.Random(day))["codex"]["state"])
            self.assertEqual(states, ["ok", "ok", "watch", "watch", "alarm"])
            self.assertIn("5 of the last 5", monitor.cards()[0]["message"])
            good = True
            state = monitor.tick(["codex"], NOW + timedelta(days=5), run)["codex"]
            self.assertEqual(state["answers"], 5)
            for day, expected in [(6, "alarm"), (7, "alarm"), (8, "ok")]:
                state = monitor.tick(["codex"], NOW + timedelta(days=day), run)["codex"]
                self.assertEqual(state["state"], expected)
            self.assertEqual(len(monitor.cards()), 1)

    def test_2_vendor_latch_and_hard_failures(self) -> None:
        """Inputs: Local fixtures. Outputs: Vendor alarm latch and separate transport failure accounting.
        Errors: Assertion failures.
        """
        detector = BernoulliCusum()
        for _ in range(5):
            detector.update(True)
        for _ in range(30):
            self.assertEqual(detector.update(False), "alarm")
        self.assertFalse(DriftMonitor().day_backstop(0, 2))
        with self.assertRaises(ValueError):
            BernoulliCusum(p0=0.9)
        with sqlite3.connect(":memory:") as db:
            monitor = CanaryMonitor(db)
            for day, reason in enumerate(("timeout", "401", "quota") * 3):
                state = monitor.tick(["codex"], NOW + timedelta(days=day),
                                     lambda lane, probe, maximum: Reply("", 99, reason))["codex"]
            self.assertEqual(state["answers"], 0)
            self.assertEqual(state["score"], 0)
            self.assertEqual(state["last_failure"]["result"], "quota")

    def test_3_missing_canary_and_4_handoff(self) -> None:
        """Inputs: Local fixtures. Outputs: Degraded output, durable handoff and fresh follow-up session.
        Errors: Assertion failures.
        """
        with tempfile.TemporaryDirectory() as folder, sqlite3.connect(":memory:") as db:
            work = (Work("Fix the display", ("Tests pass",), ("view",)),)
            ledger = ContextLedger(db)
            first = prepare(work, {"view": "code/view.py"}, "Project rules", None, 4000)
            self.assertFalse(first.auto_compact)
            self.assertIn(first.canary, first.card.rules)
            generated = first.create_agents(folder)
            self.assertIn(first.canary, generated.read_text(encoding="utf-8"))
            with self.assertRaises(FileExistsError):
                first.create_agents(folder)
            note = Handoff("One file changed", "Keep the display", "Verify the layout")
            self.assertEqual(ledger.finish("1", "codex", first, ["Missing marker"], 600, 1000, note, folder),
                             "context degraded")
            self.assertEqual(ledger.profile("codex"), 1)
            self.assertEqual(ledger.snapshot()["tasks"][0]["savings_percent"], 40.0)
            second = prepare(work, {"view": "code/view.py"}, "Project rules", Handoff.read(folder), 4000)
            self.assertNotEqual(second.session, first.session)
            self.assertEqual(second.card.handoff, note)
            self.assertEqual(ledger.finish("2", "codex", second, ["Body " + second.canary],
                                           600, 1000, note, folder), "complete")

    def test_2_conductor_gate(self) -> None:
        """Inputs: Local fixtures. Outputs: Route eligibility before and after a canary alarm.
        Errors: Assertion failures.
        """
        with sqlite3.connect(":memory:") as db:
            monitor = CanaryMonitor(db)
            conductor = MonitoredConductor.__new__(MonitoredConductor)
            conductor.monitor = monitor
            conductor.build_lanes = {"opencode": "opencode/example"}
            conductor.probe_inventory = lambda observed: ["opencode/example"]
            conductor.run_probe = lambda lane, probe, maximum: Reply("", 50)
            conductor.task_context = lambda worker, issue: {
                "work": (Work("Fix display", ("Display renders",), ("view",)),),
                "file_map": {"view": "code/view.py"}, "rules": "",
                "context_limit": 4000, "handoff": None,
            }
            conductor.refresh_health(NOW, {})
            self.assertIsNone(conductor.preflight("opencode", {"number": 1}))
            self.assertIn("KESTREL-", conductor.prepared[0].card.rules)
            for day in range(1, 7):
                conductor.refresh_health(NOW + timedelta(days=day), {})
            self.assertIn("recertification", conductor.preflight("opencode", {"number": 1}))


    def test_4_split_and_bad_input(self) -> None:
        """Inputs: Local fixtures. Outputs: Oversize splitting, unsafe paths and handoff word limits.
        Errors: Assertion failures.
        """
        first = Work("A" * 100, ("Check A",), ("a",))
        second = Work("B" * 100, ("Check B",), ("b",))
        files = {"a": "a.py", "b": "b.py"}
        result = prepare((first, second), files, "", None, 920)
        self.assertIsInstance(result, Split)
        self.assertEqual(result.parts, ((first,), (second,)))
        for part in result.parts:
            self.assertIsInstance(prepare(part, files, "", None, 920), Dispatch)
        with self.assertRaises(NeedsSplit):
            prepare((first,), files, "", None, 100)
        with self.assertRaises(ValueError):
            prepare((first,), {"a": "../a.py"}, "", None, 920)
        self.assertEqual(len(Handoff("word " * 300, "", "").state.split()), 300)
        with self.assertRaises(ValueError):
            Handoff("word " * 300, "", "extra")


if __name__ == "__main__":
    print("Canary check: KESTREL-20261211")
    unittest.main()
