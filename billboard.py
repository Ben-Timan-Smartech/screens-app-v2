"""Times Square billboard: the page SEDNA Creator plays, and what it reports.

The marquee is driven by a SEDNA player. Creator can play a web page
(Assets > Media > HTML), so the CMS serves one at /billboard/<key> and Creator
loads it on its schedule. Changing what plays then happens here, not over a
remote desktop.

Bookings live in the Billboard Scheduler (its own service and page). The CMS
reads them from there and never keeps a copy, so the two can't drift apart.

Layout. A brand's artwork is one 6528x704 ribbon: Left 1536 | Centre 3456 |
Right 1536. The player outputs a 3840x2160 frame, and SNA's raster map
(drawing 5210) puts ribbon x 0-3455 at (0,0) and ribbon x 3456-6527 at (0,704).
The rest of the frame is not on the sign. These are the same numbers the
Scheduler's video formatter uses (billboardLayout.js).

Pure functions only, so tests can run them without a server.
"""
from __future__ import annotations

import hmac
import re
import secrets

LAYOUT = {
    "ribbon": {"width": 6528, "height": 704},
    "canvas": {"width": 3840, "height": 2160},
    "sections": [
        {"name": "Left",   "x": 0,    "width": 1536},
        {"name": "Centre", "x": 1536, "width": 3456},
        {"name": "Right",  "x": 4992, "width": 1536},
    ],
    # Ribbon slice -> where it lands in the player frame.
    "placements": [
        {"name": "row1", "src": {"x": 0,    "width": 3456}, "dst": {"x": 0, "y": 0}},
        {"name": "row2", "src": {"x": 3456, "width": 3072}, "dst": {"x": 0, "y": 704}},
    ],
}

TIMEZONE = "America/New_York"

# Keys are token_urlsafe(24): 32 characters of [A-Za-z0-9_-].
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{24,64}$")
# Anything long enough to be a key after /billboard/ or /billboard/watcher/ is
# masked in logs, which also covers the /api/billboard/... report paths. Short
# words (/api/billboard/link) stay readable.
_KEY_IN_PATH = re.compile(r"(/billboard/(?:watcher/)?)[A-Za-z0-9_-]{16,}")


def new_key() -> str:
    return secrets.token_urlsafe(24)


def looks_like_key(value: str) -> bool:
    return bool(value) and bool(_KEY_RE.match(value))


def key_matches(stored: str, provided: str) -> bool:
    """Constant-time compare. An unset key never matches anything."""
    if not stored or not provided:
        return False
    return hmac.compare_digest(stored.encode("utf-8"), provided.encode("utf-8"))


def redact(text: str) -> str:
    """Mask billboard keys in a log line (the request line carries the path)."""
    return _KEY_IN_PATH.sub(r"\1[key]", text)


def feed_link(base_url: str, key: str) -> str:
    return f"{base_url.rstrip('/')}/billboard/{key}"


# ── Reports from the page ──────────────────────────────────────────
# The page posts one when it loads, a heartbeat every minute, and one per
# script error. Only the fields below are kept, each clipped, so a bad or
# hostile body can't grow memory or inject anything into the CMS.

REPORT_KINDS = ("load", "beat", "error")
CODEC_KEYS = ("h264_4k", "h264_1080", "hevc", "vp9", "av1")
_PLAY_ANSWERS = ("probably", "maybe", "")


def _s(value, limit: int) -> str:
    if value is None:
        return ""
    text = str(value)
    # Control characters out; they'd only make a mess of the log line.
    text = "".join(ch for ch in text if ch >= " " or ch == "\t")
    return text[:limit]


def _n(value, lo: float = 0, hi: float = 1e9):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:          # NaN
        return None
    return max(lo, min(hi, round(num, 2)))


def _b(value):
    return value if isinstance(value, bool) else None


