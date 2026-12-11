"""Tests for Batch MC-A3: Mission Control local server and phone start.

Inputs: made-up chain, status and GitHub reply files in temporary folders, the real web/mission
folder and the real scripts/termux_start_mission.sh; a server on 127.0.0.1 with a free port.
Outputs: real normal and bad-input assertions for MC-A301 to MC-A305.
Errors: any broken assertion makes this standalone suite exit non-zero.
"""

import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

import apccs_mission_server as server_module
from apccs_logs import append_and_verify_log_v2_chain, build_eight_line_log_v2_record
from apccs_mcp import handle_apccs_mcp_request
from apccs_mission_server import (
    build_github_cache,
    check_github_cache,
    check_phone_script,
    handle_mission_request,
    list_open_pr_numbers,
    run_mission_server,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_WEB_DIR = REPO_ROOT / "web" / "mission"
REAL_SCRIPT = REPO_ROOT / "scripts" / "termux_start_mission.sh"
NOW = datetime(2026, 11, 8, 17, 20, 0, tzinfo=timezone.utc)
FETCHED = "2026-11-08T17:17:00+00:00"
AGENT_MAP = {"builder-claude": "Claude", "gem-bot": "Gemini"}
SIX_FILES = ("index.html", "app.js", "style.css", "manifest.webmanifest", "sw.js", "icon.svg")

PULLS_REPLY = json.dumps([
    {"number": 8, "title": "Made-up open batch", "state": "open", "created_at": "2026-11-08T17:00:00Z",
     "merged_at": None, "user": {"login": "builder-claude", "id": 1, "email": "person@example.com"},
     "head": {"ref": "batch/ZZ2", "sha": "abc"}, "_links": {"self": {"href": "x"}}, "body": "private text"},
    {"number": 7, "title": "Made-up merged batch", "state": "closed", "created_at": "2026-11-08T16:00:00Z",
     "merged_at": "2026-11-08T16:50:00Z", "user": {"login": "builder-claude"}, "head": {"ref": "batch/ZZ1"}},
])
REVIEWS_REPLY = json.dumps([
    {"user": {"login": "gem-bot"}, "state": "APPROVED", "submitted_at": "2026-11-08T17:10:00Z", "body": "ok"},
    {"user": {"login": "gem-bot"}, "state": "PENDING", "submitted_at": None},
])


def _record(identifier: str, ask: str) -> str:
    """Inputs: made-up ID and ASK text. Outputs: an eight-line Log v2 record. Errors: ValueError."""
    return build_eight_line_log_v2_record({
        "ID": identifier, "ASK": ask, "DID": "Made-up work", "RESULT": "G", "CHANGED": "None",
        "SOURCE": "Made-up fixture", "OPEN": "None", "NEXT": "Nothing",
    })


@contextlib.contextmanager
def _made_up_config(with_cache: bool = True):
    """Inputs: whether to write a GitHub cache. Outputs: (config, scratch folder) in a temporary folder.

    Errors: OSError. The working folder moves into the temporary folder while the block runs, so
    every write uses a literal relative path; the folder is removed and the old one restored.
    """
    before = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="apccs_mission_server_") as scratch:
        os.chdir(scratch)
        try:
            append_and_verify_log_v2_chain("chain.jsonl", _record("20261108-0100-CL", "Build made-up batch"))
            with open("status.jsonl", "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"kind": "batch", "batch_id": "ZZ1", "state": "DONE", "holder": "Claude",
                                         "time": "2026-11-08T16:55:00+00:00"}) + "\n")
            if with_cache:
                cache = build_github_cache(PULLS_REPLY, {8: REVIEWS_REPLY}, FETCHED)
                with open("cache.json", "w", encoding="utf-8") as handle:
                    json.dump(cache, handle)
            copy = Path(scratch) / "mission"
            shutil.copytree(REAL_WEB_DIR, copy)
            config = {"repo_root": str(REPO_ROOT), "status_path": str(Path(scratch) / "status.jsonl"),
                      "chain_path": str(Path(scratch) / "chain.jsonl"),
                      "github_cache_path": str(Path(scratch) / "cache.json"),
                      "agent_map": AGENT_MAP, "web_dir": str(copy), "commit_sha": "abc1234",
                      "code_version": "mc-a3-test", "rate_state": {}}
            yield config, Path(scratch)
        finally:
            os.chdir(before)


def _get(path: str, method: str = "GET", **extra) -> dict:
    """Inputs: a path, a method and extra request fields. Outputs: a request dictionary. Errors: none."""
    return {"path": path, "method": method, "client_ip": "127.0.0.1", "headers": {}, **extra}


def _tree_fingerprint(folder: Path) -> str:
    """Inputs: a folder. Outputs: one SHA-256 over every file name and content in it. Errors: OSError."""
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        digest.update(str(path.relative_to(folder)).encode("utf-8"))
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


