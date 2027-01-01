"""Inputs: synthetic fixtures. Outputs: unittest results. Errors: assertion failures."""

import unittest

import apccs2_cache_cards as cc

CARDS = cc.load_cards()


def _runs(cached: int | None, tokens_in: int = 1000, count: int = 4) -> list:
    """Inputs: counts. Outputs: helper records. Errors: none."""
    return [{"tokens_in": tokens_in, "cached": cached, "right": True} for _ in range(count)]


def _row(cached: int | None, when: str = "2027-01-01", route: str = "direct") -> dict:
    """Inputs: counts. Outputs: one proof row. Errors: none."""
    return cc.proof_row("gemini-3-flash", when, route, _runs(cached), "run 1")


class CacheCards(unittest.TestCase):
    """Inputs: the real cards and made-up counts. Outputs: checks. Errors: assertion failures."""

    def test_real_cards_load_and_name_their_source(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        self.assertEqual({"gemini-3-flash", "claude", "openai", "deepseek"}, set(CARDS))
        self.assertTrue(all(card["source"].startswith("https://") for card in CARDS.values()))

    def test_bad_cards_are_refused(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        good = CARDS["claude"]
        for change in ({"how": "magic"}, {"source": ""}, {"read_price": 2}):
            with self.assertRaises(cc.CacheCardError):
                cc.check_cards({"cards": [dict(good, **change)]})
        with self.assertRaises(cc.CacheCardError):
            cc.check_cards({"cards": [good, good]})

    def test_four_helpers_cost_by_company(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        paid = {name: cc.plan_swarm(card, "x", 10000, 4)["files_paid"]
                for name, card in CARDS.items()}
        self.assertEqual({"gemini-3-flash": 1.4, "claude": 1.55, "openai": 1.55,
                          "deepseek": 2.2}, paid)

    def test_who_goes_first(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        self.assertEqual([0, 1, 2], [cc.plan_swarm(CARDS[name], "x", 10000, 4)["first"]
                                     for name in ("gemini-3-flash", "claude", "deepseek")])

    def test_no_sharing_when_it_cannot_pay(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        claude = CARDS["claude"]
        for plan in (cc.plan_swarm(claude, "x", 100, 4), cc.plan_swarm(claude, "x", 10000, 1),
                     cc.plan_swarm(None, "x", 10000, 4),
                     cc.plan_swarm(claude, "x", 10000, 4, state="STOPPED WORKING")):
            self.assertEqual("no_cache", plan["start"])
            self.assertEqual(plan["files_without"], plan["files_paid"])

    def test_one_changed_letter_changes_the_fingerprint(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        first, second = (cc.plan_swarm(None, text, 1, 1)["fingerprint"] for text in ("a b", "a  b"))
        self.assertNotEqual(first, second)

    def test_legal_work_never_goes_to_deepseek(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        with self.assertRaises(cc.CacheCardError):
            cc.plan_swarm(CARDS["deepseek"], "x", 10000, 4, legal=True)

    def test_proof_results(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        self.assertEqual("WORKED", _row(990)["result"])
        self.assertEqual("MISSED", _row(0)["result"])
        self.assertEqual("NOT REPORTED", _row(None)["result"])

    def test_one_helper_missing_is_a_miss(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        runs = _runs(990, count=3) + _runs(0, count=1)
        self.assertEqual("MISSED", cc.proof_row("claude", "2027-01-01", "direct", runs, "p")["result"])

    def test_bad_proof_is_refused(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        for runs, proof in (([], "p"), (_runs(1), ""), (_runs(2000), "p"), (_runs(-1), "p")):
            with self.assertRaises(cc.CacheCardError):
                cc.proof_row("claude", "2027-01-01", "direct", runs, proof)

    def test_card_states(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        good, bad = _row(990), _row(0)
        cases = (([], "NOT TESTED"), ([good], "TOO FEW RUNS"), ([good] * 3, "WORKS"),
                 ([good] * 5 + [bad] * 2, "STOPPED WORKING"), ([good, bad, good], "MIXED"))
        for rows, want in cases:
            self.assertEqual(want, cc.card_state(rows, "gemini-3-flash", "direct", "2027-01-02"))
        self.assertEqual("TEST AGAIN", cc.card_state([good] * 3, "gemini-3-flash", "direct", "2027-03-01"))

    def test_one_route_never_proves_another(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        self.assertEqual("NOT TESTED", cc.card_state([_row(990)] * 3, "gemini-3-flash", "omniroute", "2027-01-02"))

    def test_record_lines_come_back_the_same_and_hold_no_text(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        rows = [_row(990), _row(0)]
        text = "".join(cc.row_line(row) for row in rows)
        self.assertEqual(rows, cc.rows_from_text(text))
        self.assertEqual([], cc.rows_from_text(""))
        self.assertEqual({"company", "date", "route", "helpers", "right", "proof",
                          "tokens_in", "cached", "result"}, set(rows[0]))

    def test_our_real_record_says_what_we_measured(self) -> None:
        """Inputs: made-up counts and our cards. Outputs: checks. Errors: assertion failures."""
        rows = cc.rows_from_text(cc.RUNS_PATH.read_text(encoding="utf-8"))
        states = {route: cc.card_state(rows, "gemini-3-flash", route, "2027-01-01")
                  for route in ("direct", "omniroute", "direct, automatic cache")}
        self.assertEqual({"direct": "WORKS", "omniroute": "WORKS",
                          "direct, automatic cache": "STOPPED WORKING"}, states)
        self.assertEqual("NOT TESTED", cc.card_state(rows, "claude", "omniroute", "2027-01-01"))


if __name__ == "__main__":
    unittest.main()
