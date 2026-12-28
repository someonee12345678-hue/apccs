"""Tests for the small fuzzer: faults are planted, and it has to find them.

Inputs: planted faults. Outputs: test results. Errors: assertion errors propagate.
"""
import unittest

import apccs2_fuzz as fuzzer


def breaks_on_two_signs(text: str) -> int:
    """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
    if "{" in text and "@" in text:
        raise KeyError("planted")
    return len(text)


def endless(text: str) -> None:
    """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
    while text:
        pass


class RememberingClient:
    """Gives back what it was told."""

    def create_issue(self, repo: str, title: str, body: str, labels: list) -> tuple:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        return repo, title, body, labels


class Apccs2FuzzTests(unittest.TestCase):
    """Canary: damaged text -> smallest example."""

    def test_finds_a_planted_fault_and_cuts_it_down(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        print("Canary check: damaged text -> smallest example")
        got = fuzzer.fuzz(breaks_on_two_signs, ("an ordinary line of text",), (), 3, 1)
        self.assertEqual([kind for kind, _file, _line in got["faults"]], ["KeyError"])
        self.assertEqual(sorted(next(iter(got["faults"].values()))), ["@", "{"])

    def test_an_error_that_is_an_answer_is_no_fault(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.assertEqual(fuzzer.fuzz(breaks_on_two_signs, ("{@",), (KeyError,), 0.5, 1)["faults"], {})

    def test_a_loop_without_end_is_caught(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        self.assertEqual(fuzzer.attempt(endless, "x")[1][0], "Slow")

    def test_every_reader_takes_its_good_examples(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        for function, first, seeds, allowed in fuzzer.TARGETS:
            for seed in seeds:
                self.assertIsNone(fuzzer.attempt(lambda text, f=function, a=first: f(*a, text), seed, allowed)[1], str(function))

    def test_one_issue_names_the_place_and_the_input(self) -> None:
        """Inputs: None. Outputs: None. Errors: Assertion errors propagate."""
        _repo, title, body, labels = fuzzer.report(RememberingClient(), "m.f('a',)", ("KeyError", "m.py", 7), "\ud83d", 5)
        self.assertEqual((title, labels), ("Fuzzer: m.f breaks (KeyError)", ["security"]))
        self.assertIn("'\\ud83d'", body)


if __name__ == "__main__":
    unittest.main()
