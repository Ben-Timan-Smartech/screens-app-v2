"""Heartbeat network report and lighter heartbeats (v0.2.28, 17/12/2026)."""

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import serve  # noqa: E402

_REAL_AUTH = {n: serve.Handler.__dict__[n] for n in ("_current_user", "_require_perm")}


class CleanNetworkReport(unittest.TestCase):
    def test_wifi_report_kept(self):
        got = serve._clean_network_report(
            {"type": "WIRELESS", "rssiDbm": -71, "freqMhz": 2437, "linkMbps": 72})
        self.assertEqual(got, {"type": "WIRELESS", "rssiDbm": -71, "freqMhz": 2437, "linkMbps": 72})

    def test_wired_report_has_no_radio_numbers(self):
        got = serve._clean_network_report({"type": "wired", "rssiDbm": None})
        self.assertEqual(got, {"type": "WIRED", "rssiDbm": None, "freqMhz": None, "linkMbps": None})

    def test_out_of_range_numbers_dropped(self):
        got = serve._clean_network_report(
            {"type": "WIRELESS", "rssiDbm": 12, "freqMhz": 99999, "linkMbps": True})
        self.assertEqual(got, {"type": "WIRELESS", "rssiDbm": None, "freqMhz": None, "linkMbps": None})

    def test_bad_shapes_mean_no_change(self):
        for raw in (None, "WIRELESS", [], {"type": "BLUETOOTH"}, {"rssiDbm": -60}):
            self.assertIsNone(serve._clean_network_report(raw), raw)

    def test_heartbeat_sec(self):
        self.assertEqual(serve._clean_heartbeat_sec(30), 30)
        self.assertEqual(serve._clean_heartbeat_sec(10.0), 10)
        for raw in (0, 4, 601, "30", True, None):
            self.assertIsNone(serve._clean_heartbeat_sec(raw), raw)


class HeartbeatMerge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for name, fn in _REAL_AUTH.items():
            setattr(serve.Handler, name, fn)

    def setUp(self):
        user = {"id": 1, "role": "manager", "status": "active", "display_name": "Test"}
        serve.Handler._current_user = lambda handler: user
        serve.Handler._require_perm = _REAL_AUTH["_require_perm"]
        self.call("/api/screens/register", {"deviceId": "nw-a", "name": "nw-a", "appFlavor": "modern",
                                            "deviceModel": "Amlogic TX3 Mini"})
        self.addCleanup(serve._screens.pop, "nw-a", None)
        self.addCleanup(serve._per_screen.pop, "nw-a", None)
        self.secret = serve._screens["nw-a"].get("deviceSecret")

    def call(self, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        if body is None:
            c.request("GET", path)
        else:
            c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, None

    def beat(self, **fields):
        body = {"deviceId": "nw-a", "appFlavor": "modern", "deviceSecret": self.secret, **fields}
        self.assertEqual(self.call("/api/screens/heartbeat", body)[0], 200)

    def listed(self):
        return next(s for s in self.call("/api/screens")[1]["screens"] if s["deviceId"] == "nw-a")

    def test_network_and_interval_listed(self):
        self.beat(network={"type": "WIRELESS", "rssiDbm": -78, "freqMhz": 2412, "linkMbps": 39},
                  heartbeatSec=30)
        s = self.listed()
        self.assertEqual(s["network"], {"type": "WIRELESS", "rssiDbm": -78, "freqMhz": 2412, "linkMbps": 39})
        self.assertEqual(s["heartbeatSec"], 30)

    def test_cached_list_kept_when_a_beat_leaves_it_out(self):
        # A v0.2.28 player only sends the list when it changes.
        self.beat(cachedVideoIds=["anker-1", "shokz-2"])
        self.beat(cacheBytes=123)
        self.assertEqual(self.listed()["cachedVideoIds"], ["anker-1", "shokz-2"])
        self.beat(cachedVideoIds=[])
        self.assertEqual(self.listed()["cachedVideoIds"], [])

    def test_bad_network_report_keeps_the_last_good_one(self):
        self.beat(network={"type": "WIRED"})
        self.beat(network={"type": "SATELLITE"})
        self.assertEqual(self.listed()["network"]["type"], "WIRED")


if __name__ == "__main__":
    unittest.main()
