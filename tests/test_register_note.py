"""A screen that comes back after going quiet says so in the [register] log
line (17/12/2026): how long it was gone and what it last reported."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import advertising as ads  # noqa: E402
import serve  # noqa: E402

NOW = 1_797_300_000.0


class RegisterNote(unittest.TestCase):
    def note(self, **prev):
        return serve._register_note(prev, NOW)

    def test_a_restart_says_nothing(self):
        self.assertEqual(self.note(lastHeartbeat=NOW - 30, syncStatus={"state": "playing"}), "")
        self.assertEqual(self.note(lastHeartbeat=NOW - 599), "")

    def test_a_new_screen_says_nothing(self):
        self.assertEqual(self.note(), "")
        self.assertEqual(self.note(lastHeartbeat=None), "")

    def test_switched_off(self):
        self.assertEqual(self.note(lastHeartbeat=NOW - 164 * 60, syncStatus={"state": "hidden"}),
                         " back after 164 min, last said hidden")

    def test_stopped_while_playing(self):
        self.assertEqual(self.note(lastHeartbeat=NOW - 3 * 3600, syncStatus={"state": "playing"}),
                         " back after 180 min, last said playing")

    def test_android_screen_off(self):
        self.assertEqual(self.note(lastHeartbeat=NOW - 900, screenOn=False),
                         " back after 15 min, last said nothing, screen off")

    def test_long_gone(self):
        self.assertEqual(self.note(lastHeartbeat=NOW - 5 * 86400, syncStatus={"state": "loading"}),
                         " back after 5 days, last said loading")

    def test_junk_is_ignored(self):
        self.assertEqual(self.note(lastHeartbeat="yesterday"), "")
        self.assertEqual(self.note(lastHeartbeat=NOW - 900, syncStatus="playing"),
                         " back after 15 min, last said nothing")
        self.assertEqual(self.note(lastHeartbeat=NOW - 900, syncStatus={"state": "x" * 500}),
                         " back after 15 min, last said " + "x" * 20)


class HiddenPageIsNotProof(unittest.TestCase):
    """A web player whose page is hidden (a Samsung switched off into standby)
    reports state "hidden", and proof of play doesn't count it."""

    def setUp(self):
        data = ads.default_data()
        self.p = data["placements"][0]
        self.key = "a" * 32
        data["loops"][self.key] = {"state": "ready", "seconds": 60, "sha256": "0" * 64, "bytes": 1,
                                   "slots": [{"start": 0, "seconds": 30, "brand": "0"},
                                             {"start": 30, "seconds": 30, "brand": "1"}]}
        data["live"][self.p["id"]] = {"loop": self.key, "keys": ["house", "bk-test"], "before": {}, "since": 0}
        for patch in (mock.patch.object(serve, "_ads", data),
                      mock.patch.object(serve, "_ad_proof", ads.Proof()),
                      mock.patch.dict(serve._screens, {"tv1": {"deviceId": "tv1", "name": "COL.T-1"}})):
            patch.start()
            self.addCleanup(patch.stop)
        self.today = serve._city_today(self.p["city"], NOW)

    def beat(self, state, times):
        for t in times:
            report = serve._clean_sync_report({"group": self.p["group"], "itemId": ads.item_id(self.key),
                                               "positionMs": t % 60 * 1000, "state": state})
            report["receivedAt"] = NOW + t
            serve._ads_note_playing("tv1", report)

    def counted(self):
        rec = serve._ad_proof.day(self.p["id"], self.today)["screens"].get("tv1") or {}
        return sum(rec.get("seconds", {}).values())

    def test_hidden_is_kept_in_the_report(self):
        self.assertEqual(serve._clean_sync_report({"state": "hidden"})["state"], "hidden")

    def test_hidden_counts_for_nobody(self):
        self.beat("hidden", range(0, 201, 20))
        self.assertEqual(self.counted(), 0)

    def test_playing_then_hidden_stops_counting(self):
        self.beat("playing", (0, 20, 40))
        self.beat("hidden", (60, 80, 100))
        self.assertEqual(self.counted(), 40)
        self.beat("playing", (120, 140))       # back on screen: counts again from the second report
        self.assertEqual(self.counted(), 60)


if __name__ == "__main__":
    unittest.main()