def clean_report(raw: dict, *, now: float) -> dict | None:
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    if kind not in REPORT_KINDS:
        return None
    out: dict = {"kind": kind, "at": now}
    out["pageId"] = _s(raw.get("pageId"), 24)
    out["ua"] = _s(raw.get("ua"), 300)
    vp = raw.get("viewport") if isinstance(raw.get("viewport"), dict) else {}
    out["viewport"] = {"w": _n(vp.get("w"), 0, 20000), "h": _n(vp.get("h"), 0, 20000)}
    sc = raw.get("screen") if isinstance(raw.get("screen"), dict) else {}
    out["screen"] = {"w": _n(sc.get("w"), 0, 20000), "h": _n(sc.get("h"), 0, 20000)}
    out["dpr"] = _n(raw.get("dpr"), 0, 16)
    out["transparent"] = _b(raw.get("transparent"))
    out["uptimeS"] = _n(raw.get("uptimeS"), 0, 1e8)
    out["loadsToday"] = _n(raw.get("loadsToday"), 0, 1e6)
    out["fps"] = _n(raw.get("fps"), 0, 1000)
    out["gpu"] = _s(raw.get("gpu"), 200)
    codecs = raw.get("codecs") if isinstance(raw.get("codecs"), dict) else {}
    out["codecs"] = {
        k: (codecs.get(k) if codecs.get(k) in _PLAY_ANSWERS else "")
        for k in CODEC_KEYS
    }
    dec = raw.get("decode4k") if isinstance(raw.get("decode4k"), dict) else {}
    out["decode4k"] = {
        "supported":      _b(dec.get("supported")),
        "smooth":         _b(dec.get("smooth")),
        "powerEfficient": _b(dec.get("powerEfficient")),
    }
    vid = raw.get("video") if isinstance(raw.get("video"), dict) else None
    if vid:
        src = _s(vid.get("src"), 200)
        out["video"] = {
            # A path on this server only; anything else is dropped.
            "src":     src if src.startswith("/") and not src.startswith("//") else "",
            "w":       _n(vid.get("w"), 0, 20000),
            "h":       _n(vid.get("h"), 0, 20000),
            "playing": _b(vid.get("playing")),
            "dropped": _n(vid.get("dropped"), 0, 1e9),
            "total":   _n(vid.get("total"), 0, 1e9),
            "error":   _s(vid.get("error"), 200),
        }
    if kind == "error":
        out["message"] = _s(raw.get("message"), 300)
    return out


def summary(reports: list[dict]) -> dict:
    """What the CMS shows: the newest load report, topped up by later
    heartbeats from the same page, plus the newest error."""
    if not reports:
        return {"lastSeenAt": None, "engine": None, "lastError": None}
    newest = reports[-1]
    load = next((r for r in reversed(reports) if r.get("kind") == "load"), None)
    engine = dict(load) if load else dict(newest)
    if load:
        for r in reversed(reports):
            if r.get("kind") == "beat" and r.get("pageId") == load.get("pageId"):
                for k in ("fps", "uptimeS", "video", "decode4k"):
                    if r.get(k) is not None:
                        engine[k] = r[k]
                engine["lastBeatAt"] = r["at"]
                break
    err = next((r for r in reversed(reports) if r.get("kind") == "error"), None)
    return {
        "lastSeenAt": newest.get("at"),
        "engine":     engine,
        "lastError":  {"at": err["at"], "message": err.get("message", "")} if err else None,
    }


def log_line(report: dict) -> str:
    """One readable line for Cloud Logging. No key, no body dump."""
    c = report.get("codecs") or {}
    d = report.get("decode4k") or {}
    vp = report.get("viewport") or {}
    bits = [
        f"[billboard] {report['kind']}",
        f"page={report.get('pageId') or '?'}",
        f"viewport={vp.get('w')}x{vp.get('h')}",
        f"dpr={report.get('dpr')}",
        f"h264_4k={c.get('h264_4k') or 'no'}",
        f"smooth4k={d.get('smooth')}",
        f"fps={report.get('fps')}",
    ]
    v = report.get("video")
    if v:
        bits.append(f"video={v.get('w')}x{v.get('h')} dropped={v.get('dropped')}/{v.get('total')}")
        if v.get("error"):
            bits.append(f"video_error={v['error']!r}")
    if report.get("kind") == "error":
        bits.append(f"message={report.get('message')!r}")
    if report.get("kind") == "load":
        bits.append(f"ua={report.get('ua')!r}")
    return " ".join(bits)


