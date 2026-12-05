"""Store sleep (05/12/2026): screens go black while their store is closed.

Ben's rules:
  * Opening hours are typed in the CMS per store: a weekly table plus
    one-off dates (late openings, Christmas Day, Boxing Day).
  * Screens sleep 30 minutes after closing and wake 30 minutes before
    opening (per store, editable).
  * A sleeping screen is black, with "Sleeping. Tap to wake." fading in now
    and then. A tap keeps it awake until 10 minutes after the last touch.
  * "Wake store" in the CMS asks how long each time; "Sleep now" sleeps the
    store until its next opening.
  * Street-facing screens never sleep (per-screen setting); a store with no
    hours, or sleep switched off, never sleeps.

This module is the pure part: validating a store's hours and working out the
awake windows. The server sends each screen its awake windows for the next
days, not just "asleep until 08:30", so a box that loses its network still
wakes for opening. Beyond the windows sent, the player stays awake.

Times are local to the store's city. A close at or before the open means the
store closes after midnight.
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Optional

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_SLEEP_AFTER_MIN = 30
DEFAULT_WAKE_BEFORE_MIN = 30
MAX_MARGIN_MIN = 240
TOUCH_WAKE_MIN = 10
MESSAGE_TOUCH = "Sleeping. Tap to wake."
MESSAGE_REMOTE = "Sleeping. Press any button to wake."
WINDOW_DAYS = 8               # how far ahead each screen is told
MAX_DATES = 400               # one-off dates kept per store
WAKE_CHOICES_MIN = (60, 240)  # the CMS offers these plus "until next closing"
MAX_OVERRIDE_SEC = 7 * 24 * 3600

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Invalid(ValueError):
    """A store's hours or a wake/sleep request didn't make sense."""


def _minutes(hhmm: str) -> int:
    m = _HHMM.match(hhmm or "")
    if not m:
        raise Invalid(f"'{hhmm}' isn't a time like 09:30")
    return int(m.group(1)) * 60 + int(m.group(2))


def _clean_hours(v, where: str) -> Optional[dict]:
    """One day's hours: {"open","close"}, or None for closed all day."""
    if v is None or v is False:
        return None
    if not isinstance(v, dict):
        raise Invalid(f"{where}: send open and close, or null for closed")
    if v.get("closed"):
        return None
    o, c = v.get("open"), v.get("close")
    if not isinstance(o, str) or not isinstance(c, str):
        raise Invalid(f"{where}: send open and close, or null for closed")
    if _minutes(o) == _minutes(c):
        raise Invalid(f"{where}: opening and closing are the same time")
    return {"open": o, "close": c}


def _clean_margin(v, name: str, default: int) -> int:
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
        raise Invalid(f"{name} must be a whole number of minutes")
    v = int(v)
    if v < 0 or v > MAX_MARGIN_MIN:
        raise Invalid(f"{name} must be between 0 and {MAX_MARGIN_MIN} minutes")
    return v


def validate_config(body: dict) -> dict:
    """A store's sleep settings as sent by the CMS, checked and normalised.

    {"enabled": bool,
     "week": {"mon": {"open": "10:00", "close": "21:00"} | null, ...},
     "dates": {"2026-12-24": {"open": "09:00", "close": "18:00"} | {"closed": true}},
     "sleepAfterMin": 30, "wakeBeforeMin": 30}
    """
    if not isinstance(body, dict):
        raise Invalid("send the store's hours as an object")
    week_in = body.get("week") or {}
    if not isinstance(week_in, dict):
        raise Invalid("week must be an object keyed mon..sun")
    unknown = [k for k in week_in if k not in DAYS]
    if unknown:
        raise Invalid(f"unknown day(s): {', '.join(sorted(unknown))}")
    week = {d: _clean_hours(week_in.get(d), d) for d in DAYS}
    dates_in = body.get("dates") or {}
    if not isinstance(dates_in, dict):
        raise Invalid("dates must be an object keyed YYYY-MM-DD")
    if len(dates_in) > MAX_DATES:
        raise Invalid(f"at most {MAX_DATES} one-off dates")
    dates = {}
    for k, v in dates_in.items():
        if not isinstance(k, str) or not _DATE.match(k):
            raise Invalid(f"'{k}' isn't a date like 2026-12-24")
        try:
            _dt.date.fromisoformat(k)
        except ValueError:
            raise Invalid(f"'{k}' isn't a real date")
        hours = _clean_hours(v, k)
        dates[k] = hours if hours else {"closed": True}
    enabled = bool(body.get("enabled"))
    if enabled and not any(week.values()) and not any(not v.get("closed") for v in dates.values()):
        raise Invalid("add opening hours before switching sleep on")
    return {
        "enabled": enabled,
        "week": week,
        "dates": dict(sorted(dates.items())),
        "sleepAfterMin": _clean_margin(body.get("sleepAfterMin"), "sleepAfterMin", DEFAULT_SLEEP_AFTER_MIN),
        "wakeBeforeMin": _clean_margin(body.get("wakeBeforeMin"), "wakeBeforeMin", DEFAULT_WAKE_BEFORE_MIN),
    }


