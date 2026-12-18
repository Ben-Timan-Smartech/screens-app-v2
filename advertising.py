"""Advertising: which brands are booked on which screens, and proof they played.

A placement is a set of screens we sell time on (the Holt columns). A booking
is one brand on one placement: its videos, its share of the loop, and its
dates. What's left of the loop goes to our own videos (the "house").

The Holt TVs only stay in step on ONE stored video (docs/samsung-web-player.md),
so each day's mix of brands is stitched into a single loop (stitched_loop.py).
Two days with the same videos and shares use the same loop.

Everything here is plain logic: no disk, no network, no CMS state. serve.py
owns those. Dates are whole days in the placement's own city.
"""
from __future__ import annotations

import csv
import datetime as dt
import functools
import hashlib
import html
import io
import json
import re
import secrets
import threading

import stitched_loop

HOUSE = "house"                  # the key our own videos play under
MAX_BRANDS = 8                   # in one loop, ours included
MAX_VIDEOS = 10                  # per brand
MAX_DAYS = 366                   # a booking's longest run
LOOK_AHEAD_DAYS = 7              # loops are made this far ahead

LOOP_PREFIX = "loop-"


class AdError(ValueError):
    """Something a person can put right, in words for them."""


def default_data() -> dict:
    return {
        "placements": [{
            "id": "holt-columns", "name": "Holt columns", "group": "holt-columns",
            "city": "TOR", "orientation": "portrait", "paused": False,
            "house": {"brand": "tm:rw", "videos": []},
        }],
        "bookings": [], "loops": {}, "live": {}, "photos": [],
    }


def load(raw) -> dict:
    """advertising.json as saved, with anything missing filled in."""
    data = default_data()
    if isinstance(raw, dict):
        for k, empty in data.items():
            if isinstance(raw.get(k), type(empty)):
                data[k] = raw[k]
    return data


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(5)}"


# --- checking what people type ------------------------------------------------

def _text(v, limit: int) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:limit]


def parse_date(v) -> dt.date | None:
    try:
        return dt.date.fromisoformat(v) if isinstance(v, str) and len(v) == 10 else None
    except ValueError:
        return None


def clean_videos(raw) -> list[dict]:
    if not isinstance(raw, list):
        raise AdError("Choose at least one video.")
    out, seen = [], set()
    for v in raw[:MAX_VIDEOS]:
        url = str((v or {}).get("url") or "") if isinstance(v, dict) else ""
        if not re.match(r"^/(media|uploaded)/[^\s?#]+$", url) or url.startswith("/media/loop/") or url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "title": _text(v.get("title"), 160)})
    return out


def clean_placement(body: dict, cities) -> dict:
    """The fields of a placement in `body`, checked. Only what was sent."""
    out: dict = {}
    if "name" in body:
        out["name"] = _text(body["name"], 60)
        if not out["name"]:
            raise AdError("Give it a name.")
    if "group" in body:
        out["group"] = _text(body["group"], 80)
        if not out["group"]:
            raise AdError("Choose the sync group it plays on.")
    if "city" in body:
        if body["city"] not in cities:
            raise AdError("Choose the city it's in.")
        out["city"] = body["city"]
    if "orientation" in body:
        if body["orientation"] not in ("portrait", "landscape"):
            raise AdError("Choose portrait or landscape.")
        out["orientation"] = body["orientation"]
    if "paused" in body:
        out["paused"] = bool(body["paused"])
    if "house" in body:
        h = body["house"] if isinstance(body["house"], dict) else {}
        out["house"] = {"brand": _text(h.get("brand"), 60) or "tm:rw", "videos": clean_videos(h.get("videos") or [])}
    if "hours" in body:
        out["hours"] = clean_hours(body["hours"])
    return out


def _minute(v) -> int | None:
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", str(v or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def clean_hours(raw) -> dict | None:
    """When the store is open, {"open": "HH:MM", "close": "HH:MM"} in its own
    city's time, or None for "count all day"."""
    if not raw:
        return None
    h = raw if isinstance(raw, dict) else {}
    a, b = _minute(h.get("open")), _minute(h.get("close"))
    if a is None or b is None:
        raise AdError("Give the opening and closing times, like 10:00 and 21:00.")
    if b <= a:
        raise AdError("The store has to open before it closes.")
    return {"open": h["open"], "close": h["close"]}