class ApccsBatchMCA3Tests(unittest.TestCase):
    """Inputs: made-up sources and a localhost server. Outputs: MC-A301 to MC-A305 evidence. Errors: assertions."""

    print("Canary check: MISSION = LOCALHOST -> phone")

    def test_mca301_01_serves_page_snapshot_and_mcp_door(self) -> None:
        """Inputs: GETs for the page, each file, the snapshot and the MCP door. Outputs: right answers. Errors: assertions."""
        with _made_up_config() as (config, _scratch):
            page = handle_mission_request(config, _get("/"), NOW)
            self.assertEqual(page["http_status"], 200)
            self.assertTrue(page["headers"]["Content-Type"].startswith("text/html"))
            self.assertIn("Mission control", page["body"])
            for name in SIX_FILES:
                answer = handle_mission_request(config, _get("/" + name), NOW)
                self.assertEqual(answer["http_status"], 200, name)
                self.assertEqual(answer["body"], (REAL_WEB_DIR / name).read_text(encoding="utf-8"))
                self.assertEqual(answer["headers"]["Content-Type"], server_module.CONTENT_TYPES[name])
            snapshot = handle_mission_request(config, _get("/api/mission/snapshot"), NOW)
            self.assertEqual(snapshot["http_status"], 200)
            body = snapshot["body"]
            self.assertEqual(body["generated_at"], "2026-11-08T17:20:00Z")
            self.assertTrue(any(line.startswith("github cache FRESH (3 minutes old)")
                                for line in body["sources"]["warnings"]))
            self.assertEqual(body["sources"]["github_cache"], {"status": "FRESH", "age_minutes": 3})
            self.assertIn("PR-8", {event["ref"] for event in body["timeline"]["full"]})
            unsigned = {key: value for key, value in body.items() if key != "snapshot_sha256"}
            canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            self.assertEqual(body["snapshot_sha256"], hashlib.sha256(canonical.encode("utf-8")).hexdigest())
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            mcp_request = _get("/mcp", "POST", body=rpc)
            direct = handle_apccs_mcp_request(config["repo_root"], config["status_path"], config["chain_path"],
                                              mcp_request, {}, [], "abc1234", "mc-a3-test", {}, now=NOW)
            self.assertEqual(handle_mission_request(config, mcp_request, NOW), direct)
            self.assertEqual(direct["http_status"], 200)
            api_request = _get("/api/not_a_tool")
            self.assertEqual(handle_mission_request(config, api_request, NOW),
                             handle_apccs_mcp_request(config["repo_root"], config["status_path"],
                                                      config["chain_path"], api_request, {}, [], "abc1234",
                                                      "mc-a3-test", {}, now=NOW))

    def test_mca301_02_refuses_unsafe_paths_and_write_methods(self) -> None:
        """Inputs: unsafe paths, symlinks, other methods, bad config. Outputs: refusals, nothing changed. Errors: assertions."""
        with _made_up_config() as (config, scratch):
            before = _tree_fingerprint(REAL_WEB_DIR)
            for bad in ("/../AGENTS.md", "/..", "/a/../index.html", "//index.html", "/\\index.html",
                        "/%2e%2e/AGENTS.md", "/index.html\x00", "index.html", "/etc/passwd"):
                answer = handle_mission_request(config, _get(bad), NOW)
                self.assertIn(answer["http_status"], (400, 404), bad)
                self.assertEqual(answer["body"]["status"], "BLOCKED", bad)
            self.assertEqual(handle_mission_request(config, _get("/extra.txt"), NOW)["http_status"], 404)
            self.assertEqual(handle_mission_request(config, _get("/api/mission/other"), NOW)["http_status"], 404)
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                for path in ("/", "/app.js", "/api/mission/snapshot"):
                    answer = handle_mission_request(config, _get(path, method), NOW)
                    self.assertEqual(answer["http_status"], 405, (method, path))
            self.assertEqual(handle_mission_request(config, _get("/mcp", "GET"), NOW)["http_status"], 405)
            self.assertEqual(handle_mission_request(config, _get("/api/queue_status", "POST"), NOW)["http_status"], 405)
            outside = scratch / "outside.js"
            shutil.copyfile(REAL_WEB_DIR / "app.js", outside)
            (Path(config["web_dir"]) / "app.js").unlink()
            (Path(config["web_dir"]) / "app.js").symlink_to(outside)
            self.assertEqual(handle_mission_request(config, _get("/app.js"), NOW)["http_status"], 403)
            (Path(config["web_dir"]) / "app.js").unlink()
            self.assertEqual(handle_mission_request(config, _get("/app.js"), NOW)["http_status"], 404)
            self.assertEqual(handle_mission_request({}, _get("/"), NOW)["http_status"], 500)
            self.assertEqual(handle_mission_request(config, {"method": "GET"}, NOW)["http_status"], 400)
            self.assertEqual(handle_mission_request(config, _get("/"), datetime(2026, 11, 8, 1, 0))["http_status"], 400)
            broken = dict(config, chain_path=str(scratch / "nowhere.jsonl"))
            partial = handle_mission_request(broken, _get("/api/mission/snapshot"), NOW)
            self.assertEqual(partial["http_status"], 200)
            self.assertEqual(partial["body"]["sources"]["status"], "PARTIAL")
            self.assertEqual(before, _tree_fingerprint(REAL_WEB_DIR))
            self.assertEqual(
                {path.name for path in scratch.iterdir()},
                {"chain.jsonl", "status.jsonl", "cache.json", "mission", "outside.js"})

    def test_mca302_01_serves_snapshot_on_localhost(self) -> None:
        """Inputs: a server on 127.0.0.1 port 0. Outputs: page and snapshot over HTTP, clean shutdown. Errors: assertions."""
        with _made_up_config() as (config, _scratch):
            ready = threading.Event()
            thread = threading.Thread(target=run_mission_server, args=(config, "127.0.0.1", 0, ready), daemon=True)
            thread.start()
            try:
                self.assertTrue(ready.wait(10), "the server did not start")
                port = ready.server_port
                self.assertGreater(port, 0)
                self.assertEqual(ready.server.server_address[0], "127.0.0.1")
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                connection.request("GET", "/api/mission/snapshot")
                reply = connection.getresponse()
                snapshot = json.loads(reply.read().decode("utf-8"))
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.getheader("Content-Type"), "application/json")
                self.assertIn("snapshot_sha256", snapshot)
                self.assertIn("Claude", snapshot["agents"])
                connection.request("GET", "/")
                page = connection.getresponse()
                self.assertEqual(page.status, 200)
                self.assertIn("Mission control", page.read().decode("utf-8"))
                connection.request("POST", "/", body="x=1")
                refused = connection.getresponse()
                refused.read()
                self.assertEqual(refused.status, 405)
                connection.close()
            finally:
                if hasattr(ready, "server"):
                    ready.server.shutdown()
                thread.join(10)
            self.assertFalse(thread.is_alive())

    def test_mca302_02_refuses_network_host(self) -> None:
        """Inputs: hosts that would listen on a network, a bad port and a bad config. Outputs: ValueError. Errors: assertions."""
        with _made_up_config() as (config, _scratch):
            for host in ("0.0.0.0", "", "::", "192.168.1.20", "example.com", "127.0.0.2"):
                ready = threading.Event()
                with self.assertRaises(ValueError, msg=host) as caught:
                    run_mission_server(config, host, 0, ready)
                self.assertIn("HOST_REFUSED", str(caught.exception))
                self.assertFalse(ready.is_set())
            for port in (-1, 70000, "80", 1.5):
                with self.assertRaises(ValueError):
                    run_mission_server(config, "127.0.0.1", port)
            with self.assertRaises(ValueError):
                run_mission_server({"repo_root": "x"}, "localhost", 0)
            self.assertEqual(server_module.ALLOWED_HOSTS, ("127.0.0.1", "localhost"))

    def test_mca303_01_builds_cache_from_saved_replies(self) -> None:
        """Inputs: saved pulls and reviews replies. Outputs: the MC-A101 cache, only the named fields. Errors: assertions."""
        self.assertEqual(list_open_pr_numbers(PULLS_REPLY), [8])
        self.assertEqual(list_open_pr_numbers("[]"), [])
        cache = build_github_cache(PULLS_REPLY, {8: REVIEWS_REPLY}, "2026-11-08T09:17:00-08:00")
        self.assertEqual(cache["fetched_at"], "2026-11-08T17:17:00Z")
        self.assertEqual([pull["number"] for pull in cache["pulls"]], [8, 7])
        first, second = cache["pulls"]
        self.assertEqual(set(first), {"number", "title", "author", "state", "created_at", "merged_at",
                                      "head_ref", "reviews"})
        self.assertEqual((first["author"], first["head_ref"], first["merged_at"]), ("builder-claude", "batch/ZZ2", None))
        self.assertEqual(first["reviews"], [{"reviewer": "gem-bot", "state": "APPROVED",
                                             "submitted_at": "2026-11-08T17:10:00Z"}])
        self.assertEqual((second["merged_at"], second["reviews"]), ("2026-11-08T16:50:00Z", []))
        text = json.dumps(cache)
        for dropped in ("private text", "person@example.com", "_links", "sha", "email"):
            self.assertNotIn(dropped, text)
        as_list = build_github_cache(PULLS_REPLY, {"8": json.loads(REVIEWS_REPLY)}, NOW)
        self.assertEqual(as_list["pulls"][0]["reviews"], first["reviews"])

    def test_mca303_02_refuses_malformed_replies(self) -> None:
        """Inputs: broken replies and times. Outputs: ValueError each time. Errors: assertions."""
        good = json.loads(PULLS_REPLY)
        no_user = [dict(good[0])]
        del no_user[0]["user"]
        no_head = [dict(good[0], head={})]
        no_number = [dict(good[0], number="8")]
        no_title = [{key: value for key, value in good[0].items() if key != "title"}]
        for reply in ("not json", "{}", '{"a": 1}', json.dumps(no_user), json.dumps(no_head),
                      json.dumps(no_number), json.dumps(no_title), json.dumps(["x"]), None, 5):
            with self.assertRaises(ValueError, msg=str(reply)):
                build_github_cache(reply, {}, NOW)
        for bad_time in ("2026-11-08T17:17:00", "yesterday", None, 12):
            with self.assertRaises(ValueError, msg=str(bad_time)):
                build_github_cache(PULLS_REPLY, {}, bad_time)
        with self.assertRaises(ValueError):
            build_github_cache(PULLS_REPLY, [], NOW)
        for reviews in ("not json", "{}", json.dumps([{"state": "APPROVED"}]),
                        json.dumps([{"user": {"login": "gem-bot"}, "state": "APPROVED"}])):
            with self.assertRaises(ValueError, msg=reviews):
                build_github_cache(PULLS_REPLY, {8: reviews}, NOW)
        for reply in ("nope", "{}", json.dumps([{"number": 0}])):
            with self.assertRaises(ValueError):
                list_open_pr_numbers(reply)

    def test_mca304_01_fresh_and_stale_cache(self) -> None:
        """Inputs: caches 3, 10 and 25 minutes old. Outputs: FRESH or STALE with whole minutes. Errors: assertions."""
        with _made_up_config() as (config, _scratch):
            path = config["github_cache_path"]
            self.assertEqual(check_github_cache(path, NOW), {"status": "FRESH", "age_minutes": 3})
            self.assertEqual(check_github_cache(path, NOW + timedelta(minutes=7)),
                             {"status": "FRESH", "age_minutes": 10})
            self.assertEqual(check_github_cache(path, NOW + timedelta(minutes=22)),
                             {"status": "STALE", "age_minutes": 25})
            self.assertEqual(check_github_cache(path, NOW + timedelta(minutes=22), max_age_minutes=30),
                             {"status": "FRESH", "age_minutes": 25})
            self.assertEqual(check_github_cache(Path(path), NOW - timedelta(hours=1)),
                             {"status": "FRESH", "age_minutes": 0})

    def test_mca304_02_missing_or_bad_cache(self) -> None:
        """Inputs: missing and broken caches, naive time, bad limit. Outputs: MISSING, BAD or ValueError. Errors: assertions."""
        with _made_up_config(with_cache=False) as (config, scratch):
            path = config["github_cache_path"]
            self.assertEqual(check_github_cache(path, NOW), {"status": "MISSING", "age_minutes": None})
            for text in ("not json", "[]", "{}", '{"fetched_at": "2026-11-08T17:17:00"}', '{"fetched_at": 5}'):
                with open("cache.json", "w", encoding="utf-8") as handle:
                    handle.write(text)
                self.assertEqual(check_github_cache(path, NOW), {"status": "BAD", "age_minutes": None}, text)
            self.assertEqual(check_github_cache(scratch, NOW)["status"], "MISSING")
            with self.assertRaises(ValueError):
                check_github_cache(path, datetime(2026, 11, 8, 17, 20))
            for limit in (0, -5, 0.5, True, "10"):
                with self.assertRaises(ValueError, msg=str(limit)):
                    check_github_cache(path, NOW, limit)

    def test_mca305_01_real_script_passes_checks(self) -> None:
        """Inputs: the real phone script. Outputs: PASS, a valid shell syntax and the required steps. Errors: assertions."""
        text = REAL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(check_phone_script(text), {"status": "PASS", "problems": []})
        self.assertTrue(text.startswith("#!/bin/sh"))
        self.assertIn("termux-wake-lock", text)
        self.assertIn("apccs_mission_server.py", text)
        self.assertIn("git pull --ff-only", text)
        self.assertIn("sleep 60", text)
        self.assertIn("APCCS_GITHUB_READ_TOKEN", text)
        self.assertIn("build_github_cache", text)
        self.assertNotIn("set -x", text)
        shell = shutil.which("sh")
        if shell:
            result = subprocess.run([shell, "-n", str(REAL_SCRIPT)], capture_output=True, text=True, timeout=30)
            self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_mca305_02_checker_refuses_echoed_token_or_trace(self) -> None:
        """Inputs: script texts that print the token, trace, skip --fail or hold a token. Outputs: FAIL. Errors: assertions."""
        base = '#!/bin/sh\ncurl --fail -o out.json "$URL"\n'
        self.assertEqual(check_phone_script(base)["status"], "PASS")
        fake_token = "gh" + "p_" + "a1B2" * 9
        bad_scripts = {
            "prints the token": base + 'echo "token is $APCCS_GITHUB_READ_TOKEN"\n',
            "prints with printf": base + 'printf "%s" "$APCCS_GITHUB_READ_TOKEN"\n',
            "writes the token to a file": base + 'APCCS_GITHUB_READ_TOKEN=$X >> notes.txt\n',
            "command tracing": "#!/bin/sh\nset -x\n" + base,
            "tracing with other flags": "#!/bin/sh\nset -eux\n" + base,
            "no --fail": '#!/bin/sh\ncurl -o out.json "$URL"\n',
            "token literal": base + "KEY=" + fake_token + "\n",
            "fine-grained literal": base + "KEY=github_pat_" + "A1b2C3d4" * 4 + "\n",
        }
        for label, script in bad_scripts.items():
            result = check_phone_script(script)
            self.assertEqual(result["status"], "FAIL", label)
            self.assertTrue(result["problems"], label)
        self.assertIn("line 3: prints or logs the token", check_phone_script(bad_scripts["prints the token"])["problems"])
        self.assertIn("line 2: turns on command tracing (set -x)", check_phone_script(bad_scripts["command tracing"])["problems"])
        self.assertIn("line 2: curl without --fail", check_phone_script(bad_scripts["no --fail"])["problems"])
        for empty in ("", "   \n", None, 7):
            self.assertEqual(check_phone_script(empty)["status"], "FAIL")
        commented = base + '# echo "$APCCS_GITHUB_READ_TOKEN" would be wrong, so we never do it\n'
        self.assertEqual(check_phone_script(commented)["status"], "PASS")


