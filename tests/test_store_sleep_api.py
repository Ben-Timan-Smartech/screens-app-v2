"""Store sleep through the server (05/12/2026): CMS hours and wake/sleep,
the per-screen opt-out, what a screen is sent on /api/state, and what the
CMS sees."""

import datetime as dt
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import auth  # noqa: E402
import db  # noqa: E402
import serve  # noqa: E402
import store_sleep  # noqa: E402

DEV = "dev-sleep-test"
STORE = "smartech-selfridges"
DAY = 24 * 3600


def _hours_around_now(start_in_h: float, length_h: float) -> dict:
    """Every day open from now+start to now+start+length, London time."""
    now = dt.datetime.now(store_sleep._zone("Europe/London"))
    o = now + dt.timedelta(hours=start_in_h)
    c = o + dt.timedelta(hours=length_h)
    hours = {"open": o.strftime("%H:%M"), "close": c.strftime("%H:%M")}
    return {d: hours for d in store_sleep.DAYS}


class StoreSleepApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = (serve.STORE_SLEEP_JSON, dict(serve._store_sleep))
        serve.STORE_SLEEP_JSON = Path(tempfile.mkdtemp(prefix="store-sleep-")) / "store_sleep.json"
        serve._store_sleep.clear()
        serve._store_sleep.update({"stores": {}, "overrides": {}})
        db.insert_user({"id": "u-sleep-owner", "email": "owner@example.com", "display_name": "Owner",
                        "role": "owner", "status": "active"})
        db.insert_user({"id": "u-sleep-viewer", "email": "viewer@example.com", "display_name": "Viewer",
                        "role": "viewer", "status": "active"})
        db.insert_session("tok-sleep-owner", "u-sleep-owner", DAY)
        db.insert_session("tok-sleep-viewer", "u-sleep-viewer", DAY)
        with serve._STATE_LOCK:
            serve._screens[DEV] = {"deviceId": DEV, "name": "SLEEP1", "deviceSecret": "sec",
                                   "location": {"storeId": STORE, "city": "LDN", "screenCode": "SLEEP1"},
                                   "lastHeartbeat": time.time()}
            serve._ensure_screen_state(DEV)
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        with serve._STATE_LOCK:
            serve._screens.pop(DEV, None)
            serve._per_screen.pop(DEV, None)
        serve.STORE_SLEEP_JSON = cls._saved[0]
        serve._store_sleep.clear()
        serve._store_sleep.update(cls._saved[1])
        serve._STORE_SLEEP_CACHE.clear()

    def _req(self, method, path, body=None, who="owner", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json", **(headers or {})}
        if who:
            h["Cookie"] = f"{auth.SESSION_COOKIE}=tok-sleep-{who}"
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw or b"null")
        except ValueError:
            return r.status, raw

    def _state(self):
        st, j = self._req("GET", f"/api/state?screenId={DEV}", who=None)
        self.assertEqual(st, 200)
        return j["sleep"]

    def _set_hours(self, week, enabled=True, **kw):
        return self._req("POST", "/api/store-sleep",
                         {"storeId": STORE, "enabled": enabled, "week": week,
                          "sleepAfterMin": 0, "wakeBeforeMin": 0, **kw})

    def setUp(self):
        with serve._STATE_LOCK:
            serve._store_sleep["stores"].clear()
            serve._store_sleep["overrides"].clear()
            serve._per_screen[DEV]["neverSleep"] = False
            serve._STORE_SLEEP_CACHE.clear()

    def test_no_hours_means_no_sleep(self):
        self.assertIsNone(self._state())

    def test_permissions_and_validation(self):
        week = _hours_around_now(2, 1)
        self.assertEqual(self._req("POST", "/api/store-sleep", {"storeId": STORE, "week": week}, who=None)[0], 401)
        self.assertEqual(self._req("POST", "/api/store-sleep", {"storeId": STORE, "week": week}, who="viewer")[0], 403)
        st, j = self._req("POST", "/api/store-sleep", {"storeId": STORE, "enabled": True,
                                                        "week": {"mon": {"open": "9am", "close": "5pm"}}})
        self.assertEqual(st, 400)
        self.assertIn("09:30", j["detail"])
        self.assertEqual(self._req("POST", "/api/store-sleep", {"storeId": "nowhere", "week": week})[0], 400)
        self.assertEqual(self._req("GET", "/api/store-sleep", who=None)[0], 401)

    def test_a_closed_store_sends_its_screens_to_sleep(self):
        st, j = self._set_hours(_hours_around_now(2, 1))
        self.assertEqual(st, 200, j)
        self.assertTrue(j["store"]["state"]["asleep"])
        b = self._state()
        self.assertTrue(b["asleep"])
        self.assertEqual(b["message"], "Sleeping. Tap to wake.")
        self.assertEqual(b["touchWakeMin"], 10)
        first = b["awakeWindows"][0]
        self.assertGreater(first[0], time.time() * 1000)          # next opening is ahead
        self.assertTrue(serve.STORE_SLEEP_JSON.is_file())

    def test_an_open_store_stays_awake(self):
        self._set_hours(_hours_around_now(-1, 3))
        self.assertFalse(self._state()["asleep"])

    def test_wake_store_then_resume(self):
        self._set_hours(_hours_around_now(2, 1))
        st, j = self._req("POST", "/api/store-sleep/override", {"storeId": STORE, "action": "wake", "minutes": 60})
        self.assertEqual(st, 200, j)
        self.assertEqual(j["store"]["override"]["mode"], "wake")
        b = self._state()
        self.assertFalse(b["asleep"])
        self.assertEqual(b["override"]["mode"], "wake")
        self.assertAlmostEqual(b["override"]["untilMs"] / 1000, time.time() + 3600, delta=5)
        self._req("POST", "/api/store-sleep/override", {"storeId": STORE, "action": "resume"})
        b = self._state()
        self.assertTrue(b["asleep"])
        self.assertIsNone(b["override"])

    def test_wake_until_next_closing_and_sleep_now(self):
        self._set_hours(_hours_around_now(-1, 3))                  # open now, closes in 2 h
        st, j = self._req("POST", "/api/store-sleep/override", {"storeId": STORE, "action": "sleep"})
        self.assertEqual(st, 200, j)
        self.assertTrue(self._state()["asleep"])
        st, j = self._req("POST", "/api/store-sleep/override",
                          {"storeId": STORE, "action": "wake", "untilClosing": True})
        self.assertAlmostEqual(j["store"]["override"]["untilMs"] / 1000, time.time() + 2 * 3600, delta=90)
        self.assertEqual(self._req("POST", "/api/store-sleep/override",
                                   {"storeId": STORE, "action": "wake", "minutes": 60}, who="viewer")[0], 403)

    def test_override_needs_sleep_switched_on(self):
        st, j = self._req("POST", "/api/store-sleep/override", {"storeId": STORE, "action": "wake", "minutes": 60})
        self.assertEqual(st, 400)

    def test_switching_off_clears_the_schedule_and_any_wake(self):
        self._set_hours(_hours_around_now(2, 1))
        self._req("POST", "/api/store-sleep/override", {"storeId": STORE, "action": "wake", "minutes": 60})
        self._set_hours(_hours_around_now(2, 1), enabled=False)
        self.assertIsNone(self._state())
        self.assertEqual(serve._store_sleep["overrides"], {})

    def test_a_street_facing_screen_never_sleeps(self):
        self._set_hours(_hours_around_now(2, 1))
        st, j = self._req("POST", f"/api/screens/{DEV}/never-sleep", {"neverSleep": True})
        self.assertEqual((st, j), (200, {"ok": True, "neverSleep": True}))
        self.assertIsNone(self._state())
        self.assertEqual(self._req("POST", f"/api/screens/{DEV}/never-sleep", {"neverSleep": False},
                                   who=None, headers={"X-Device-Secret": "sec"})[0], 401)

    def test_the_cms_sees_schedule_and_what_the_player_does(self):
        self._set_hours(_hours_around_now(2, 1))
        st, j = self._req("POST", "/api/screens/heartbeat",
                          {"deviceId": DEV, "sleeping": True, "sleepSupport": True},
                          who=None, headers={"X-Device-Secret": "sec"})
        self.assertIn(st, (200, 204), j)
        st, j = self._req("GET", "/api/screens")
        self.assertEqual(st, 200)
        rec = next(x for x in (j.get("screens") if isinstance(j, dict) else j) if x.get("deviceId") == DEV)
        self.assertTrue(rec["sleeping"])
        self.assertTrue(rec["sleepSupport"])
        self.assertFalse(rec["neverSleep"])
        self.assertTrue(rec["storeSleep"]["asleep"])
        st, j = self._req("GET", "/api/store-sleep")
        self.assertEqual(st, 200)
        self.assertTrue(j["stores"][STORE]["enabled"])
        self.assertIn("tmrw-times-square", j["stores"])
        self.assertEqual(j["defaults"], {"sleepAfterMin": 30, "wakeBeforeMin": 30})


if __name__ == "__main__":
    unittest.main()