def is_open(hours: dict | None, minute: int) -> bool:
    """Whether `minute` (since midnight, in the store's city) is in opening hours."""
    return not hours or _minute(hours["open"]) <= minute < _minute(hours["close"])


def say_hours(hours: dict | None) -> str:
    return f"{hours['open']} to {hours['close']}" if hours else ""


def clean_booking(body: dict) -> dict:
    """The fields of a booking in `body`, checked. Only what was sent."""
    out: dict = {}
    if "placementId" in body:
        out["placementId"] = _text(body["placementId"], 60)
    if "brand" in body:
        out["brand"] = _text(body["brand"], 60)
        if not out["brand"]:
            raise AdError("Say which brand it's for.")
    if "share" in body:
        s = body["share"]
        if isinstance(s, bool) or not isinstance(s, (int, float)) or not 1 <= s <= 100:
            raise AdError("The share of the loop has to be between 1% and 100%.")
        out["share"] = round(s, 1)
    if "videos" in body:
        out["videos"] = clean_videos(body["videos"])
    for k, label in (("startDate", "first"), ("endDate", "last")):
        if k in body:
            d = parse_date(body[k])
            if d is None:
                raise AdError(f"Choose the {label} day.")
            out[k] = d.isoformat()
    if "status" in body:
        if body["status"] not in ("draft", "confirmed"):
            raise AdError("A booking is a draft or confirmed.")
        out["status"] = body["status"]
    if "notes" in body:
        out["notes"] = str(body["notes"] or "").strip()[:500]
    return out


def check_booking(b: dict, placements: list[dict], bookings: list[dict]) -> None:
    """Raise AdError if this booking can't stand. `bookings` may include the
    old version of it."""
    if not any(p["id"] == b.get("placementId") for p in placements):
        raise AdError("Choose where it plays.")
    for k, why in (("brand", "Say which brand it's for."), ("share", "Say what share of the loop it gets."),
                   ("startDate", "Choose the first day."), ("endDate", "Choose the last day.")):
        if not b.get(k):
            raise AdError(why)
    start, end = parse_date(b["startDate"]), parse_date(b["endDate"])
    if end < start:
        raise AdError("The last day is before the first day.")
    if (end - start).days >= MAX_DAYS:
        raise AdError("A booking can run for a year at most.")
    if b.get("status") != "confirmed":
        return
    if not b.get("videos"):
        raise AdError("Choose at least one video before confirming.")
    others = [o for o in bookings if o["id"] != b["id"]] + [b]
    for day in _change_days(b["placementId"], others, start, end):
        on = booked(b["placementId"], others, day)
        total = sum(o["share"] for o in on)
        if total > 100.05:
            rest = ", ".join(f"{o['brand']} {o['share']:g}%" for o in on if o["id"] != b["id"])
            raise AdError(f"That's more than 100% on {say_date(day)}: {rest} already booked.")
        if len(on) >= MAX_BRANDS:
            raise AdError(f"{len(on)} brands on {say_date(day)} is too many for one loop ({MAX_BRANDS - 1} at most).")


# --- who plays when -----------------------------------------------------------

def booked(placement_id: str, bookings: list[dict], day: str) -> list[dict]:
    """The confirmed bookings running on `day`, longest-standing first."""
    on = [b for b in bookings if b.get("placementId") == placement_id and b.get("status") == "confirmed"
          and b["startDate"] <= day <= b["endDate"]]
    return sorted(on, key=lambda b: (b["startDate"], b.get("createdAt") or 0, b["id"]))


def _change_days(placement_id: str, bookings: list[dict], first: dt.date, last: dt.date) -> list[str]:
    """`first`, and every later day up to `last` on which the mix changes."""
    days = {first}
    for b in bookings:
        if b.get("placementId") == placement_id and b.get("status") == "confirmed":
            days.add(parse_date(b["startDate"]))
            days.add(parse_date(b["endDate"]) + dt.timedelta(days=1))
    return [d.isoformat() for d in sorted(days) if first <= d <= last]


