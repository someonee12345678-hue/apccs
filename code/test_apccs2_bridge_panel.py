"""PB-3 read-only panel tests.

Inputs: synthetic evidence. Outputs: unittest results. Errors: assertion failures."""

from contextlib import chdir
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import urlopen

import apccs2_bridge_panel as bp


class ApccsBridgePanelTests(unittest.TestCase):

    def prepare(self) -> None:
        """Inputs: synthetic records. Outputs: temporary panel configuration. Errors: fixture creation failures."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(chdir(folder.name))
        self.path = Path("status.json")
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(conn.close)
        self.config = {"repo_root": folder.name, "bridge_status_file": self.path.name,
                       "port": 8766, "conn": conn,
                       "install": {"project_id": "demo", "version": "1", "paths": []}}
        self.record = {
            "route": {"provider": "DeepSeek", "queue_repo": "demo/queue", "checked_on": "2026-12-01"},
            "jobs": [{"title": "task", "open": True, "comments": [{"time": "then",
                      "body": "Failed <script>\n<!-- phone-bridge:1:failed:abc -->"}]},
                     {"title": "next", "open": False, "comments": [{"time": "now",
                      "body": "https://github.com/demo/app/pull/2 <!-- deepseek-phone-bridge-code-result:2:abc -->"}]}],
            "reviews": [{"repo": "apccs", "pr": 2, "builder": "deepseek", "stage": "before merge"}]}
        Path("status.json").write_text(json.dumps(self.record), encoding="utf-8")
        self.request = {"method": "GET", "path": "/bridge.html", "client_ip": "127.0.0.1",
                        "headers": {"Host": "127.0.0.1:8766"}, "body": None}


    def test_pb_3_01_snapshot(self) -> None:
        """Inputs: bridge fixture. Outputs: snapshot assertions. Errors: unexpected results fail the test."""
        print("Canary check: BRIDGE = PAGE -> read only")
        self.prepare()
        data = bp.bridge_page_data(self.config)
        self.assertEqual(data["route"]["provider"], "DeepSeek")
        self.assertEqual(data["last_job"]["state"], "pull request created")
        self.assertIn("<script>", data["last_error"]["detail"])
        self.assertEqual(data["reviews"][0]["reviewer"], "codex")
        self.assertEqual(self.path.read_text(), json.dumps(self.record))
        self.assertEqual(bp.bridge_page_data({})["status"], "NOT CHECKED")
        self.config["bridge_status_file"] = "missing"
        self.assertEqual(bp.bridge_page_data(self.config)["reason"], "no bridge status file")

    def test_pb_3_01_errors(self) -> None:
        """Inputs: bridge fixture. Outputs: errors assertions. Errors: unexpected results fail the test."""
        self.prepare()
        for value in ("{", "[]", "{}"):
            Path("status.json").write_text(value, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "BP_BAD_FILE"):
                bp.bridge_page_data(self.config)
        for key, field, prefix in (("route", "provider", "BR_"), ("reviews", "stage", "RR_")):
            row = self.record[key] if key == "route" else self.record[key][0]
            with patch.dict(row, {field: "invalid"}):
                Path("status.json").write_text(json.dumps(self.record), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, prefix):
                    bp.bridge_page_data(self.config)
        self.config["bridge_status_file"] = "../outside"
        with self.assertRaisesRegex(ValueError, "BP_BAD_CONFIG"):
            bp.bridge_page_data(self.config)

    def test_pb_3_02_escape(self) -> None:
        """Inputs: bridge fixture. Outputs: escape assertions. Errors: unexpected results fail the test."""
        self.prepare()
        data = bp.bridge_page_data(self.config)
        data["reviews"].append({"status": "AUDIT PENDING", "reason": "a & b"})
        page = bp.bridge_page_html(data)
        for value in ("&lt;script&gt;", "AUDIT PENDING", "a &amp; b", "ROUTED", "codex",
                      'href="https://github.com/demo/app/pull/2"', "[DeepSeek-Code]", "now", *bp.NOTES):
            self.assertIn(value, page)
        self.assertNotIn("<script", page)

    def test_pb_3_02_invalid(self) -> None:
        """Inputs: bridge fixture. Outputs: invalid assertions. Errors: unexpected results fail the test."""
        self.prepare()
        data = bp.bridge_page_data(self.config)
        data["last_job"]["pr_link"] = "javascript:bad"
        for invalid in ({}, None, data):
            with self.assertRaisesRegex(ValueError, "BP_BAD_DATA"):
                bp.bridge_page_html(invalid)

    def test_pb_3_03_routes(self) -> None:
        """Inputs: bridge fixture. Outputs: routes assertions. Errors: unexpected results fail the test."""
        self.prepare()
        page = bp.handle_bridge_request(self.config, self.request)
        self.assertEqual(page["headers"]["Content-Security-Policy"], bp.panel.CSP_LINE)
        self.assertEqual(page["headers"]["Content-Type"], "text/html; charset=utf-8")
        for path in ("/bridge.html", "/api/bridge/status"):
            request = dict(self.request, path=path, method="DELETE")
            self.assertEqual(bp.handle_bridge_request(self.config, request),
                             bp.offline.handle_offline_request(self.config, request))
            request.update(method="POST", body=b"{}", headers={"Host": "127.0.0.1:8766",
                                                               "Content-Type": "application/json"})
            reply = bp.handle_bridge_request(self.config, request)
            self.assertEqual(reply["http_status"], 405)
            self.assertEqual(reply["headers"]["Allow"], "GET")

    def test_pb_3_03_preserves_door(self) -> None:
        """Inputs: bridge fixture. Outputs: preserves door assertions. Errors: unexpected results fail the test."""
        self.prepare()
        self.assertEqual(bp.handle_bridge_request(self.config, dict(self.request, headers={"Host": "bad"}))
                         ["http_status"], 403)
        reply = {"http_status": 404, "body": "specific"}
        with patch.object(bp.offline, "handle_offline_request", return_value=reply):
            self.assertIs(bp.handle_bridge_request(self.config, self.request), reply)
        Path("status.json").write_text("bad", encoding="utf-8")
        result = bp.handle_bridge_request(self.config, self.request)
        self.assertEqual(result["http_status"], 500)
        self.assertEqual(result["body"], {"status": "ERROR", "reason": "internal error"})

    def test_pb_3_04_local(self) -> None:
        """Inputs: bridge fixture. Outputs: local assertions. Errors: unexpected results fail the test."""
        self.prepare()
        ready = threading.Event()
        worker = threading.Thread(target=bp.run_bridge_server, args=(self.config, "127.0.0.1", 0, ready),
                                  daemon=True)
        worker.start()
        self.assertTrue(ready.wait(5))
        try:
            url = f"http://127.0.0.1:{ready.server_port}"
            with urlopen(url + "/bridge.html", timeout=5) as response:
                self.assertIn(b"Phone chat bridge", response.read())
            with urlopen(url + "/api/bridge/status", timeout=5) as response:
                self.assertEqual(json.load(response), bp.bridge_page_data(self.config))
        finally:
            ready.server.shutdown()
            worker.join(5)
        self.assertFalse(worker.is_alive())

    def test_pb_3_04_refusal(self) -> None:
        """Inputs: bridge fixture. Outputs: refusal assertions. Errors: unexpected results fail the test."""
        self.prepare()
        with patch.object(bp, "ThreadingHTTPServer") as server:
            for config, host, port, error in ((self.config, "0.0.0.0", 0, "HOST_REFUSED"),
                                              (self.config, "localhost", 65536, "BAD_PORT"),
                                              ({}, "localhost", 0, "BAD_CONFIG")):
                with self.assertRaisesRegex(ValueError, "BP_" + error):
                    bp.run_bridge_server(config, host, port)
            server.assert_not_called()

    def test_pb_3_05_scan(self) -> None:
        """Inputs: bridge fixture. Outputs: scan assertions. Errors: unexpected results fail the test."""
        self.prepare()
        texts = {"source": Path(bp.__file__).read_text(), "page": bp.bridge_page_html(bp.bridge_page_data(self.config))}
        self.assertEqual(bp.bridge_secret_check(texts)["status"], "PASS")
        texts.update(first="ghp_", second="http.client")
        self.assertEqual(bp.bridge_secret_check(texts), {"status": "FAIL", "failed": ["first", "second"]})

    def test_pb_3_05_invalid(self) -> None:
        """Inputs: bridge fixture. Outputs: invalid assertions. Errors: unexpected results fail the test."""
        self.prepare()
        for invalid in ([], {1: "value"}, {"name": None}):
            with self.assertRaisesRegex(ValueError, "BP_BAD_TEXTS"):
                bp.bridge_secret_check(invalid)


if __name__ == "__main__":
    unittest.main()