class MissionDashboardTests(unittest.TestCase):
    print("Canary check: MISSION = DASHBOARD -> lanes")

    def test_mission_v2_dashboard_and_refresh_serve_every_lane(self) -> None:
        """Inputs: GitHub fixtures. Outputs: rows and refresh assertions. Errors: assertions."""
        from datetime import timedelta
        from unittest.mock import Mock
        from apccs_mission_server import Dashboard

        stamp = "2026-11-08T17:00:00Z"

        def item(number: int, title: str, **fields: object) -> dict:
            """Inputs: Issue or pull fields. Outputs: a fixture row. Errors: none."""
            return {"number": number, "title": title, "created_at": stamp, "updated_at": stamp,
                    "state": "open", **fields}

        class FixtureGitHub:
            mode = "cli"

            def clean(self, value: str) -> str:
                """Inputs: Fixture JSON. Outputs: the same text. Errors: none."""
                return value

            def get(self, endpoint: str) -> dict | list:
                """Inputs: Fixture endpoint. Outputs: data or a source error. Errors: simulated access failures."""
                _, _, _, repo, *rest = endpoint.split("/")
                resource = "/".join(rest).split("?")[0]
                if resource == "pulls":
                    return [item(1, "Review " + repo, draft=False, head={"sha": "a" * 40}),
                            item(2, "Draft example", draft=True, head={}),
                            {**item(3, "Prior merge", head={}), "state": "closed", "merged_at": stamp}]
                if resource.endswith("check-runs"):
                    return {"check_runs": [{"conclusion": "failure" if repo == "uclrcde" else "success"}]}
                if resource.endswith("statuses"):
                    return []
                if resource == "actions/workflows/codex-ci.yml/runs":
                    return {"workflow_runs": [{"id": n, "run_number": n, "name": "Sample run",
                                               "conclusion": "failure", "created_at": stamp}
                                              for n in range(10, 5, -1)]}
                if resource == "issues/116":
                    return item(116, "Folder Agent report", body=json.dumps({
                        "app_version": "0.1-demo", "provider": "local", "model_pick": "test-model",
                        "model_label": "Test model", "events": ["start", "connect", "run", "done"]}))
                if resource == "issues/9/comments":
                    return [{"body": "Bridge checkout updated: example A → B\nSecond line"}]
                if resource.endswith("/comments"):
                    return [{"body": "Result: Qwen4 sample\nSecond line"}]
                if repo == "apccs":
                    return [item(4, "Sample builder", labels=[{"name": "codex-taken"}])]
                if repo == "Opencode-":
                    return [item(5, "Sample research", labels=[{"name": "oc-queue"}]),
                            item(6, "Laptop Qwen4 bench sample", body="Sample result")]
                return [item(7, "Qwen4 phone bench", body="Waiting on the Owner", comments=1),
                        {**item(9, "Refresh bridge checkout", comments=1), "state": "closed"}]

        with _made_up_config() as (config, _):
            factory = Mock(side_effect=FixtureGitHub)
            config["dashboard"] = Dashboard(config["github_cache_path"], factory)
            response = handle_mission_request(config, _get("/api/mission/dashboard"), NOW)
            self.assertEqual(response["http_status"], 200)
            data = response["body"]
            lanes = data["lanes"]
            self.assertTrue(all(lanes.values()))
            self.assertEqual(len(lanes["waiting"]), 6)
            self.assertEqual({row["repo"] for row in lanes["waiting"]},
                             {"apccs", "uclrcde", "Opencode-", "deepseek-phone-bridge", "workflows"})
            self.assertIn("Checks failed", [row["state"] for row in lanes["waiting"]])
            self.assertEqual(len([row for row in lanes["builder"] if row["state"] == "failure"]), 5)
            self.assertIn("Taken", [row["state"] for row in lanes["builder"]])
            self.assertEqual(lanes["phone"][0]["details"], ["Result: Qwen4 sample"])
            self.assertEqual(lanes["phone"][0]["state"], "Waiting for you")
            self.assertEqual(lanes["phone"][1]["details"], ["Bridge checkout updated: example A → B"])
            self.assertEqual(lanes["folder"][0]["details"][-3:], ["connect", "run", "done"])
            self.assertEqual(lanes["folder"][0]["details"][2:4],
                             ["model_pick · test-model", "model_label · Test model"])
            self.assertEqual(len(lanes["models"]), 2)

            path = "/api/mission/dashboard"
            handle_mission_request(config, _get(path), NOW + timedelta(minutes=4))
            self.assertEqual(factory.call_count, 1)
            handle_mission_request(config, _get(path + "?refresh=1"), NOW + timedelta(minutes=4))
            handle_mission_request(config, _get(path), NOW + timedelta(minutes=9))
            self.assertEqual(factory.call_count, 3)
            self.assertEqual(handle_mission_request(config, _get(path, "POST"), NOW)["http_status"], 405)
            foreign = dict(_get(path), headers={"Host": "example.invalid"})
            self.assertEqual(handle_mission_request(config, foreign, NOW)["http_status"], 403)

    def test_mission_v2_uses_stale_cache_and_names_repositories_that_need_sign_in(self) -> None:
        """Inputs: Public and offline replies. Outputs: cache assertions. Errors: assertions."""
        from datetime import timedelta
        from apccs_mission_server import Dashboard, GitHubAccessDenied, GitHubUnavailable

        class PublicGitHub:
            mode = "public"
            offline = False

            def clean(self, value: str) -> str:
                """Inputs: Fixture JSON. Outputs: the same text. Errors: none."""
                return value

            def get(self, endpoint: str) -> dict | list:
                """Inputs: Fixture endpoint. Outputs: data or a source error. Errors: simulated access failures."""
                if self.offline:
                    raise GitHubUnavailable
                if "/deepseek-phone-bridge/" in endpoint:
                    raise GitHubAccessDenied
                if "/runs?" in endpoint:
                    return {"workflow_runs": []}
                return []

        with _made_up_config() as (config, _):
            example = PublicGitHub()
            client = Dashboard(config["github_cache_path"], lambda: example)
            first = client.get(NOW)
            self.assertEqual(first["access"], "public")
            self.assertEqual(first["sources"]["deepseek-phone-bridge"]["status"], "sign-in required")
            self.assertEqual(first["sources"]["apccs"]["status"], "live")
            self.assertEqual(first["as_of"], NOW.isoformat())
            example.offline = True
            restarted = Dashboard(config["github_cache_path"], lambda: example)
            stale = restarted.get(NOW + timedelta(minutes=10))
            self.assertEqual(stale["as_of"], first["as_of"])
            self.assertEqual(stale["sources"]["apccs"]["status"], "offline")
            self.assertEqual(stale["lanes"], first["lanes"])

    def test_mission_v2_github_cli_precedes_environment_token(self) -> None:
        """Inputs: Mock CLI and token. Outputs: source and environment assertions. Errors: assertions."""
        from subprocess import CompletedProcess
        from unittest.mock import patch
        from apccs_mission_server import GitHub

        with patch.dict(os.environ, {"APCCS_GITHUB_READ_TOKEN": "fixture", "GH_DEBUG": "api"}, clear=True):
            with patch("apccs_mission_server.subprocess.run") as run:
                run.return_value = CompletedProcess([], 0, '{"login":"sample-bot"}', "")
                github = GitHub()
                self.assertEqual(github.mode, "cli")
                self.assertEqual(run.call_args.args[0], ["gh", "api", "--hostname", "github.com", "/user"])
                self.assertNotIn("APCCS_GITHUB_READ_TOKEN", run.call_args.kwargs["env"])
                self.assertNotIn("GH_DEBUG", run.call_args.kwargs["env"])
                run.return_value = CompletedProcess([], 1, "", "HTTP 401")
                self.assertEqual(GitHub().mode, "token")

    def test_mission_v2_serves_demo_without_reading_github(self) -> None:
        """Inputs: Demo GETs. Outputs: asset and method assertions. Errors: assertions."""
        with _made_up_config() as (config, _):
            for path in ("/demo.html", "/?demo=1", "/dashboard.js"):
                self.assertEqual(handle_mission_request(config, _get(path), NOW)["http_status"], 200)
            self.assertEqual(handle_mission_request(config, _get("/demo.html", "POST"), NOW)["http_status"], 405)
            self.assertEqual(handle_mission_request(config, _get("xdemo.html"), NOW)["http_status"], 400)