def hours_on(cfg: dict, day: _dt.date) -> Optional[dict]:
    """The store's hours on a local date: a one-off date beats the week."""
    d = (cfg.get("dates") or {}).get(day.isoformat())
    if d is not None:
        return None if d.get("closed") else d
    return (cfg.get("week") or {}).get(DAYS[day.weekday()])


def _nth_sunday(y: int, m: int, n: int) -> int:
    first = _dt.date(y, m, 1)
    return 1 + (6 - first.weekday()) % 7 + 7 * (n - 1)


def _last_sunday(y: int, m: int) -> int:
    last = (_dt.date(y + (m == 12), m % 12 + 1, 1) - _dt.timedelta(days=1))
    return last.day - (last.weekday() + 1) % 7


class _RuleZone(_dt.tzinfo):
    """Fallback when the system has no time zone database (Windows without
    tzdata): the store cities' own summer-time rules, as serve._city_today."""

    def __init__(self, std_hours: int, us: bool, name: str):
        self._std = _dt.timedelta(hours=std_hours)
        self._us = us
        self._name = name

    def _is_dst_utc(self, utc: _dt.datetime) -> bool:
        y = utc.year
        if self._us:
            start = _dt.datetime(y, 3, _nth_sunday(y, 3, 2), 2) - self._std
            end = _dt.datetime(y, 11, _nth_sunday(y, 11, 1), 2) - self._std - _dt.timedelta(hours=1)
        else:
            start = _dt.datetime(y, 3, _last_sunday(y, 3), 1)
            end = _dt.datetime(y, 10, _last_sunday(y, 10), 1)
        return start <= utc < end

    def utcoffset(self, dt):
        if dt is None:
            return self._std
        local = dt.replace(tzinfo=None)
        if self._is_dst_utc(local - self._std - _dt.timedelta(hours=1)):
            return self._std + _dt.timedelta(hours=1)
        return self._std

    def dst(self, dt):
        return self.utcoffset(dt) - self._std

    def fromutc(self, dt):
        utc = dt.replace(tzinfo=None)
        off = self._std + (_dt.timedelta(hours=1) if self._is_dst_utc(utc) else _dt.timedelta(0))
        return (utc + off).replace(tzinfo=self)

    def tzname(self, dt):
        return self._name


_FALLBACK_ZONES = {
    "Europe/London": (0, False), "Europe/Berlin": (1, False), "Europe/Rome": (1, False),
    "America/New_York": (-5, True), "America/Toronto": (-5, True),
}


