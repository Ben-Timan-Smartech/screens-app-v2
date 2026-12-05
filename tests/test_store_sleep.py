"""Store sleep schedule logic (store_sleep.py, 05/12/2026)."""

import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import store_sleep as ss  # noqa: E402

LDN = "Europe/London"
NYC = "America/New_York"


def at(y, m, d, hh, mm, tz=LDN) -> float:
    return dt.datetime(y, m, d, hh, mm, tzinfo=ss._zone(tz)).timestamp()


def week(open_="10:00", close="20:00", sunday=("12:00", "18:00")):
    w = {d: {"open": open_, "close": close} for d in ss.DAYS}
    w["sun"] = {"open": sunday[0], "close": sunday[1]} if sunday else None
    return w


def cfg(**kw):
    base = {"enabled": True, "week": week(), "dates": {}}
    base.update(kw)
    return ss.validate_config(base)


class Validate(unittest.TestCase):
    def test_defaults_and_normalising(self):
        c = cfg()
        self.assertEqual((c["sleepAfterMin"], c["wakeBeforeMin"]), (30, 30))
        self.assertEqual(c["week"]["mon"], {"open": "10:00", "close": "20:00"})

    def test_closed_dates_and_bad_input(self):
        c = cfg(dates={"2026-12-25": None, "2026-12-24": {"open": "09:00", "close": "18:00"}})
        self.assertEqual(list(c["dates"]), ["2026-12-24", "2026-12-25"])
        self.assertEqual(c["dates"]["2026-12-25"], {"closed": True})
        for bad in ({"week": {"mon": {"open": "9am", "close": "20:00"}}},
                    {"week": {"funday": None}},
                    {"week": {"mon": {"open": "10:00", "close": "10:00"}}},
                    {"dates": {"2026-02-30": None}},
                    {"sleepAfterMin": -5},
                    {"wakeBeforeMin": 1000},
                    {"enabled": True, "week": {}}):
            with self.assertRaises(ss.Invalid, msg=bad):
                ss.validate_config({"week": week(), **bad})

    def test_off_without_hours_is_fine(self):
        c = ss.validate_config({"enabled": False})
        self.assertFalse(c["enabled"])
        self.assertIsNone(ss.state(c, LDN, at(2026, 12, 7, 23, 0)))


class Schedule(unittest.TestCase):
    def test_margins(self):
        c = cfg()                                   # Mon 10:00-20:00
        mon = (2026, 12, 7)
        self.assertTrue(ss.state(c, LDN, at(*mon, 9, 29))["asleep"])
        self.assertFalse(ss.state(c, LDN, at(*mon, 9, 30))["asleep"])     # 30 min before opening
        self.assertFalse(ss.state(c, LDN, at(*mon, 20, 29))["asleep"])    # 30 min after closing
        st = ss.state(c, LDN, at(*mon, 20, 30))
        self.assertTrue(st["asleep"])
        self.assertEqual(st["untilTs"], at(2026, 12, 8, 9, 30))           # Tuesday's wake

    def test_until_while_awake_is_the_next_sleep(self):
        st = ss.state(cfg(), LDN, at(2026, 12, 7, 12, 0))
        self.assertEqual((st["asleep"], st["untilTs"]), (False, at(2026, 12, 7, 20, 30)))

    def test_closed_sunday_and_one_off_dates(self):
        c = cfg(week=week(sunday=None),
                dates={"2026-12-24": {"open": "09:00", "close": "18:00"}, "2026-12-25": None})
        sun = ss.state(c, LDN, at(2026, 12, 13, 13, 0))
        self.assertTrue(sun["asleep"])
        self.assertEqual(sun["untilTs"], at(2026, 12, 14, 9, 30))
        self.assertFalse(ss.state(c, LDN, at(2026, 12, 24, 8, 45))["asleep"])
        self.assertTrue(ss.state(c, LDN, at(2026, 12, 24, 18, 45))["asleep"])
        xmas = ss.state(c, LDN, at(2026, 12, 25, 12, 0))
        self.assertTrue(xmas["asleep"])
        self.assertEqual(xmas["untilTs"], at(2026, 12, 26, 9, 30))

    def test_after_midnight_close(self):
        c = cfg(week={d: {"open": "18:00", "close": "02:00"} for d in ss.DAYS})
        self.assertFalse(ss.state(c, LDN, at(2026, 12, 8, 1, 0))["asleep"])   # Monday's night, still open
        self.assertFalse(ss.state(c, LDN, at(2026, 12, 8, 2, 20))["asleep"])
        self.assertTrue(ss.state(c, LDN, at(2026, 12, 8, 2, 31))["asleep"])

    def test_store_time_zone_and_clock_change(self):
        c = cfg()
        self.assertFalse(ss.state(c, NYC, at(2026, 12, 7, 19, 0, NYC))["asleep"])
        self.assertTrue(ss.state(c, NYC, at(2026, 12, 7, 21, 0, NYC))["asleep"])
        # UK clocks go back on 25/10/2026: the wake is still 09:30 local.
        st = ss.state(c, LDN, at(2026, 10, 24, 22, 0))
        self.assertEqual(st["untilTs"], at(2026, 10, 25, 11, 30))       # Sunday opens 12:00

    def test_windows_merge_and_cover_the_week(self):
        c = cfg(week={d: {"open": "00:00", "close": "23:45"} for d in ss.DAYS})
        w = ss.awake_windows(c, LDN, at(2026, 12, 7, 12, 0))
        self.assertEqual(len(w), 1)                 # margins join every day into one window
        self.assertFalse(ss.state(c, LDN, at(2026, 12, 9, 23, 50))["asleep"])