class MissionControlScreenTests(unittest.TestCase):
    print("Canary check: MISSION = CONTROL -> screens")

    def test_320_01_approval_post_executes_signed_in_cli_and_audits_refusal(self) -> None:
        """Inputs: a fake GitHub CLI and local requests. Outputs: assertions. Errors: unexpected behavior."""
        import sys
        from datetime import timedelta
        from apccs_mission_server import APPROVAL_PATH, SESSION_PATH, MissionScreens

        head = "b" * 40

        class FakeGitHub:
            mode = "cli"
            failed = False

            def get(self, endpoint: str) -> dict | list:
                """Inputs: GitHub endpoint. Outputs: fixture reply. Errors: unknown endpoint."""
                if endpoint.endswith("/pulls/12"):
                    return {"state": "open", "head": {"sha": head}}
                if "/check-runs?" in endpoint:
                    return {"check_runs": [{"conclusion": "failure" if self.failed else "success"}]}
                if "/statuses?" in endpoint:
                    return []
                raise AssertionError(endpoint)

        with _made_up_config() as (config, folder):
            cli = folder / "gh"
            calls = folder / "calls.jsonl"
            with open("gh.py", "w", encoding="utf-8") as handle:
                handle.write(
                    f"#!{sys.executable}\nimport json, sys\n"
                    f"with open({str(calls)!r}, 'a') as handle:\n"
                    "    handle.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                )
            Path("gh.py").rename(cli)
            cli.chmod(0o700)
            github = FakeGitHub()
            github.env = {"PATH": str(folder)}
            audit = folder / "actions.jsonl"
            config["screens"] = MissionScreens(dict(config, actions_path=audit,
                                                    screens_client_factory=lambda: github))
            host = {"Host": "127.0.0.1:8765"}
            request = {"path": APPROVAL_PATH, "method": "POST", "client_ip": "127.0.0.1",
                       "headers": host, "body": json.dumps(
                           {"repo": "apccs", "pr": 12, "head": head, "action": "merge"})}
            self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 403)
            session = {"path": SESSION_PATH, "method": "GET", "client_ip": "127.0.0.1", "headers": host}
            response = handle_mission_request(config, session, NOW)
            self.assertEqual(response["headers"]["Cache-Control"], "no-store")
            token = response["body"]["token"]
            request["headers"] = dict(host, **{"X-Mission-Session": token})
            for changes, expected in (({"method": "GET"}, 405), ({"client_ip": "127.0.0.2"}, 403),
                                      ({"headers": dict(request["headers"], Origin="https://example.com")}, 403),
                                      ({"path": APPROVAL_PATH + "?demo=1"}, 400)):
                self.assertEqual(handle_mission_request(config, dict(request, **changes), NOW)["http_status"], expected)
            self.assertEqual(handle_mission_request(config, request, NOW + timedelta(days=1))["http_status"], 403)
            self.assertFalse(calls.exists())

            github.failed = True
            refused = handle_mission_request(config, request, NOW)
            self.assertEqual((refused["http_status"], refused["body"]["result"]), (409, "Checks failed"))
            self.assertFalse(calls.exists())
            github.failed = False
            self.assertEqual(handle_mission_request(config, request, NOW)["body"]["result"], "Merge accepted by GitHub")
            payload = json.loads(request["body"])
            hold = dict(request, body=json.dumps(dict(payload, action="hold")))
            self.assertEqual(handle_mission_request(config, hold, NOW)["body"]["result"], "Held")
            changed = dict(request, body=json.dumps(dict(payload, head="c" * 40)))
            self.assertEqual(handle_mission_request(config, changed, NOW)["http_status"], 409)

            self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [
                ["pr", "merge", "12", "--repo", "someonee12345678-hue/apccs", "--squash",
                 "--match-head-commit", head],
                ["pr", "edit", "12", "--repo", "someonee12345678-hue/apccs", "--add-label", "hold"],
            ])
            records = [json.loads(line) for line in audit.read_text().splitlines()]
            self.assertEqual([(row["action"], row["result"]) for row in records[:3]],
                             [("merge", "Checks failed"), ("merge", "Merge accepted by GitHub"), ("hold", "Held")])
            self.assertEqual(records[0]["repo"], "apccs")
            self.assertEqual(records[0]["pr"], 12)
            self.assertEqual(records[0]["time"], NOW.isoformat())
            self.assertNotIn(token, audit.read_text())

    def test_320_02_log_parsers_keep_valid_events_and_skip_malformed_lines(self) -> None:
        """Inputs: valid and malformed action and phone lines. Outputs: assertions. Errors: unexpected behavior."""
        from apccs_mission_server import log_rows

        stamp = "2026-12-10T21:30:00Z"
        action = dict(time=stamp, repo="corolla-obd", pr=7, action="hold", result="Held")
        phone = dict(time=stamp, event="finished", issue=7, exit_code=0, script="private fixture")
        self.assertEqual(log_rows(["{", "4", json.dumps(dict(action, time="yesterday")),
                                   json.dumps(dict(action, pr=True)), json.dumps(action)], "Action"),
                         [{"repo": "corolla-obd", "title": "Hold #7", "state": "Held", "at": stamp,
                           "source": "Action", "details": []}])
        self.assertEqual(log_rows([json.dumps(dict(phone, issue=None)), json.dumps(phone)], "Termux"),
                         [{"repo": "Opencode-", "title": "Termux access #7", "state": "finished",
                           "at": stamp, "source": "Termux", "details": ["exit_code · 0"]}])

    def test_320_03_project_filter_applies_to_all_lanes_and_logs(self) -> None:
        """Inputs: made-up lanes and project queries. Outputs: assertions. Errors: unexpected behavior."""
        from apccs_mission_server import LANES, PROJECTS, SCREENS_PATH, MissionScreens, project_snapshot

        def entry(repo: str) -> dict:
            """Inputs: project name. Outputs: a dated fixture row. Errors: none."""
            return {"repo": repo, "at": "2026-12-10T18:00:00Z"}

        repo = "corolla-obd"
        sources = {name: {"lanes": {lane: [entry(name)] for lane in LANES},
                          "open_count": 3, "merged": [entry(name)]} for name in PROJECTS}
        snapshot = project_snapshot(sources, repo, [entry(repo), entry("omniguide")])
        self.assertEqual(set(snapshot["sources"]), {repo})
        self.assertEqual(set(snapshot["projects"]), set(PROJECTS))
        self.assertEqual(snapshot["projects"][repo], {"open_count": 3, "merged": [entry(repo)]})
        self.assertEqual(snapshot["logs"], [entry(repo)])
        self.assertEqual(snapshot["lanes"], {lane: [entry(repo)] for lane in LANES})
        self.assertEqual(snapshot["activity"], {lane: entry(repo) for lane in LANES})
        with self.assertRaises(ValueError):
            project_snapshot(sources, "unlisted", [])
        with _made_up_config() as (config, folder):
            screens = MissionScreens(dict(config, actions_path=folder / "actions.jsonl",
                                          termux_access_path=folder / "access.jsonl"))
            screens.sources = sources
            screens.attempt = NOW
            config["screens"] = screens
            request = {"path": SCREENS_PATH + "?project=corolla-obd", "method": "GET",
                       "client_ip": "127.0.0.1", "headers": {"Host": "127.0.0.1"}}
            self.assertEqual(handle_mission_request(config, request, NOW)["body"]["lanes"], snapshot["lanes"])
            request["path"] = SCREENS_PATH + "?project=unlisted"
            self.assertEqual(handle_mission_request(config, request, NOW)["http_status"], 400)

    def test_320_04_collect_counts_merges_badges_and_workflow_milestones(self) -> None:
        """Inputs: pull, file, check and workflow fixtures. Outputs: assertions. Errors: unexpected behavior."""
        from apccs_mission_server import GitHubUnavailable, collect_screen_repo

        stamp = "2026-12-10T18:00:00Z"
        pull = {"number": 3, "head": {"sha": "a" * 40, "ref": "muse/3"},
                "state": "open", "title": "Example", "created_at": stamp, "updated_at": stamp}

        class FixtureGitHub:
            mode = "public"

            def get(self, endpoint: str) -> dict | list:
                """Inputs: GitHub endpoint. Outputs: fixture reply. Errors: unknown endpoint."""
                resource = endpoint.split("/corolla-obd/")[1]
                if resource.startswith("pulls?state=all"):
                    merged = [dict(pull, number=n, state="closed", merged_at=stamp) for n in range(10, 34)]
                    return [pull, dict(pull, number=4, draft=True), *merged]
                if resource.startswith("pulls/3/files?"):
                    return [{"filename": "example.py", "previous_filename": ".github/workflows/build.yml"}]
                if resource == "pulls/3":
                    return {"changed_files": 1}
                if "check-runs?" in resource:
                    return {"check_runs": [{"conclusion": "success"}]}
                if "statuses?" in resource or resource.startswith("releases?"):
                    return []
                if resource.startswith("actions/runs?"):
                    return {"workflow_runs": [{"name": "Build APK", "id": 9, "run_number": 2,
                                               "conclusion": "success", "updated_at": stamp}]}
                raise GitHubUnavailable

        data = collect_screen_repo(FixtureGitHub(), "corolla-obd")
        self.assertEqual(data["open_count"], 2)
        self.assertEqual(len(data["merged"]), 20)
        self.assertEqual(len(data["lanes"]["waiting"]), 1)
        card = data["lanes"]["waiting"][0]
        self.assertEqual((card["builder"], card["changed_files"], card["review"], card["state"]),
                         ("Muse", 1, True, "Checks passed"))
        self.assertEqual(len([entry for entry in data["logs"] if entry["milestone"]]), 25)
        self.assertEqual(data["logs"][-1]["title"], "Build APK")


