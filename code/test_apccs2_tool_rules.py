"""Tests for apccs2_tool_rules (apccs #422). Fakes only, no network:
live configs are made-up texts handed to drift() through a fake fetch. Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""

import copy
import json
import unittest
from pathlib import Path

import apccs2_tool_rules as tool_rules

RULES_PATH = (Path(__file__).resolve().parents[1]
              / "factory" / "tool_rules.json")
OPENCODE_LIVE = json.dumps({"permission": {
    "external_directory": {"*": "deny", "/tmp/*": "allow"},
    "doom_loop": "deny",
    "skill": {"*": "deny", "writing-plans": "allow",
              "executing-plans": "allow",
              "test-driven-development": "allow",
              "verification-before-completion": "allow"}}})
CODEX_LIVE = ("command = ['codex', '--ask-for-approval', 'never', "
              "'exec', '--json', '--sandbox', 'workspace-write']")


def load_rules() -> object:
    """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
    return tool_rules.load(RULES_PATH)


def fake_fetch(texts: list) -> object:
    """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
    def fetch(repo: str, path: str) -> object:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        return texts.get((repo, path))
    return fetch


class ToolRulesTests(unittest.TestCase):
    def test_422_shipped_rules_are_valid(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rules = load_rules()
        self.assertEqual(tool_rules.validate(rules), [])
        self.assertEqual(sorted(rules["lanes"]), sorted(tool_rules.LANES))
        for lane in tool_rules.LANES:
            for tool in tool_rules.MUST_BLOCK:
                self.assertEqual(tool_rules.tier_of(rules, lane, tool),
                                 "block", f"{lane} {tool}")

    def test_422_bad_tier_is_refused(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rules = load_rules()
        broken = copy.deepcopy(rules)
        broken["lanes"]["codex"]["bash"]["tier"] = "sometimes"
        errors = tool_rules.validate(broken)
        self.assertTrue(any(e.startswith("TR_BAD_TIER") for e in errors))
        with self.assertRaises(tool_rules.ToolRulesError):
            tool_rules.load(text=json.dumps(broken))

    def test_422_unknown_lane_and_tool_are_refused(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        broken = copy.deepcopy(load_rules())
        broken["lanes"]["mystery-bot"] = broken["lanes"].pop("muse")
        errors = tool_rules.validate(broken)
        self.assertTrue(any(e.startswith("TR_UNKNOWN_LANE")
                            for e in errors))
        self.assertTrue(any(e.startswith("TR_MISSING_LANE")
                            for e in errors))
        broken = copy.deepcopy(load_rules())
        broken["lanes"]["codex"]["teleport"] = {"tier": "allow",
                                                "reason": "made up"}
        self.assertTrue(any(e.startswith("TR_UNKNOWN_TOOL")
                            for e in tool_rules.validate(broken)))

    def test_422_lane_allowing_github_edit_is_refused(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        for tool in ("edit_github", "edit_tools", "push_main", "secrets",
                     "external_directory"):
            broken = copy.deepcopy(load_rules())
            broken["lanes"]["muse"][tool]["tier"] = "allow"
            errors = tool_rules.validate(broken)
            self.assertTrue(
                any(e.startswith("TR_FORBIDDEN_ALLOW") for e in errors),
                tool)
            with self.assertRaises(tool_rules.ToolRulesError):
                tool_rules.render("muse", broken)

    def test_422_render_opencode_block(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rendered = tool_rules.render("opencode-nvidia", load_rules())
        permission = rendered["permission"]
        self.assertEqual(permission["external_directory"],
                         {"*": "deny", "/tmp/*": "allow"})
        self.assertEqual(permission["doom_loop"], "deny")
        self.assertEqual(permission["skill"]["*"], "deny")
        self.assertEqual(permission["skill"]["writing-plans"], "allow")
        self.assertEqual(permission["bash"], "allow")
        self.assertIn('"permission"', tool_rules.render_text(
            "opencode-groq", load_rules()))

    def test_422_render_codex_flags(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rendered = tool_rules.render("codex", load_rules())
        self.assertEqual(rendered["flags"],
                         ["--ask-for-approval", "never",
                          "--sandbox", "workspace-write"])
        self.assertEqual(tool_rules.render_text("codex", load_rules()),
                         "--ask-for-approval never "
                         "--sandbox workspace-write")

    def test_422_render_phone_allowlist(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        lines = tool_rules.render("phone", load_rules())["lines"]
        self.assertIn("allow read", lines)
        self.assertTrue(any(line.startswith("ask bash") for line in lines))
        self.assertIn("block secrets", lines)
        self.assertIn("block edit_github", lines)

    def test_422_drift_fake_live_allows_bash_where_rule_says_ask(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rules = copy.deepcopy(load_rules())
        rules["lanes"]["codex"]["bash"]["tier"] = "ask"
        rows = tool_rules.drift(rules, fetch=fake_fetch({
            tool_rules.LIVE_SOURCES["codex"]: CODEX_LIVE,
            tool_rules.LIVE_SOURCES["opencode"]: OPENCODE_LIVE}))
        drift_rows = [row for row in rows if row["kind"] == "drift"]
        self.assertEqual(
            [(row["lane"], row["tool"], row["live"], row["rule"])
             for row in drift_rows],
            [("codex", "bash", "allow", "ask")])
        self.assertIn("codex bash", drift_rows[0]["line"])

    def test_422_drift_today_configs_do_not_drift(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rows = tool_rules.drift(load_rules(), fetch=fake_fetch({
            tool_rules.LIVE_SOURCES["codex"]: CODEX_LIVE,
            tool_rules.LIVE_SOURCES["opencode"]: OPENCODE_LIVE}))
        self.assertEqual([row for row in rows if row["kind"] == "drift"],
                         [])
        not_checked = [row["line"] for row in rows
                       if row["kind"] == "not_checked"]
        self.assertTrue(any("phone" in line for line in not_checked))

    def test_422_drift_looser_opencode_and_phone(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        loose = json.dumps({"permission": {
            "external_directory": {"*": "allow"},
            "skill": {"*": "allow"}}})
        rows = tool_rules.drift(load_rules(), fetch=fake_fetch({
            tool_rules.LIVE_SOURCES["opencode"]: loose,
            tool_rules.LIVE_SOURCES["phone"]:
                json.dumps({"shell_enabled": True})}))
        found = {(row["lane"], row["tool"]) for row in rows
                 if row["kind"] == "drift"}
        self.assertIn(("opencode-zen", "external_directory"), found)
        self.assertIn(("opencode-nvidia", "skill:*"), found)
        self.assertIn(("phone", "bash"), found)

    def test_422_drift_unreadable_is_not_checked_not_drift(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rows = tool_rules.drift(load_rules(),
                                fetch=fake_fetch({}))
        self.assertEqual([row for row in rows if row["kind"] == "drift"],
                         [])
        self.assertTrue(all(row["line"].startswith("NOT CHECKED")
                            for row in rows))

    def test_422_ask_makes_one_card_and_carries_on(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rules = load_rules()
        cards = []
        outcome = tool_rules.resolve_tool(
            rules, "phone", "bash",
            job_link="https://example.invalid/issues/1", cards=cards)
        self.assertEqual(outcome["effective"], "ask")
        self.assertTrue(outcome["carry_on"])
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["state"], "waiting")
        self.assertIn("https://example.invalid/issues/1",
                      cards[0]["body"])
        again = tool_rules.resolve_tool(
            rules, "phone", "bash",
            job_link="https://example.invalid/issues/1", cards=cards)
        self.assertEqual(len(cards), 1)  # never a duplicate card
        self.assertEqual(again["card"]["key"], cards[0]["key"])
        allowed = tool_rules.resolve_tool(rules, "codex", "bash")
        self.assertEqual(allowed["effective"], "allow")
        self.assertIsNone(allowed["card"])

    def test_422_unanswered_ask_counts_as_block_and_moves_lane(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rules = load_rules()
        settled = tool_rules.settle_ask(rules, "phone", "bash",
                                        answered=None)
        self.assertEqual(settled["effective"], "block")
        # After phone in the fallback order, opencode-nvidia allows bash.
        self.assertEqual(settled["next_lane"], "opencode-nvidia")
        answered = tool_rules.settle_ask(rules, "phone", "bash",
                                         answered=True)
        self.assertEqual(answered["effective"], "allow")
        self.assertIsNone(answered["next_lane"])
        refused = tool_rules.settle_ask(rules, "muse", "git_push",
                                        answered=False)
        self.assertEqual(refused["effective"], "block")

    def test_422_named_mcp_and_skill_fall_back_to_star(self) -> None:
        """Inputs: as named in the signature. Outputs: the result described by the name. Errors: assertion or input errors propagate."""
        rules = load_rules()
        self.assertEqual(tool_rules.tier_of(rules, "codex", "mcp:github"),
                         "ask")
        self.assertEqual(
            tool_rules.tier_of(rules, "opencode-zen", "skill:writing-plans"),
            "allow")
        self.assertEqual(
            tool_rules.tier_of(rules, "opencode-zen", "skill:unknown"),
            "block")
        with self.assertRaises(tool_rules.ToolRulesError):
            tool_rules.tier_of(rules, "codex", "teleport")


if __name__ == "__main__":
    unittest.main()