def coming_up(placement_id: str, bookings: list[dict], today: str, days: int = LOOK_AHEAD_DAYS) -> list[str]:
    """The days after today, within `days`, on which a different mix starts."""
    first = parse_date(today)
    out, before = [], None
    for d in _change_days(placement_id, bookings, first, first + dt.timedelta(days=days)):
        on = booked(placement_id, bookings, d)
        if on and d != today and on != before:
            out.append(d)
        before = on
    return out


def mix(placement: dict, bookings: list[dict], day: str) -> list[dict] | None:
    """Who is in the loop on `day`: [{key, brand, share, videos}], our own
    videos first. None when nothing is booked (the screens play their own
    playlist)."""
    on = booked(placement["id"], bookings, day)
    if not on:
        return None
    left = round(100 - sum(b["share"] for b in on), 1)
    out = []
    if left > 0:
        house = placement.get("house") or {}
        out.append({"key": HOUSE, "brand": house.get("brand") or "tm:rw", "share": left,
                    "videos": house.get("videos") or []})
    return out + [{"key": b["id"], "brand": b["brand"], "share": b["share"], "videos": b.get("videos") or []}
                  for b in on]


# --- the loop -----------------------------------------------------------------

def loop_spec(entries: list[dict], orientation: str, source) -> dict:
    """What to stitch. `source(video)` gives {"src", "seconds"}, or {"why"}."""
    brands = []
    for e in entries:
        if not e["videos"]:
            raise AdError(f"Choose a {e['brand']} video for the other {e['share']:g}% of the loop."
                          if e["key"] == HOUSE else f"{e['brand']} has no videos yet.")
        videos = []
        for v in e["videos"]:
            got = source(v)
            if got.get("why"):
                raise AdError(f"{v.get('title') or e['brand']}: {got['why']}")
            videos.append({"src": got["src"], "seconds": got["seconds"]})
        brands.append({"share": e["share"], "videos": videos})
    return {"orientation": orientation, "brands": brands}


def loop_key(spec: dict) -> str:
    """The same videos in the same shares always give the same key."""
    return hashlib.sha256(json.dumps({"v": 1, **spec}, sort_keys=True).encode()).hexdigest()[:32]


@functools.lru_cache(maxsize=64)
def _plan(spec_json: str) -> str:
    spec = json.loads(spec_json)
    return json.dumps(stitched_loop.plan([
        {"brand": str(i), "share": b["share"],
         "videos": [{"id": v["src"], "seconds": v["seconds"]} for v in b["videos"]]}
        for i, b in enumerate(spec["brands"])]))


def plan(spec: dict) -> dict:
    """What plays when (stitched_loop.plan), with each brand as its place in the spec."""
    try:
        return json.loads(_plan(json.dumps(spec, sort_keys=True)))
    except stitched_loop.LoopError as e:
        raise AdError(str(e))


def show_plan(made: dict, entries: list[dict]) -> dict:
    """A plan with names, for the CMS."""
    who = [{"key": e["key"], "brand": e["brand"]} for e in entries]
    return {"seconds": made["seconds"],
            "slots": [{"start": s["start"], "seconds": s["seconds"], **who[int(s["brand"])]} for s in made["slots"]],
            "brands": [{**who[int(b["brand"])], "plays": b["plays"], "seconds": b["seconds"],
                        "share": b["share"], "wanted": b["wanted"]} for b in made["brands"]]}


def item_id(key: str) -> str:
    return LOOP_PREFIX + key[:12]


def is_loop(items) -> bool:
    return (isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
            and str(items[0].get("id") or "").startswith(LOOP_PREFIX))


def playlist_item(placement: dict, key: str, loop: dict) -> dict:
    """The loop as a playlist item. Its address is its contents, so a screen
    that has stored one loop can never mistake it for another."""
    tall = placement.get("orientation") != "landscape"
    return {"id": item_id(key), "type": "video", "title": f"{placement['name']} loop", "brand": "Advertising",
            "durationSec": loop["seconds"], "url": f"/media/loop/{loop['sha256']}.mp4",
            "sizeMb": round(loop["bytes"] / 1048576, 1),
            "width": 1080 if tall else 1920, "height": 1920 if tall else 1080}


