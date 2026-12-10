"""Exercise setup and prior-art requests.

Inputs: temporary phone files, synthetic requests and a fake CLI.
Outputs: unittest results. Errors: failed assertions or fixture setup errors.
"""

from contextlib import chdir
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from apccs_mission_server import _answer_request


ROOT = Path(__file__).resolve().parents[1]


class ControlPanelBatch3Tests(unittest.TestCase):
    def test_cp1_fresh_phone_check_is_read_only(self) -> None:
        """Inputs: empty and configured fake homes. Outputs: checks for both. Errors: assertions."""
        print("Canary check: Control panel batch 3")
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            commands = home / "bin"
            commands.mkdir()
            with chdir(commands):
                Path("signed_out.txt").write_text(
                    '#!/bin/sh\n[ "$*" = "auth status --hostname github.com" ] || exit 99\nexit 1\n',
                    encoding="utf-8",
                )
                Path("packages.txt").write_text("#!/bin/sh\nprintf 'package:example.other\\n'\n", encoding="utf-8")
                Path("mutation.txt").write_text('#!/bin/sh\ntouch "$HOME/changed"\n', encoding="utf-8")
                for fixture in commands.glob("*.txt"):
                    fixture.chmod(0o755)
                Path("gh").symlink_to("signed_out.txt")
                Path("pm").symlink_to("packages.txt")
                Path("pkg").symlink_to("mutation.txt")
                Path("git").symlink_to("mutation.txt")

            def _check() -> str:
                return subprocess.run(
                    ["sh", str(ROOT / "scripts" / "termux_setup_panel.sh"), "--check"],
                    env=dict(os.environ, HOME=folder, PATH=f"{commands}:/usr/bin:/bin"),
                    capture_output=True, text=True, check=True,
                ).stdout

            before = sorted(home.rglob("*"))
            output = _check()
            for missing in ("repos/apccs", "repos/Opencode-", "gh sign-in", "Folder Agent",
                            "llm-qwen4", "Phone runner"):
                self.assertIn(missing, output)
            self.assertEqual(sorted(home.rglob("*")), before)

            for repo in ("apccs", "Opencode-"):
                (home / "repos" / repo / ".git").mkdir(parents=True)
            (home / "llm-qwen4").mkdir()
            (home / "llm-qwen4" / "example.gguf").touch()
            runner = home / "deepseek-github-bridge"
            runner.mkdir()
            (runner / "bridge.py").touch()
            with chdir(commands):
                Path("signed_out.txt").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                Path("packages.txt").write_text(
                    "#!/bin/sh\nprintf 'package:example.folderagent\\n'\n", encoding="utf-8",
                )
            output = _check()
            for found in ("repos/", "gh sign-in", "Folder Agent", "llm-qwen4", "Phone runner"):
                self.assertNotIn(found, output)

    def test_cp1_rejects_unknown_setup_option(self) -> None:
        """Inputs: invalid flag. Outputs: usage and exit code 2. Errors: assertions."""
        result = subprocess.run(
            ["sh", str(ROOT / "scripts" / "termux_setup_panel.sh"), "--wrong"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Usage:", result.stderr)

    def test_prior_art_endpoint_runs_fake_tool_and_refuses_bad_requests(self) -> None:
        """Inputs: local and rejected HTTP requests. Outputs: cards or errors. Errors: assertions."""
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"HOME": folder}):
            scratch = Path(folder)
            config = dict(repo_root=ROOT, status_path=scratch / "status.jsonl",
                          chain_path=scratch / "chain.jsonl", github_cache_path=scratch / "github.json")

            def _request(method: str, path: str, body: bytes = b"", **headers: str) -> tuple[int, bytes]:
                handler = Mock()
                handler.client_address = ("127.0.0.1", 12345)
                handler.rfile = BytesIO(body)
                handler.command = method
                handler.path = path
                handler.headers = {"Host": "127.0.0.1:8765", "Content-Length": str(len(body)), **headers}
                _answer_request(handler, config)
                return handler.send_response.call_args.args[0], handler.connection.sendall.call_args.args[0]

            def _post(query: str, **headers: str) -> tuple[int, dict]:
                status, body = _request(
                    "POST", "/api/mission/prior-art", json.dumps({"text": query}).encode(),
                    **{"Content-Type": "application/json", **headers},
                )
                return status, json.loads(body)

            self.assertEqual(_post("Example"), (503, {"reason": "tool not installed yet"}))
            self.assertEqual(_post("  ")[0], 400)
            self.assertEqual(_post("--help")[0], 400)
            self.assertEqual(_post("Example", Origin="https://example.org")[0], 403)
            self.assertEqual(_post("Example", Host="example.org")[0], 403)
            status, page = _request("GET", "/prior-art.html")
            self.assertEqual(status, 200)
            self.assertIn(b"Has this been made before?", page)

            tool_dir = scratch / "repos" / "Opencode-" / "tools" / "prior_art"
            tool_dir.mkdir(parents=True)
            with chdir(tool_dir):
                Path("check.py").write_text(
                    'import json, sys\n'
                    'assert sys.argv[2:] == ["--json"]\n'
                    'print(json.dumps({"results": [{"title": sys.argv[1], "url": "https://example.org"},'
                    '{"title": "Skip", "url": "javascript:alert(1)"}]}))\n',
                    encoding="utf-8",
                )
            idea = 'An idea with "quotes" and $(literal)'
            self.assertEqual(_post(idea), (200, {"results": [
                {"title": idea, "url": "https://example.org", "description": ""},
            ]}))
            with chdir(tool_dir):
                Path("check.py").write_text('print("bad JSON")\n', encoding="utf-8")
            self.assertEqual(_post("Example")[0], 502)


if __name__ == "__main__":
    unittest.main()
