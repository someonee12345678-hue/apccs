"""Inputs: synthetic fixtures. Outputs: unittest results and canary. Errors: assertion failures."""

import json
import os
import tempfile
import unittest
from pathlib import Path

import apccs2_router_facts as rf


def _payload(price_in=2.0, price_out=8.0, status="active"):
    return {"openai": {"models": {"gpt-x": {
        "id": "gpt-x", "canonical_model_id": "openai/gpt-x",
        "cost": {"input": price_in, "output": price_out},
        "limit": {"context": 128000, "output": 16000},
        "tool_call": True, "reasoning": True, "open_weights": False,
        "status": status}}}}


def _lane(name, company="Acme", cost=3, can=("small repair",), **over):
    lane = {"name": name, "company": company, "can": list(can),
            "allows_private": True, "max_context": 100000,
            "can_edit_workflows": False, "cost": cost,
            "allowance_left": True, "resting": False}
    lane.update(over)
    return lane


def _rows(lane, kind, passed, total):
    return [{"lane": lane, "model": "m", "kind": kind,
             "passed": index < passed, "tries": 1, "minutes": 5,
             "tokens": 100, "date": "2026-12-20",
             "proof": f"proof-{lane}-{kind}-{index}", "note": ""}
            for index in range(total)]


class ApccsRouterFactsTests(unittest.TestCase):
    """Inputs: made-up payloads, rows and lanes. Outputs: #640 results. Errors: assertions."""

    print("Canary check: ROUTER = FACTS + SCORES -> choice", flush=True)

    def test_640_facts_parse_keeps_only_our_models(self) -> None:
        """Inputs: a models.dev-shaped payload. Outputs: kept facts with source and date. Errors: assertions."""
        payload = _payload()
        payload["other"] = {"models": {"zz": {"id": "zz",
                                              "canonical_model_id": "other/zz",
                                              "cost": {"input": 1, "output": 1},
                                              "limit": {"context": 10, "output": 5}}}}
        parsed = rf.parse_models_dev(payload, ("openai/gpt-x",), date="2026-12-28")
        fact = parsed["facts"]["openai/gpt-x"]
        self.assertEqual(fact["price_in"], 2.0)
        self.assertEqual(fact["context"], 128000)
        self.assertEqual(fact["source"], rf.FACTS_SOURCE)
        self.assertNotIn("other/zz", parsed["facts"])
        codex = rf.parse_models_dev(
            {"openai-codex": {"models": {"cx": {"id": "cx",
                                                "canonical_model_id": "openai-codex/cx",
                                                "cost": {"input": 0, "output": 0},
                                                "limit": {"context": 10, "output": 5}}}}},
            ("openai-codex/cx",), date="2026-12-28")
        self.assertTrue(codex["facts"]["openai-codex/cx"]["experimental"])

    def test_640_bad_data_keeps_old_facts(self) -> None:
        """Inputs: missing, cut-off and odd payloads. Outputs: old facts kept, marked OLD. Errors: assertions."""
        old = rf.parse_models_dev(_payload(), ("openai/gpt-x",), date="2026-12-20")["facts"]
        for bad in [None, "site down", {"openai": {"models": "cut off"}},
                    _payload(price_in=None), _payload(price_in=-3),
                    _payload(price_in="free")]:
            kept = rf.refresh_facts(old, bad, ("openai/gpt-x",), date="2026-12-28")
            self.assertEqual(kept["facts"]["openai/gpt-x"]["price_in"], 2.0)
            self.assertTrue(kept["facts"]["openai/gpt-x"]["old"])
            self.assertTrue(kept["stale"])

    def test_640_fact_changes_are_one_line_each(self) -> None:
        """Inputs: deprecated, gone, repriced and no-longer-free facts. Outputs: one line each. Errors: assertions."""
        old = rf.parse_models_dev(_payload(), ("openai/gpt-x",), date="2026-12-20")["facts"]
        gone = rf.refresh_facts(old, {"openai": {"models": {}}},
                                ("openai/gpt-x",), date="2026-12-28")
        self.assertTrue(any("no longer listed" in line for line in gone["lines"]))
        deprecated = rf.refresh_facts(old, _payload(status="deprecated"),
                                      ("openai/gpt-x",), date="2026-12-28")
        self.assertTrue(any("deprecated" in line for line in deprecated["lines"]))
        repriced = rf.refresh_facts(old, _payload(price_in=3.0),
                                    ("openai/gpt-x",), date="2026-12-28")
        self.assertTrue(any("price changed" in line for line in repriced["lines"]))
        free_old = rf.parse_models_dev(_payload(price_in=0, price_out=0),
                                       ("openai/gpt-x",), date="2026-12-20")["facts"]
        no_longer_free = rf.refresh_facts(free_old, _payload(price_in=1.0),
                                          ("openai/gpt-x",), date="2026-12-28")
        self.assertTrue(any("no longer free" in line for line in no_longer_free["lines"]))

    def test_640_seed_rows_too_few_to_judge(self) -> None:
        """Inputs: the two provable exam rows. Outputs: TOO FEW TO JUDGE for both. Errors: assertions."""
        rows = rf.seed_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rf.judge(rows, "chatgpt_chat", "exam")["verdict"],
                         "TOO FEW TO JUDGE")
        self.assertEqual(rf.judge(rows, "claude", "exam")["judged"], 1)
        by_lane = {row["lane"]: row for row in rows}
        self.assertIn("7 of 32", by_lane["chatgpt_chat"]["note"])
        self.assertIn("3 of 32", by_lane["claude"]["note"])

    def test_640_bot_claim_is_not_proof(self) -> None:
        """Inputs: a bot claiming success while its tests failed. Outputs: a failed row. Errors: assertions."""
        row = rf.row_from_result({"lane": "codex", "kind": "small repair",
                                  "date": "2026-12-28", "proof": "run-1",
                                  "bot_claimed": True, "tests_passed": False})
        self.assertFalse(row["passed"])
        with self.assertRaisesRegex(ValueError, "^RF_"):
            rf.row_from_result({"lane": "codex", "kind": "small repair",
                                "date": "2026-12-28", "proof": "run-2",
                                "bot_claimed": True})

    def test_640_store_dedupes_and_loses_no_row(self) -> None:
        """Inputs: the same job twice; two jobs at once. Outputs: one row; both rows. Errors: assertions."""
        with tempfile.TemporaryDirectory() as folder:
            store = rf.ScoreStore(folder)
            row = rf.seed_rows()[0]
            self.assertTrue(store.record(row))
            self.assertFalse(store.record(dict(row)))
            other = rf.ScoreStore(folder)
            second = dict(rf.seed_rows()[1])
            self.assertTrue(store.record(second))
            self.assertTrue(other.record(
                {"lane": "muse", "model": "muse", "kind": "exam",
                 "passed": True, "tries": 1, "minutes": None, "tokens": None,
                 "date": "2026-12-28", "proof": "proof-muse-1", "note": ""}))
            self.assertEqual(len(rf.ScoreStore(folder).rows()), 3)
            self.assertEqual(os.listdir(folder), ["router_scores.json"])

    def test_640_empty_table_uses_todays_order_not_measured(self) -> None:
        """Inputs: no rows at all. Outputs: today's order wins, line says not measured. Errors: assertions."""
        lanes = [_lane("dear", cost=9), _lane("cheap", cost=1)]
        decision = rf.choose({"kind": "small repair"}, lanes, [],
                             ("dear", "cheap"))
        self.assertEqual(decision["lane"], "dear")
        self.assertFalse(decision["measured"])
        self.assertIn("not measured", decision["line"])

    def test_640_cheap_within_five_points_wins(self) -> None:
        """Inputs: rates 0.80 (dear) and 0.77 (cheap). Outputs: the cheap lane wins. Errors: assertions."""
        rows = _rows("dear", "small repair", 80, 100) + _rows("cheap", "small repair", 77, 100)
        lanes = [_lane("dear", cost=9), _lane("cheap", cost=1)]
        decision = rf.choose({"kind": "small repair"}, lanes, rows, ("dear", "cheap"))
        self.assertEqual(decision["lane"], "cheap")
        self.assertTrue(decision["measured"])

    def test_640_cheap_outside_five_points_loses(self) -> None:
        """Inputs: rates 0.80 (dear) and 0.70 (cheap). Outputs: the dear lane wins. Errors: assertions."""
        rows = _rows("dear", "small repair", 80, 100) + _rows("cheap", "small repair", 70, 100)
        lanes = [_lane("dear", cost=9), _lane("cheap", cost=1)]
        decision = rf.choose({"kind": "small repair"}, lanes, rows, ("dear", "cheap"))
        self.assertEqual(decision["lane"], "dear")
        self.assertIn("more than 5 points below", decision["passed_over"]["cheap"])

    def test_640_four_judged_do_not_count_as_five(self) -> None:
        """Inputs: a 4-judged perfect lane and a 5-judged half lane. Outputs: the judged lane wins. Errors: assertions."""
        rows = _rows("few", "small repair", 4, 4) + _rows("many", "small repair", 5, 10)
        lanes = [_lane("few", cost=1), _lane("many", cost=9)]
        decision = rf.choose({"kind": "small repair"}, lanes, rows, ("few", "many"))
        self.assertEqual(decision["lane"], "many")
        self.assertIsNone(decision["rates"]["few"])

    def test_640_private_work_never_to_a_barred_lane(self) -> None:
        """Inputs: a perfect barred lane and a weaker allowed one, private job. Outputs: the allowed lane. Errors: assertions."""
        rows = _rows("barred", "small repair", 10, 10) + _rows("safe", "small repair", 5, 10)
        lanes = [_lane("barred", cost=1, allows_private=False), _lane("safe", cost=9)]
        decision = rf.choose({"kind": "small repair", "private": True},
                             lanes, rows, ("barred", "safe"))
        self.assertEqual(decision["lane"], "safe")
        self.assertIn("not allowed on this lane", decision["passed_over"]["barred"])
        legal = rf.choose({"kind": "small repair", "legal": True},
                          lanes, rows, ("barred", "safe"))
        self.assertEqual(legal["lane"], "safe")

    def test_640_checking_goes_to_another_company(self) -> None:
        """Inputs: a checking job whose best lane is the worker's company. Outputs: another company. Errors: assertions."""
        rows = _rows("same", "checking another bot", 10, 10) \
            + _rows("other", "checking another bot", 5, 10)
        lanes = [_lane("same", company="OpenAI", can=("checking another bot",)),
                 _lane("other", company="Anthropic", can=("checking another bot",))]
        decision = rf.choose({"kind": "checking another bot",
                              "worker_company": "OpenAI"},
                             lanes, rows, ("same", "other"))
        self.assertEqual(decision["lane"], "other")
        self.assertIn("same company", decision["passed_over"]["same"])

    def test_640_two_failures_move_company(self) -> None:
        """Inputs: a lane with two failed tries. Outputs: it is out; a different company is chosen. Errors: assertions."""
        lanes = [_lane("first", company="Acme"), _lane("second", company="Other")]
        decision = rf.choose({"kind": "small repair", "failed": {"first": 2},
                              "last_failed_company": "Acme"},
                             lanes, [], ("first", "second"))
        self.assertEqual(decision["lane"], "second")
        self.assertIn("two failed tries", decision["passed_over"]["first"])

    def test_640_resting_and_no_allowance_are_out(self) -> None:
        """Inputs: a resting lane and an out-of-allowance lane. Outputs: both passed over. Errors: assertions."""
        lanes = [_lane("resting", resting=True),
                 _lane("empty", allowance_left=False), _lane("ready")]
        decision = rf.choose({"kind": "small repair"}, lanes, [],
                             ("resting", "empty", "ready"))
        self.assertEqual(decision["lane"], "ready")
        self.assertIn("resting", decision["passed_over"]["resting"])
        self.assertIn("no allowance", decision["passed_over"]["empty"])

    def test_640_unknown_lane_gets_small_low_risk_job(self) -> None:
        """Inputs: a low-risk job, one known and one unknown lane. Outputs: the unknown lane, to fill the table. Errors: assertions."""
        rows = _rows("known", "small repair", 2, 3)
        lanes = [_lane("known"), _lane("new")]
        decision = rf.choose({"kind": "small repair", "risk": "low"},
                             lanes, rows, ("known", "new"))
        self.assertEqual(decision["lane"], "new")
        normal = rf.choose({"kind": "small repair"}, lanes, rows, ("known", "new"))
        self.assertEqual(normal["lane"], "known")

    def test_640_chatgpt_chat_lane_added(self) -> None:
        """Inputs: the repo's capability profiles. Outputs: chatgpt_chat present, others untouched. Errors: assertions."""
        profiles = json.loads(
            (Path(__file__).parent.parent / "plan" / "CAPABILITY_PROFILES.json")
            .read_text(encoding="utf-8"))
        routes = [entry["route"] for entry in profiles["profiles"]]
        self.assertIn("chatgpt_chat", routes)
        updated = rf.with_chatgpt_chat({"profiles": []})
        self.assertEqual(updated["profiles"][0]["route"], "chatgpt_chat")
        filled = rf.fill_profile_scores(profiles, rf.seed_rows())
        chat = [entry for entry in filled["profiles"]
                if entry["route"] == "chatgpt_chat"][0]
        self.assertEqual(chat["scores"][0]["verdict"], "TOO FEW TO JUDGE")
        codex = [entry for entry in filled["profiles"]
                 if entry["route"] == "codex-ci"][0]
        self.assertEqual(codex["scores"], [])

    def test_640_replay_shows_the_difference(self) -> None:
        """Inputs: 50 made-up finished jobs. Outputs: old vs new per job and the changed count. Errors: assertions."""
        rows = _rows("dear", "small repair", 80, 100) + _rows("cheap", "small repair", 77, 100)
        lanes = [_lane("dear", cost=9), _lane("cheap", cost=1)]
        jobs = [{"id": f"job-{index}", "kind": "small repair",
                 "old_choice": "dear"} for index in range(50)]
        result = rf.replay(jobs, lanes, rows, ("dear", "cheap"))
        self.assertEqual(result["total"], 50)
        self.assertEqual(result["changed"], 50)
        self.assertTrue(all(row["new"] == "cheap" for row in result["rows"]))
        same = rf.replay([{"id": "job-x", "kind": "small repair",
                           "old_choice": "cheap"}], lanes, rows, ("dear", "cheap"))
        self.assertEqual(same["changed"], 0)

    def test_640_bad_inputs(self) -> None:
        """Inputs: malformed payloads, jobs and rows. Outputs: RF_ errors. Errors: assertions."""
        with self.assertRaisesRegex(ValueError, "^RF_"):
            rf.parse_models_dev("nope", (), date="2026-12-28")
        with self.assertRaisesRegex(ValueError, "^RF_"):
            rf.choose({"kind": "cooking"}, [_lane("a")], [], ("a",))
        with self.assertRaisesRegex(ValueError, "^RF_"):
            rf.choose({"kind": "small repair"}, [], [], ())
        with self.assertRaisesRegex(ValueError, "^RF_"):
            rf.ScoreStore("")


if __name__ == "__main__":
    unittest.main()
