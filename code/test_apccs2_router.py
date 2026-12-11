"""Tests for lane policies, escalation and decision records.

Inputs: synthetic tasks, lane profiles and timestamps.
Outputs: unittest results and the router canary.
Errors: assertion failures when router behavior differs from policy.
"""

import hashlib
import json
import unittest

from apccs2_router import decide, record_decision


NOW = "2026-12-17T05:13Z"
BEFORE = "2026-12-17T05:12:59Z"
CHEAP = {"cost_rank": 0, "max_context": 4096}


class RouterTests(unittest.TestCase):
    def test_1_legal_filter_covers_all_deepseek_routes(self) -> None:
        """Inputs: fictional legal tasks and DeepSeek route aliases. Outputs: policy assertions. Errors: assertion failure."""
        print("Canary check: ROUTER = FILTERED -> decision")
        lanes = {
            "deepseek_web": CHEAP,
            "deepseek_api": CHEAP,
            "opencode_zen_deepseek": CHEAP,
            "zen_alias": CHEAP | {"model": "deepseek/deepseek-chat"},
            "codex": {},
        }
        for text in ("Draft a fictional affidavit", "Summarize ＣＡＮＬＩＩ", "civil_rights"):
            with self.subTest(text=text):
                result = decide(text, lanes, "owner", NOW)
                self.assertEqual(result["candidates"], ["codex"])
        self.assertEqual(len(decide("Summarize a book", lanes, "owner", NOW)["candidates"]), 5)

    def test_1_web_lock_expires_at_utc_boundary(self) -> None:
        """Inputs: timestamps before and at the DeepSeek web unlock. Outputs: policy assertions. Errors: assertion failure."""
        lanes = {"deepseek_web": CHEAP, "deepseek_api": CHEAP}
        self.assertEqual(decide("Summarize", lanes, "owner", BEFORE)["candidates"], ["deepseek_api"])
        self.assertIn("deepseek_web", decide("Summarize", lanes, "owner", NOW)["candidates"])
        self.assertIn(
            "deepseek_web",
            decide("Summarize", lanes, "owner", "2026-12-16T21:13-08:00")["candidates"],
        )
        with self.assertRaises(ValueError):
            decide("Summarize", lanes, "owner", "2026-12-17T05:13")

    def test_1_kid_requires_allowlist_and_excludes_owner_only(self) -> None:
        """Inputs: kid profiles and owner-only lane metadata. Outputs: policy assertions. Errors: assertion failure."""
        lanes = {"qwen4_local": {"owner_only": True}, "qwen_web": {}, "muse": {}}
        profile = {"kind": "kid", "allowlist": ["qwen4_local", "qwen_web"]}
        self.assertEqual(decide("Summarize", lanes, profile, NOW)["candidates"], ["qwen_web"])
        self.assertIsNone(decide("Summarize", lanes, "kid", NOW)["chosen"])
        with self.assertRaises(ValueError):
            decide("Summarize", lanes, {"kind": "kid", "allowlist": "qwen_web"}, NOW)

    def test_1_unavailable_lanes_are_skipped(self) -> None:
        """Inputs: lane cooldown and quota status. Outputs: policy assertions. Errors: assertion failure."""
        lanes = {
            "qwen4_local": {"cooldown": True}, "qwen_web": {"out_of_quota": True},
            "opencode_nvidia": {"status": "cooldown"}, "opencode_groq": {"status": "out_of_quota"},
            "muse": {},
        }
        self.assertEqual(decide("Summarize", lanes, "owner", NOW)["candidates"], ["muse"])
        self.assertIsNone(decide("Summarize", {"qwen_web": lanes["qwen_web"]}, "owner", NOW)["chosen"])

    def test_1_protected_work_requires_codex(self) -> None:
        """Inputs: workflow, runner and secret paths. Outputs: policy assertions. Errors: assertion failure."""
        for path in (".github/workflows/example.yml", "ops/runner_config.py", "infra/secrets.json"):
            with self.subTest(path=path):
                task = {"text": "Update settings", "paths": [path]}
                self.assertEqual(decide(task, None, "owner", NOW)["candidates"], ["codex"])
                self.assertIsNone(decide(task, {"qwen_web": {}}, "owner", NOW)["chosen"])
        self.assertIsNone(decide("Rotate secrets", {"codex": {"cooldown": True}}, "owner", NOW)["chosen"])

    def test_1_cheapest_lane_passing_capabilities_and_context(self) -> None:
        """Inputs: tasks with capability and context requirements. Outputs: policy assertions. Errors: assertion failure."""
        self.assertEqual(decide("abcd", None, "owner", NOW)["est_tokens"], 1)
        self.assertEqual(decide("Summarize", None, "owner", NOW)["chosen"], "qwen4_local")
        task = {"text": "Look up a recipe", "needs_research": True, "needs_code": True}
        self.assertEqual(decide(task, None, "owner", NOW)["chosen"], "qwen_web")
        self.assertIsNone(decide(task, {"qwen4_local": {}}, "owner", NOW)["chosen"])
        self.assertEqual(decide("a" * 16385, None, "owner", NOW)["chosen"], "qwen_web")

    def test_1_escalates_to_next_eligible_cost_tier(self) -> None:
        """Inputs: a lane catalog and failed lane histories. Outputs: policy assertions. Errors: assertion failure."""
        lanes = {"opencode_groq": {}, "opencode_nvidia": {}, "muse": {}, "codex": {}}
        task = "Summarize"
        result = decide(task, lanes, "owner", NOW, failed_lanes=["opencode_groq"])
        self.assertEqual(result["candidates"], ["muse", "codex"])
        self.assertEqual(result["chosen"], "muse")
        self.assertEqual(result["reason"], "escalated")
        result = decide(task, lanes, "owner", NOW, failed_lanes=["opencode_groq", "muse"])
        self.assertEqual(result["chosen"], "codex")
        self.assertIsNone(decide(task, lanes, "owner", NOW, failed_lanes=["codex"])["chosen"])
        with self.assertRaises(ValueError):
            decide(task, lanes, "owner", NOW, failed_lanes=["unknown"])

    def test_2_log_is_one_line_and_omits_full_text(self) -> None:
        """Inputs: long and short synthetic tasks and a routing decision. Outputs: policy assertions. Errors: assertion failure."""
        task = ("Example description\né" * 12) + " OMITTED TAIL"
        decision = decide(task, None, "owner", NOW)
        line = record_decision(task, decision, NOW)
        self.assertEqual(line.count("\n"), 1)
        record = json.loads(line)
        self.assertEqual(record, {
            "time": "2026-12-17T05:13:00Z",
            "task_sha256": hashlib.sha256(task.encode("utf-8")).hexdigest(),
            "task_length": len(task),
            "task_preview": task[:160],
            "candidates": decision["candidates"],
            "chosen": decision["chosen"],
            "reason": decision["reason"],
        })
        self.assertNotIn("OMITTED TAIL", line)
        short_task = "unique short task"
        self.assertNotIn(short_task, record_decision(short_task, decision, NOW))


if __name__ == "__main__":
    unittest.main()