def clean_result(raw) -> dict | None:
    """The loop builder's record (loops/<key>.json), or None if it makes no sense."""
    if not isinstance(raw, dict) or raw.get("state") not in ("ready", "failed"):
        return None
    if raw["state"] == "failed":
        return {"state": "failed", "run": raw.get("run"), "error": str(raw.get("error") or "It didn't work.")[:400]}
    made = raw.get("plan") or {}
    if (not re.fullmatch(r"[0-9a-f]{64}", str(raw.get("sha256") or "")) or not isinstance(raw.get("bytes"), int)
            or not 0 < raw["bytes"] <= stitched_loop.MAX_BYTES or not made.get("slots")
            or not isinstance(made.get("seconds"), int) or made["seconds"] <= 0):
        return None
    return {"state": "ready", "run": raw.get("run"), "sha256": raw["sha256"], "bytes": raw["bytes"],
            "seconds": made["seconds"], "slots": [{k: s[k] for k in ("start", "seconds", "brand")} for s in made["slots"]]}


# --- proof of play ------------------------------------------------------------

class Proof:
    """Counts what each screen plays, from what the screens report.

    A screen in a sync group says every 20 seconds which video it's playing and
    how far in it is. Two reports in a row from the same loop, close together,
    mean it played what's in between; the loop's plan says whose that was. A
    play counts once its middle has gone by. A gap (off, offline, loading, a
    different video) counts for nobody, so this can only under-report.

    It proves the player was playing, not that the panel was lit: that's what
    the photos are for.
    """
    GAP = 90.0          # longest wait between two reports that still counts
    SLACK = 5.0         # how far the position may be from where time says
    KEEP = 500          # day records held in memory

    def __init__(self, read=None):
        self._read = read                        # (placement, date) -> saved record or None
        self._lock = threading.RLock()
        self._days: dict[tuple, dict] = {}
        self._last: dict[str, tuple] = {}
        self._dirty: set[tuple] = set()

    def day(self, placement: str, date: str) -> dict:
        with self._lock:
            k = (placement, date)
            if k not in self._days:
                saved = self._read(placement, date) if self._read else None
                self._days[k] = saved if isinstance(saved, dict) else {}
                self._days[k].setdefault("screens", {})
                for old in list(self._days)[:max(0, len(self._days) - self.KEEP)]:
                    if old not in self._dirty:
                        del self._days[old]
            return self._days[k]

    def playing(self, placement: str, date: str, screen: str, name: str, loop: dict, keys: list[str],
                at: float, now: float) -> None:
        """`screen` is `at` seconds into `loop` ({key, seconds, slots})."""
        with self._lock:
            before = self._last.get(screen)
            self._last[screen] = (now, loop["key"], at)
            if not before or before[1] != loop["key"] or not 0 < now - before[0] <= self.GAP:
                return
            gap, length, start = now - before[0], loop["seconds"], before[2]
            ahead = (at - start) % length
            end = start + ahead + max(0, round((gap - ahead) / length)) * length
            if abs(end - start - gap) > self.SLACK:
                return                                        # it jumped, so it didn't play through
            rec = self.day(placement, date)["screens"].setdefault(screen, {"seconds": {}, "plays": {}, "first": round(now)})
            rec.update({"name": name, "last": round(now)})
            for lap in range(int(start // length), int(end // length) + 1):
                for s in loop["slots"]:
                    key = keys[int(s["brand"])]
                    a = lap * length + s["start"]
                    b = a + s["seconds"]
                    on = min(end, b) - max(start, a)
                    if on > 0:
                        rec["seconds"][key] = round(rec["seconds"].get(key, 0) + on, 2)
                    if start < (a + b) / 2 <= end:
                        rec["plays"][key] = rec["plays"].get(key, 0) + 1
            self._dirty.add((placement, date))

    def stopped(self, screen: str) -> None:
        with self._lock:
            self._last.pop(screen, None)

    def beat(self, placement: str, date: str, now: float, gap: float) -> None:
        """Something that only says "I'm running" (the billboard)."""
        with self._lock:
            before = self._last.get(placement)
            self._last[placement] = (now, None, 0)
            rec = self.day(placement, date)
            rec.setdefault("first", round(now))
            rec["last"] = round(now)
            if before and 0 < now - before[0] <= gap:
                rec["seconds"] = round(rec.get("seconds", 0) + now - before[0], 1)
            self._dirty.add((placement, date))

    def opening(self, placement: str, date: str, hours: str) -> None:
        """Which opening hours `date` was counted in ("" for all day)."""
        with self._lock:
            rec = self.day(placement, date)
            if rec.get("hours", "") != hours:
                rec["hours"] = hours
                self._dirty.add((placement, date))

    def picture(self, placement: str, date: str, name: str, now: float) -> None:
        with self._lock:
            self.day(placement, date).setdefault("pictures", []).append({"name": name, "at": round(now)})
            self._dirty.add((placement, date))

    def to_save(self) -> list[tuple[str, str, str]]:
        """[(placement, date, JSON)] changed since the last call."""
        with self._lock:
            out = [(p, d, json.dumps(self._days[(p, d)])) for p, d in sorted(self._dirty)]
            self._dirty.clear()
            return out


def days_between(first: str, last: str) -> list[str]:
    a, b = parse_date(first), parse_date(last)
    return [(a + dt.timedelta(days=i)).isoformat() for i in range((b - a).days + 1)] if a and b else []


def _each(plays: float, seconds: float, n: int) -> dict | None:
    return {"plays": round(plays / n), "seconds": round(seconds / n)} if n else None


def booking_report(booking: dict, days: list[tuple[str, dict]], today: str = "", clock=None) -> dict:
    """How a booking did. `days`: [(date, Proof.day record)]. `today` is still
    going, so it's left out of the per-screen averages. `clock(ts)` gives a
    time of day in the placement's city, like "09:45".

    Every screen counts on its own, so "plays" and "seconds" add all the
    screens up; "each" is one screen's day.
    """
    key = booking["id"]
    by_day, by_screen = [], {}
    all_seconds = 0.0
    whole = [0, 0.0, 0]                                   # plays, seconds, screen-days, over whole days
    for date, rec in days:
        plays = seconds = total = 0
        on, first, last = 0, None, None
        partial = date == today
        for sid, s in (rec.get("screens") or {}).items():
            mine = s.get("seconds", {}).get(key, 0)
            total += sum(s.get("seconds", {}).values())
            if not mine:
                continue
            n = s.get("plays", {}).get(key, 0)
            plays, seconds, on = plays + n, seconds + mine, on + 1
            if s.get("first"):
                first = min(first or s["first"], s["first"])
            if s.get("last"):
                last = max(last or s["last"], s["last"])
            t = by_screen.setdefault(sid, {"name": s.get("name") or sid, "plays": 0, "seconds": 0, "days": 0,
                                           "whole": [0, 0.0, 0]})
            t["name"] = s.get("name") or t["name"]
            t["plays"] += n
            t["seconds"] += mine
            t["days"] += 1
            if not partial:
                t["whole"] = [t["whole"][0] + n, t["whole"][1] + mine, t["whole"][2] + 1]
        if not partial:
            whole = [whole[0] + plays, whole[1] + seconds, whole[2] + on]
        all_seconds += total
        by_day.append({"date": date, "plays": plays, "seconds": round(seconds), "screens": on,
                       "share": round(100 * seconds / total, 1) if total else None,
                       "each": _each(plays, seconds, on), "partial": partial,
                       "from": clock(first) if clock and first else None,
                       "to": clock(last) if clock and last else None,
                       "hours": rec.get("hours") or ""})
    seconds = sum(d["seconds"] for d in by_day)
    counted = [d for d in by_day if d["hours"]]
    so_far = not whole[2]
    if so_far:                                            # only today so far: say what there is
        whole = [sum(d["plays"] for d in by_day), seconds, sum(d["screens"] for d in by_day)]
    return {
        "plays": sum(d["plays"] for d in by_day), "seconds": seconds,
        "share": round(100 * seconds / all_seconds, 1) if all_seconds else None,
        "days": by_day, "daysPlayed": sum(1 for d in by_day if d["plays"]),
        "each": _each(*whole), "eachSoFar": so_far,
        "hours": {"text": counted[-1]["hours"], "from": counted[0]["date"],
                  "always": len(counted) == len(by_day)} if counted else None,
        "screens": sorted(({"name": s["name"], "plays": s["plays"], "seconds": round(s["seconds"]), "days": s["days"],
                            "each": _each(*s["whole"]) or _each(s["plays"], s["seconds"], s["days"])}
                           for s in by_screen.values()), key=lambda s: s["name"]),
    }


def booking_csv(booking: dict, days: list[tuple[str, dict]], clock=None) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(["Date", "Screen", "Brand", "Plays", "Minutes on screen", "On from", "On until", "Opening hours"])
    for date, rec in days:
        rows = [(s.get("name") or sid, s) for sid, s in (rec.get("screens") or {}).items()]
        for name, s in sorted(rows, key=lambda r: r[0]):
            sec = s.get("seconds", {}).get(booking["id"], 0)
            if sec:
                # A leading = + - or @ would run as a formula in a spreadsheet.
                cells = [("'" + c if c[:1] in "=+-@" else c) for c in (name, booking["brand"])]
                when = [clock(s[k]) if clock and s.get(k) else "" for k in ("first", "last")]
                w.writerow([date, *cells, s.get("plays", {}).get(booking["id"], 0), round(sec / 60, 1),
                            *when, rec.get("hours") or "all day"])
    return "﻿" + out.getvalue()


# --- the report a brand gets --------------------------------------------------

def say_date(day: str) -> str:
    d = parse_date(day)
    return f"{d.day} {d:%B %Y}" if d else day


def say_time(seconds: float) -> str:
    m = round(seconds / 60)
    if seconds and not m:
        return "under a minute"
    return f"{m // 60:,} h {m % 60:02d} min" if m >= 60 else f"{m} min"


_REPORT_CSS = """
*{box-sizing:border-box}body{margin:0;background:#fff;color:#0a0a0a;font:15px/1.5 "PP Neue Montreal","Helvetica Neue",Arial,sans-serif}
main{max-width:820px;margin:0 auto;padding:48px 32px}
.by{font-size:14px;color:#555;margin:0 0 28px;padding-top:14px;border-top:6px solid #8FBCB1}
h1{font-size:34px;line-height:1.15;margin:0 0 6px;font-weight:700;letter-spacing:-.01em}
h2{font-size:17px;margin:36px 0 10px;font-weight:700}
.when{font-size:17px;margin:0}
.sums{display:flex;flex-wrap:wrap;gap:12px 40px;margin:28px 0 0}
.sums div{min-width:120px}.sums b{display:block;font-size:30px;line-height:1.2}.sums span{color:#555;font-size:14px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:right;padding:7px 0 7px 16px;border-bottom:1px solid #e3e3e3}th:first-child,td:first-child{text-align:left;padding-left:0}
th{font-size:13px;color:#555;font-weight:400}tr{break-inside:avoid}
.pics{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:14px}
figure{margin:0;break-inside:avoid}img{width:100%;display:block;border:1px solid #e3e3e3}figcaption{font-size:13px;color:#555;padding-top:4px}
.how{color:#555;font-size:13px;margin-top:40px}
button{font:inherit;padding:8px 16px;border:1px solid #0a0a0a;background:#fff;cursor:pointer;margin-bottom:28px}
@media print{button{display:none}main{padding:0}@page{margin:16mm}}
"""


def _page(title: str, body: str) -> str:
    return (f'<!doctype html><html lang="en-GB"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f'<style>{_REPORT_CSS}</style></head><body><main>'
            f'<button onclick="print()">Print or save as PDF</button>{body}</main></body></html>')


def _pictures(pics: list[dict]) -> str:
    if not pics:
        return ""
    return ("<h2>Pictures</h2><div class=pics>" + "".join(
        f'<figure><img src="{html.escape(p["src"], quote=True)}" alt=""><figcaption>{html.escape(p["caption"])}</figcaption></figure>'
        for p in pics) + "</div>")


def _dates(first: str, last: str) -> str:
    return say_date(first) if first == last else f"{say_date(first)} to {say_date(last)}"


def booking_html(booking: dict, place: str, report: dict, pics: list[dict], until: str) -> str:
    e = html.escape
    title = f"{booking['brand']} at {place}"
    n = len(report["screens"])
    each = report.get("each")
    sums = []
    if each:
        day = "so far today" if report.get("eachSoFar") else "a day"
        sums += [(f"{each['plays']:,}", f"plays {day}, on each screen"), (say_time(each["seconds"]), f"on screen {day}, each screen")]
    sums += [(f"{n}", "screen" if n == 1 else "screens"), (f"{report['plays']:,}", "plays, all screens together")]
    if report["share"] is not None:
        sums.append((f"{report['share']:g}%", f"of screen time ({booking['share']:g}% booked)"))
    body = [f"<p class=by>tm:rw proof of play</p><h1>{e(title)}</h1><p class=when>{e(_dates(booking['startDate'], booking['endDate']))}</p>"]
    if until < booking["endDate"]:
        body.append(f"<p class=by style='border:0;padding:0'>Still running. Figures up to {e(say_date(until))}.</p>")
    body.append("<div class=sums>" + "".join(f"<div><b>{e(a)}</b><span>{e(b)}</span></div>" for a, b in sums) + "</div>")

    def on(d):
        return f"{d['from']} to {d['to']}" if d.get("from") and d.get("to") else ""

    def per(d, k):
        x = d.get("each")
        return "" if not x else f"{x['plays']:,}" if k == "plays" else say_time(x["seconds"])

    body.append("<h2>Day by day</h2><table><tr><th>Date</th><th>Screens on</th><th>Screens</th><th>Plays per screen</th>"
                "<th>Time per screen</th><th>Plays, all screens</th></tr>"
                + "".join(f"<tr><td>{e(say_date(d['date']))}{' (so far)' if d.get('partial') else ''}</td><td>{e(on(d))}</td>"
                          f"<td>{d['screens']}</td><td>{per(d, 'plays')}</td><td>{e(per(d, 'seconds'))}</td>"
                          f"<td>{d['plays']:,}</td></tr>" for d in report["days"]) + "</table>")
    if report["screens"]:
        body.append("<h2>Screen by screen</h2><table><tr><th>Screen</th><th>Days</th><th>Plays a day</th>"
                    "<th>Time a day</th><th>Plays in all</th></tr>"
                    + "".join(f"<tr><td>{e(s['name'])}</td><td>{s['days']}</td><td>{per(s, 'plays')}</td>"
                              f"<td>{e(per(s, 'seconds'))}</td><td>{s['plays']:,}</td></tr>" for s in report["screens"])
                    + "</table>")
    body.append(_pictures(pics))
    how = ("Every screen reports what it is playing about every 20 seconds, and each screen is counted on its own. "
           "A play is counted once the screen has played past the middle of the video. Time when a screen was off or "
           "offline isn't counted. Figures per screen, and a day, are one screen's average over whole days; "
           "all screens together adds them up.")
    hours = report.get("hours")
    if hours:
        rule = f"nly time the store is open ({hours['text']}, local time) is counted."
        how += f" O{rule}" if hours["always"] else f" From {say_date(hours['from'])}, o{rule}"
    body.append(f"<p class=how>{e(how)}</p>")
    return _page(f"{title}: proof of play", "".join(body))


def billboard_html(place: str, brand: str, first: str, last: str, days: list[tuple[str, dict]], pics: list[dict]) -> str:
    e = html.escape
    title = f"{brand} at {place}" if brand else place
    rows = "".join(f"<tr><td>{e(say_date(d))}</td><td>{e(say_time(r.get('seconds') or 0))}</td>"
                   f"<td>{len(r.get('pictures') or [])}</td></tr>" for d, r in days)
    return _page(f"{title}: proof of play", (
        f"<p class=by>tm:rw proof of play</p><h1>{e(title)}</h1><p class=when>{e(_dates(first, last))}</p>"
        f"<h2>Day by day</h2><table><tr><th>Date</th><th>Billboard running</th><th>Pictures</th></tr>{rows}</table>"
        f"{_pictures(pics)}<p class=how>The billboard's player checks in while it's running, and takes a picture of "
        f"what it's showing once an hour.</p>"))