class MissionVersionTests(unittest.TestCase):
    print("Canary check: Mission Control shows checkout freshness")

    def _git(self, root: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def _init_checkout(self, root: Path) -> str:
        self._git(root, "init", "-q")
        self._git(root, "-c", "user.name=Test", "-c", "user.email=person@example.com",
                 "commit", "--allow-empty", "-qm", "Initial checkout")
        return self._git(root, "rev-parse", "HEAD")

    def test_349_1_running_commit_refresh_and_offline(self) -> None:
        """Inputs: a changing checkout and main. Outputs: cached, behind and offline assertions. Errors: assertion failure."""
        from apccs2_mission_versions import MissionVersions

        class Offline(Exception):
            pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = self._init_checkout(root)

            class GitHubFixture:
                remote = original

                def get(self, endpoint: str) -> dict | list:
                    """Inputs: endpoint. Outputs: fixture response. Errors: simulated GitHub outage."""
                    if self.remote is None:
                        raise Offline
                    if "/git/ref/" not in endpoint:
                        return []
                    return {"object": {"sha": self.remote}}

            github = GitHubFixture()
            versions = MissionVersions(root, lambda: root / "bridge-status.json",
                                       lambda: github, Offline, "owner")
            first = versions.get(NOW)
            self.assertEqual(first["mission"]["state"], "current")
            self._git(root, "-c", "user.name=Test", "-c", "user.email=person@example.com",
                     "commit", "--allow-empty", "-qm", "Checkout updated")
            github.remote = self._git(root, "rev-parse", "HEAD")
            self.assertEqual(versions.get(NOW + timedelta(minutes=1)), first)
            checked = NOW + timedelta(minutes=1)
            refreshed = versions.get(checked, force=True)
            self.assertEqual(refreshed["mission"]["state"], "behind")
            self.assertEqual(refreshed["mission"]["running"], original)
            github.remote = None
            offline = versions.get(checked + timedelta(minutes=5))
            self.assertEqual(offline["mission"]["state"], "offline")
            self.assertEqual(offline["mission"]["checked_at"], checked.isoformat())

    def test_349_2_runner_report_and_bridge_heartbeat(self) -> None:
        """Inputs: runner reports and heartbeat. Outputs: status and freshness assertions. Errors: assertion failure."""
        from apccs2_mission_versions import MissionVersions

        runner = "a" * 40
        bridge = "b" * 40

        class GitHubFixture:
            def get(self, endpoint: str) -> dict | list:
                """Inputs: endpoint. Outputs: fixture response. Errors: none."""
                if "/Opencode-/" in endpoint:
                    return {"object": {"sha": runner}}
                if "/deepseek-phone-bridge/" in endpoint:
                    return {"object": {"sha": "c" * 40}}
                if "/issues/7/comments" in endpoint:
                    return [
                        {"user": {"login": "owner"}, "body": "Running runner code: " + runner[:7],
                         "created_at": NOW.isoformat()},
                        {"user": {"login": "someone-else"}, "body": "Running runner code: ddddddd"},
                    ]
                if "/issues?" in endpoint:
                    return [{"number": 7, "body": "JOB: status"}]
                return {}

        with _made_up_config(with_cache=False) as (_, root):
            heartbeat = root / "bridge-status.json"
            with open("bridge-status.json", "w", encoding="utf-8") as handle:
                json.dump({"updated_at": NOW.timestamp(), "failure_streak": 0,
                           "commit": bridge[:10]}, handle)
            versions = MissionVersions(root, lambda: heartbeat, GitHubFixture, OSError, "owner")
            result = versions.get(NOW)
            self.assertEqual(result["runner"]["state"], "current")
            self.assertEqual(result["runner"]["reported_at"], NOW.isoformat())
            self.assertEqual(result["bridge"]["state"], "behind")
            result = versions.get(NOW + timedelta(minutes=10))
            self.assertEqual(result["bridge"]["state"], "offline")
            self.assertEqual(result["bridge"]["checked_at"], NOW.isoformat())
            with open("bridge-status.json", "w", encoding="utf-8") as handle:
                handle.write("{")
            self.assertEqual(versions.get(NOW, force=True)["bridge"]["state"], "unavailable")

    def test_349_3_merge_requires_checkout_ancestry(self) -> None:
        """Inputs: real local revisions. Outputs: merge ancestry assertions. Errors: assertion failure."""
        from apccs2_mission_versions import merged_pull_state

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous = self._init_checkout(root)
            self._git(root, "-c", "user.name=Test", "-c", "user.email=person@example.com",
                     "commit", "--allow-empty", "-qm", "Merge")
            merged = self._git(root, "rev-parse", "HEAD")
            self._git(root, "-c", "user.name=Test", "-c", "user.email=person@example.com",
                     "commit", "--allow-empty", "-qm", "Later change")
            head = self._git(root, "rev-parse", "HEAD")
            self.assertEqual(merged_pull_state(root, head, merged), "merged ✓ (pulled)")
            self.assertEqual(merged_pull_state(root, previous, merged), "merged, not pulled yet")
            self.assertEqual(merged_pull_state(root, None, merged), "merged · pull status unavailable")
            pull = {"number": 7, "head": {}, "base": {"ref": "main"}, "merged_at": NOW.isoformat(),
                    "merge_commit_sha": merged}
            self.assertEqual(server_module.row("apccs", pull, "Merged")["merge_commit"], merged)
            pull["base"]["ref"] = "feature"
            self.assertNotIn("merge_commit", server_module.row("apccs", pull, "Merged"))

    def test_349_4_versions_route_refresh_and_refusals(self) -> None:
        """Inputs: allowed and refused requests. Outputs: route assertions. Errors: assertion failure."""
        class VersionsFixture:
            def get(self, now: datetime, force: bool = False) -> dict:
                """Inputs: request time and refresh flag. Outputs: refresh flag. Errors: none."""
                return {"forced": force}

        config = {"screens": server_module.MissionScreens({}), "versions": VersionsFixture()}
        request = {"path": "/api/mission/versions?refresh=1", "method": "GET",
                   "headers": {"Host": "127.0.0.1"}, "client_ip": "127.0.0.1"}
        response = handle_mission_request(config, request, NOW)
        self.assertEqual((response["http_status"], response["body"]), (200, {"forced": True}))
        self.assertEqual(response["headers"]["Cache-Control"], "no-store")
        self.assertEqual(handle_mission_request(config, dict(request, method="POST"), NOW)["http_status"], 405)
        self.assertEqual(handle_mission_request(config, dict(request, client_ip="127.0.0.2"), NOW)["http_status"], 403)


if __name__ == "__main__":
    unittest.main()