class Overrides(unittest.TestCase):
    def setUp(self):
        self.c = cfg()
        self.night = at(2026, 12, 7, 23, 0)
        self.w = ss.awake_windows(self.c, LDN, self.night)

    def test_wake_for_minutes_then_back_to_schedule(self):
        until = ss.override_until("wake", self.w, self.night, minutes=60)
        ov = {"mode": "wake", "until": until}
        self.assertFalse(ss.state(self.c, LDN, self.night, ov)["asleep"])
        self.assertTrue(ss.state(self.c, LDN, until + 1, ov)["asleep"])

    def test_wake_until_next_closing_runs_through_the_next_day(self):
        until = ss.override_until("wake", self.w, self.night, until_closing=True)
        self.assertEqual(until, at(2026, 12, 8, 20, 30))

    def test_sleep_now_lasts_until_the_next_opening(self):
        noon = at(2026, 12, 7, 12, 0)
        w = ss.awake_windows(self.c, LDN, noon)
        until = ss.override_until("sleep", w, noon)
        self.assertEqual(until, at(2026, 12, 8, 9, 30))
        st = ss.state(self.c, LDN, noon, {"mode": "sleep", "until": until})
        self.assertEqual((st["asleep"], st["reason"]), (True, "sleep"))

    def test_bad_requests(self):
        for kw in ({"minutes": 0}, {"minutes": True}, {"minutes": 99999}, {}):
            with self.assertRaises(ss.Invalid, msg=kw):
                ss.override_until("wake", self.w, self.night, **kw)
        with self.assertRaises(ss.Invalid):
            ss.override_until("nap", self.w, self.night)


class PlayerBlock(unittest.TestCase):
    def test_fallback_zone_matches_the_rules(self):
        z = ss._RuleZone(0, False, "LDN")
        summer = dt.datetime(2026, 7, 1, 12, 0, tzinfo=z)
        self.assertEqual(summer.utcoffset(), dt.timedelta(hours=1))
        self.assertEqual(dt.datetime(2026, 12, 1, 12, 0, tzinfo=z).utcoffset(), dt.timedelta(0))
        ny = ss._RuleZone(-5, True, "NYC")
        self.assertEqual(dt.datetime(2026, 7, 1, 12, 0, tzinfo=ny).utcoffset(), dt.timedelta(hours=-4))
        t = dt.datetime(2026, 7, 1, 11, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(dt.datetime.fromtimestamp(t, ny).hour, 7)

    def test_block_shape_and_event(self):
        c = cfg()
        night = at(2026, 12, 7, 23, 0)
        st = ss.state(c, LDN, night)
        b = ss.player_block(st, night)
        self.assertTrue(b["asleep"])
        self.assertEqual(b["message"], "Sleeping. Tap to wake.")
        self.assertEqual(b["touchWakeMin"], 10)
        self.assertGreaterEqual(len(b["awakeWindows"]), 7)
        first = b["awakeWindows"][0]
        self.assertEqual(first[0], int(at(2026, 12, 8, 9, 30) * 1000))
        self.assertIsNone(b["override"])
        ev = ss.player_block(st, night, event_until=night + 3600)
        self.assertFalse(ev["asleep"])
        self.assertEqual(ev["override"], {"mode": "wake", "untilMs": int((night + 3600) * 1000)})


if __name__ == "__main__":
    unittest.main()
