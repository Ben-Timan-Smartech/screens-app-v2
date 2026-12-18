"""Advertising: bookings, loops on screens, and proof of play.

Run: python -m unittest discover -s tests -v
Real HTTP against serve.py on throwaway state. Nothing talks to the cloud.
"""
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "jobs" / "screen_copies"))

_STATE = tempfile.mkdtemp(prefix="screens-test-ads-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import advertising as ads  # noqa: E402
import auth                # noqa: E402
import loop_job            # noqa: E402
import serve               # noqa: E402
import stitched_loop       # noqa: E402

OWNER = {"id": "u1", "display_name": "Tester", "role": "owner", "status": "active"}
PLACE = ads.default_data()["placements"][0]


def booking(brand="PlayStation", share=25, first="2026-12-14", last="2026-12-20", **more):
    return {"id": f"bk-{brand.lower()}", "placementId": "holt-columns", "brand": brand, "share": share,
            "startDate": first, "endDate": last, "status": "confirmed",
            "videos": [{"url": f"/media/{brand}", "title": brand}], **more}


def loop(key="a" * 32, seconds=60, slots=((0, 30, 0), (30, 15, 1), (45, 15, 2))):
    return {"key": key, "seconds": seconds, "sha256": "c" * 64, "bytes": 5_000_000, "state": "ready",
            "slots": [{"start": a, "seconds": s, "brand": str(b)} for a, s, b in slots]}


class Bookings(unittest.TestCase):
    def check(self, b, *others):
        ads.check_booking(b, [PLACE], list(others))

    def test_our_videos_fill_what_is_not_booked(self):
        place = {**PLACE, "house": {"brand": "tm:rw", "videos": [{"url": "/media/T"}]}}
        got = ads.mix(place, [booking(), booking("Anker")], "2026-12-14")
        self.assertEqual([(e["brand"], e["share"]) for e in got], [("tm:rw", 50), ("Anker", 25), ("PlayStation", 25)])
        self.assertIsNone(ads.mix(place, [booking()], "2026-12-21"))
        self.assertIsNone(ads.mix(place, [booking(status="draft")], "2026-12-14"))
        self.assertEqual([e["brand"] for e in ads.mix(place, [booking(share=100)], "2026-12-14")], ["PlayStation"])

    def test_too_much_on_one_day_is_refused(self):
        self.check(booking(share=75), booking("Anker", 25))
        with self.assertRaisesRegex(ads.AdError, "more than 100% on 16 December 2026: Anker 30%"):
            self.check(booking(share=75), booking("Anker", 30, first="2026-12-16"))
        self.check(booking(share=75), booking("Anker", 30, first="2026-12-21", last="2026-12-22"))
        self.check(booking(share=75), booking("Anker", 30, status="draft"))

    def test_changing_a_booking_does_not_count_it_twice(self):
        self.check(booking(share=80), booking(share=60))

    def test_what_a_booking_needs(self):
        for b, why in ((booking(videos=[]), "at least one video"), (booking(brand=""), "which brand"),
                       (booking(first="2026-12-20", last="2026-12-19"), "before the first"),
                       (booking(last="2028-01-01"), "a year at most"),
                       (booking(placementId="nowhere"), "where it plays")):
            with self.subTest(why), self.assertRaisesRegex(ads.AdError, why):
                self.check(b)
        self.check(booking(videos=[], status="draft"))

    def test_bad_input_is_refused_in_words(self):
        for body in ({"share": 0}, {"share": "50"}, {"share": True}, {"share": 101}, {"startDate": "soon"},
                     {"startDate": "2026-02-30"}, {"status": "live"}, {"brand": "  "}, {"videos": "x"}):
            with self.subTest(body), self.assertRaises(ads.AdError):
                ads.clean_booking(body)

    def test_only_our_own_video_addresses_are_kept(self):
        got = ads.clean_videos([{"url": "/media/abc", "title": "A"}, {"url": "https://elsewhere.example/v.mp4"},
                                {"url": "/media/abc"}, {"url": f"/media/loop/{'a' * 64}.mp4"}, "junk", {"url": "/uploaded/x.mp4"}])
        self.assertEqual([v["url"] for v in got], ["/media/abc", "/uploaded/x.mp4"])

    def test_loops_are_wanted_a_week_ahead(self):
        bs = [booking(), booking("Anker", first="2026-12-16")]
        self.assertEqual(ads.coming_up("holt-columns", bs, "2026-12-13"), ["2026-12-14", "2026-12-16"])
        self.assertEqual(ads.coming_up("holt-columns", bs, "2026-12-01"), [])
        self.assertEqual(ads.coming_up("holt-columns", bs, "2026-12-14"), ["2026-12-16"])   # the 15th is the same as the 14th

    def test_the_same_videos_and_shares_are_the_same_loop(self):
        def key(entries):
            return ads.loop_key(ads.loop_spec(entries, "portrait", lambda v: {"src": v["url"], "seconds": 15}))
        a = ads.mix(PLACE, [booking(share=100)], "2026-12-14")
        b = ads.mix(PLACE, [booking(share=100, id="bk-again", first="2026-12-10")], "2026-12-11")
        self.assertEqual(key(a), key(b))
        self.assertNotEqual(key(a), key(ads.mix(PLACE, [booking("Anker", 100)], "2026-12-14")))

    def test_a_missing_video_says_which(self):
        with self.assertRaisesRegex(ads.AdError, "Choose a tm:rw video for the other 75%"):
            ads.loop_spec(ads.mix(PLACE, [booking()], "2026-12-14"), "portrait", None)
        with self.assertRaisesRegex(ads.AdError, "PlayStation: not ready"):
            ads.loop_spec(ads.mix(PLACE, [booking(share=100)], "2026-12-14"), "portrait", lambda v: {"why": "not ready"})

    def test_saved_data_survives_a_damaged_file(self):
        self.assertEqual(ads.load(None), ads.default_data())
        got = ads.load({"bookings": [booking()], "live": "oops"})
        self.assertEqual(len(got["bookings"]), 1)
        self.assertEqual(got["live"], {})

    def test_a_loop_record_that_makes_no_sense_is_ignored(self):
        good = {"state": "ready", "sha256": "a" * 64, "bytes": 10, "run": "r",
                "plan": {"seconds": 60, "slots": [{"start": 0, "seconds": 60, "brand": "0", "video": "x"}]}}
        self.assertEqual(ads.clean_result(good)["slots"], [{"start": 0, "seconds": 60, "brand": "0"}])
        for bad in (None, {}, {**good, "sha256": "../x"}, {**good, "bytes": stitched_loop.MAX_BYTES + 1}, {**good, "plan": {}}):
            self.assertIsNone(ads.clean_result(bad))


class Proof(unittest.TestCase):
    KEYS = ["house", "ps", "anker"]

    def setUp(self):
        self.p = ads.Proof()

    def report(self, at, now, screen="tv1", day="2026-12-14", made=None):
        self.p.playing("holt", day, screen, screen.upper(), made or loop(), self.KEYS, at, now)

    def counts(self, screen="tv1", day="2026-12-14"):
        rec = self.p.day("holt", day)["screens"].get(screen) or {"plays": {}, "seconds": {}}
        return rec["plays"], rec["seconds"]

    def test_ten_minutes_of_reports(self):
        for t in range(0, 601, 20):
            self.report(t % 60, 1000 + t)
        plays, seconds = self.counts()
        self.assertEqual(plays, {"house": 10, "ps": 10, "anker": 10})
        self.assertEqual(seconds, {"house": 300, "ps": 150, "anker": 150})

    def test_reports_a_second_late_count_the_same(self):
        for i in range(31):
            self.report((i * 20 + (i % 2)) % 60, 1000 + i * 20)
        plays, seconds = self.counts()
        self.assertEqual(plays["ps"], 10)
        self.assertAlmostEqual(sum(seconds.values()), 600, delta=2)

    def test_a_gap_counts_for_nobody(self):
        self.report(0, 1000)
        self.report(20, 1200)
        self.assertEqual(self.counts(), ({}, {}))
        self.report(40, 1220)
        self.assertEqual(self.counts()[1], {"house": 10, "ps": 10})

    def test_stopping_breaks_the_chain(self):
        self.report(0, 1000)
        self.p.stopped("tv1")
        self.report(20, 1020)
        self.assertEqual(self.counts()[1], {})

    def test_a_jump_counts_for_nobody(self):
        self.report(0, 1000)
        self.report(50, 1020)
        self.assertEqual(self.counts()[1], {})

    def test_a_new_loop_starts_again(self):
        self.report(0, 1000)
        self.report(20, 1020, made=loop("b" * 32))
        self.assertEqual(self.counts()[1], {})

    def test_a_loop_shorter_than_the_wait_between_reports(self):
        short = loop(seconds=15, slots=((0, 5, 0), (5, 5, 1), (10, 5, 2)))
        for t in range(0, 121, 20):
            self.report(t % 15, 1000 + t, made=short)
        plays, seconds = self.counts()
        self.assertEqual(plays, {"house": 8, "ps": 8, "anker": 8})
        self.assertEqual(seconds["ps"], 40)

    def test_days_are_saved_and_read_back(self):
        self.report(0, 1000)
        self.report(20, 1020)
        saved = {(p, d): json.loads(t) for p, d, t in self.p.to_save()}
        self.assertEqual(self.p.to_save(), [])
        again = ads.Proof(read=lambda p, d: saved.get((p, d)))
        again.playing("holt", "2026-12-14", "tv1", "TV1", loop(), self.KEYS, 0, 2000)
        again.playing("holt", "2026-12-14", "tv1", "TV1", loop(), self.KEYS, 20, 2020)
        self.assertEqual(again.day("holt", "2026-12-14")["screens"]["tv1"]["seconds"], {"house": 40})

    def test_billboard_time(self):
        for now in (1000, 1060, 1120, 5000, 5060):
            self.p.beat("times-square", "2026-12-14", now, gap=180)
        self.assertEqual(self.p.day("times-square", "2026-12-14")["seconds"], 180)

    def test_the_report(self):
        for screen in ("tv1", "tv2"):
            for t in range(0, 121, 20):
                self.report(t % 60, 1000 + t, screen)
        days = [(d, self.p.day("holt", d)) for d in ads.days_between("2026-12-14", "2026-12-15")]
        clock = lambda ts: f"t{ts}"
        got = ads.booking_report({"id": "ps"}, days, "2026-12-15", clock)
        self.assertEqual((got["plays"], got["seconds"], got["share"], got["daysPlayed"]), (4, 60, 25.0, 1))
        self.assertEqual([(s["name"], s["plays"]) for s in got["screens"]], [("TV1", 2), ("TV2", 2)])
        self.assertEqual((got["days"][0]["each"], got["days"][0]["from"], got["days"][0]["to"]),
                         ({"plays": 2, "seconds": 30}, "t1020", "t1120"))
        self.assertEqual(got["days"][1], {"date": "2026-12-15", "plays": 0, "seconds": 0, "screens": 0, "share": None,
                                          "each": None, "partial": True, "from": None, "to": None, "hours": ""})
        self.assertEqual((got["each"], got["eachSoFar"], got["hours"]), ({"plays": 2, "seconds": 30}, False, None))

        lines = ads.booking_csv({"id": "ps", "brand": "=HYPERLINK(1)"}, days, clock).splitlines()
        self.assertEqual(lines[0].lstrip("\ufeff"), "Date,Screen,Brand,Plays,Minutes on screen,On from,On until,Opening hours")
        self.assertEqual(lines[1], "2026-12-14,TV1,'=HYPERLINK(1),2,0.5,t1020,t1120,all day")
        self.assertEqual(len(lines), 3)

    def test_a_day_is_one_screen_not_all_of_them_added_up(self):
        """12 screens on a 4-minute loop for 12 hours: 180 plays a day each,
        not 2,160, and today (still going) doesn't drag the average down."""
        def day(screens, laps):
            return {"screens": {f"tv{i}": {"name": f"TV{i}", "plays": {"ps": laps, "house": 3 * laps},
                                           "seconds": {"ps": 60 * laps, "house": 180 * laps}} for i in range(screens)}}
        days = [("2026-12-14", {**day(12, 180), "hours": "10:00 to 22:00"}), ("2026-12-15", day(12, 10))]
        got = ads.booking_report({"id": "ps"}, days, "2026-12-15")
        self.assertEqual(got["each"], {"plays": 180, "seconds": 3 * 3600})
        self.assertEqual(got["plays"], 12 * 190)
        self.assertEqual(got["screens"][0]["each"], {"plays": 180, "seconds": 3 * 3600})
        self.assertEqual(got["hours"], {"text": "10:00 to 22:00", "from": "2026-12-14", "always": False})
        page = ads.booking_html(booking(), "Holt columns", got, [], "2026-12-15")
        for words in ("plays a day, on each screen", "3 h 00 min", "2,280", "15 December 2026 (so far)",
                      "From 14 December 2026, only time the store is open (10:00 to 22:00, local time) is counted."):
            self.assertIn(words, page)

    def test_only_today_so_far(self):
        got = ads.booking_report({"id": "ps"}, [("2026-12-14", {"screens": {"tv1": {"plays": {"ps": 4}, "seconds": {"ps": 120}}}})],
                                 "2026-12-14")
        self.assertEqual((got["each"], got["eachSoFar"]), ({"plays": 4, "seconds": 120}, True))
        self.assertIn("plays so far today, on each screen", ads.booking_html(booking(), "Holt", got, [], "2026-12-14"))

    def test_opening_hours(self):
        self.assertIsNone(ads.clean_hours(None))
        self.assertEqual(ads.clean_hours({"open": "10:00", "close": "21:30"}), {"open": "10:00", "close": "21:30"})
        for bad in ({"open": "10:00"}, {"open": "21:00", "close": "10:00"}, {"open": "25:00", "close": "26:00"}, "all day"):
            with self.subTest(bad), self.assertRaises(ads.AdError):
                ads.clean_hours(bad)
        h = {"open": "10:00", "close": "21:00"}
        self.assertEqual([ads.is_open(h, m) for m in (599, 600, 1259, 1260)], [False, True, True, False])
        self.assertTrue(ads.is_open(None, 0))
        self.p.opening("holt", "2026-12-14", "10:00 to 21:00")
        self.assertEqual(self.p.day("holt", "2026-12-14")["hours"], "10:00 to 21:00")
        self.assertEqual(len(self.p.to_save()), 1)
        self.p.opening("holt", "2026-12-14", "10:00 to 21:00")
        self.assertEqual(self.p.to_save(), [])

    def test_the_printed_report_is_safe(self):
        b = booking("<script>alert(1)</script>")
        page = ads.booking_html(b, "Holt <columns>", ads.booking_report(b, []),
                                [{"src": '"><script>', "caption": "<b>x"}], "2026-12-15")
        self.assertNotIn("<script>", page)
        self.assertIn("Figures up to 15 December 2026", page)
        self.assertNotIn("<b>x", page)
        self.assertNotIn("<script>", ads.billboard_html("Times Square", "<script>", "2026-12-14", "2026-12-14", [], []))


class FakeCopies:
    """Screen copies of four Drive files, each 15 seconds long but one."""
    records = {f"{n}{'x' * 24}": {"object": f"v/{n}.mp4", "durationSec": s}
               for n, s in (("tmrw", 30.02), ("play", 15.0), ("anker", 15.0))}

    def get(self, file_id):
        return self.records.get(file_id)

    def snapshot(self):
        return self.records, {"broken" + "x" * 24: {"error": "no picture in it"}}


def video(name):
    return {"url": f"/media/{name}{'x' * 24}", "title": name}


class Server(unittest.TestCase):
    TVS = ["tv1", "tv2", "tv3"]

    @classmethod
    def setUpClass(cls):
        serve.Handler._current_user = lambda self: dict(OWNER)
        serve.Handler._require_perm = lambda self, perm: dict(OWNER)
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for name in ("_current_user", "_require_perm"):
            if name in serve.Handler.__dict__:
                delattr(serve.Handler, name)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="screens-test-ads-run-")
        self.now = time.time()
        self.today = serve._city_today("TOR", self.now)
        self.bucket = {}          # what the job has written
        self.jobs = []            # what it was asked to make

        def stream(name, *a, **k):
            if name not in self.bucket:
                raise urllib.error.HTTPError(name, 404, "no", {}, None)
            yield 200, 0, len(self.bucket[name]) - 1, len(self.bucket[name]), self.bucket[name]

        def no_file_of_that_name(file_id):
            return None

        patches = [
            mock.patch.object(serve, "ADS_JSON", Path(self.dir) / "advertising.json"),
            mock.patch.object(serve, "ADS_PROOF_DIR", Path(self.dir) / "ad_proof"),
            mock.patch.object(serve, "_COPY_MAP", FakeCopies()),
            mock.patch.object(serve, "_ad_proof", ads.Proof(read=serve._ads_proof_read)),
            mock.patch.object(serve, "_ads_run_job", self.jobs.append),
            mock.patch.object(serve, "_library_lookup_by_drive_id", no_file_of_that_name),
            mock.patch.object(serve, "_save_per_screen_soon", lambda: None),
            mock.patch.object(serve, "_save_per_screen", lambda: None),
            mock.patch.object(serve, "_save_screens_soon", lambda: None),
            mock.patch.object(serve, "_save_events", lambda: None),
            mock.patch.object(serve.media_copies, "stream_object", stream),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.dir, True)

        serve._ads.clear()
        serve._ads.update(ads.default_data())
        serve._ads["placements"][0]["house"]["videos"] = [video("tmrw")]
        for d in self.TVS + ["elsewhere"]:
            serve._screens[d] = {"deviceId": d, "name": f"Holt {d}", "lastHeartbeat": self.now}
            st = serve._ensure_screen_state(d)
            st.update(items=[{"id": f"own-{d}", "url": "/media/own", "title": "Own", "durationSec": 10}],
                      mixSplash=True, contentMode="playlist", revision=5,
                      syncGroup="holt-columns" if d in self.TVS else None)
        self.addCleanup(self._tidy)

    def _tidy(self):
        for d in self.TVS + ["elsewhere", "tv9"]:
            serve._screens.pop(d, None)
            serve._per_screen.pop(d, None)
        serve._sync_groups.pop("holt-columns", None)
        serve._events.clear()
        serve._ads.clear()
        serve._ads.update(ads.default_data())

    # -- helpers --

    def req(self, method, path, body=None, raw=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data, h = raw, dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r, out

    def ok(self, method, path, body=None):
        r, out = self.req(method, path, body)
        self.assertEqual(r.status, 200, out)
        return json.loads(out)

    def book(self, brand="PlayStation", name="play", share=50, days=0, length=3, status="confirmed"):
        first = ads.days_between(self.today, "2099-01-01")[days]
        last = ads.days_between(first, "2099-01-01")[length]
        got = self.ok("POST", "/api/ads/bookings", {
            "placementId": "holt-columns", "brand": brand, "share": share, "videos": [video(name)],
            "startDate": first, "endDate": last, "status": status})
        return next(b for b in got["bookings"] if b["brand"] == brand)["id"]

    def finish(self, **change):
        """The job finishes whatever it was last asked to make."""
        spec = self.jobs[-1]
        made = ads.plan({k: spec[k] for k in ("orientation", "brands")})
        rec = {"state": "ready", "key": spec["key"], "run": spec["run"], "sha256": f"{len(self.jobs):064x}",
               "bytes": 5_000_000, "plan": made, **change}
        self.bucket[f"loops/{spec['key']}.json"] = json.dumps(rec).encode()
        return rec

    def tick(self, days=0):
        """Go round as the background thread would, until it would wait."""
        while True:
            serve._ads_wake.clear()
            serve._ads_tick(self.now + days * 86400)
            if not serve._ads_wake.is_set():
                return

    def on_air(self):
        self.book()
        self.tick()
        rec = self.finish()
        self.tick()
        return rec

    def items(self, d):
        return [i["id"] for i in serve._per_screen[d]["items"]]

    def place(self):
        return self.ok("GET", "/api/ads")["placements"][0]

    # -- tests --

    def test_a_booking_goes_on_and_comes_off_by_itself(self):
        bid = self.book()
        self.tick()
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual([[v["src"] for v in b["videos"]] for b in self.jobs[0]["brands"]], [["v/tmrw.mp4"], ["v/play.mp4"]])
        self.assertEqual(self.items("tv1"), ["own-tv1"])            # nothing changes until the loop is made
        self.assertEqual(self.place()["today"]["loop"]["state"], "building")

        rec = self.finish()
        self.tick()
        item = serve._per_screen["tv1"]["items"][0]
        self.assertEqual(item["url"], f"/media/loop/{rec['sha256']}.mp4")
        self.assertEqual(item["durationSec"], rec["plan"]["seconds"])
        for d in self.TVS:
            self.assertEqual(self.items(d), [item["id"]])
            self.assertIs(serve._per_screen[d]["mixSplash"], False)
            self.assertEqual(serve._per_screen[d]["revision"], 6)
        self.assertEqual(self.items("elsewhere"), ["own-elsewhere"])
        self.assertIn("holt-columns", serve._sync_groups)           # they start together
        place = self.place()
        self.assertTrue(all(s["on"] for s in place["screens"]))
        self.assertEqual(len(place["screens"]), 3)
        self.assertTrue(serve._ads_find("bookings", bid)["firstOnAt"])

        self.tick()
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(serve._per_screen["tv1"]["revision"], 6)   # a screen that's right is left alone

        self.tick(days=4)                                           # the day after it ends
        for d in self.TVS:
            self.assertEqual(self.items(d), [f"own-{d}"])
            self.assertIs(serve._per_screen[d]["mixSplash"], True)
        self.assertEqual(serve._ads["live"], {})

    def test_it_is_all_still_there_after_a_restart(self):
        self.on_air()
        saved = json.loads(serve.ADS_JSON.read_text())
        self.assertEqual(saved, serve._ads)
        serve._ads.clear()
        serve._ads.update(ads.load(saved))
        self.tick(days=4)
        self.assertEqual(self.items("tv2"), ["own-tv2"])

    def test_the_next_mix_is_made_before_its_day(self):
        self.on_air()
        self.book("Anker", "anker", 25, days=1, length=1)
        self.tick()
        self.assertEqual(len(self.jobs), 2)
        self.assertEqual([(len(d["brands"]), d["loop"]["state"]) for d in self.place()["coming"]],
                         [(3, "building"), (2, "ready")])           # with Anker, then without
        now_on = self.items("tv1")
        second = self.finish()
        self.tick()
        self.assertEqual(self.items("tv1"), now_on)
        self.tick(days=1)
        self.assertEqual(serve._per_screen["tv1"]["items"][0]["url"], f"/media/loop/{second['sha256']}.mp4")
        self.tick(days=3)                                           # Anker's over, PlayStation isn't
        self.assertEqual(self.items("tv1"), now_on)
        self.tick(days=4)
        self.assertEqual(self.items("tv1"), ["own-tv1"])

    def test_what_is_on_stays_on_until_a_changed_loop_is_ready(self):
        self.on_air()
        bid = self.ok("GET", "/api/ads")["bookings"][0]["id"]
        was = self.items("tv1")
        self.ok("PATCH", f"/api/ads/bookings/{bid}", {"share": 25})
        self.tick()
        self.assertEqual(self.items("tv1"), was)
        self.finish()
        self.tick()
        self.assertNotEqual(self.items("tv1"), was)
        self.tick(days=4)
        self.assertEqual(self.items("tv1"), ["own-tv1"])

    def test_a_playlist_pushed_by_hand_is_left_alone(self):
        self.on_air()
        serve._per_screen["tv2"]["items"] = [{"id": "by-hand", "url": "/media/h", "durationSec": 5}]
        self.tick()
        self.assertEqual(self.items("tv2"), ["by-hand"])
        self.assertEqual([s["name"] for s in self.place()["screens"] if not s["on"]], ["Holt tv2"])

        self.ok("POST", "/api/ads/placements/holt-columns/retake")
        self.tick()
        self.assertEqual(self.items("tv2"), self.items("tv1"))
        self.tick(days=4)
        self.assertEqual(self.items("tv2"), ["by-hand"])            # its latest playlist comes back
        self.assertEqual(self.items("tv1"), ["own-tv1"])

    def test_pausing_gives_the_screens_back(self):
        self.on_air()
        self.ok("PATCH", "/api/ads/placements/holt-columns", {"paused": True})
        self.tick()
        self.assertEqual(self.items("tv1"), ["own-tv1"])
        self.ok("PATCH", "/api/ads/placements/holt-columns", {"paused": False})
        self.tick()
        self.assertTrue(ads.is_loop(serve._per_screen["tv1"]["items"]))

    def test_a_draft_never_reaches_a_screen(self):
        bid = self.book(status="draft")
        self.tick()
        self.assertEqual(self.jobs, [])
        self.ok("PATCH", f"/api/ads/bookings/{bid}", {"status": "confirmed"})
        self.tick()
        self.assertEqual(len(self.jobs), 1)

    def test_screens_joining_and_leaving_the_group(self):
        self.on_air()
        serve._screens["tv9"] = {"deviceId": "tv9", "name": "New"}
        serve._ensure_screen_state("tv9").update(items=[], syncGroup="holt-columns")
        serve._per_screen["tv3"]["syncGroup"] = None
        self.tick()
        self.assertTrue(ads.is_loop(serve._per_screen["tv9"]["items"]))
        self.assertEqual(self.items("tv3"), ["own-tv3"])

    def test_an_event_plays_over_the_loop(self):
        snap = {"items": [{"id": "own-tv1", "url": "/media/own"}], "mixSplash": True, "revision": 5}
        serve._events.append({"id": "ev", "state": "active", "snapshots": {"tv1": snap}, "controlled": {}})
        serve._per_screen["tv1"]["items"] = [{"id": "event", "url": "/media/e"}]
        self.on_air()
        self.assertEqual(self.items("tv1"), ["event"])
        self.assertTrue(ads.is_loop(snap["items"]))                 # it shows when the event ends
        self.tick(days=4)
        self.assertEqual([i["id"] for i in snap["items"]], ["own-tv1"])

    def test_a_loop_that_fails_says_why_and_can_be_tried_again(self):
        self.book()
        self.tick()
        self.finish(state="failed", error="Playing every video once takes 300 s")
        self.tick()
        got = self.place()["today"]["loop"]
        self.assertEqual((got["state"], got["error"]), ("failed", "Playing every video once takes 300 s"))
        self.tick()
        self.assertEqual(len(self.jobs), 1)                         # it isn't tried over and over
        self.ok("POST", f"/api/ads/loops/{got['key']}/retry")
        self.tick()
        self.assertEqual(len(self.jobs), 2)                         # the old failure doesn't count
        self.assertEqual(self.place()["today"]["loop"]["state"], "building")
        self.finish()
        self.tick()
        self.assertTrue(ads.is_loop(serve._per_screen["tv1"]["items"]))

    def test_a_job_that_never_answers_is_given_up_on(self):
        self.book()
        self.tick()
        serve._ads_tick(self.now + serve._ADS_LOOP_MAX_SEC + 1)
        self.assertEqual(self.place()["today"]["loop"]["state"], "failed")

    def test_a_job_that_will_not_start(self):
        with mock.patch.object(serve, "_ads_run_job", side_effect=RuntimeError("loops are only made on the live server")):
            self.book()
            self.tick()
        self.assertIn("only made on the live server", self.place()["today"]["loop"]["error"])

    def test_a_loop_already_in_the_bucket_is_used(self):
        self.on_air()
        serve._ads["loops"].clear()
        self.tick()
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(next(iter(serve._ads["loops"].values()))["state"], "ready")

    def test_a_video_that_is_not_ready_says_so(self):
        self.book(name="unknown")
        self.tick()
        self.assertEqual(self.jobs, [])
        self.assertIn("still being prepared", self.place()["today"]["problem"])
        self.book("Anker", "broken", 25)
        bid = next(b["id"] for b in self.ok("GET", "/api/ads")["bookings"] if b["brand"] == "PlayStation")
        self.ok("PATCH", f"/api/ads/bookings/{bid}", {"status": "draft"})
        self.assertIn("no picture in it", self.place()["today"]["problem"])

    def test_the_editor_shows_the_loop_before_saving(self):
        got = self.ok("POST", "/api/ads/plan", {"placementId": "holt-columns", "brand": "Anker", "share": 25,
                                                "videos": [video("anker")], "startDate": self.today, "endDate": self.today})
        self.assertEqual({b["brand"]: b["share"] for b in got["plan"]["brands"]}, {"tm:rw": 75.0, "Anker": 25.0})
        self.assertEqual(self.ok("GET", "/api/ads")["bookings"], [])
        self.book(share=80)
        got = self.ok("POST", "/api/ads/plan", {"placementId": "holt-columns", "brand": "Anker", "share": 25,
                                                "videos": [video("anker")], "startDate": self.today, "endDate": self.today})
        self.assertIn("more than 100%", got["problem"])

    def test_what_is_refused(self):
        bid = self.book(share=80)
        for method, path, body, status in (
                ("POST", "/api/ads/bookings", {"placementId": "holt-columns", "brand": "Anker", "share": 25, "status": "confirmed",
                                               "videos": [video("anker")], "startDate": self.today, "endDate": self.today}, 400),
                ("PATCH", "/api/ads/bookings/bk-nope", {"share": 10}, 404),
                ("DELETE", "/api/ads/bookings", None, 404),
                ("POST", f"/api/ads/bookings/{bid}", {"share": 10}, 404),
                ("DELETE", "/api/ads/placements/holt-columns", None, 409),
                ("POST", "/api/ads/placements", {"name": "Again", "group": "holt-columns", "city": "TOR"}, 400),
                ("POST", "/api/ads/placements", {"name": "X", "group": "g", "city": "Atlantis"}, 400),
                ("POST", "/api/ads/placements/holt-columns/retake", {}, 409),
                ("POST", "/api/ads/loops/nope/retry", {}, 404),
                ("GET", "/api/ads/photos/ph-nope", None, 404),
                ("GET", "/api/ads/photos/..%2f..%2fusers", None, 404),
                ("GET", "/api/ads/bookings/bk-nope/proof", None, 404),
                ("GET", "/api/ads/billboard/proof?from=x&to=y", None, 400)):
            with self.subTest(path=path, method=method):
                r, out = self.req(method, path, body)
                self.assertEqual(r.status, status, out)

    def test_a_booking_that_played_is_kept(self):
        self.on_air()
        bid = self.ok("GET", "/api/ads")["bookings"][0]["id"]
        self.assertEqual(self.req("DELETE", f"/api/ads/bookings/{bid}")[0].status, 409)
        other = self.book("Anker", "anker", 10, days=2)
        self.ok("DELETE", f"/api/ads/bookings/{other}")
        self.assertEqual(len(self.ok("GET", "/api/ads")["bookings"]), 1)

    def test_who_can_do_what(self):
        for role, view, edit in (("owner", True, True), ("admin", True, True), ("manager", True, False),
                                 ("viewer", False, False), ("brand_partner", False, False)):
            u = {"id": "x", "role": role, "status": "active"}
            self.assertEqual((auth.has_permission(u, "ads.view"), auth.has_permission(u, "ads.edit")), (view, edit), role)

    def test_proof_from_heartbeats(self):
        self.on_air()
        bid = self.ok("GET", "/api/ads")["bookings"][0]["id"]
        item = serve._per_screen["tv1"]["items"][0]
        length = item["durationSec"]
        for t in range(0, 121, 20):
            with mock.patch.object(serve.time, "time", lambda t=t: self.now + t):
                self.req("POST", "/api/screens/heartbeat", {
                    "deviceId": "tv1", "sync": {"group": "holt-columns", "itemId": item["id"], "itemIndex": 0,
                                                "positionMs": int(t % length * 1000), "state": "playing"}})
        got = self.ok("GET", f"/api/ads/bookings/{bid}/proof")
        self.assertEqual((got["report"]["seconds"], got["report"]["share"]), (60, 50.0))
        self.assertEqual(got["report"]["screens"][0]["name"], "Holt tv1")
        serve._ads_save_proof()
        self.assertTrue((Path(self.dir) / "ad_proof" / "holt-columns" / f"{self.today}.json").is_file())

        r, out = self.req("GET", f"/api/ads/bookings/{bid}/proof.csv")
        self.assertIn('filename="PlayStation-Holt-columns-proof-of-play.csv"', r.getheader("Content-Disposition"))
        self.assertIn(f"{self.today},Holt tv1,PlayStation,", out.decode("utf-8-sig"))
        r, out = self.req("GET", f"/api/ads/bookings/{bid}/proof.html")
        self.assertIn("PlayStation at Holt columns", out.decode())

    def test_nothing_counts_while_the_store_is_shut(self):
        self.on_air()
        local = serve._city_local("TOR", self.now)
        shut = {"open": "23:00", "close": "23:30"} if local.hour < 12 else {"open": "00:00", "close": "00:30"}
        self.ok("PATCH", "/api/ads/placements/holt-columns", {"hours": shut})
        self.assertEqual(self.place()["hours"], shut)
        item = serve._per_screen["tv1"]["items"][0]["id"]
        for t in (0, 20, 40):
            serve._ads_note_playing("tv1", {"itemId": item, "positionMs": t * 1000, "state": "playing", "receivedAt": self.now + t})
        self.assertEqual(serve._ad_proof.day("holt-columns", self.today)["screens"], {})
        self.ok("PATCH", "/api/ads/placements/holt-columns", {"hours": None})
        for t in (60, 80):
            serve._ads_note_playing("tv1", {"itemId": item, "positionMs": t * 1000, "state": "playing", "receivedAt": self.now + t})
        self.assertIn("tv1", serve._ad_proof.day("holt-columns", self.today)["screens"])
        self.assertEqual(self.req("PATCH", "/api/ads/placements/holt-columns", {"hours": {"open": "21:00", "close": "10:00"}})[0].status, 400)

    def test_other_content_is_not_counted(self):
        self.on_air()
        for item, state in (("own-tv1", "playing"), (serve._per_screen["tv1"]["items"][0]["id"], "loading")):
            for t in (0, 20):
                serve._ads_note_playing("tv1", {"itemId": item, "positionMs": t * 1000, "state": state, "receivedAt": self.now + t})
        self.assertEqual(serve._ad_proof.day("holt-columns", self.today)["screens"], {})

    def test_photos(self):
        bid = self.book()
        jpeg = b"\xff\xd8\xff\xe0" + b"x" * 500
        r, out = self.req("POST", f"/api/ads/photos?booking={bid}&caption=By%20the%20till", raw=jpeg,
                          headers={"Content-Type": "image/jpeg"})
        self.assertEqual(r.status, 200, out)
        photo = json.loads(out)["photos"][0]
        self.assertEqual(photo["caption"], "By the till")
        r, out = self.req("GET", photo["src"])
        self.assertEqual((r.getheader("Content-Type"), out), ("image/jpeg", jpeg))
        self.assertIn(photo["src"], self.req("GET", f"/api/ads/bookings/{bid}/proof.html")[1].decode())
        self.ok("DELETE", photo["src"])
        self.assertEqual(self.req("GET", photo["src"])[0].status, 404)
        self.assertEqual(self.req("POST", f"/api/ads/photos?booking={bid}", raw=b"<html>nope</html>")[0].status, 400)
        self.assertEqual(self.req("POST", "/api/ads/photos?booking=nope", raw=jpeg)[0].status, 404)

    def test_billboard_proof(self):
        ny = serve._city_today("NYC")
        now = time.time()
        for t in (0, 60, 120):
            serve._ads_billboard_seen(now + t)
        for _ in range(3):
            serve._ads_billboard_seen(now, b"\xff\xd8\xff\xe0picture")
        got = self.ok("GET", f"/api/ads/billboard/proof?from={ny}&to={ny}")
        self.assertEqual(got["days"][0]["pictures"], 1)             # one an hour is kept
        self.assertEqual(got["days"][0]["seconds"], 120)
        r, out = self.req("GET", got["pictures"][0]["src"])
        self.assertEqual(out, b"\xff\xd8\xff\xe0picture")
        page = self.req("GET", f"/api/ads/billboard/proof.html?from={ny}&to={ny}&brand=Anker")[1].decode()
        self.assertIn("Anker at Times Square", page)

    def test_a_screen_can_fetch_the_loop(self):
        rec = self.on_air()
        self.bucket[f"v/{rec['sha256']}.mp4"] = b"the loop"
        r, out = self.req("GET", f"/media/loop/{rec['sha256']}.mp4")
        self.assertEqual((r.status, out), (200, b"the loop"))
        r, out = self.req("GET", f"/media/loop/{'9' * 64}.mp4")
        self.assertGreaterEqual(r.status, 400)
        self.assertEqual(self.req("GET", "/media/loop/../../users.json")[0].status, 404)


class LoopJob(unittest.TestCase):
    SPEC = {"key": "k" * 32, "run": "r1", "orientation": "portrait", "brands": [
        {"share": 50, "videos": [{"src": "v/a.mp4"}]}, {"share": 50, "videos": [{"src": "v/b.mp4"}, {"src": "v/a.mp4"}]}]}

    def run_job(self, build):
        wrote, sent, fetched = {}, [], []

        def stream(name, *a, **k):
            fetched.append(name)
            yield 200, 0, 3, 4, name.encode()

        with mock.patch.object(loop_job.mc, "stream_object", stream), \
             mock.patch.object(loop_job.mc, "put_json", lambda name, obj: wrote.update({name: obj})), \
             mock.patch.object(loop_job.mc, "upload_file", lambda *a: sent.append(a[1:])), \
             mock.patch.object(loop_job.stitched_loop, "build", build), \
             mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(loop_job.main(json.dumps(self.SPEC)), 0)
        return wrote["loops/" + "k" * 32 + ".json"], sent, fetched

    def test_makes_and_reports_a_loop(self):
        def build(brands, out, orientation, cache=None):
            self.assertEqual([len(b["videos"]) for b in brands], [1, 2])
            self.assertEqual(brands[0]["videos"][0].read_bytes(), b"v/a.mp4")
            out.write_bytes(b"made")
            return {"seconds": 30, "brands": [], "slots": [{"start": 0, "seconds": 30, "brand": "0", "video": "/tmp/x"}]}
        rec, sent, fetched = self.run_job(build)
        self.assertEqual(sorted(fetched), ["v/a.mp4", "v/b.mp4"])   # each fetched once
        got = ads.clean_result(rec)
        self.assertEqual((got["state"], got["run"], got["bytes"]), ("ready", "r1", 4))
        self.assertEqual(sent[0], (f"v/{got['sha256']}.mp4", "video/mp4", loop_job.CACHE_FOREVER))

    def test_says_when_it_cannot(self):
        def build(*a, **k):
            raise stitched_loop.LoopError("Use fewer or shorter videos")
        rec, sent, _ = self.run_job(build)
        self.assertEqual((rec["state"], rec["error"], rec["run"], sent), ("failed", "Use fewer or shorter videos", "r1", []))

    def test_only_reads_the_bucket_and_https(self):
        for src in ("http://example.com/x.mp4", "file:///etc/passwd", "/etc/passwd", "copies/x.json"):
            with self.subTest(src), self.assertRaises(ValueError):
                loop_job.fetch(src, Path(tempfile.mkdtemp()) / "x")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_for_real(self):
        import subprocess
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        for n, colour in (("a", "red"), ("b", "blue")):
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={colour}:s=1080x1920:r=30:d=2",
                            "-pix_fmt", "yuv420p", str(tmp / f"{n}.mp4")], check=True)
        wrote = {}

        def stream(name, *a, **k):
            yield 200, 0, 0, 0, (tmp / name.removeprefix("v/")).read_bytes()

        def upload(path, name, *a):
            shutil.copy(path, tmp / "out.mp4")

        with mock.patch.object(loop_job.mc, "stream_object", stream), \
             mock.patch.object(loop_job.mc, "put_json", lambda name, obj: wrote.update(obj)), \
             mock.patch.object(loop_job.mc, "upload_file", upload), mock.patch("sys.stdout", io.StringIO()):
            loop_job.main(json.dumps(self.SPEC))
        got = ads.clean_result(wrote)
        self.assertEqual(got["state"], "ready", wrote)
        self.assertEqual((tmp / "out.mp4").stat().st_size, got["bytes"])
        self.assertEqual(sum(s["seconds"] for s in got["slots"]), got["seconds"])


if __name__ == "__main__":
    unittest.main()
