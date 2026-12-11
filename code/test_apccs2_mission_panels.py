"""Inputs: fake panel modules and live routes. Outputs: test results. Errors: failed assertions."""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import apccs2_panels
import apccs_mission_server as mission


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


class MissionPanelsTests(unittest.TestCase):
    def config(self) -> dict:
        """Inputs: none. Outputs: isolated sample server settings. Errors: none."""
        config = dict.fromkeys(mission.REQUIRED_CONFIG_TEXT, ROOT)
        return dict(config, commit_sha="a" * 40, test_status="Passed", profile="owner")

    def request(self, path: str, method: str = "GET", config: dict | None = None, **extra: object) -> dict:
        """Inputs: path, method and overrides. Outputs: HTTP response. Errors: none."""
        request = {"path": path, "method": method, "client_ip": "127.0.0.1",
                   "headers": {"Host": "localhost"}}
        return mission.handle_mission_request(config or self.config(), dict(request, **extra), NOW)

    def fake_panels(self) -> dict[str, apccs2_panels.Panel]:
        """Inputs: simulated modules. Outputs: discovered panels. Errors: assertion failures."""
        def available(ctx: dict) -> dict:
            """Inputs: panel context. Outputs: success marker. Errors: none."""
            return {"ready": True}

        def broken(ctx: dict) -> dict:
            """Inputs: panel context. Outputs: none. Errors: simulated data failure."""
            raise ValueError("internal error")

        def action(ctx: dict, name: str, payload: dict) -> dict:
            """Inputs: context, name and payload. Outputs: action echo. Errors: none."""
            return {"name": name, "payload": payload}

        alpha = SimpleNamespace(PANEL={"id": "alpha", "title": "Alpha", "order": 20}, data=available)
        zulu = SimpleNamespace(PANEL={"id": "zulu", "title": "Zulu", "order": 5}, data=broken, actions=action)
        names = [SimpleNamespace(name=name, ispkg=False) for name in ("alpha", "broken", "zulu")]
        with patch("apccs2_panels.pkgutil.iter_modules", return_value=names):
            with patch("apccs2_panels.pkgutil.resolve_name", side_effect=[alpha, ImportError(), zulu]):
                return apccs2_panels.load_panels(apccs2_panels)

    def test_discovers_panels_in_order_and_reports_import_failure(self) -> None:
        """Inputs: fake modules. Outputs: ordered descriptors and a load error. Errors: failed assertions."""
        with patch.object(mission, "_PANELS", self.fake_panels()):
            listing = self.request("/api/panels")
            self.assertEqual(listing["http_status"], 200)
            self.assertEqual(listing["body"], {"panels": [
                {"id": "zulu", "title": "Zulu", "order": 5},
                {"id": "alpha", "title": "Alpha", "order": 20},
                {"id": "broken", "title": "Broken", "order": 1000,
                 "error": "Panel could not be loaded."},
            ]})
            self.assertEqual(self.request("/api/panels/broken")["http_status"], 500)

    def test_broken_data_returns_error_and_http_server_keeps_answering(self) -> None:
        """Inputs: failing and healthy data callbacks. Outputs: HTTP replies. Errors: failed assertions."""
        with patch.object(mission, "_PANELS", self.fake_panels()):
            handler = Mock(command="GET", client_address=("127.0.0.1", 0),
                           headers={"Host": "localhost"})
            handler.path = "/api/panels/zulu"
            mission._answer_request(handler, self.config())
            self.assertEqual(handler.send_response.call_args.args, (500,))
            error = json.loads(handler.connection.sendall.call_args.args[0])
            self.assertEqual(error, {"error": "Panel could not complete the request."})

            handler.path = "/api/panels/alpha"
            mission._answer_request(handler, self.config())
            self.assertEqual(handler.send_response.call_args.args, (200,))
            self.assertEqual(json.loads(handler.connection.sendall.call_args.args[0]), {"ready": True})

    def test_sample_data_and_script(self) -> None:
        """Inputs: sample paths and invalid requests. Outputs: HTTP responses. Errors: failed assertions."""
        panel = {"id": "about-this-build", "title": "About this build", "order": 10}
        self.assertIn(panel, self.request("/api/panels")["body"]["panels"])
        self.assertEqual(self.request("/api/panels/about-this-build")["body"], {
            "commit": "a" * 40, "time": NOW.isoformat(), "tests": "Passed",
        })
        response = self.request("/panels/about-this-build.js")
        self.assertEqual(response["http_status"], 200)
        self.assertIn('register("about-this-build"', response["body"])
        self.assertEqual(self.request("/panels/../dashboard.js")["http_status"], 400)
        self.assertEqual(self.request("/api/panels/missing")["http_status"], 404)
        self.assertEqual(self.request("/api/panels", "POST")["http_status"], 405)
        self.assertEqual(self.request("/api/panels", headers={"Host": "example.com"})["http_status"], 403)

    def test_actions_require_owner_session_and_valid_body(self) -> None:
        """Inputs: action and session variants. Outputs: acceptance or refusal. Errors: failed assertions."""
        with patch.object(mission, "_PANELS", self.fake_panels()):
            path = "/api/panels/zulu"
            self.assertEqual(self.request(path, "POST")["http_status"], 403)
            config = self.config()
            screens = mission.MissionScreens(config)
            config["screens"] = screens
            headers = {"Host": "localhost", "X-Mission-Session": screens.issue_session(NOW)}
            self.assertEqual(self.request(path, "POST", config=config, headers=headers, body="[]")["http_status"], 400)
            body = {"name": "sample", "payload": {"example": True}}
            self.assertEqual(self.request(path, "POST", config=config, headers=headers, body=json.dumps(body))["body"], body)
            config["profile"] = "kid"
            self.assertEqual(self.request(path, "POST", config=config, headers=headers)["http_status"], 403)

    def test_agents_directs_future_panels_to_the_plugin_folders(self) -> None:
        """Inputs: AGENTS.md. Outputs: policy line verification. Errors: failed assertions."""
        line = ("New Mission Control features go in code/apccs2_panels/ and web/mission_panels/ "
                "— do not append to apccs_mission_server.py or dashboard.js.")
        self.assertIn(line, (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines())

    def test_panel_scripts_use_sibling_of_configured_web_dir(self) -> None:
        """Inputs: custom asset directory and its sibling. Outputs: missing and served script."""
        with TemporaryDirectory() as directory:
            web = Path(directory) / "custom"
            legacy_folder = web / "panels"
            legacy_folder.mkdir(parents=True)
            name = "about-this-build.js"
            (legacy_folder / name).write_text("// legacy location", encoding="utf-8")
            config = dict(self.config(), web_dir=web)
            path = "/panels/" + name
            self.assertEqual(self.request(path, config=config)["http_status"], 404)

            sibling = web.with_name("mission_panels")
            sibling.mkdir()
            (sibling / name).write_text("// sibling location", encoding="utf-8")
            response = self.request(path, config=config)
            self.assertEqual(response["http_status"], 200)
            self.assertEqual(response["body"], "// sibling location")


if __name__ == "__main__":
    unittest.main()
