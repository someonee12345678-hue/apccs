"""Offline hook policy and wire-format tests.

Inputs: temporary fixtures. Outputs: unittest results. Errors: failed assertions.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from apccs_q1_part3 import _b31_write_atomic as atomic_replace
from unittest.mock import patch

import apccs2_shunt as shunt


class ShuntTests(unittest.TestCase):
    def _prepare(self):
        print("Canary check: T = W -> compass")

        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, APCCS_SHUNT="on"))
        atomic_replace((self.root / "big.md"), "a\n" * 350 + "end")
        atomic_replace((self.root / "small.md"), "a\n" * 350)

    def test_2_read_boundaries(self) -> None:
        """Inputs: fixtures. Outputs: checks line thresholds and media exemptions. Errors: assertion failures."""
        self._prepare()
        data = {"file_path": "big.md"}
        allow, reason = shunt.decide("Read", data, self.root)
        self.assertFalse(allow)
        self.assertIn("351 lines", reason)
        for change in ({"offset": 2, "limit": 300}, {"limit": 2}, {"file_path": "small.md"},
                       {"file_path": "missing"}):
            self.assertTrue(shunt.decide("Read", data | change, self.root)[0])
        self.assertFalse(shunt.decide("Read", data | {"limit": 301}, self.root)[0])
        atomic_replace((self.root / "big.pdf"), b"x\n" * 400)
        self.assertTrue(shunt.decide("Read", {"file_path": "big.pdf"}, self.root)[0])

    def test_2_shell(self) -> None:
        """Inputs: fixtures. Outputs: checks shell ranges and unknown commands. Errors: assertion failures."""
        self._prepare()
        for cmd in ("cat", "less", "more", "nl", "sed -n '1,$p'", "tail -301", "head -n 301"):
            self.assertFalse(shunt.decide("Bash", {"command": cmd + " big.md"}, self.root)[0], cmd)
        for cmd in ("head -n 50 big.md", "grep a big.md", "unknown big.md", "cat big.md |wc",
                    "cat big.md|grep end", "cat big.md >copy", "sed -n '2,301p' big.md", "cat '"):
            self.assertTrue(shunt.decide("Bash", {"command": cmd}, self.root)[0], cmd)

    def test_2_git_uses_blob_size(self) -> None:
        """Inputs: fixtures. Outputs: checks revision size and missing blobs. Errors: assertion failures."""
        self._prepare()
        data = {"command": "git show HEAD:small.md"}
        with patch("apccs2_shunt.subprocess.check_output", return_value=b"x\n" * 351) as git:
            self.assertFalse(shunt.decide("Bash", data, self.root)[0])
            self.assertEqual(git.call_args.args[0][-1], "HEAD:small.md")
            git.side_effect = OSError
            self.assertTrue(shunt.decide("Bash", data, self.root)[0])

    def test_2_switches(self) -> None:
        """Inputs: fixtures. Outputs: checks both bypass switches. Errors: assertion failures."""
        self._prepare()
        data = {"command": "cat big.md"}
        with patch.dict(os.environ, APCCS_SHUNT="off"):
            self.assertTrue(shunt.decide("Bash", data, self.root)[0])
        config = self.root / "config"
        atomic_replace(config, json.dumps(dict(json.loads(shunt.CONFIG.read_text()), enabled=False)))
        with patch.object(shunt, "CONFIG", config):
            self.assertTrue(shunt.decide("Bash", data, self.root)[0])

    def test_1_wire(self) -> None:
        """Inputs: fixtures. Outputs: checks hook JSON and silent allowance. Errors: assertion failures."""
        self._prepare()
        hook = shunt.CONFIG.parents[1] / "scripts/claude_shunt_hook.py"
        for name in ("big.md", "small.md"):
            event = dict(tool_name="Read", tool_input=dict(file_path=name), cwd=str(self.root))
            out = subprocess.check_output([sys.executable, str(hook)], input=json.dumps(event), text=True)
            if name == "big.md":
                decision = json.loads(out)["hookSpecificOutput"]
                self.assertEqual(decision["permissionDecision"], "deny")
                self.assertIn("bulk_read.py", decision["permissionDecisionReason"])
            else:
                self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