# ── The Mac watcher ────────────────────────────────────────────────
# A small LaunchAgent on the Mac that runs SEDNA. Every minute it posts what
# it sees (is SEDNA running, displays, disk, clock); every 5 minutes it sends
# a screenshot. It has its own key, so making a new Creator link doesn't
# stop the watcher, and the other way round.

WATCHER_VERSION = "1"
WATCHER_STALE_S = 180          # no report for 3 minutes: the CMS says so
_BASE_URL_RE = re.compile(r"^https?://[A-Za-z0-9.:-]+$")


def watcher_install_url(base_url: str, key: str) -> str:
    return f"{base_url.rstrip('/')}/billboard/watcher/{key}/install.sh"


def watcher_install_command(base_url: str, key: str) -> str:
    return f'curl -fsSL "{watcher_install_url(base_url, key)}" | bash'


def watcher_script(template: str, base_url: str, key: str) -> str | None:
    """The install script with this server and key filled in. Both are
    checked first, since they end up inside a shell script."""
    base = base_url.rstrip("/")
    if not _BASE_URL_RE.match(base) or not looks_like_key(key):
        return None
    return (template.replace("__SERVER__", base)
                    .replace("__KEY__", key)
                    .replace("__VERSION__", WATCHER_VERSION))


def clean_watch(raw: dict, *, now: float) -> dict | None:
    if not isinstance(raw, dict):
        return None
    out: dict = {"at": now}
    out["version"] = _s(raw.get("version"), 20)
    out["host"] = _s(raw.get("host"), 100)
    out["macos"] = _s(raw.get("macos"), 40)
    out["model"] = _s(raw.get("model"), 60)
    out["uptimeS"] = _n(raw.get("uptimeS"), 0, 1e9)
    clock = _n(raw.get("clock"), 0, 1e11)
    out["clockSkewS"] = round(clock - now, 1) if clock else None
    out["diskFreeGB"] = _n(raw.get("diskFreeGB"), 0, 1e6)
    out["diskTotalGB"] = _n(raw.get("diskTotalGB"), 0, 1e6)
    procs = raw.get("sedna") if isinstance(raw.get("sedna"), list) else []
    seen: list[str] = []
    for name in procs[:20]:
        name = _s(name, 80).strip()
        if name and name not in seen:
            seen.append(name)
    out["sedna"] = seen[:10]
    displays = raw.get("displays") if isinstance(raw.get("displays"), list) else []
    out["displays"] = [
        {"name": _s(d.get("name"), 80), "res": _s(d.get("res"), 40)}
        for d in displays[:4] if isinstance(d, dict)
    ]
    out["displaysChecked"] = _b(raw.get("displaysChecked"))
    out["shotError"] = _s(raw.get("shotError"), 200)
    return out


def watcher_summary(reports: list[dict], *, now: float) -> dict:
    if not reports:
        return {"lastSeenAt": None, "stale": None, "latest": None}
    latest = dict(reports[-1])
    # Displays are only checked every few minutes; carry the last answer.
    if not latest.get("displaysChecked"):
        prev = next((r for r in reversed(reports) if r.get("displaysChecked")), None)
        if prev:
            latest["displays"] = prev.get("displays", [])
    return {
        "lastSeenAt": latest["at"],
        "stale":      now - latest["at"] > WATCHER_STALE_S,
        "latest":     latest,
    }


def watch_log_line(report: dict) -> str:
    return " ".join([
        "[billboard] watcher",
        f"host={report.get('host')!r}",
        f"sedna={','.join(report.get('sedna') or []) or 'NOT RUNNING'}",
        f"disk_free_gb={report.get('diskFreeGB')}",
        f"clock_skew_s={report.get('clockSkewS')}",
    ])


_JPEG_START = bytes((0xFF, 0xD8, 0xFF))


def is_jpeg(data: bytes) -> bool:
    return len(data) > 4 and data[:3] == _JPEG_START
