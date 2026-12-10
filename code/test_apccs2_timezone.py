"""Test Vancouver time-zone resolution and Mission Control startup.

Inputs: simulated system and package data, a temporary home and a loopback port.
Outputs: lookup-order, fallback and dashboard HTTP assertions.
Errors: failed checks exit non-zero.
"""

from datetime import timedelta, timezone
from functools import partial
import http.client
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfoNotFoundError

import apccs2_timezone as vancouver


class VancouverTimezoneTests(unittest.TestCase):
    """Exercise the lookup order and start the dashboard without time-zone data."""

    def test_341_system_zone_takes_priority(self) -> None:
        """Inputs: available system zone. Outputs: system zone used. Errors: failed assertions."""
        with patch.object(vancouver, "ZoneInfo", return_value=timezone.utc) as lookup:
            with patch.object(vancouver, "files") as resources:
                self.assertIs(vancouver.vancouver_tz(), timezone.utc)
        lookup.assert_called_once_with("America/Vancouver")
        resources.assert_not_called()

    def test_341_package_zone_when_system_zone_is_missing(self) -> None:
        """Inputs: missing system zone and packaged bytes. Outputs: package lookup assertions.
        Errors: failed assertions.
        """
        resource = MagicMock()
        packaged_data = b"example zone data"
        resource.joinpath.return_value.read_bytes.return_value = packaged_data
        with patch.object(vancouver, "ZoneInfo", side_effect=ZoneInfoNotFoundError) as lookup:
            lookup.from_file.return_value = timezone.utc
            with patch.object(vancouver, "files", return_value=resource) as resources:
                self.assertIs(vancouver.vancouver_tz(), timezone.utc)
        resources.assert_called_once_with("tzdata.zoneinfo.America")
        resource.joinpath.assert_called_once_with("Vancouver")
        resource.joinpath.return_value.read_bytes.assert_called_once_with()
        lookup.from_file.assert_called_once()
        args, kwargs = lookup.from_file.call_args
        self.assertEqual(args[0].read(), packaged_data)
        self.assertEqual(kwargs, {"key": "America/Vancouver"})

    def test_341_dashboard_serves_http_without_zone_data(self) -> None:
        """Inputs: missing zone data and a free port. Outputs: fallback and HTTP assertions.
        Errors: failed assertions.
        """
        print("Canary check: Mission Control starts without Vancouver time-zone data")
        with (patch.dict(sys.modules),
              patch.object(vancouver, "ZoneInfo", side_effect=ZoneInfoNotFoundError),
              patch.object(vancouver, "files", side_effect=ModuleNotFoundError),
              patch.object(vancouver, "_warned", False),
              patch.object(vancouver, "print", create=True) as warn):
            for name in ("apccs_mission_server", "apccs_events", "apccs_mcp"):
                sys.modules.pop(name, None)
            import apccs_events
            import apccs_mcp
            import apccs_mission_server as mission

            for zone in (apccs_events.LOG_TIME_ZONE, apccs_mcp.LOG_TIME_ZONE,
                         vancouver.vancouver_tz()):
                self.assertEqual(zone.utcoffset(None), timedelta(hours=-7))
                self.assertEqual(zone.tzname(None), "Vancouver")
            warn.assert_called_once()
            self.assertIn("UTC-07:00", warn.call_args.args[0])

            ready = threading.Event()
            serve = partial(mission.run_mission_server, ready_event=ready)
            with (tempfile.TemporaryDirectory() as folder,
                  patch.object(Path, "home", return_value=Path(folder)),
                  patch.object(mission, "DEFAULT_PORT", 0),
                  patch.object(mission, "run_mission_server", new=serve)):
                worker = threading.Thread(target=mission.start_mission_dashboard, daemon=True)
                worker.start()
                self.assertTrue(ready.wait(5), "Mission Control did not start")
                connection = http.client.HTTPConnection("127.0.0.1", ready.server_port, timeout=5)
                try:
                    connection.request("GET", "/")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b"<title>Mission control</title>", response.read())
                finally:
                    connection.close()
                    ready.server.shutdown()
                    worker.join(5)
                self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
