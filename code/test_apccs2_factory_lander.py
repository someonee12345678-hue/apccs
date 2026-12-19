"""Offline checks for the factory lander's landing and retry plans.

Inputs: made-up pull request, run and history records.
Outputs: test assertions.
Errors: assertion failures.
"""
import json
import unittest

import apccs2_factory_lander as lander

WAITING_RUN = dict(name="APCCS tests / Frozen files and all tests",
                   head_branch="copilot/issue-1-launcher",
                   status="completed", conclusion="action_required")
AGENT_PR = dict(number=12, draft=False, state="open", title="[WIP] Add the launcher",
                body="Fixes #1", head=dict(ref="copilot/issue-1-launcher"),
                files=["code/apccs2_thing.py"])


class ApccsFactoryLanderTests(unittest.TestCase):
    """FL-1 to FL-5: which agent work is stalled, how it lands, and when to stop."""

    print("Canary check: LAND = ONCE -> relay", flush=True)

    def test_fl1_01_finds_a_stalled_agent_pull_request(self) -> None:
        """Inputs: one agent pull request whose required check waits.
        Outputs: an assertion that it is returned.
        Errors: assertion failures."""
        found = lander.find_stalled_agent_prs([AGENT_PR], [WAITING_RUN])
        self.assertEqual([p["number"] for p in found], [12])

    def test_fl1_02_leaves_out_drafts_owners_and_running_checks(self) -> None:
        """Inputs: a draft, an owner branch, and a check already running.
        Outputs: assertions that none of them is returned.
        Errors: assertion failures."""
        self.assertEqual(lander.find_stalled_agent_prs([dict(AGENT_PR, draft=True)], [WAITING_RUN]), [])
        owner = dict(AGENT_PR, head=dict(ref="fix/1-launcher"))
        self.assertEqual(lander.find_stalled_agent_prs([owner], [WAITING_RUN]), [])
        running = dict(WAITING_RUN, status="in_progress", conclusion=None)
        self.assertEqual(lander.find_stalled_agent_prs([AGENT_PR], [running]), [])
        with self.assertRaisesRegex(ValueError, "^LF_BAD_INPUT:"):
            lander.find_stalled_agent_prs("not a list", [])

    def test_fl2_01_plans_an_owner_branch_named_for_the_issue(self) -> None:
        """Inputs: an agent pull request that closes issue 1.
        Outputs: assertions on the target branch, body and commands.
        Errors: assertion failures."""
        plan = lander.land_plan(AGENT_PR, [])
        self.assertEqual(plan["target_branch"], "fix/1-pr12")
        self.assertEqual(plan["title"], "Add the launcher")
        self.assertIn("Fixes #1.", plan["body"])
        self.assertEqual(len(plan["commands"]), 4)
        self.assertNotIn("skip", plan)

    def test_fl2_02_refuses_a_taken_name_and_a_missing_branch(self) -> None:
        """Inputs: a target branch that exists, then a record with no head branch.
        Outputs: assertions that it skips rather than guesses, then raises.
        Errors: assertion failures."""
        plan = lander.land_plan(AGENT_PR, ["fix/1-pr12"])
        self.assertEqual(plan["skip"], "LF_BRANCH_EXISTS")
        self.assertEqual(plan["commands"], [])
        with self.assertRaisesRegex(ValueError, "^LF_NO_BRANCH:"):
            lander.land_plan(dict(AGENT_PR, head={}), [])

    def test_fl3_01_allows_ordinary_code_and_refuses_frozen_paths(self) -> None:
        """Inputs: ordinary code files, then one file under plan/.
        Outputs: assertions on the safe flag and the reason.
        Errors: assertion failures."""
        self.assertTrue(lander.safe_to_land(["code/a.py", "web/panel/app.js"])["safe"])
        verdict = lander.safe_to_land(["code/a.py", "plan/QUEUE.md"])
        self.assertFalse(verdict["safe"])
        self.assertTrue(verdict["reason"].startswith("LF_FROZEN_PATH"))
        self.assertFalse(lander.safe_to_land(["AGENTS.md"])["safe"])
        with self.assertRaisesRegex(ValueError, "^LF_BAD_INPUT:"):
            lander.safe_to_land([7])

    def test_fl4_01_hands_back_twice_then_escalates(self) -> None:
        """Inputs: the same failure with none, one and two hand-backs recorded.
        Outputs: assertions that the third time escalates.
        Errors: assertion failures."""
        first = lander.retry_decision(AGENT_PR, ["test_a"], {})
        self.assertEqual(first["action"], "hand_back")
        self.assertIn("test_a", first["prompt"])
        second = lander.retry_decision(AGENT_PR, ["test_a"], {"12": {"handbacks": 1}})
        self.assertEqual(second["action"], "hand_back")
        third = lander.retry_decision(AGENT_PR, ["test_a"], {"12": {"handbacks": 2}})
        self.assertEqual(third["action"], "escalate")
        self.assertTrue(third["reason"].startswith("LF_CYCLE_CAP"))

    def test_fl4_02_escalates_a_frozen_path_and_a_repeated_failure(self) -> None:
        """Inputs: a frozen-path failure, then a test that already failed twice.
        Outputs: assertions that both escalate on sight.
        Errors: assertion failures."""
        frozen = lander.retry_decision(AGENT_PR, ["LF_FROZEN_PATH: plan/QUEUE.md"], {})
        self.assertEqual(frozen["action"], "escalate")
        history = {"12": {"handbacks": 0, "failed_tests": ["test_a", "test_a"]}}
        looped = lander.retry_decision(AGENT_PR, ["test_a"], history)
        self.assertEqual(looped["action"], "escalate")
        self.assertTrue(looped["reason"].startswith("LF_LOOP"))
        with self.assertRaisesRegex(ValueError, "^LF_BAD_INPUT:"):
            lander.retry_decision(AGENT_PR, ["test_a"], "not a mapping")

    def test_fl5_01_lands_one_and_makes_the_rest_wait(self) -> None:
        """Inputs: two landable agent pull requests with a limit of one.
        Outputs: assertions that exactly one lands and the other waits.
        Errors: assertion failures."""
        second = dict(AGENT_PR, number=13, body="Fixes #2",
                      head=dict(ref="copilot/issue-2-other"))
        runs = [WAITING_RUN, dict(WAITING_RUN, head_branch="copilot/issue-2-other")]
        receipts = lander.plan_cycle([AGENT_PR, second], runs, {}, {"max_open_landings": 1})
        self.assertEqual([r["action"] for r in receipts], ["land", "wait"])
        self.assertEqual([r["pr"] for r in receipts], [12, 13])
        self.assertEqual(len(receipts[0]["commands"]), 4)

    def test_fl5_02_escalates_frozen_work_and_refuses_a_bad_limit(self) -> None:
        """Inputs: a pull request touching .github/, then a negative limit.
        Outputs: assertions that it escalates, then raises.
        Errors: assertion failures."""
        frozen = dict(AGENT_PR, files=[".github/workflows/x.yml"])
        receipts = lander.plan_cycle([frozen], [WAITING_RUN], {}, {})
        self.assertEqual(receipts[0]["action"], "escalate")
        self.assertEqual(receipts[0]["commands"], [])
        with self.assertRaisesRegex(ValueError, "^LF_BAD_INPUT:"):
            lander.plan_cycle([], [], {}, {"max_open_landings": -1})

    def test_fl5_03_plans_from_json_text_and_refuses_bad_input(self) -> None:
        """Inputs: the JSON text of a records file, then text that is not JSON.
        Outputs: assertions that the plan is returned, then that it raises.
        Errors: assertion failures."""
        text = json.dumps({"pulls": [AGENT_PR], "runs": [WAITING_RUN],
                           "history": {}, "settings": {}})
        plan = lander.plan_from_text(text)
        self.assertEqual(plan[0]["action"], "land")
        self.assertEqual(plan[0]["pr"], 12)
        with self.assertRaisesRegex(ValueError, "^LF_BAD_INPUT:"):
            lander.plan_from_text("not json at all")
        with self.assertRaisesRegex(ValueError, "^LF_BAD_INPUT:"):
            lander.plan_from_text(json.dumps([1, 2, 3]))

    def test_fl5_04_main_refuses_the_wrong_number_of_arguments(self) -> None:
        """Inputs: no argument, then two arguments.
        Outputs: assertions that both raise LF_BAD_ARGS.
        Errors: assertion failures."""
        with self.assertRaisesRegex(ValueError, "^LF_BAD_ARGS:"):
            lander.main([])
        with self.assertRaisesRegex(ValueError, "^LF_BAD_ARGS:"):
            lander.main(["one.json", "two.json"])


if __name__ == "__main__":
    unittest.main()