def _zone(tz_name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        std, us = _FALLBACK_ZONES[tz_name]
        return _RuleZone(std, us, tz_name)


def awake_windows(cfg: dict, tz_name: str, now: float, days: int = WINDOW_DAYS) -> list[tuple[float, float]]:
    """Epoch-second (start, end) windows when screens should be awake: each
    day's opening hours widened by the margins, merged where they touch.
    Covers yesterday (a late close may still be running) to `days` ahead."""
    tz = _zone(tz_name)
    today = _dt.datetime.fromtimestamp(now, tz).date()
    before = _dt.timedelta(minutes=cfg.get("wakeBeforeMin", DEFAULT_WAKE_BEFORE_MIN))
    after = _dt.timedelta(minutes=cfg.get("sleepAfterMin", DEFAULT_SLEEP_AFTER_MIN))
    raw = []
    for i in range(-1, days + 1):
        day = today + _dt.timedelta(days=i)
        h = hours_on(cfg, day)
        if not h:
            continue
        o, c = _minutes(h["open"]), _minutes(h["close"])
        start = _dt.datetime.combine(day, _dt.time(o // 60, o % 60), tz)
        end_day = day if c > o else day + _dt.timedelta(days=1)
        end = _dt.datetime.combine(end_day, _dt.time(c // 60, c % 60), tz)
        raw.append(((start - before).timestamp(), (end + after).timestamp()))
    raw.sort()
    merged: list[list[float]] = []
    for s, e in raw:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    horizon = now + days * 86400
    return [(s, e) for s, e in merged if e > now and s < horizon]


def schedule_asleep(windows: list[tuple[float, float]], now: float) -> bool:
    return not any(s <= now < e for s, e in windows)


def next_opening(windows: list[tuple[float, float]], now: float) -> Optional[float]:
    """When the next awake window starts (after any window we're in)."""
    for s, _e in windows:
        if s > now:
            return s
    return None


def next_closing(windows: list[tuple[float, float]], now: float) -> Optional[float]:
    """The end of the window we're in, or of the next one if we're asleep:
    "until next closing" from the CMS wakes a closed store through the next
    trading day."""
    for s, e in windows:
        if e > now:
            return e
    return None


def active_override(ov: Optional[dict], now: float) -> Optional[dict]:
    if not isinstance(ov, dict) or ov.get("mode") not in ("wake", "sleep"):
        return None
    until = ov.get("until")
    if not isinstance(until, (int, float)) or until <= now:
        return None
    return ov


def state(cfg: Optional[dict], tz_name: Optional[str], now: float,
          override: Optional[dict] = None) -> Optional[dict]:
    """A store's sleep state now, or None when sleep doesn't apply (off, no
    hours, or a city we don't know the time zone of).

    {"asleep": bool, "reason": "schedule"|"wake"|"sleep",
     "windows": [(start, end), ...], "override": {...} | None,
     "untilTs": when the state next changes, or None}"""
    if not cfg or not cfg.get("enabled") or not tz_name:
        return None
    windows = awake_windows(cfg, tz_name, now)
    ov = active_override(override, now)
    sched = schedule_asleep(windows, now)
    if ov:
        asleep = ov["mode"] == "sleep"
        reason = ov["mode"]
        until = ov["until"]
    else:
        asleep = sched
        reason = "schedule"
        until = next_opening(windows, now) if asleep else next_closing(windows, now)
    return {"asleep": asleep, "reason": reason, "windows": windows,
            "override": ov, "untilTs": until}


def override_until(action: str, windows: list[tuple[float, float]], now: float,
                   minutes=None, until_closing: bool = False) -> float:
    """When a CMS "wake" or "sleep" should end.

    wake: `minutes` from now, or until the next closing.
    sleep: until the next opening."""
    if action == "sleep":
        t = next_opening(windows, now)
        if t is None:
            raise Invalid("this store has no opening in the next week to sleep until")
        return t
    if action != "wake":
        raise Invalid("action must be wake, sleep or resume")
    if until_closing:
        t = next_closing(windows, now)
        if t is None:
            raise Invalid("this store has no closing in the next week")
        return t
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0:
        raise Invalid("send minutes, or untilClosing: true")
    if minutes * 60 > MAX_OVERRIDE_SEC:
        raise Invalid("wake for at most a week")
    return now + minutes * 60


def player_block(st: dict, now: float, event_until: Optional[float] = None) -> dict:
    """What a screen is sent under `sleep` in /api/state. Milliseconds, like
    the rest of the player's times. An active event keeps the screen awake
    (as a wake override) until the event ends."""
    ov = st.get("override")
    asleep = st["asleep"]
    if event_until is not None and event_until > now:
        ov = {"mode": "wake", "until": event_until}
        asleep = False
    return {
        "asleep": asleep,
        "awakeWindows": [[int(s * 1000), int(e * 1000)] for s, e in st["windows"]],
        "coverUntilMs": int((now + WINDOW_DAYS * 86400) * 1000),
        "override": ({"mode": ov["mode"], "untilMs": int(ov["until"] * 1000)} if ov else None),
        "message": MESSAGE_TOUCH,
        "messageRemote": MESSAGE_REMOTE,
        "touchWakeMin": TOUCH_WAKE_MIN,
    }
