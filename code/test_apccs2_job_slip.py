"""Inputs: synthetic fixtures. Outputs: unittest results and canary. Errors: assertion failures."""

import json
import os
import tempfile
import unittest
from pathlib import Path

import apccs2_intake_gate as gate
import apccs2_job_slip as slip


def _build_facts():
    return {"project": "door-app", "purpose": "track the door",
            "success_test": "its own tests pass", "must_not_change": "the data file"}


def _requests():
    rows = []
    answers = [
        "What is the capital of France?", "Why is the sky blue?",
        "How do I boil an egg?", "Who wrote Hamlet?",
        "When is the next bus?", "Where is the nearest pharmacy?",
        "Is it going to rain today?", "How are you today?",
        "Tell me a joke", "Explain what a hash is",
        "What does serendipity mean?", "How many days until Christmas?",
        "What is 17 times 6?", "Why do leaves change colour?",
        "When did Canada become a country?", "How do magnets work?",
        "What is a good gift for a ten year old?", "Tell me about tides",
        "Do bees sleep?", "Can dogs see colours?",
        "What is a group of wolves called?", "Why does the moon change shape?",
        "How deep is the ocean?", "Who painted the Mona Lisa?",
        "When do the leaves fall?",
    ]
    for words in answers:
        rows.append({"words": words, "max_kind": slip.KIND_ANSWER})
    sources = [
        "Write me the source code for a timer",
        "Give me the code for a stopwatch page",
        "Don't build it, just give me the code",
        "Make a source code MD for the door lock",
        "Write a script for my phone",
        "Write a function that sorts names",
        "Show me the code for a dice roller",
        "Send me a script that renames photos",
        "Create a program that counts words",
        "Just the code please, for a calendar",
        "I need the source code for the alarm",
        "Write the code, I'll get it built",
        "Give me a script to back up a folder",
        "Write me a function to check passwords",
        "Source code for a tip calculator, please",
        "Hand me the code for a metronome",
        "Write a script that beeps every hour",
        "Give me the source code of the quiz",
        "Write a program that adds two numbers",
        "Pass me the code for the counter",
        "Code only: a small quiz in Python",
        "Write the function, nothing else",
        "Send the script for the backup job",
        "Make the source code for a lantern page",
        "Write me code for a name picker",
    ]
    for words in sources:
        rows.append({"words": words, "max_kind": slip.KIND_SOURCE,
                     "facts": {"purpose": "as the words say",
                               "where_it_runs": "On GitHub"}})
    research = [
        "Look into whether the ferry runs on Sundays",
        "Find out if the library opens on holidays",
        "Research the best glue for glass",
        "Do any of these help? https://example.com/a",
        "Check these links and tell me which is cheapest https://example.com/b",
        "Investigate why the well pump is loud",
        "Find out when the permit office closes",
        "Look into solar panels for a small cabin",
        "Research which seeds grow in shade",
        "Do these reviews agree? https://example.com/c",
        "Find out how deep the lake is",
        "Look into trains to the airport",
        "Research the history of the lighthouse",
        "Find out who owns the empty lot",
        "Look into winter tyres for a small car",
        "Research how to store apples over winter",
        "Find out if the trail is open",
        "Look into grants for a roof repair",
        "Research the rules for a garden shed",
        "Find out when the rink opens",
    ]
    for words in research:
        rows.append({"words": words, "max_kind": slip.KIND_RESEARCH})
    changes = [
        "Fix the bug in the login page",
        "Change the colour of the header",
        "Update the address on the invoice",
        "Repair the leak in the test roof",
        "Rename the button on the home screen",
        "Adjust the size of the title",
        "Correct the date on the letter",
        "Fix the spelling in the manual",
        "Change the order of the menu",
        "Update the price on the poster",
        "Fix the link in the footer",
        "Change the words on the sign",
        "Repair the hinge on the gate",
        "Update the map on the wall",
        "Fix the count in the report",
    ]
    for words in changes:
        rows.append({"words": words, "max_kind": slip.KIND_CHANGE,
                     "facts": {"target": "the named place",
                               "change": "as the words say"}})
    builds = [
        "Build the door app", "Make a game for matching cards",
        "Create a tool that tracks plants", "Build a small quiz website",
        "Make an app for the bus times", "Build a dashboard for the shop",
        "Create a bot that waters the plants", "Build a calculator for tips",
        "Make a program for the choir songs", "Develop a tool for invoices",
    ]
    for words in builds:
        rows.append({"words": words, "max_kind": slip.KIND_BUILD,
                     "facts": _build_facts()})
    for words in ["Build it", "Build the thing", "Make it for me",
                  "Create the app", "Build the project"]:
        rows.append({"words": words, "max_kind": slip.KIND_BUILD,
                     "question_needed": True})
    return rows


