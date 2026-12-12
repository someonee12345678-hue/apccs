"""Offline reader, privacy and usage receipts.

Inputs: temporary fixtures. Outputs: unittest results. Errors: failed assertions.
"""
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from apccs_q1_part3 import _b31_write_atomic as atomic_replace
from unittest.mock import Mock, patch

import apccs2_bulk_reader as reader


class BulkTests(unittest.TestCase):
    def _prepare(self):
        print("Canary check: T = W -> compass")

        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}, clear=True))
        self.file = self.root / "module.py"
        atomic_replace(self.file, "# Heading\ndef find():\n    return 4")
        self.reply = json.dumps(dict(answer="Four", findings=["module.py lines 2-3"], not_sure="None"))
        self.send = Mock(return_value=(self.reply, 50, 10))

    def _ask(self):
        return reader.bulk_read("find", [self.file], transport=self.send)

    def test_3_worker_cache_and_usage(self) -> None:
        """Inputs: fixtures. Outputs: checks cache invalidation and receipts. Errors: assertion failures."""
        self._prepare()
        os.environ["GEMINI_API_KEY"] = "dummy"
        answer = self._ask()
        self.assertIn("2-3 (" + reader.LABEL + ")", answer)
        self.assertEqual(answer, self._ask())
        self.send.assert_called_once()
        lane, _, prompt, temp = self.send.call_args.args
        self.assertEqual((lane, temp), ("gemini", 0.2))
        self.assertIn(f'<file path="{self.file}">', prompt)
        self.assertIn("2: def find()", prompt)
        with closing(reader.gemini.open_sqlite_file(self.root / ".apccs/shunt/cache.sqlite")) as db:
            notes = [json.loads(row[0]) for row in db.execute("SELECT note FROM ub_events ORDER BY event_id")]
        self.assertEqual([n["worker"] for n in notes], ["gemini", "cache"])
        self.assertEqual(notes[0]["tokens_in"], 50)
        self.assertEqual(notes[0]["claude_tokens_saved"], (len(self.file.read_text()) - len(answer))/4)
        atomic_replace(self.file, "changed")
        self._ask()
        self.assertEqual(self.send.call_count, 2)

    def test_3_errors_fall_through(self) -> None:
        """Inputs: fixtures. Outputs: checks worker order on failure. Errors: assertion failures."""
        self._prepare()
        for lane in ("GEMINI", "GROQ", "NVIDIA"):
            os.environ[lane + "_API_KEY"] = "dummy"
        self.send.side_effect = [OSError("dummy"), ("invalid", 1, 2), (self.reply, 50, 10)]
        self.assertIn("Four", self._ask())
        self.assertEqual([call.args[0] for call in self.send.call_args_list], ["gemini", "groq", "nvidia"])

    def test_3_harness_bulk_free_only(self) -> None:
        """Inputs: fixtures. Outputs: checks free Gemini sampling and paid refusal. Errors: assertion failures."""
        self._prepare()
        os.environ["GEMINI_API_KEY"] = "dummy"
        fake = Mock()
        fake.generate.return_value = reader.gemini.NormalizedResponse(
            self.reply, "STOP", None, {"prompt_tokens": 50, "output_tokens": 10})
        with patch.object(reader.gemini, "DEFAULT_OUTPUT", self.root), patch.object(
                reader.gemini, "GenerateContentTransport", return_value=fake):
            self.assertIn("Four", reader.bulk_read("find", [self.file]))
            request = fake.generate.call_args.args[0]
            self.assertEqual(request.model, reader.gemini.load_config().chain("bulk")[0].name)
            self.assertEqual(request.sampling, {"temperature": 0.2})
            with patch.object(reader.gemini, "load_config", return_value=Mock(tier="paid")):
                self.assertIn("Local outline", reader.bulk_read("new", [self.file]))
            fake.generate.assert_called_once()

    def test_3_no_keys(self) -> None:
        """Inputs: fixtures. Outputs: checks offline outline and blank input rejection. Errors: assertion failures."""
        self._prepare()
        self.assertIn("def find()", self._ask())
        self.send.assert_not_called()
        with self.assertRaises(ValueError):
            reader.bulk_read(" ", [self.file])

    def test_3_private_mixed_input(self) -> None:
        """Inputs: fixtures. Outputs: checks mixed private paths and aliases. Errors: assertion failures."""
        self._prepare()
        os.environ["GROQ_API_KEY"] = "dummy"
        for name in ("cases", "legal", ".env", "keys.json"):
            path = self.root / name
            atomic_replace(path, "# dummy")
            alias = self.root / (name + ".link")
            alias.symlink_to(path)
            for target in (path, alias):
                output = reader.bulk_read("find", [self.file, target], transport=self.send)
                self.assertIn("Local outline", output)
                self.assertNotIn("dummy", output)
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