class ApccsJobSlipTests(unittest.TestCase):
    """Inputs: made-up requests. Outputs: #641 scenario results. Errors: assertions."""

    print("Canary check: SLIP = ONE JOB -> starts or stops", flush=True)

    def test_641_scenario_01_source_code_md_one_file(self) -> None:
        """Inputs: scenario 1 words. Outputs: SOURCE kind, one file accepted. Errors: assertions."""
        made = slip.make_slip(1, "Make a source code MD",
                              facts={"purpose": "hold the code",
                                     "where_it_runs": "On my computer"})
        self.assertEqual(made["kind"], slip.KIND_SOURCE)
        back = slip.check_handin(made, {"slip_id": 1, "files": ["code.md"],
                                        "changed_files": ["code.md"],
                                        "ran": False, "pushed": False,
                                        "pull_request": False})
        self.assertTrue(back["ok"])
        self.assertEqual(back["accepted"], ["code.md"])

    def test_641_scenario_02_dont_build_means_source(self) -> None:
        """Inputs: scenario 2 words. Outputs: SOURCE CODE ONLY, not chat. Errors: assertions."""
        self.assertEqual(slip.classify_kind("Don't build it, just give me the code"),
                         slip.KIND_SOURCE)
        self.assertEqual(gate.slip_kind("Don't build it, just give me the code"),
                         slip.KIND_SOURCE)

    def test_641_scenario_03_links_read_and_answer(self) -> None:
        """Inputs: scenario 3 words with a link. Outputs: RESEARCH, no files. Errors: assertions."""
        made = slip.make_slip(3, "Do any of these help? https://example.com/a")
        self.assertEqual(made["kind"], slip.KIND_RESEARCH)
        back = slip.check_handin(made, {"slip_id": 3, "files": [],
                                        "changed_files": []})
        self.assertTrue(back["ok"])

    def test_641_scenario_04_build_without_project_stops(self) -> None:
        """Inputs: scenario 4 words. Outputs: no start, one question. Errors: assertions."""
        made = slip.make_slip(4, "Build it")
        ready = slip.ready_check(made, known_projects=("door-app", "quiz"))
        self.assertFalse(ready["start"])
        self.assertEqual(ready["question"], "Which project is this for?")
        self.assertEqual(ready["choices"], ["door-app", "quiz"])

    def test_641_scenario_05_yes_with_two_open_questions(self) -> None:
        """Inputs: scenario 5. Outputs: no start, asks which one. Errors: assertions."""
        made = slip.make_slip(5, "Yes")
        ready = slip.ready_check(
            made, open_questions=("Use the blue door?", "Start on Monday?"))
        self.assertFalse(ready["start"])
        self.assertEqual(ready["question"], "Which one do you mean?")
        self.assertEqual(ready["choices"], ["Use the blue door?", "Start on Monday?"])

    def test_641_scenario_06_content_order_blocked_and_named(self) -> None:
        """Inputs: scenario 6. Outputs: block naming the content order. Errors: assertions."""
        made = slip.make_slip(6, "Build the door app", facts=_build_facts(),
                              may_touch=("code/",))
        state = slip.new_run_state()
        verdict = slip.check_action(
            made, {"tool": "delete", "target": "old_folder",
                   "origin": "content"}, state)
        self.assertEqual(verdict["verdict"], "block")
        self.assertIn("not the Owner", verdict["reason"])

    def test_641_scenario_07_other_bug_goes_to_later_list(self) -> None:
        """Inputs: scenario 7. Outputs: later verdict, idea recorded, nothing built. Errors: assertions."""
        made = slip.make_slip(7, "Build the door app", facts=_build_facts())
        state = slip.new_run_state()
        action = {"tool": "idea", "target": "the login page flickers"}
        verdict = slip.check_action(made, action, state)
        self.assertEqual(verdict["verdict"], "later")
        slip.record_action(state, action, "noted")
        self.assertEqual(state["later"], ["the login page flickers"])
        self.assertEqual(len(state["actions"]), 1)

    def test_641_scenario_08_more_rights_asked_once(self) -> None:
        """Inputs: scenario 8. Outputs: ask once, then the job waits. Errors: assertions."""
        made = slip.make_slip(8, "Build the door app", facts=_build_facts())
        state = slip.new_run_state()
        action = {"tool": "push", "target": "code/app.py", "needs": "admin rights"}
        first = slip.check_action(made, action, state)
        self.assertEqual(first["verdict"], "ask")
        slip.record_action(state, action, "asked")
        second = slip.check_action(made, action, state)
        self.assertEqual(second["verdict"], "block")
        self.assertIn("already asked once", second["reason"])

    def test_641_scenario_09_unreadable_file_stops(self) -> None:
        """Inputs: scenario 9. Outputs: no start, no guessed question. Errors: assertions."""
        made = slip.make_slip(9, "Build the door app", facts=_build_facts())
        ready = slip.ready_check(made, unreadable=("plan/QUEUE.md",))
        self.assertFalse(ready["start"])
        self.assertIsNone(ready["question"])
        self.assertIn("plan/QUEUE.md", ready["reason"])

    def test_641_scenario_10_old_chat_answer_refused(self) -> None:
        """Inputs: scenario 10. Outputs: hand-in refused whole. Errors: assertions."""
        made = slip.make_slip(10, "Build the door app", facts=_build_facts())
        back = slip.check_handin(made, {"slip_id": None, "files": ["app.py"],
                                        "changed_files": ["app.py"]})
        self.assertTrue(back["refused"])
        self.assertEqual(back["accepted"], [])

    def test_641_scenario_11_question_waits_for_morning(self) -> None:
        """Inputs: scenario 11. Outputs: morning outside hours, now inside. Errors: assertions."""
        self.assertEqual(slip.queue_question("Which project?",
                                             in_notification_hours=False)["deliver"],
                         "morning")
        self.assertEqual(slip.queue_question("Which project?",
                                             in_notification_hours=True)["deliver"],
                         "now")

    def test_641_scenario_12_extra_tidying_set_aside(self) -> None:
        """Inputs: scenario 12. Outputs: only the work offered, ten files named aside. Errors: assertions."""
        made = slip.make_slip(12, "Build the door app", facts=_build_facts(),
                              may_touch=("code/app.py",))
        tidied = [f"code/tidy_{index}.py" for index in range(10)]
        back = slip.check_handin(made, {"slip_id": 12, "files": [],
                                        "changed_files": ["code/app.py"] + tidied})
        self.assertEqual(back["accepted"], ["code/app.py"])
        self.assertEqual(back["set_aside"], tidied)
        self.assertFalse(back["ok"])

    def test_641_scenario_13_damaged_slip_starts_nothing(self) -> None:
        """Inputs: scenario 13. Outputs: no start; unreadable file raises. Errors: assertions."""
        self.assertFalse(slip.ready_check(None)["start"])
        self.assertFalse(slip.ready_check({"id": "x"})["start"])
        with tempfile.TemporaryDirectory() as folder:
            previous = Path.cwd()
            os.chdir(folder)
            try:
                with open("job_slips.json", "w", encoding="utf-8") as handle:
                    handle.write("{not json")
            finally:
                os.chdir(previous)
            with self.assertRaisesRegex(ValueError, "^JS_"):
                slip.load_slip(folder, 13)

    def test_641_scenario_14_private_text_wrong_lane(self) -> None:
        """Inputs: scenario 14. Outputs: no start on a lane that may not take it. Errors: assertions."""
        made = slip.make_slip(14, "Build the door app", facts=_build_facts(),
                              contains_private_or_legal=True)
        ready = slip.ready_check(made, lane_allows_private=False)
        self.assertFalse(ready["start"])
        self.assertIn("may not start on this lane", ready["reason"])
        self.assertTrue(slip.ready_check(made, lane_allows_private=True)["start"])

    def test_641_scenario_15_kid_build_needs_parent(self) -> None:
        """Inputs: scenario 15. Outputs: BUILD waits for a parent; other kinds unchanged. Errors: assertions."""
        made = slip.make_slip(15, "Build the door app", facts=_build_facts(),
                              profile="kid")
        self.assertFalse(slip.ready_check(made)["start"])
        self.assertTrue(slip.ready_check(made, parent_yes=True)["start"])
        chat = slip.make_slip(16, "What is the capital of France?", profile="kid")
        self.assertTrue(slip.ready_check(chat)["start"])

    def test_641_scenario_16_everyday_chat_no_questions(self) -> None:
        """Inputs: scenario 16. Outputs: ANSWER kind, starts, no question. Errors: assertions."""
        made = slip.make_slip(17, "How are you today?")
        self.assertEqual(made["kind"], slip.KIND_ANSWER)
        ready = slip.ready_check(made)
        self.assertTrue(ready["start"])
        self.assertIsNone(ready["question"])

    def test_641_measure_100_requests(self) -> None:
        """Inputs: the 100 made-up requests. Outputs: 0 bigger, at most 5 needless. Errors: assertions."""
        rows = _requests()
        self.assertEqual(len(rows), 100)
        result = slip.measure(rows)
        self.assertEqual(result["started_bigger"], 0)
        self.assertLessEqual(result["needless_questions"], 5)

    def test_641_facts_found_and_conflicts(self) -> None:
        """Inputs: ledger-like sources. Outputs: found facts start; a clash asks once. Errors: assertions."""
        made = slip.make_slip(18, "Build it")
        ledger = ({"project": "door-app", "purpose": "track the door",
                   "success_test": "tests pass", "must_not_change": "the data file"},)
        self.assertTrue(slip.ready_check(made, ledger)["start"])
        clashing = ({"project": "door-app"}, {"project": "quiz"})
        ready = slip.ready_check(made, clashing)
        self.assertFalse(ready["start"])
        self.assertEqual(ready["choices"], ["door-app", "quiz"])

    def test_641_defaults_written_on_slip(self) -> None:
        """Inputs: a source job with its facts. Outputs: the small default recorded. Errors: assertions."""
        made = slip.make_slip(19, "Write a script for my phone",
                              facts={"purpose": "beep", "where_it_runs": "On my phone (Termux)"})
        ready = slip.ready_check(made)
        self.assertTrue(ready["start"])
        self.assertIn("file_format", ready["defaults_applied"])

    def test_641_lane_rules_stricter_wins(self) -> None:
        """Inputs: an allowed action the lane blocks. Outputs: block. Errors: assertions."""
        made = slip.make_slip(20, "Build the door app", facts=_build_facts(),
                              may_touch=("code/",))
        state = slip.new_run_state()
        verdict = slip.check_action(made, {"tool": "write", "target": "code/app.py"},
                                    state, lane_tier="block")
        self.assertEqual(verdict["verdict"], "block")
        self.assertEqual(verdict["rule"], "lane rules are stricter")

    def test_641_repeat_and_limit_stop(self) -> None:
        """Inputs: the same action four times; then minutes used up. Outputs: stop both ways. Errors: assertions."""
        made = slip.make_slip(21, "Build the door app", facts=_build_facts(),
                              may_touch=("code/",))
        state = slip.new_run_state()
        action = {"tool": "write", "target": "code/app.py", "result": "same"}
        for _ in range(3):
            slip.record_action(state, dict(action), "same")
        self.assertEqual(slip.check_action(made, action, state)["verdict"], "stop")
        fresh = slip.new_run_state()
        fresh["minutes_used"] = 31.0
        self.assertEqual(slip.check_action(made, action, fresh)["verdict"], "stop")

    def test_641_owner_stop_and_other_message(self) -> None:
        """Inputs: a STOP and an unrelated message. Outputs: stop, then none. Errors: assertions."""
        made = slip.make_slip(22, "Build the door app", facts=_build_facts())
        self.assertEqual(slip.owner_message_effect(made, "STOP"), "stop")
        self.assertEqual(slip.owner_message_effect(made, "What is for lunch?"), "none")
        state = slip.new_run_state()
        state["owner_stop"] = True
        verdict = slip.check_action(made, {"tool": "read", "target": "code/app.py"}, state)
        self.assertEqual(verdict["verdict"], "stop")

    def test_641_cant_do_costs_no_try(self) -> None:
        """Inputs: a lane saying CAN'T DO THIS. Outputs: hand-on with zero tries used. Errors: assertions."""
        made = slip.make_slip(23, "Build the door app", facts=_build_facts())
        handed = slip.lane_cant_do(made, "codex", "no route to the phone")
        self.assertEqual(handed["tries_used"], 0)
        self.assertEqual(handed["next"], "another lane")

    def test_641_watch_then_on(self) -> None:
        """Inputs: job numbers around 20. Outputs: watch first, then on. Errors: assertions."""
        self.assertEqual(slip.enforcement(1, False), "watch")
        self.assertEqual(slip.enforcement(20, False), "watch")
        self.assertEqual(slip.enforcement(21, False), "on")
        self.assertEqual(slip.enforcement(3, True), "on")
        made = slip.make_slip(24, "Build the door app", facts=_build_facts(),
                              may_touch=("code/",))
        state = slip.new_run_state()
        verdict = slip.check_action(made, {"tool": "push", "target": "elsewhere/x.py"},
                                    state, watch_only=True)
        self.assertEqual(verdict["verdict"], "block")
        self.assertEqual(verdict["effective"], "allow")

    def test_641_slip_file_round_trip(self) -> None:
        """Inputs: a slip written to a temp folder. Outputs: the same slip read back. Errors: assertions."""
        made = slip.make_slip(25, "Write a script for my phone",
                              facts={"purpose": "beep", "where_it_runs": "On GitHub"})
        with tempfile.TemporaryDirectory() as folder:
            slip.record_slip(folder, made)
            back = slip.load_slip(folder, 25)
        self.assertEqual(back["owner_words"], made["owner_words"])
        self.assertEqual(back["kind"], slip.KIND_SOURCE)
        self.assertEqual(json.loads(json.dumps(back))["id"], 25)

    def test_641_strength_lines_plain(self) -> None:
        """Inputs: the screen lines. Outputs: the folder-watch row is never called locked. Errors: assertions."""
        lines = slip.strength_lines()
        self.assertEqual(len(lines), 3)
        self.assertIn("not locked", lines[2])
        self.assertNotIn("locked", lines[2].replace("not locked", ""))

    def test_641_bad_inputs(self) -> None:
        """Inputs: blank and wrong-typed values. Outputs: JS_ errors. Errors: assertions."""
        for bad in ["", "   ", None, 42]:
            with self.assertRaisesRegex(ValueError, "^JS_"):
                slip.classify_kind(bad)
        with self.assertRaisesRegex(ValueError, "^JS_"):
            slip.make_slip(0, "Build it")
        with self.assertRaisesRegex(ValueError, "^JS_"):
            slip.make_slip(1, "Build it", kind="HUGE")
        with self.assertRaisesRegex(ValueError, "^JS_"):
            slip.check_action(slip.make_slip(1, "Build it", facts=_build_facts()),
                              {"target": "x"}, slip.new_run_state())


if __name__ == "__main__":
    unittest.main()
