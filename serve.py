"""
Demo server for the Screens CMS.

Serves two trees:
    /            → app/                              (the CMS)
    /media/...   → G:\\Shared drives\\Smartech\\Screens\\Brand Content\\... (videos)

Why custom: the standard `python -m http.server` doesn't support HTTP Range
requests, and HTML5 `<video>` issues range fetches when seeking. Without
range support, seek bars don't work and large files re-download from byte 0
on every interaction. The `serve_media` path below handles 200/206 properly.

Run from the project root:
    python serve.py
"""

from __future__ import annotations

import functools
import hmac
import html
import http.server
import json
import os
import queue
import re
import secrets
import shutil
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
from pathlib import Path

# Drive integration is import-guarded — local dev without google libs
# installed still runs. drive_client.is_configured() returns false when
# the env doesn't ask for cloud mode, in which case nothing in this
# module's code paths actually calls Drive.
try:
    import drive_client
except ImportError:
    drive_client = None  # type: ignore

# Persistence + auth. Both modules side-effect on import: db.init() applies
# schema migrations, auth.ensure_owner_seeded() inserts the Owner row if
# no Owner exists yet. Keep them imported here so a fresh boot is ready
# to authenticate first request.
import db          # noqa: E402  (after drive_client import-guard above)
import auth        # noqa: E402
import video_recipe  # noqa: E402  (the shared screen video recipe; stdlib only)
import media_copies  # noqa: E402  (screen copies in Cloud Storage; stdlib only)
import billboard     # noqa: E402  (Times Square billboard page for SEDNA Creator; stdlib only)
import pc_console    # noqa: E402  (remote console for in-store Windows PCs; stdlib only)
import advertising   # noqa: E402  (brands booked on our screens, and proof they played; stdlib only)
import stitched_loop  # noqa: E402  (several brands' videos in one loop; only its sums run here)

PROJECT = Path(__file__).resolve().parent
APP_DIR = PROJECT / "app"
BRAND_DIR = PROJECT / "brand"           # logos, favicons, wordmark
# v0.1.92: guided brand experiences — self-contained, single-file HTML with no
# external assets (see interactive/README.md). Served public + read-only at
# /interactive/<name>.html; the tablet downloads one once and caches it, then
# renders from the local copy, so the experience runs with no network. Kept in
# the repo (not the uploads bucket) so content is versioned + code-reviewed and
# ships on a normal server deploy — no APK release needed to change it.
INTERACTIVE_DIR = PROJECT / "interactive"

# App version, read once at module load from the VERSION file at the repo
# root. Surfaced via /api/auth/me so the CMS sidebar can show "v0.1.2"
# and admins can tell at a glance which release is running. Falls back
# to "dev" when the file isn't present (e.g. running outside a checkout).
def _read_version() -> str:
    try:
        return (PROJECT / "VERSION").read_text(encoding="utf-8").strip() or "dev"
    except OSError:
        return "dev"

APP_VERSION = _read_version()

# ── Latest-release lookup ────────────────────────────────────────────
# Both the CMS login screen and the Android player ask "what's the
# newest APK URL?". We answer by hitting GitHub's REST API for the
# latest release on this repo, picking out the modern + legacy APK
# assets, and exposing a server-side proxy URL for the actual binary
# download.
#
# Why proxy instead of returning github.com URLs directly: the source
# repo is private, so anonymous downloads (the login page button) and
# unauthenticated devices (tablets without GitHub credentials) can't
# fetch directly. The proxy uses SCREENS_GITHUB_TOKEN (a fine-grained
# PAT with read access to releases) to fetch from GitHub and stream
# the bytes back. With a public repo it'd still work but the token
# would be unnecessary.
#
# The repo is hard-coded here because it's where serve.py itself lives
# — overridable for forks via SCREENS_RELEASES_REPO.
GITHUB_RELEASES_REPO = os.environ.get(
    "SCREENS_RELEASES_REPO",
    "Ben-Timan-Smartech/screens-app-v2",
)

import urllib.request  # noqa: E402

_release_cache: dict = {"data": None, "fetched_at": 0.0}
_release_cache_lock = threading.Lock()
RELEASE_CACHE_TTL = 300  # 5 minutes


def _github_headers(*, accept: str = "application/vnd.github+json") -> dict:
    """Common headers for any GitHub API call. Adds the bearer token
    when SCREENS_GITHUB_TOKEN is set — without it, private repos 404."""
    h = {
        "Accept": accept,
        "User-Agent": "screens-app-v2-server",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("SCREENS_GITHUB_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _github_urlopen(url: str, *, accept: str = "application/vnd.github+json", timeout: int = 8, extra_headers: dict | None = None):
    """Open a GitHub API URL, falling back to an *unauthenticated* request
    when a configured token is rejected.

    The releases repo is public. A stale/expired `SCREENS_GITHUB_TOKEN`
    makes even public-repo requests fail with 401 (GitHub doesn't ignore a
    bad token and serve anonymously — it rejects the call), which silently
    broke `/api/release/latest` (returns empty → players think they're up
    to date) and the APK download proxy. So: try the token first if set,
    then retry once with no Authorization header. Raises the last error if
    both attempts fail."""
    token = os.environ.get("SCREENS_GITHUB_TOKEN")
    header_sets = []
    if token:
        header_sets.append(_github_headers(accept=accept))
    anon = {k: v for k, v in _github_headers(accept=accept).items() if k != "Authorization"}
    header_sets.append(anon)
    if extra_headers:
        # v0.1.78: forward client headers (notably Range) to GitHub + the CDN
        # so the APK proxy supports resumable downloads.
        for h in header_sets:
            h.update(extra_headers)
    last_exc: Exception | None = None
    for i, headers in enumerate(header_sets):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)
        except urllib.error.HTTPError as e:
            last_exc = e
            authed = "Authorization" in headers
            if authed and e.code in (401, 403, 404) and i < len(header_sets) - 1:
                print(f"[github] token rejected ({e.code}) on {url}; retrying anonymously", file=sys.stderr)
                continue
            raise
        except Exception as e:
            last_exc = e
            if i < len(header_sets) - 1:
                continue
            raise
    if last_exc:
        raise last_exc


def _fetch_latest_release(repo: str = GITHUB_RELEASES_REPO) -> dict | None:
    """Hit GitHub's API for the latest release. Returns the parsed JSON
    or None on any error. Errors are swallowed because the consumers
    (login page, player) both have graceful "release info unavailable"
    paths — they should never crash because GitHub is briefly slow."""
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with _github_urlopen(url, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[release] fetch failed: {e}", file=sys.stderr)
        return None


def _latest_tag_from_atom() -> str | None:
    """Token-free fallback for the latest release tag.

    Reads the PUBLIC `releases.atom` feed, served by github.com — NOT
    api.github.com — so it isn't subject to the API's 60/hr anonymous
    per-IP limit that Cloud Run's shared egress IP keeps tripping once the
    `SCREENS_GITHUB_TOKEN` is dead. The newest release is the first
    `<entry>`; its alternate link is `…/releases/tag/<tag>`. Returns the tag
    (e.g. "v0.1.77") or None."""
    url = f"https://github.com/{GITHUB_RELEASES_REPO}/releases.atom"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "screens-app-v2-server", "Accept": "application/atom+xml"}
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            xml = resp.read().decode("utf-8", "replace")
    except Exception as e:
        print(f"[release] atom fallback failed: {e}", file=sys.stderr)
        return None
    m = re.search(r"/releases/tag/([^\"'<>\s]+)", xml)
    return m.group(1) if m else None


def _release_info() -> dict:
    """Return {tagName, versionName, versionCode, modernUrl, legacyUrl,
    publishedAt, releaseUrl} for the latest release, or {} if we can't
    reach GitHub. Cached for RELEASE_CACHE_TTL seconds.

    `modernUrl`/`legacyUrl` are *proxy* URLs pointing back at this
    server (so private-repo assets still resolve for anonymous + device
    clients). Asset IDs are kept on the cached dict with a leading
    underscore so the download handler can look them up without
    re-fetching from GitHub."""
    now = time.time()
    with _release_cache_lock:
        if _release_cache["data"] is not None and (now - _release_cache["fetched_at"]) < RELEASE_CACHE_TTL:
            return _release_cache["data"]
    raw = _fetch_latest_release()
    assets: list = []
    notes = ""
    published_at = None
    release_url = None
    if raw:
        tag = raw.get("tag_name") or ""
        assets = raw.get("assets") or []
        notes = raw.get("body") or ""
        published_at = raw.get("published_at")
        release_url = raw.get("html_url")
    else:
        # API unreachable — typically a dead SCREENS_GITHUB_TOKEN plus
        # anonymous api.github.com calls that Cloud Run's shared egress IP
        # gets rate-limited on (60/hr per IP). Fall back to the PUBLIC
        # releases.atom feed (github.com, not the rate-limited
        # api.github.com) for the latest tag. That's all we need: APKs
        # download via the public release-download URL, which requires no
        # asset IDs (see _serve_release_download). Keeps updates flowing
        # with no token at all.
        tag = _latest_tag_from_atom() or ""
        if tag:
            release_url = f"https://github.com/{GITHUB_RELEASES_REPO}/releases/tag/{tag}"
            print(f"[release] API unavailable — atom fallback, latest tag {tag}", file=sys.stderr)
    if not tag:
        # Couldn't reach GitHub at all. Don't poison the cache with empty
        # data — let the next request retry.
        return {}
    version_name = tag[1:] if tag.startswith("v") else tag
    # Match: MAJOR.MINOR.PATCH → MAJOR*10000 + MINOR*100 + PATCH (mirrors
    # the formula in player/app/build.gradle.kts so the player can
    # compare server-reported versionCode to its own BuildConfig).
    try:
        major, minor, patch = (int(p) for p in version_name.split(".")[:3])
        version_code = major * 10_000 + minor * 100 + patch
    except (ValueError, TypeError):
        version_code = 0
    def _find_asset(flavor: str) -> dict | None:
        for a in assets:
            if flavor in (a.get("name") or "").lower():
                return a
        return None
    modern_asset = _find_asset("modern")
    legacy_asset = _find_asset("legacy")
    # On the atom fallback we have no asset list — our release workflow
    # always ships both flavors, so advertise both URLs in that case.
    have_assets = raw is not None

    # All download URLs point at our own /apk routes. The bytes still
    # come from GitHub but they're proxied through Cloud Run, which:
    #   • Bypasses corporate networks that allow `github.com` but
    #     block `release-assets.githubusercontent.com` (a common
    #     restriction we've seen in the wild).
    #   • Gives a stable filename + same-origin URL so the browser
    #     starts the download instantly instead of loading a GitHub
    #     page in between.
    # The cost is some Cloud Run egress per download (~5 MB per APK,
    # rare), which is well inside the free tier.
    public = (auth.PUBLIC_URL or "").rstrip("/")
    def _apk_url(flavor: str) -> str:
        # /apk is the modern build; legacy gets its own subpath.
        path = "/apk" if flavor == "modern" else f"/apk/{flavor}"
        return f"{public}{path}" if public else path

    info = {
        "tagName":      tag,
        "versionName":  version_name,
        "versionCode":  version_code,
        "modernUrl":    _apk_url("modern") if (modern_asset or not have_assets) else None,
        "legacyUrl":    _apk_url("legacy") if (legacy_asset or not have_assets) else None,
        "publishedAt":  published_at,
        "releaseUrl":   release_url,
        "notes":        notes,
        # Internal: asset IDs for the proxy endpoint. Leading underscore
        # is purely a "don't ship this to public consumers" hint — we
        # return the same dict to /api/auth/me, but no UI surfaces it.
        "_modernAssetId": modern_asset.get("id") if modern_asset else None,
        "_legacyAssetId": legacy_asset.get("id") if legacy_asset else None,
        "_modernSize":    modern_asset.get("size") if modern_asset else None,
        "_legacySize":    legacy_asset.get("size") if legacy_asset else None,
    }
    with _release_cache_lock:
        _release_cache["data"] = info
        _release_cache["fetched_at"] = now
    return info


# ── tm:rw Screens for Windows releases ──────────────────────────────────
# The in-store PCs run tm:rw Screens for Windows, built and signed in its own
# repo. /win, /win/latest.json and /win/download/<version> pass its newest
# *published* release through, the way /apk does for the player. The repo is
# private, so SCREENS_GITHUB_TOKEN needs read access to its releases.
WIN_RELEASES_REPO = os.environ.get(
    "SCREENS_WIN_RELEASES_REPO",
    "Ben-Timan-Smartech/tmrw-screens-windows",
)
_win_release_cache: dict = {"data": None, "fetched_at": 0.0}


def _read_release_asset(repo: str, asset_id, limit: int = 64 * 1024) -> str | None:
    """A small release asset (an update signature) as text, or None."""
    url = f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}"
    try:
        with _github_urlopen(url, accept="application/octet-stream", timeout=15) as resp:
            return resp.read(limit).decode("utf-8").strip() or None
    except Exception as e:
        print(f"[win-release] asset {asset_id} fetch failed: {e}", file=sys.stderr)
        return None


def _win_release_from(raw: dict, read_asset) -> dict | None:
    """{version, notes, pubDate, signature, installerId, installerName,
    installerSize} from a GitHub release; {} when it isn't a usable Windows
    release (no installer, or no signature for it); None when its signature
    couldn't be read just now."""
    tag = raw.get("tag_name") or ""
    version = tag[1:] if tag.startswith("v") else tag
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return {}
    assets = raw.get("assets") or []
    installer = next((a for a in assets
                      if (a.get("name") or "").lower().endswith("-setup.exe")), None)
    if not installer:
        return {}
    sig = next((a for a in assets if a.get("name") == installer["name"] + ".sig"), None)
    if not sig:
        return {}
    signature = read_asset(WIN_RELEASES_REPO, sig["id"])
    if not signature:
        return None
    return {
        "version":       version,
        "notes":         raw.get("body") or "",
        "pubDate":       raw.get("published_at"),
        "signature":     signature,
        "installerId":   installer.get("id"),
        "installerName": installer["name"],
        "installerSize": installer.get("size"),
    }


def _win_release() -> dict | None:
    """The newest published Windows release (see _win_release_from). {} when
    GitHub answered but has no usable release yet; None when it couldn't be
    reached (or the token can't see the repo). Cached for
    RELEASE_CACHE_TTL seconds; failures aren't cached."""
    now = time.time()
    with _release_cache_lock:
        c = _win_release_cache
        if c["data"] is not None and now - c["fetched_at"] < RELEASE_CACHE_TTL:
            return c["data"]
    raw = _fetch_latest_release(WIN_RELEASES_REPO)
    if raw is None:
        return None
    info = _win_release_from(raw, _read_release_asset)
    if info is None:
        return None
    with _release_cache_lock:
        _win_release_cache["data"] = info
        _win_release_cache["fetched_at"] = now
    return info


def _win_manifest(info: dict, base_url: str) -> dict:
    """The answer to a PC's update check, in the Tauri updater's format. The
    app installs it only if the signature matches its built-in key."""
    out = {
        "version": info["version"],
        "notes": info.get("notes") or "",
        "platforms": {
            "windows-x86_64": {
                "signature": info["signature"],
                "url": f"{base_url}/win/download/{info['version']}",
            },
        },
    }
    if info.get("pubDate"):
        out["pub_date"] = info["pubDate"]
    return out


def _clean_windows_report(val) -> dict | None:
    """What a PC running tm:rw Screens for Windows says about itself in its
    heartbeat: app version, Windows edition, graphics card, uptime, whether
    it's a laptop, which controllers are plugged in, and why it last turned
    down a CMS button. Short strings and numbers only, so nothing else lands
    on the screen record."""
    if not isinstance(val, dict):
        return None

    def text(key: str, most: int, src: dict = val) -> str | None:
        v = src.get(key)
        if isinstance(v, bool) or not isinstance(v, (str, int, float)):
            return None
        v = re.sub(r"\s+", " ", str(v)).strip()
        return v[:most] or None

    def secs(key: str, src: dict = val) -> int | None:
        v = src.get(key)
        return (int(v) if isinstance(v, (int, float)) and not isinstance(v, bool)
                and 0 <= v < 10 ** 9 else None)

    out = {"app": text("app", 32), "edition": text("edition", 80),
           "gpu": text("gpu", 200), "uptimeSec": secs("uptimeSec")}
    # Both only from app v0.1.4. An empty controller list is kept: it means
    # nothing is plugged in, where no list means the app doesn't say.
    if val.get("form") in ("laptop", "desktop"):
        out["form"] = val["form"]
    if isinstance(val.get("controllers"), list):
        names = (text("name", 64, {"name": n}) for n in val["controllers"][:8])
        out["controllers"] = [n for n in names if n]
    # "The PC didn't reboot: it only started 45 seconds ago."
    no = val.get("refused")
    if isinstance(no, dict) and no.get("command") in ("reboot", "restartPlayer", "update"):
        why, ago = text("why", 200, no), secs("agoSec", no)
        if why and ago is not None:
            why = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "<url>", why)
            out["refused"] = {"command": no["command"], "why": why, "agoSec": ago}
    return out if out["app"] else None


# ── Device types ─────────────────────────────────────────────────────
# What kind of thing a screen is. Worked out here from what the device
# reports, sent in /api/screens as `deviceType`, and used by every CMS view.
# The CMS's names and icons for these are DEVICE_TYPES in components/data.jsx.
# Staff can overrule it on the screen's page (`deviceTypeOverride`).
DEVICE_TYPES = ("tablet", "android-box", "samsung-tv", "windows-pc",
                "windows-laptop", "web", "android")

# Android hardware by model. A model that isn't here comes out as plain
# "android" rather than a guess: staff can set it, or add it below.
_TABLET_MODELS = re.compile(
    r"\bWST\d+|"          # Rockchip WST36 / WST29: the NYC tablets
    r"\bOCT\d+V|"         # Allwinner ADSA-OCT156V-T: the Selfridges tablets
    r"\b21051182G\b|"     # Xiaomi Pad 5
    r"\b(tab|tablet|pad)\b", re.I)
_BOX_MODELS = re.compile(
    r"\bMBOX\b|\bTX\d+ ?mini|\bADT-\d|\bT95|\bMiTV-|\bAndroid ?TV\b|"
    r"\bBackpack-\d", re.I)   # Elo Backpack: a box that clips behind a display


@functools.lru_cache(maxsize=512)
def _android_device_type(model: str) -> str:
    if _BOX_MODELS.search(model):
        return "android-box"
    return "tablet" if _TABLET_MODELS.search(model) else "android"


def _detected_device_type(s: dict) -> str:
    """The device type from what the screen itself reports."""
    model = s.get("deviceModel")
    model = model if isinstance(model, str) else ""
    if s.get("appFlavor") != "web":
        return _android_device_type(model)
    win = s.get("windows")
    if isinstance(win, dict) and win.get("form") == "laptop":
        return "windows-laptop"
    if isinstance(win, dict) or model.startswith("Windows PC"):
        return "windows-pc"
    return "samsung-tv" if model.startswith("Samsung Tizen") else "web"


def _device_type(s: dict) -> str:
    """What staff set, or else what the screen reports."""
    chosen = s.get("deviceTypeOverride")
    return chosen if chosen in DEVICE_TYPES else _detected_device_type(s)


# v0.2.22: automatic (overnight) updates only go to screens that can finish
# one with nobody there: the auto-confirm accessibility service is on, and the
# player is new enough to get through the installer, Play Protect and the
# reopen by itself. Anything else would stop on a dialog until someone taps
# it. Manual updates (the CMS Update button) still go out to every screen.
# SCREENS_AUTO_UPDATE_GATE=0 turns the gate off; SCREENS_AUTO_UPDATE_MIN_APP
# raises the bar when a later player handles more of the install.
AUTO_UPDATE_GATE = os.environ.get("SCREENS_AUTO_UPDATE_GATE", "1") != "0"
AUTO_UPDATE_MIN_APP = os.environ.get("SCREENS_AUTO_UPDATE_MIN_APP", "0.2.22")
# The newest version screens may install by themselves. A newer release is on
# the download page and behind every Update / Check for updates button, but no
# screen takes it overnight until this is raised to it.
AUTO_UPDATE_MAX_APP = os.environ.get("SCREENS_AUTO_UPDATE_MAX_APP", "0.2.23")

# Players before v0.2.22 ask for the release anonymously, so the only way to
# let one through for a CMS Update press is by address: draining an "update"
# command opens a short window for the IP the screen polled from.
MANUAL_UPDATE_WINDOW_SEC = 15 * 60
_manual_update_ips: dict[str, float] = {}   # client IP -> window end (epoch s)
_manual_update_lock = threading.Lock()

# Those players also send exactly the same request for "Check for updates" and
# for their overnight check. Two requests a few seconds apart are a person
# pressing twice, as long as there's only one such player on that address: the
# overnight check is every two hours, but a store's screens share one address.
CHECK_AGAIN_MIN_SEC = 2          # the network test fires three at once
CHECK_AGAIN_MAX_SEC = 3 * 60
PLAYER_SEEN_SEC = 20 * 60        # longer than the slowest poll (5 min)
_last_checks: dict[str, float] = {}              # client IP -> last anonymous check
_players_by_ip: dict[str, dict[str, float]] = {}  # client IP -> device id -> last seen
_players_pruned_at = 0.0
_server_started_at = time.time()


def _version_tuple(v) -> tuple:
    try:
        return tuple(int(p) for p in str(v).split(".")[:3])
    except (ValueError, TypeError):
        return (0, 0, 0)


def _open_manual_update_window(ip: str) -> None:
    if not ip:
        return
    with _manual_update_lock:
        now = time.time()
        for k in [k for k, until in _manual_update_ips.items() if until <= now]:
            del _manual_update_ips[k]
        _manual_update_ips[ip] = now + MANUAL_UPDATE_WINDOW_SEC


def _note_player_ip(ip: str, device_id: str) -> None:
    """Remember which screens poll from an address (see _last_checks)."""
    global _players_pruned_at
    if not ip or not device_id:
        return
    now = time.time()
    with _manual_update_lock:
        if now - _players_pruned_at > 60:
            _players_pruned_at = now
            for k in list(_players_by_ip):
                seen = {d: t for d, t in _players_by_ip[k].items() if now - t <= PLAYER_SEEN_SEC}
                if seen:
                    _players_by_ip[k] = seen
                else:
                    del _players_by_ip[k]
            for k in [k for k, t in _last_checks.items() if now - t > CHECK_AGAIN_MAX_SEC]:
                del _last_checks[k]
        _players_by_ip.setdefault(ip, {})[device_id] = now


def _note_player_start(ip: str) -> None:
    """A player re-registers each time it starts, and may check for an update
    ten seconds later. Two starts in a row aren't two presses."""
    with _manual_update_lock:
        _last_checks.pop(ip, None)


def _asks_anonymously(device_id: str) -> bool:
    """Is this a player older than v0.2.22? ("0.2.21-legacy" counts by its
    numbers; a web player never asks for a release.)"""
    meta = _screens.get(device_id) or {}
    if meta.get("appFlavor") == "web":
        return False
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", str(meta.get("appVersion") or ""))
    return m is None or tuple(int(g) for g in m.groups()) < (0, 2, 22)


def _is_second_press(ip: str) -> bool:
    """Record an anonymous release check; True if it's a person pressing
    "Check for updates" again."""
    now = time.time()
    with _manual_update_lock:
        before = _last_checks.get(ip)
        if before is not None and now - before < CHECK_AGAIN_MIN_SEC:
            return False
        _last_checks[ip] = now
        seen = [d for d, t in _players_by_ip.get(ip, {}).items() if now - t <= PLAYER_SEEN_SEC]
    return (before is not None and now - before <= CHECK_AGAIN_MAX_SEC
            and _second_press_works(seen, now))


def _second_press_works(seen: list, now: float) -> bool:
    # Just after a restart we don't know yet who shares the address.
    return (now - _server_started_at > PLAYER_SEEN_SEC
            and sum(1 for d in seen if _asks_anonymously(d)) <= 1)


def _release_hold_reason(params: dict, user_agent: str, client_ip: str, version: str = "") -> str | None:
    """Why this caller shouldn't be offered the latest release right now, or
    None to offer it. Browsers (the login page's download button) always get
    it; so does any manual update."""
    def p(name: str, default: str = "") -> str:
        return (params.get(name) or [default])[0]
    unapproved = _version_tuple(version) > _version_tuple(AUTO_UPDATE_MAX_APP)
    not_yet = f"v{version} isn't approved for automatic updates yet"
    if p("deviceId"):
        # v0.2.22+ player: says who it is, how the check started and whether
        # its auto-confirm service is on.
        if p("trigger", "auto") == "manual":
            return None
        if AUTO_UPDATE_GATE:
            if _version_tuple(p("appVersion", "0")) < _version_tuple(AUTO_UPDATE_MIN_APP):
                return f"automatic updates need player v{AUTO_UPDATE_MIN_APP} or later"
            if p("autoConfirm") != "1":
                return "the auto-update accessibility setting is off on this screen"
        return not_yet if unapproved else None
    if user_agent.lower().startswith("okhttp"):
        # A player older than v0.2.22: it can't finish an update by itself.
        if not AUTO_UPDATE_GATE and not unapproved:
            return None
        with _manual_update_lock:
            if _manual_update_ips.get(client_ip, 0) > time.time():
                return None
        if _is_second_press(client_ip):
            return None
        return (f"automatic updates need player v{AUTO_UPDATE_MIN_APP} or later"
                if AUTO_UPDATE_GATE else not_yet)
    return None


# The address people type on a tablet to get the player: the shortest route to
# the download page. Tablet keyboards are slow and often capitalise the first
# letter, so /d (any case) is the one we print; /download and /install still
# work. The host printed is SCREENS_SHORT_HOST when set (e.g.
# s.smartechworld.com, a second Cloud Run domain mapping onto this service),
# else the host from SCREENS_PUBLIC_URL, so a test server prints its own.
DOWNLOAD_SHORT_PATH = "/d"
_DOWNLOAD_PAGE_PATHS = ("/d", "/download", "/install")
WIN_DOWNLOAD_PAGE_PATH = "/download/windows"
# The only routes the short host serves: the public, sign-in-free install pages
# and downloads (matched in any case). Everything else is sent to the main
# host, where Google sign-in and the session cookie work.
_SHORT_HOST_PATHS = _DOWNLOAD_PAGE_PATHS + (
    WIN_DOWNLOAD_PAGE_PATH, "/apk", "/apk/legacy", "/apk/modern", "/win")


# Both install pages' styles (Handler._send_install_page).
_INSTALL_PAGE_CSS = """\
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: #0b0b0d; color: #e7e7ea;
    display: flex; align-items: flex-start; justify-content: center;
    padding: 40px 18px;
  }
  .card { width: 100%; max-width: 460px; }
  .kicker { font-size: 12px; letter-spacing: .14em; text-transform: uppercase; color: #6b6b73; }
  h1 { font-size: 26px; line-height: 1.2; margin: 8px 0 6px; color: #fafafa; }
  .ver { font-size: 13.5px; color: #9a9aa2; margin: 0 0 24px; line-height: 1.5; }
  .ver strong { color: #d4d4d8; font-weight: 600; }
  .btn {
    display: flex; flex-direction: column; gap: 2px;
    text-decoration: none; border-radius: 12px;
    padding: 16px 18px; margin-bottom: 12px;
    transition: transform .04s ease;
  }
  .btn:active { transform: scale(.99); }
  .btn-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .btn-title { font-size: 16px; font-weight: 600; }
  .btn-sub { font-size: 12.5px; opacity: .8; }
  .rec { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px;
          background: rgba(255,255,255,.22); color: #fff; letter-spacing: .01em; white-space: nowrap; }
  .detect { font-size: 13.5px; color: #c8c8d0; margin: 0 0 18px; line-height: 1.55;
             background: #131316; border: 1px solid #26262c; border-radius: 10px; padding: 12px 14px; }
  .detect strong { color: #fafafa; font-weight: 600; }
  .help {
    margin-top: 22px; padding: 16px 18px;
    background: #131316; border: 1px solid #26262c; border-radius: 12px;
    font-size: 13px; line-height: 1.6; color: #a8a8b0;
  }
  .help b { color: #d4d4d8; font-weight: 600; }
  .help ol { margin: 8px 0 0; padding-left: 18px; }
  .help li { margin-bottom: 4px; }
  .notes { display: inline-block; margin-top: 14px; font-size: 13px; color: #7aa2f7; text-decoration: none; }
  .foot { margin-top: 28px; font-size: 11.5px; color: #5a5a62; text-align: center; }
  .foot a { color: #7aa2f7; }
  .short { font-size: 13px; color: #9a9aa2; margin: -14px 0 22px; }
  .short strong { color: #fafafa; font-weight: 600; font-family: ui-monospace, Menlo, Consolas, monospace; }
"""


def _short_host() -> str:
    """SCREENS_SHORT_HOST without scheme, path or port, lower-cased; "" when
    unset. Read on each call so a test can change it."""
    raw = (os.environ.get("SCREENS_SHORT_HOST") or "").strip().lower()
    return re.sub(r"^https?://", "", raw).split("/", 1)[0].split(":", 1)[0]


def _public_host(host_header: str = "") -> str:
    """Host people type, e.g. "screens.smartechworld.com" (no scheme)."""
    url = (auth.PUBLIC_URL or "").strip()
    host = re.sub(r"^https?://", "", url).split("/", 1)[0] if url else ""
    return host or (host_header or "").strip() or "screens.smartechworld.com"


def _download_short_address(host_header: str = "") -> str:
    """The download address to print for people to type, e.g.
    "s.smartechworld.com/d" (SCREENS_SHORT_HOST) or, when that's unset,
    "screens.smartechworld.com/d"."""
    return (_short_host() or _public_host(host_header)) + DOWNLOAD_SHORT_PATH


def _held_back_release(info: dict, reason: str, identified: bool, client_ip: str) -> dict:
    """What a held-back player is told."""
    held = {
        "heldBack":          True,
        "heldBackReason":    reason,
        "versionCode":       0,
        "latestVersionName": info.get("versionName"),
    }
    if identified:
        return held
    # A player before v0.2.22 doesn't know about heldBack, and reads version 0
    # as "up to date" even when someone pressed the button. Given a newer
    # version with no file it does nothing in the background, and on a press
    # shows "Release <versionName> has no APK URL". So say what to do there.
    now = time.time()
    with _manual_update_lock:
        seen = [d for d, t in _players_by_ip.get(client_ip, {}).items() if now - t <= PLAYER_SEEN_SEC]
    held["versionCode"] = info.get("versionCode") or 0
    held["modernUrl"] = held["legacyUrl"] = None
    held["versionName"] = f"{info.get('versionName')} is available. " + (
        "Press Check for updates again now to install it. The first press"
        if _second_press_works(seen, now) else
        f"Install it from {_download_short_address()} or press Update on this screen in the CMS. This button")
    return held

# MEDIA_DIR / SPLASH_DIR are overridable via environment so the same code
# runs on a dev laptop (default Windows G:\ path) and inside a container
# where the Drive mount doesn't exist (e.g. Cloud Run). The defaults work
# locally; override SCREENS_MEDIA_DIR and SCREENS_SPLASH_DIR in deploy
# environments. If the path doesn't exist at startup, the server still
# boots — splash registry will just be empty until media is mounted.
MEDIA_DIR = Path(os.environ.get(
    "SCREENS_MEDIA_DIR",
    r"G:\Shared drives\Smartech\Screens\Brand Content",
))
SPLASH_DIR = Path(os.environ.get(
    "SCREENS_SPLASH_DIR",
    r"G:\Shared drives\Smartech\Screens",
))
# Library JSON path. Defaults to a sibling of the CMS source, which is
# fine for local dev (writes land in the checkout). On Cloud Run point
# this at `/data/library.json` so the Drive-Sync output survives
# container restarts — the FUSE-mounted bucket is the only writable
# place outside the ephemeral container filesystem.
LIBRARY_JSON = Path(os.environ.get(
    "SCREENS_LIBRARY_PATH",
    str(APP_DIR / "components" / "library.json"),
))

# Per-screen playlist state, tablet registry, and sync-group epochs
# default to siblings of LIBRARY_JSON so a single existing
# `SCREENS_LIBRARY_PATH=/data/library.json` env var pins all four
# files on the FUSE-mounted bucket. Without this auto-derivation the
# v0.1.5/v0.1.6 state files were silently writing to the ephemeral
# container filesystem on Cloud Run — wiped on every redeploy, even
# though the persistence code was in place. Explicit env vars still
# win when set (useful for local-dev split-paths or staging swaps).
def _state_path_default(filename: str) -> str:
    """Sibling of LIBRARY_JSON with the given filename."""
    return str(LIBRARY_JSON.parent / filename)

# v0.1.20: where uploaded videos go. Sibling of LIBRARY_JSON so a
# single env var pins everything to /data on Cloud Run, including
# the uploads dir — files live across container redeploys.
UPLOADS_DIR = Path(os.environ.get(
    "SCREENS_UPLOADS_DIR",
    _state_path_default("uploads"),
))

# v0.1.75: CMS-uploaded splash overrides. One subfolder per brand/concept
# (key = "<kind>-<name>" slug) holding landscape.* / portrait.* + a
# meta.json recording the exact {kind, name}. Lives under the persistent
# uploads dir so it survives redeploys, and is overlaid onto the Drive-
# scanned splash registry (see _apply_uploaded_splashes) — letting an
# operator replace a screen's splash straight from the CMS, no Drive
# round-trip and no APK release.
SPLASH_UPLOADS_DIR = UPLOADS_DIR / "splashes"

# v0.1.96: CMS-uploaded guided experiences. Lives under the persistent uploads
# dir (NOT baked into the container image like interactive/ — that's exactly the
# trap that made v0.1.92's vendored content 404 in prod), so an admin can add a
# brand experience with no deploy and it survives redeploys. Served by the same
# public /interactive/<name>.html route the vendored ones use, so the tablet
# caches uploaded and built-in experiences identically.
EXPERIENCE_UPLOADS_DIR = UPLOADS_DIR / "experiences"

# v0.1.21: where tablet crash reports land. One JSON file per crash,
# named `<deviceId>-<crashTimeMs>.json` so listings sort by tablet
# then by time. Same FUSE-mount lineage so we don't lose evidence
# on a Cloud Run redeploy.
CRASHES_DIR = Path(os.environ.get(
    "SCREENS_CRASHES_DIR",
    _state_path_default("crashes"),
))

# v0.1.25: tablet warning/error log stream. One .jsonl file per
# deviceId, appended to as the heartbeat ships new entries. Keeps
# pre-crash + non-fatal evidence so the engineer can read it via
# /api/logs without waiting for the next uncaught exception.
LOGS_DIR = Path(os.environ.get(
    "SCREENS_LOGS_DIR",
    _state_path_default("logs"),
))

PER_SCREEN_JSON = Path(os.environ.get(
    "SCREENS_PER_SCREEN_PATH",
    _state_path_default("per_screen.json"),
))
SCREENS_JSON = Path(os.environ.get(
    "SCREENS_REGISTRY_PATH",
    _state_path_default("screens.json"),
))
SYNC_GROUPS_JSON = Path(os.environ.get(
    "SCREENS_SYNC_GROUPS_PATH",
    _state_path_default("sync_groups.json"),
))
# Remote console for in-store Windows PCs: pairings and the audit log (see
# pc_console.py). Written by its own background thread, never on a request.
CONSOLE_JSON = Path(os.environ.get(
    "SCREENS_CONSOLE_PATH",
    _state_path_default("console.json"),
))
# v0.1.38: stores added from the CMS Locations tab. Built-ins live in
# the static taxonomy on both clients (app/components/data.jsx and
# LocationTaxonomy.kt) so the picker has a default if /api/stores is
# unreachable; this file is just the additions.
CUSTOM_STORES_JSON = Path(os.environ.get(
    "SCREENS_CUSTOM_STORES_PATH",
    _state_path_default("custom_stores.json"),
))
# v0.2.26: what the tm:rw index said about each product (see _tmrw_fill).
TMRW_DETAILS_JSON = Path(os.environ.get("SCREENS_TMRW_DETAILS_PATH", _state_path_default("tmrw_details.json")))
# v0.2.26: prices typed in by hand in the CMS (see _manual_prices).
MANUAL_PRICES_JSON = Path(os.environ.get("SCREENS_MANUAL_PRICES_PATH", _state_path_default("manual_prices.json")))
# Times Square billboard: the private link SEDNA Creator plays (see billboard.py).
BILLBOARD_JSON = Path(os.environ.get("SCREENS_BILLBOARD_PATH", _state_path_default("billboard.json")))
# Advertising bookings (see advertising.py), and a folder of proof of play:
# <placement>/<day>.json, plus photos.
ADS_JSON = Path(os.environ.get("SCREENS_ADS_PATH", _state_path_default("advertising.json")))
ADS_PROOF_DIR = Path(os.environ.get("SCREENS_ADS_PROOF_DIR", _state_path_default("ad_proof")))
# Where the Billboard Scheduler (bookings) lives, for the CMS page's link to it.
BILLBOARD_SCHEDULER_URL = os.environ.get("SCREENS_BILLBOARD_SCHEDULER_URL", "").strip()
# v0.2.26: dated promotions (see _promotions).
PROMOTIONS_JSON = Path(os.environ.get("SCREENS_PROMOTIONS_PATH", _state_path_default("promotions.json")))
# v0.2.26: videos that show another library video's product card (see _card_links).
CARD_LINKS_JSON = Path(os.environ.get("SCREENS_CARD_LINKS_PATH", _state_path_default("card_links.json")))
# Storage plan step 2 (04/12/2026): how each store / screen downloads screen
# copies. {"stores": {storeId: mode}, "screens": {deviceId: mode}}, mode
# "proxy" (default: /media streams the copy) or "redirect" (/media answers
# with a 302 to the copy in the bucket). Written only by an operator.
MEDIA_DELIVERY_JSON = Path(os.environ.get("SCREENS_MEDIA_DELIVERY_PATH",
                                          _state_path_default("media_delivery.json")))
# v0.2.15: what a location is. "retail" (the default, and what every store
# saved before this had) or "office" — offices have no in-store concept.
_STORE_KINDS = ("retail", "office")
# v0.1.96: index of CMS-uploaded guided experiences. One entry per uploaded
# file: {id, name, brand, filename, sizeBytes, uploadedAt, uploadedBy}. The
# vendored interactive/*.html are listed alongside these at runtime (see
# _list_experiences) but aren't in this file — they ship with the code.
EXPERIENCES_JSON = Path(os.environ.get(
    "SCREENS_EXPERIENCES_PATH",
    _state_path_default("experiences.json"),
))
# v0.2.15: events — a scheduled OR manual TAKEOVER on targeted screens.
# While an event is active, its playlist + settings replace the screen's
# normal state; on deactivation, the screen is restored exactly as it was
# (snapshot captured at activation). One file for the whole event index;
# per-event snapshots live inside each event record so a deploy / restart
# never loses the restore info.
EVENTS_JSON = Path(os.environ.get(
    "SCREENS_EVENTS_PATH",
    _state_path_default("events.json"),
))
# v0.1.56: city → brand splash mapping. The dict is mutated by the
# Settings → Splashes UI; pre-v0.1.56 it lived only in memory, so any
# Cloud Run redeploy silently reset it to defaults. Now persisted
# alongside the rest of the state so the operator's choices survive.
CITY_BRAND_JSON = Path(os.environ.get(
    "SCREENS_CITY_BRAND_PATH",
    _state_path_default("city_brand.json"),
))
# v0.1.58: owner-managed integration secrets (Brand Asset Manager API key,
# etc.). Stored as a flat {name: {value, updatedAt, updatedBy}} dict so we
# can extend with more keys without an endpoint change. Lives on the
# FUSE-mounted bucket on Cloud Run; an env var (SCREENS_BRAND_API_KEY)
# seeds the value on first boot but the on-disk JSON wins after that.
SECRETS_JSON = Path(os.environ.get(
    "SCREENS_SECRETS_PATH",
    _state_path_default("secrets.json"),
))

# Cloud Run injects $PORT (defaults to 8080); on a laptop we keep 8765.
PORT = int(os.environ.get("PORT", "8765"))
BIND = "0.0.0.0"   # Listen on all interfaces so the tablet can reach us on LAN.

# Shared secret for the read-only /api/metrics endpoint (Claude Projects
# Dashboard). Set on the Cloud Run service; the same value goes on the
# dashboard side. Empty = the endpoint is closed (every request 401s).
METRICS_KEY = os.environ.get("METRICS_KEY", "")

# Operator key for the PC remote console: lets Claude sessions use the console
# without a CMS browser session. Set on the Cloud Run service only, never in
# code; change or remove it to revoke. Shorter than 32 characters = off.
OPERATOR_KEY = os.environ.get("SCREENS_OPERATOR_KEY", "").strip()
if len(OPERATOR_KEY) < 32:
    OPERATOR_KEY = ""
_console = pc_console.ConsoleHub()

RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)")

# ── In-memory live state ────────────────────────────────────────────
# Per-screen playlist + commands. Each registered tablet (keyed by deviceId)
# has its own state so the CMS can push to one or many independently.
#
# State model (per device):
#   revision, items, pushedAt, mixSplash, pendingCommands

_STATE_LOCK = threading.RLock()
_per_screen: dict[str, dict] = {}   # deviceId -> {revision, items, pushedAt, mixSplash, pendingCommands}
_screens: dict[str, dict] = {}      # deviceId -> registry (last heartbeat, device info, etc.)
# v0.1.38: keyed by slug id. {id, name, address, city}
_custom_stores: dict[str, dict] = {}
# v0.2.26: media path -> {prices, products, title, brand, updatedAt, updatedBy}
_manual_prices: dict[str, dict] = {}
# Billboard: {feedKey, createdAt, createdBy}. Written only when someone makes
# a new link, never on a request path.
_billboard: dict = {}
_ads: dict = advertising.default_data()      # see "Advertising" below
# v0.2.26: {"entries": [{id, source, sku, name, city, currency, start, end,
# price, was}], "lastActive": [ids live at the last check], "v": stamp}
_promotions: dict = {"entries": [], "lastActive": []}
# v0.2.26: media path -> {from: a library video's media path, title, updatedAt,
# updatedBy}. The video shows that library video's product card: its name,
# description, photo, prices and promotions. For a file with no card of its
# own, such as a CMS upload a Drive re-scan has dropped from the library.
_card_links: dict[str, dict] = {}
_media_delivery: dict = {"stores": {}, "screens": {}}
# v0.1.96: uploaded guided experiences (the vendored interactive/*.html aren't
# in here — see _list_experiences). {id, name, brand, filename, sizeBytes,
# uploadedAt, uploadedBy}
_experiences: list[dict] = []
# v0.2.15: list of event records. Shape:
#   {id, name, startAt, endAt (both nullable for manual-only),
#    targetMode: "stores"|"screens", stores: [], screens: [deviceIds],
#    splashes: {
#      portrait:  {url, type: "video"|"image", durationSec, title?, ...},
#      landscape: {url, type: "video"|"image", durationSec, title?, ...},
#    },  # required at /start; portrait/landscape pre-uploaded or picked
#    splashOn: bool,  # master: does the splash also play when a screen
#                     # has a specific assignment? Default True.
#    screenAssignments: {
#      deviceId: {
#        items: [...pushed-item shapes...],  # custom playlist for THIS screen
#        splashOn: null|bool,  # per-screen override of master; null = inherit
#      }
#    },
#    overrides: {mixSplash, audioOn, productCard, ...} (optional),
#    state: "draft"|"scheduled"|"active"|"ended",
#    snapshots: {deviceId: {items, mixSplash, productCard, ...}},
#    createdBy, createdAt, updatedAt, startedAt, endedAt}
#
# Content resolution on start, per targeted screen:
#   - Read screen's orientation; splash = splashes[portrait|landscape]
#   - assignment = screenAssignments[deviceId] or {}
#   - effectiveSplashOn = assignment.splashOn if not None else event.splashOn
#   - If assignment.items set:
#       items = assignment.items + ([splash] if effectiveSplashOn else [])
#     Else:
#       items = [splash]  # splash is the universal fallback
# `snapshots` is only populated while state=="active" — on stop/end it's
# consumed by _restore_screen_from_event and cleared.
_events: list[dict] = []


# ── State persistence ────────────────────────────────────────────────
# Both dicts get atomically written to disk on every mutation. On Cloud
# Run the env-var-overridden paths land on the FUSE-mounted bucket so a
# redeploy (container restart) doesn't wipe playlists, registrations,
# or per-screen audio/splash flags. For ~50 tablets the files are <100kB
# each so writing on every heartbeat is fine. Atomic write = write to
# .tmp then rename; readers always see a complete file.

def _slug(s: str) -> str:
    """ASCII slug for filenames + library ids. Strips punctuation, joins
    runs of non-alnum to a single hyphen, lowercases, caps length. Used
    by the v0.1.20 upload endpoint to turn a user-provided title into
    something safe for disk + URL paths."""
    import re as _re
    out = _re.sub(r"[^a-zA-Z0-9]+", "-", (s or "").strip()).strip("-").lower()
    return out[:60] or ""


def _fmt_duration(sec: int) -> str:
    """Render seconds as `M:SS` for the library `duration` display
    field. Matches the shape scan-videos.py produces so the CMS doesn't
    have to special-case uploaded vs synced rows."""
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


# Uploaded videos and splashes go through the shared screen video recipe before
# they reach the fleet (video_recipe.py; the same recipe the Brand Asset
# Manager's cloud compressor and desktop app use, so a video comes out the same
# wherever it's made). v0.2.20 started this for splashes: legacy retail boxes
# can't hardware-decode 4K H.264 and froze on it (the tm:rw landscape splash in
# Times Square, 2026-07-17), and splashes are every screen's fallback loop
# during an event. The recipe adds the later lesson: the older Allwinner boxes
# stall on the clip that follows a change of video size (Selfridges H8,
# 2026-12-03), so every video comes out exactly 1920x1080 (or 1080x1920 for a
# picture taller than wide), scaled to fit and padded with black. It never
# crops: cutting black bars off is what made the odd sizes in the first place.
#
# Order: an upload that already passes the recipe check is kept untouched; one
# that is only "not web-optimised" is repacked losslessly; anything else is
# encoded by the shared cloud compressor when SCREENS_VIDEO_COMPRESSOR_URL and
# SCREENS_VIDEO_COMPRESSOR_KEY are set, else (or if that fails) by this
# server's ffmpeg with the same recipe (fetched from the compressor's
# GET /recipe, or the vendored video-recipe.json). Every result is checked
# against the recipe and one that fails is not used. ffmpeg runs niced on a
# /tmp scratch copy (never on the gcsfuse mount: faststart seeks back over the
# file). Any failure keeps the original upload, so compression can never make
# an upload fail.
_FFMPEG = shutil.which("ffmpeg")
_FFPROBE = shutil.which("ffprobe")
_COMPRESS_MAX_INPUT_BYTES = 500 * 1024 * 1024
_COMPRESS_TIMEOUT_SEC = 240
# One encode at a time. The Events page uploads both orientations at once, and
# two 4K decodes side by side on the one instance is the memory spike to avoid.
# The cloud path holds it too, so uploads still finish in the order they came.
_COMPRESS_LOCK = threading.Lock()


def _video_cloud_from_env() -> "video_recipe.CloudCompressor | None":
    """The shared cloud compressor, when both env vars are set. https only
    (plain http just for localhost), because every call carries the key."""
    url = os.environ.get("SCREENS_VIDEO_COMPRESSOR_URL", "").strip()
    key = os.environ.get("SCREENS_VIDEO_COMPRESSOR_KEY", "").strip()
    if not (url and key):
        return None
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
    ):
        print("[compress] SCREENS_VIDEO_COMPRESSOR_URL must be https; "
              "not using the cloud compressor", file=sys.stderr)
        return None
    return video_recipe.CloudCompressor(url, key)


_VIDEO_CLOUD = _video_cloud_from_env()
_VIDEO_RECIPES = video_recipe.RecipeSource(cloud=_VIDEO_CLOUD)
print(f"[compress] video uploads: "
      f"{'cloud compressor ' + _VIDEO_CLOUD.host + ' first, then ' if _VIDEO_CLOUD else ''}"
      f"{'this server' + chr(39) + 's ffmpeg' if (_FFMPEG and _FFPROBE) else 'no local ffmpeg'}, "
      f"shared recipe", file=sys.stderr)


def _probe_video(path: Path) -> dict | None:
    """ffprobe the first video stream. None if ffprobe is missing or fails."""
    if not _FFPROBE:
        return None
    import subprocess
    try:
        res = subprocess.run(
            [_FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height,pix_fmt,avg_frame_rate:format=duration",
             "-of", "json", str(path)],
            capture_output=True, timeout=30,
        )
        if res.returncode != 0:
            return None
        info = json.loads(res.stdout or b"{}")
    except Exception:
        return None
    streams = info.get("streams") or []
    if not streams:
        return None
    st = streams[0]
    fps = 0.0
    try:
        num, _, den = str(st.get("avg_frame_rate") or "0/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    except ValueError:
        pass
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    return {
        "codec":    st.get("codec_name"),
        "width":    int(st.get("width") or 0),
        "height":   int(st.get("height") or 0),
        "pixFmt":   st.get("pix_fmt"),
        "fps":      fps,
        "duration": duration,
    }


def _compress_video_for_fleet(data: bytes, ext: str, on_progress=None,
                              orientation: str | None = None) -> tuple[bytes, str, dict]:
    """Returns (bytes, ext, info). `info` always carries `compressed` (bool)
    plus whatever ffprobe learned (width/height/durationSec), `recipeVersion`,
    `compressedBy` when a new file is used and, when the original is kept, a
    plain-words `compressNote`. `on_progress(fraction)` is called as the
    encode runs (coarse stages on the cloud path; may overshoot 1 slightly
    when the probed duration is short). `orientation` ("landscape"/
    "portrait") forces the frame: splash uploads pass their slot's, library
    uploads leave it to the picture."""
    with _COMPRESS_LOCK:
        return _compress_video_for_fleet_locked(data, ext, on_progress, orientation)


def _compress_video_for_fleet_locked(data: bytes, ext: str, on_progress=None,
                                     orientation: str | None = None) -> tuple[bytes, str, dict]:
    return video_recipe.compress_for_fleet(
        data, ext,
        recipes=_VIDEO_RECIPES, cloud=_VIDEO_CLOUD,
        ffmpeg=_FFMPEG, ffprobe=_FFPROBE, on_progress=on_progress,
        timeout_sec=_COMPRESS_TIMEOUT_SEC, max_input_bytes=_COMPRESS_MAX_INPUT_BYTES,
        orientation=orientation,
    )


# v0.2.20: stills can be uploaded too (an event splash can be a poster). They
# play for durationSec, the same dwell a Drive-synced still gets.
_UPLOAD_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}
try:
    _UPLOAD_IMAGE_DWELL_SEC = max(1, int(os.environ.get("SCREENS_IMAGE_DWELL_SEC", "10") or 10))
except ValueError:
    _UPLOAD_IMAGE_DWELL_SEC = 10


def _compress_image_for_fleet(data: bytes, ext: str, on_progress=None) -> tuple[bytes, str, dict]:
    """Downscale a still bigger than the screen (1920x1080, or 1080x1920 for
    portrait) so the legacy 1 GB boxes don't decode a huge bitmap. Smaller
    stills are kept as they are. Same return shape as the video version, and
    the same rule: any failure keeps the original."""
    with _COMPRESS_LOCK:
        info: dict = {"compressed": False, "originalMb": round(len(data) / 1_000_000.0, 1)}
        if not (_FFMPEG and _FFPROBE):
            info["compressNote"] = "ffmpeg isn't installed on the server"
            return data, ext, info
        import subprocess
        import tempfile
        work = Path(tempfile.mkdtemp(prefix="compress-"))
        try:
            src = work / f"in.{ext}"
            src.write_bytes(data)
            if on_progress:
                on_progress(0.2)
            probe = _probe_video(src)
            if probe is None:
                info["compressNote"] = "couldn't read the image"
                return data, ext, info
            w, h = probe["width"], probe["height"]
            info.update({"width": w, "height": h})
            box_w, box_h = (1080, 1920) if h > w else (1920, 1080)
            if w <= box_w and h <= box_h:
                info["compressNote"] = "already sized for the screens"
                return data, ext, info
            out_ext = "png" if ext == "png" else "jpg"
            out = work / f"out.{out_ext}"
            cmd = [_FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                   "-vf", f"scale='min(iw,{box_w})':'min(ih,{box_h})':force_original_aspect_ratio=decrease",
                   "-frames:v", "1"]
            if out_ext == "jpg":
                cmd += ["-q:v", "2"]
            cmd.append(str(out))
            try:
                res = subprocess.run(cmd, capture_output=True, timeout=60)
            except subprocess.TimeoutExpired:
                info["compressNote"] = "resizing took too long, kept the original"
                return data, ext, info
            if res.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
                info["compressNote"] = "resizing failed, kept the original"
                return data, ext, info
            new = out.read_bytes()
            after = _probe_video(out) or {}
            info.update({
                "compressed": True,
                "width":      after.get("width") or w,
                "height":     after.get("height") or h,
                "finalMb":    round(len(new) / 1_000_000.0, 1),
            })
            print(f"[compress] image {w}x{h} {info['originalMb']} MB -> {info['width']}x{info['height']} "
                  f"{info['finalMb']} MB", file=sys.stderr)
            return new, out_ext, info
        finally:
            shutil.rmtree(work, ignore_errors=True)


# Library uploads are a read-modify-write of library.json. Background upload
# jobs (below) can now finish while another upload is saving, so serialise it.
_LIBRARY_WRITE_LOCK = threading.Lock()


def _store_library_upload(data: bytes, ext: str, meta: dict, compress_info: dict | None = None) -> dict:
    """Write an uploaded file to UPLOADS_DIR and append its library.json entry.
    `meta` is what _serve_api_library_upload validated: video_id, slug, title,
    brand, product, duration_sec, duration_given, is_image."""
    safe_filename = f"{meta['video_id']}-{meta['slug']}.{ext}"
    duration_sec = meta["duration_sec"]
    if (compress_info and compress_info.get("durationSec")
            and not meta["duration_given"] and not meta["is_image"]):
        duration_sec = max(1, min(600, int(round(compress_info["durationSec"]))))

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    target = UPLOADS_DIR / safe_filename
    with open(target, "wb") as fh:
        fh.write(data)
    size_bytes = target.stat().st_size

    brand = meta["brand"]
    with _LIBRARY_WRITE_LOCK:
        # Re-read fresh from disk rather than trust the in-memory cache so a
        # concurrent Drive sync doesn't get clobbered.
        if LIBRARY_JSON.is_file():
            with open(LIBRARY_JSON, "r", encoding="utf-8") as f:
                lib = json.load(f)
        else:
            lib = {"brands": [], "videos": []}
        videos = lib.setdefault("videos", [])
        brands = lib.setdefault("brands", [])

        # Auto-register a brand record if this is the first video for an
        # unknown brand. Keeps the brand picker self-healing — the CMS doesn't
        # need a "create brand" flow for casual uploads.
        if brand and not any((b.get("id") or "").lower() == brand.lower() for b in brands):
            brands.append({"id": brand, "name": brand.replace("-", " ").title(), "videos": 0, "products": []})

        entry = {
            "id":            meta["video_id"],
            "title":         meta["title"],
            "brand":         brand,
            "product":       meta["product"] or None,
            "durationSec":   duration_sec,
            "duration":      _fmt_duration(duration_sec),
            "sizeMb":        round(size_bytes / 1_000_000.0, 1),
            "filename":      safe_filename,
            "mediaUrl":      f"/uploaded/{safe_filename}",
            "uploadedAt":    int(time.time() * 1000),
            "screens":       0,
            "defaultUnmute": False,
        }
        if meta["is_image"]:
            entry["type"] = "image"
        if compress_info and compress_info.get("width") and compress_info.get("height"):
            entry["width"] = compress_info["width"]
            entry["height"] = compress_info["height"]
        videos.append(entry)

        LIBRARY_JSON.parent.mkdir(parents=True, exist_ok=True)
        tmp = LIBRARY_JSON.with_suffix(LIBRARY_JSON.suffix + ".tmp")
        tmp.write_text(json.dumps(lib, indent=2), encoding="utf-8")
        tmp.replace(LIBRARY_JSON)
        _LIBRARY_CACHE["mtime"] = 0.0   # force re-read on next GET

    _log_activity(
        kind="upload",
        text=f"Uploaded \"{meta['title']}\" to {brand}",
        icon="upload",
    )
    return entry


# v0.2.20: chunked uploads (see _serve_api_library_upload_chunk). Cloud Run's
# front end refuses any request over 32 MiB with its own 413, so a bigger file
# comes up in pieces and is reassembled in /tmp (RAM on Cloud Run, which is
# why the total is capped).
_CHUNK_SESSIONS: dict[str, dict] = {}
_CHUNK_LOCK = threading.Lock()
_CHUNK_MAX_BYTES = 16 * 1024 * 1024          # the CMS sends 8 MiB pieces
_CHUNKED_UPLOAD_MAX_BYTES = 500 * 1024 * 1024
_CHUNK_SESSION_TTL_SEC = 1800


# v0.2.20: a compressed upload runs as a background job so the Events page
# can show how far the encode has got (GET /api/library/upload-jobs/<id>),
# and a long encode can't run into the request timeout. In memory only: a
# restart mid-encode loses the job, and the page says the upload failed.
_UPLOAD_JOBS: dict[str, dict] = {}
_UPLOAD_JOBS_LOCK = threading.Lock()
_UPLOAD_JOB_TTL_SEC = 3600


def _set_upload_job(job_id: str, **fields) -> None:
    with _UPLOAD_JOBS_LOCK:
        job = _UPLOAD_JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def _start_upload_job(data: bytes, ext: str, meta: dict) -> str:
    job_id = secrets.token_hex(8)
    now = time.time()
    with _UPLOAD_JOBS_LOCK:
        for stale in [k for k, j in _UPLOAD_JOBS.items() if now - j["createdAt"] > _UPLOAD_JOB_TTL_SEC]:
            del _UPLOAD_JOBS[stale]
        # "queued" until the encode lock is free (one encode at a time).
        _UPLOAD_JOBS[job_id] = {"state": "queued", "progress": 0.0, "createdAt": now}
    threading.Thread(target=_run_upload_job, args=(job_id, data, ext, meta),
                     daemon=True, name=f"upload-{job_id}").start()
    return job_id


def _run_upload_job(job_id: str, data: bytes, ext: str, meta: dict) -> None:
    def progress(fraction: float) -> None:
        _set_upload_job(job_id, state="compressing", progress=round(max(0.0, min(0.99, fraction)), 3))
    try:
        if meta["is_image"]:
            out, out_ext, info = _compress_image_for_fleet(data, ext, on_progress=progress)
        else:
            # An Events splash upload says which slot it's for; a plain
            # library upload doesn't, and the picture decides the frame.
            out, out_ext, info = _compress_video_for_fleet(
                data, ext, on_progress=progress, orientation=meta.get("orientation"))
        _set_upload_job(job_id, state="saving", progress=1.0)
        entry = _store_library_upload(out, out_ext, meta, info)
        _set_upload_job(job_id, state="done", progress=1.0, video=entry, compression=info)
    except Exception as exc:
        print(f"[upload] job {job_id} failed: {exc}", file=sys.stderr)
        _set_upload_job(job_id, state="error", error="The upload couldn't be saved. Try again.")


def _parse_multipart(body: bytes, boundary: bytes) -> list[dict]:
    """Minimal multipart/form-data parser. Returns one dict per part:
        { name, filename?, content_type, data (bytes) }

    Used only by the upload endpoint. Holds the whole body in memory —
    upstream caller is responsible for size-capping via Content-Length
    before calling. No streaming because the v0.1.20 upload flow caps
    at 1 GiB and Cloud Run instances are 4 GiB.

    Trades robustness for clarity: handles the standard boundary-
    delimited shape produced by browsers + curl. Does NOT handle
    nested multipart (`multipart/mixed` inside a part) — irrelevant
    for a plain file upload."""
    delim = b"--" + boundary
    # Split on the delimiter. First chunk is the (empty) preamble; the
    # last chunk after the trailing `--` is junk we discard.
    chunks = body.split(delim)
    out: list[dict] = []
    for chunk in chunks[1:]:
        # Trailing boundary is "--\r\n" — sentinel for end-of-parts.
        if chunk.startswith(b"--"):
            break
        chunk = chunk.lstrip(b"\r\n")
        # Strip the trailing CRLF that separates this part from the
        # next delimiter; without this the file bytes pick up a stray
        # \r\n which corrupts binary content.
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        # Header / body split — first blank line.
        hdr_end = chunk.find(b"\r\n\r\n")
        if hdr_end < 0:
            continue
        headers_blob = chunk[:hdr_end].decode("utf-8", errors="replace")
        data = chunk[hdr_end + 4:]
        # Parse Content-Disposition + Content-Type from the headers.
        name: str | None = None
        filename: str | None = None
        ctype = "application/octet-stream"
        for raw_line in headers_blob.split("\r\n"):
            line = raw_line.strip()
            low = line.lower()
            if low.startswith("content-disposition:"):
                for piece in line.split(";"):
                    piece = piece.strip()
                    pl = piece.lower()
                    if pl.startswith("name="):
                        name = piece.split("=", 1)[1].strip().strip('"')
                    elif pl.startswith("filename="):
                        filename = piece.split("=", 1)[1].strip().strip('"')
            elif low.startswith("content-type:"):
                ctype = line.split(":", 1)[1].strip()
        if not name:
            continue
        out.append({
            "name":         name,
            "filename":     filename,
            "content_type": ctype,
            "data":         data,
        })
    return out


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write a pre-serialised string. Safe to call WITHOUT holding
    _STATE_LOCK — and hot paths should, so the (gcsfuse-backed, occasionally
    slow) write never runs under the lock and stalls other request threads.
    The temp file name carries the writer's thread id so a background flush and
    a rare synchronous save can't clobber each other's temp file."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".{threading.get_ident()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except Exception as e:
        # We don't want a disk hiccup to crash an API request — log and
        # continue. Worst case the next mutation re-tries the write.
        print(f"[state] atomic write to {path} failed: {e}", file=sys.stderr)


def _atomic_write_json(path: Path, data: object) -> None:
    """Atomic JSON write. Caller does NOT need to hold _STATE_LOCK —
    callers in this module already do, but this helper doesn't assume.
    Serialises and writes on the calling thread; fleet-frequency state savers
    should instead use the coalesced *_soon variants, which hand the write to
    the background flusher (see _flush_state_loop) so it never runs under the
    lock."""
    _atomic_write_text(path, json.dumps(data))


def _save_per_screen() -> None:
    """Persist _per_screen NOW, on the calling thread. Call inside _STATE_LOCK.

    Reserved for the rare paths that want the write to land before returning
    (startup migration, a full-fleet content push). Fleet-frequency / toggle
    callers must use [_save_per_screen_soon] so the gcsfuse write happens on the
    background flusher instead of under the lock — see [_flush_state_loop]."""
    _atomic_write_json(PER_SCREEN_JSON, _per_screen)


# v0.2.2: heartbeat write coalescing — see _save_screens_soon for the why.
# v0.2.12: the actual disk write for BOTH state objects now runs on the
# background flusher [_flush_state_loop], never inline under _STATE_LOCK. gcsfuse
# caps writes at ~1/sec per object; when a save stalled while the request thread
# held _STATE_LOCK, every other thread that needed the lock — crucially every
# /api/state poll and every self-edit/toggle POST — stalled with it. That is why
# a screen's rotation change could "not stick": the POST hung behind the write
# backlog and the next poll snapped the screen back to the server's old value.
# The *_soon savers just mark state dirty; the flusher serialises it under the
# lock (fast, CPU-only) and does the I/O with the lock released.
_screens_dirty = False
_screens_flushed_at = 0.0
# 10s keeps the whole fleet an order of magnitude under the GCS per-object cap
# no matter how many screens are added, and is far below the 60s poll interval,
# so nothing that reads lastHeartbeat off disk notices the delay.
_SCREENS_FLUSH_SEC = 10.0
_per_screen_dirty = False
# How often the background flusher wakes to persist dirty state.
_STATE_FLUSH_TICK_SEC = 2.0


def _save_screens() -> None:
    """Persist _screens NOW, on the calling thread. Call inside _STATE_LOCK.

    Reserved for rare operator writes (register / rename / location / unregister)
    where a person is waiting; fleet-frequency callers must use
    [_save_screens_soon]."""
    global _screens_dirty, _screens_flushed_at
    _atomic_write_json(SCREENS_JSON, _screens)
    _screens_dirty = False
    _screens_flushed_at = time.monotonic()


def _save_screens_soon() -> None:
    """Mark _screens dirty; the background flusher persists it, throttled to at
    most once per [_SCREENS_FLUSH_SEC]. Call inside _STATE_LOCK.

    `lastHeartbeat` changes on EVERY beat from EVERY screen, and _save_screens
    rewrites the whole object. In prod that object lives on a gcsfuse mount, and
    **GCS caps mutations at ~1/sec per object**. At 28 screens the fleet sustained
    ~1.35 rewrites/sec — permanently over the cap. GCS answers 429
    rateLimitExceeded, gcsfuse retries, the write blocks. Since v0.2.12 that write
    is handed to the flusher rather than run under _STATE_LOCK, so a stalled flush
    no longer takes the request threads — or the whole CMS — down with it. The
    in-memory update already happened, so /api/screens and the online/offline
    logic stay instantly accurate; only the disk flush waits."""
    global _screens_dirty
    _screens_dirty = True


def _save_per_screen_soon() -> None:
    """Mark _per_screen dirty; the background flusher persists it within
    [_STATE_FLUSH_TICK_SEC]. Call inside _STATE_LOCK.

    Used by the self-edit / per-screen toggle endpoints (rotation, audio, product
    card, sync group, …). The in-memory change is visible to the very next
    /api/state poll, and the (gcsfuse) disk write is deferred off the lock, so the
    POST returns immediately instead of hanging behind a write backlog under load
    — which is what made a rotation change fail to stick until it was retried."""
    global _per_screen_dirty
    _per_screen_dirty = True


def _flush_state_loop() -> None:
    """Background daemon: persist dirty in-memory state to disk WITHOUT holding
    _STATE_LOCK during the (gcsfuse-backed, sometimes slow) write. Each tick it
    serialises the dirty object under the lock — fast, CPU-only, no I/O — then
    releases the lock and writes. Keeping the write off the lock is what stops a
    stalled GCS flush from taking every request thread with it (v0.2.12)."""
    global _screens_dirty, _screens_flushed_at, _per_screen_dirty
    while True:
        time.sleep(_STATE_FLUSH_TICK_SEC)
        try:
            per_screen_text = None
            screens_text = None
            # Compact, not indent=2: an indent makes json use its pure-Python
            # encoder, about 6x slower, and this runs under the lock every
            # request waits on (screens.json was ~400 KB on 05/12/2026).
            with _STATE_LOCK:
                if _per_screen_dirty:
                    per_screen_text = json.dumps(_per_screen)
                    _per_screen_dirty = False
                # _screens stays throttled: lastHeartbeat churns on every beat and
                # the object must stay under the GCS per-object write cap.
                if _screens_dirty and (time.monotonic() - _screens_flushed_at) >= _SCREENS_FLUSH_SEC:
                    screens_text = json.dumps(_screens)
                    _screens_dirty = False
                    _screens_flushed_at = time.monotonic()
            # Disk I/O with the lock released. Thread-id-tagged temp files (see
            # _atomic_write_text) keep this from racing a rare synchronous save.
            if per_screen_text is not None:
                _atomic_write_text(PER_SCREEN_JSON, per_screen_text)
            if screens_text is not None:
                _atomic_write_text(SCREENS_JSON, screens_text)
        except Exception as e:
            print(f"[state] flush loop error: {e}", file=sys.stderr)


def _console_save_loop() -> None:
    """Background daemon: write the console's pairings and audit log when they
    change, at most every pc_console.SAVE_EVERY_SEC, with no lock held."""
    while True:
        time.sleep(pc_console.SAVE_EVERY_SEC)
        try:
            text = _console.dump_if_dirty()
            if text is not None:
                _atomic_write_text(CONSOLE_JSON, text)
        except Exception as e:
            print(f"[console] save error: {e}", file=sys.stderr)


# 05/12/2026: each tablet log upload appended to <logs>/<deviceId>.jsonl
# while the tablet waited. On Cloud Run that's a gcsfuse file, and an append
# re-uploads the whole object (up to 2 MB) when it's closed: about 256 ms per
# upload. The handler now queues the lines and answers at once; one writer
# thread appends them, in order, usually within a fraction of a second.
_DEVICE_LOG_QUEUE: "queue.Queue[tuple[Path, bytes]]" = queue.Queue(maxsize=5000)
_DEVICE_LOG_WRITER: dict = {"thread": None}
_DEVICE_LOG_WRITER_LOCK = threading.Lock()
_DEVICE_LOG_MAX_BYTES = 2 * 1024 * 1024    # past this, keep the newest 1 MB


def _append_device_log(target: Path, data: bytes) -> None:
    """Append to one device's log file, trimming it to the newest 1 MB once
    it passes 2 MB so a flapping tablet can't fill the disk."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if target.is_file() and target.stat().st_size > _DEVICE_LOG_MAX_BYTES:
            with open(target, "rb") as f:
                f.seek(-1024 * 1024, os.SEEK_END)
                tail = f.read()
            # Drop the partial first line.
            nl = tail.find(b"\n")
            if nl >= 0:
                tail = tail[nl + 1:]
            with open(target, "wb") as f:
                f.write(tail)
    except Exception:
        # Trimming is best-effort; the append below still happens.
        pass
    with open(target, "ab") as f:
        f.write(data)


def _device_log_writer_loop() -> None:
    """Background daemon: write queued tablet log lines, one append per file
    for whatever has arrived since the last pass."""
    while True:
        batch: dict[Path, list[bytes]] = {}
        target, data = _DEVICE_LOG_QUEUE.get()
        batch.setdefault(target, []).append(data)
        while True:
            try:
                target, data = _DEVICE_LOG_QUEUE.get_nowait()
            except queue.Empty:
                break
            batch.setdefault(target, []).append(data)
        for target, chunks in batch.items():
            try:
                _append_device_log(target, b"".join(chunks))
            except Exception as e:
                print(f"[logs] couldn't write a tablet log batch: {type(e).__name__}: {e}", file=sys.stderr)
            finally:
                for _ in chunks:
                    _DEVICE_LOG_QUEUE.task_done()


def _queue_device_log(target: Path, data: bytes) -> None:
    """Hand tablet log lines to the writer thread (started on first use)."""
    if not data:
        return
    if _DEVICE_LOG_WRITER["thread"] is None:
        with _DEVICE_LOG_WRITER_LOCK:
            if _DEVICE_LOG_WRITER["thread"] is None:
                t = threading.Thread(target=_device_log_writer_loop, daemon=True, name="device-log-writer")
                t.start()
                _DEVICE_LOG_WRITER["thread"] = t
    try:
        _DEVICE_LOG_QUEUE.put_nowait((target, data))
    except queue.Full:
        # Storage has stalled for a long while. These are diagnostics, not
        # state: drop the batch rather than tie up request threads.
        print("[logs] tablet log queue full, dropped a batch", file=sys.stderr)


def _save_custom_stores() -> None:
    """Persist _custom_stores. Call inside _STATE_LOCK after any mutation."""
    _atomic_write_json(CUSTOM_STORES_JSON, _custom_stores)


def _save_city_brand() -> None:
    """Persist _city_brand. Call inside _STATE_LOCK after any mutation."""
    _atomic_write_json(CITY_BRAND_JSON, dict(_city_brand))


def _save_experiences() -> None:
    """Persist _experiences. Call inside _STATE_LOCK after any mutation."""
    _atomic_write_json(EXPERIENCES_JSON, _experiences)


def _save_events() -> None:
    """Persist _events. Call inside _STATE_LOCK after any mutation.

    Low write frequency (operator CRUD + start/stop lifecycle), so the
    inline write is safe (unlike _screens/_per_screen which must defer
    via *_soon savers — see _save_screens_soon). Snapshots travel with
    the event record itself, so a Cloud Run restart mid-event doesn't
    orphan them."""
    _atomic_write_json(EVENTS_JSON, _events)


# ── Event helpers ─────────────────────────────────────────────────────
# What a snapshot of a screen's state captures when an event activates.
# Chosen fields = every per-screen setting the operator can set via the
# CMS, plus `items` (the current pushed playlist) and `revision` (so the
# tablet re-fetches cleanly on restore). Everything else — pushedAt,
# pendingCommands, lastHeartbeat — isn't operator-settable and either
# gets rebuilt naturally or doesn't matter for playback continuity.
_EVENT_SNAPSHOT_FIELDS = (
    "items", "mixSplash", "productCard", "rotation",
    "experienceUrl", "experiencePromptPos",
    "tapNext", "progressBar", "audioOn", "pollMode",
    "syncGroup", "displayMode", "revision",
    # v0.2.16 web page mode: an event (or a content test) switches a web
    # page screen to playlist mode, and the restore switches it back.
    "contentMode", "web",
)

# What an event always takes over on a screen. Any key in the event's
# `overrides` is added on top. Only these come back from the snapshot when
# the event ends; everything else the operator changed mid-event (rotation,
# audio, ...) is left as they set it.
_EVENT_CONTROLLED_BASE = ("items", "mixSplash", "contentMode", "web")


def _event_controlled_keys(event: dict) -> list[str]:
    keys = list(_EVENT_CONTROLLED_BASE)
    for k in (event.get("overrides") or {}):
        if k in _EVENT_SNAPSHOT_FIELDS and k not in keys and k != "revision":
            keys.append(k)
    return keys


def _target_screen_ids_for_event(event: dict) -> list[str]:
    """Flatten an event's targeting into a concrete list of deviceIds
    at this moment. For targetMode='screens' it's just event['screens'];
    for 'stores' we resolve every registered screen whose location
    storeId is in event['stores']. Called at START time to decide which
    screens to snapshot + override, and at STOP time to decide which
    screens to restore."""
    if event.get("targetMode") == "screens":
        return list(event.get("screens") or [])
    stores = set(event.get("stores") or [])
    if not stores:
        return []
    out = []
    for device_id, meta in _screens.items():
        loc = meta.get("location") or {}
        if (loc.get("storeId") or "") in stores:
            out.append(device_id)
    return out


def _snapshot_screen_for_event(event: dict, device_id: str) -> None:
    """Capture the current per-screen state onto the event record so
    we can restore it when the event ends. Must be called inside
    _STATE_LOCK. Idempotent — a re-snapshot overwrites the previous
    one, which happens if a screen is re-added to an active event's
    target list after a transient drop."""
    s = _ensure_screen_state(device_id)
    snap = {k: s.get(k) for k in _EVENT_SNAPSHOT_FIELDS}
    event.setdefault("snapshots", {})[device_id] = snap


def _sync_live_event_targets(event: dict) -> tuple[list[str], list[str]]:
    """v0.2.20: keep a live event's held screens in step with its target.
    The event used to snapshot its screens only at start, so a screen that
    joined afterwards never got it: a box reinstalled mid-event (new
    deviceId), one whose store was set after the start, or one added to the
    event's screen list. Now a screen that matches is snapshotted and taken
    over, and one that no longer matches gets its own playlist back. A screen
    another live event already holds stays with that event. Returns
    (joined, left). Must be inside _STATE_LOCK."""
    held = set((event.get("snapshots") or {}).keys())
    want = set(_target_screen_ids_for_event(event))
    taken: set[str] = set()
    for other in _events:
        if other is not event and other.get("state") == "active":
            taken |= set((other.get("snapshots") or {}).keys())
    joined = sorted(want - held - taken)
    left = sorted(held - want)
    for device_id in joined:
        _snapshot_screen_for_event(event, device_id)
        _apply_event_override_to_screen(event, device_id)
    for device_id in left:
        _restore_screen_from_event(event, device_id)
    return joined, left


def _restore_screen_from_event(event: dict, device_id: str) -> None:
    """Reverse of _snapshot_. Writes the snapshot back onto the live
    per-screen state and bumps revision so the tablet sees the change
    on its next /api/state poll. Must be called inside _STATE_LOCK.
    Pops the snapshot off the event record so a re-start of the same
    event takes a fresh snapshot (vs restoring stale pre-event state)."""
    snaps = event.get("snapshots") or {}
    snap = snaps.pop(device_id, None)
    # v0.2.18: only put back what the event took over. Edits to those keys
    # made during the event were written into the snapshot (see
    # _edit_target), so they land now; anything else the operator changed
    # mid-event stays as they set it. Events started before this recorded
    # no list, so they restore every snapshot field as before.
    controlled = (event.get("controlled") or {}).pop(device_id, None)
    if snap is None:
        return
    s = _ensure_screen_state(device_id)
    for k in (controlled or _EVENT_SNAPSHOT_FIELDS):
        if k == "revision":
            continue  # bumped separately below
        if k in snap:
            s[k] = snap[k]
    # Bump revision so the tablet detects the change immediately.
    s["revision"] = int(s.get("revision") or 0) + 1
    s["pushedAt"] = time.time()


def _cancel_preview_on(s: dict) -> bool:
    """End a running content test on one screen's state dict: put the
    pre-test fields back and drop the preview markers. Returns True if a
    test was running. Doesn't touch revision; the caller bumps it.
    Must be inside _STATE_LOCK.

    Called by the scheduler at expiry, by DELETE /api/screens/<id>/preview,
    and before any real edit to the screen. An edit made during a test
    would otherwise be overwritten by the timed restore: test, like it,
    push it, and 40 seconds later the screen snaps back."""
    snap = s.pop("_previewSnapshot", None)
    expires = s.pop("_previewExpiresAtMs", None)
    if snap is None and expires is None:
        return False
    if snap:
        for k in _EVENT_SNAPSHOT_FIELDS:
            if k == "revision":
                continue
            if k in snap:
                s[k] = snap[k]
    return True


def _effective_orientation(device_id: str) -> str:
    """"portrait" or "landscape" as the screen is actually seen.

    The tablet reports the panel's own orientation, but a CMS rotation of
    90/270 is done inside the player and Android never hears about it, so a
    TV mounted on its side still reports landscape. Swap it here. Must be
    inside _STATE_LOCK."""
    raw = str((_screens.get(device_id) or {}).get("orientation") or "landscape").lower()
    orient = "portrait" if raw.startswith("port") else "landscape"
    rot = int((_per_screen.get(device_id) or {}).get("rotation") or 0)
    if rot in (90, 270):
        orient = "landscape" if orient == "portrait" else "portrait"
    return orient


def _resolve_event_items_for_screen(event: dict, device_id: str) -> list[dict]:
    """Compute the final item list for a screen under an active event.

    Rules (per the event spec):
      1. splash = event.splashes[orientation]. If missing, the screen
         gets an empty list (will show black). /start-time validation
         enforces that both orientations have a splash, so this only
         bites if a per-orientation entry was cleared mid-event via
         PATCH — flagged in logs if it happens.
      2. assignment = event.screenAssignments[deviceId], else {}.
      3. effectiveSplashOn = assignment.splashOn if not None, else
         event.splashOn (master toggle).
      4. If assignment.items is non-empty:
           - splashOn → items = [...assignment.items, splash]
           - splashOff → items = assignment.items
         Else (no assignment):
           - items = [splash]  — splash is the universal fallback,
             regardless of the splashOn toggle.
    """
    orient = _effective_orientation(device_id)
    splash_item = (event.get("splashes") or {}).get(orient)

    assignment = (event.get("screenAssignments") or {}).get(device_id) or {}
    assigned_items = list(assignment.get("items") or [])

    master_splash_on = bool(event.get("splashOn", True))
    assigned_override = assignment.get("splashOn")  # None | True | False
    effective_splash_on = (
        master_splash_on if assigned_override is None else bool(assigned_override)
    )

    if assigned_items:
        if effective_splash_on and splash_item:
            return assigned_items + [splash_item]
        return assigned_items
    # Fallback: splash is the whole loop.
    if splash_item:
        return [splash_item]
    print(f"[event] no splash resolved for {device_id} (orient={orient}, event={event.get('id')})", file=sys.stderr)
    return []


def _apply_event_override_to_screen(event: dict, device_id: str) -> None:
    """Overwrite the live per-screen playlist + settings with the
    event's resolved content for THIS screen (splash + assignment).
    Does NOT persist the snapshot — call _snapshot_screen_for_event
    FIRST. Must be inside _STATE_LOCK."""
    s = _ensure_screen_state(device_id)
    overrides = event.get("overrides") or {}
    # mixSplash defaults to False during an event — the event's own
    # splash resolution is the whole game, no brand-splash interleave
    # unless the operator explicitly flipped the override on.
    s["mixSplash"] = bool(overrides.get("mixSplash", False))
    for key in ("productCard", "audioOn", "tapNext", "progressBar",
                "experienceUrl", "experiencePromptPos", "rotation",
                "pollMode", "syncGroup", "displayMode"):
        if key in overrides:
            s[key] = overrides[key]
    # After the overrides: a rotation override changes which splash fits.
    s["items"] = _resolve_event_items_for_screen(event, device_id)
    # A web page screen shows the event too. Its URL stays in `web`, so the
    # restore flips it straight back to the page.
    s["contentMode"] = "playlist"
    event.setdefault("controlled", {})[device_id] = _event_controlled_keys(event)
    # Clear pending commands so a stale command from before doesn't
    # fire during the event — restore after the event brings the
    # pre-event queue back if any.
    s["pendingCommands"] = []
    s["revision"] = int(s.get("revision") or 0) + 1
    s["pushedAt"] = time.time()


def _active_event_for_screen(device_id: str, store_id: str | None) -> dict | None:
    """Find the active event that targets this screen, if any. Events
    take precedence over the base playlist and over any campaign
    overlay (campaigns can't layer onto a takeover — that defeats the
    'perfect restore' guarantee). Only one event may target a given
    screen at a time (enforced at start-time)."""
    for ev in _events:
        if ev.get("state") != "active":
            continue
        if ev.get("targetMode") == "screens":
            if device_id in (ev.get("screens") or []):
                return ev
        else:
            if store_id and store_id in (ev.get("stores") or []):
                return ev
    return None


def _event_holding(device_id: str) -> dict | None:
    """The active event currently holding this screen: one that took a
    snapshot of it at start. Must be inside _STATE_LOCK."""
    for ev in _events:
        if ev.get("state") == "active" and device_id in (ev.get("snapshots") or {}):
            return ev
    return None


def _edit_target(device_id: str, keys: tuple) -> tuple[dict, dict | None]:
    """Where an operator edit to `keys` on this screen should land.

    Normally the live per-screen state. While an active event holds the
    screen and controls any of `keys`, the edit goes into the event's saved
    snapshot instead: the screen keeps showing the event, and the edit takes
    effect when the event ends (the restore writes the snapshot back).
    Without this, a fleet-wide push during an event would either break the
    takeover or be wiped by the restore.

    Returns (dict to edit, event or None). When an event is returned the
    caller must _save_events(). Must be inside _STATE_LOCK."""
    live = _ensure_screen_state(device_id)
    ev = _event_holding(device_id)
    if ev is None:
        return live, None
    controlled = (ev.get("controlled") or {}).get(device_id) or list(_EVENT_CONTROLLED_BASE)
    if not set(keys) & set(controlled):
        return live, None
    snap = ev["snapshots"][device_id]
    snap.setdefault("items", [])
    snap.setdefault("revision", 0)
    if snap.get("items") is None:
        snap["items"] = []
    return snap, ev


# A playlist item with no `url` is a tm:rw video whose file never synced from
# Drive (the library flags it `pendingSync`, mediaUrl=None). The player's state
# parser needs a url on every item, so ONE such item made it reject the whole
# /api/state payload and sit on the fallback splash. That took B2, C1 and E6
# at Selfridges dark from 2026-11-05 to 11-10. Such items are now kept off the
# wire to tablets and stripped when a playlist is saved.
def _playable_item(it) -> bool:
    if not isinstance(it, dict):
        return False
    url = it.get("url")
    return isinstance(url, str) and bool(url.strip())


def _split_playable(items) -> tuple[list, list]:
    """(playable items, skipped items) — order kept."""
    keep: list = []
    skipped: list = []
    for it in items or []:
        (keep if _playable_item(it) else skipped).append(it)
    return keep, skipped


# deviceId -> revision we last logged skipped items for. /api/state is polled
# every few seconds; log once per playlist revision, not once per poll.
_UNPLAYABLE_LOGGED: dict[str, int] = {}


# v0.2.15: preload window — a signed-off event's content is advertised
# to its targeted screens this far before startAt so tablets have time
# to pre-cache. 24h is plenty for the usual signage asset (50-800MB)
# over a store wifi; smaller for a last-minute sign-off still works
# because the tablet polls every 3-30s and starts caching as soon as it
# sees the preload list.
_EVENT_PRELOAD_WINDOW_SEC = 24 * 60 * 60


def _preload_items_for_screen(device_id: str, store_id: str | None, now_dt=None) -> list[dict]:
    """Return the de-duped list of pushed-item shapes a tablet should
    pre-cache ahead of upcoming events. Used by the /api/state resolver
    (which already runs under _STATE_LOCK, so this stays lock-free).
    Order of items doesn't matter — the tablet treats this as a cache
    hint, not a playlist.

    Events qualify when:
      - state == "signed-off"
      - startAt is set AND now < startAt <= now + _EVENT_PRELOAD_WINDOW_SEC
      - this screen is in the event's target set
    Each item is deduplicated across events by its `url`, so a shared
    splash file isn't downloaded twice."""
    now_dt = now_dt or _now_utc()
    try:
        import datetime
        window_end = now_dt + datetime.timedelta(seconds=_EVENT_PRELOAD_WINDOW_SEC)
    except Exception:
        return []
    out: list[dict] = []
    seen: set[str] = set()

    def _consider(item):
        url = (item or {}).get("url")
        if not url or url in seen:
            return
        seen.add(url)
        out.append(item)

    for ev in _events:
        if ev.get("state") != "signed-off":
            continue
        start = _parse_iso_utc(ev.get("startAt", ""))
        if not start:
            continue  # manual-only sign-off; no preload window to key off
        if not (now_dt < start <= window_end):
            continue
        # Target match
        if ev.get("targetMode") == "screens":
            if device_id not in (ev.get("screens") or []):
                continue
        else:
            if not store_id or store_id not in (ev.get("stores") or []):
                continue
        # Collect every item the resolver might play on this screen.
        splashes = ev.get("splashes") or {}
        for sp in (splashes.get("portrait"), splashes.get("landscape")):
            if sp:
                _consider(sp)
        assignment = (ev.get("screenAssignments") or {}).get(device_id) or {}
        for it in (assignment.get("items") or []):
            _consider(it)
    return out


# v0.2.15: scheduler daemon tick interval. 5s balances freshness
# (worst-case 5s lag between startAt and auto-start) against work on
# small fleets (iterate _events + check previews, O(N) over tiny lists).
_EVENT_SCHEDULER_TICK_SEC = 5.0


def _event_scheduler_loop() -> None:
    """Background daemon:
      - auto-start signed-off events whose startAt has passed
      - auto-stop active events whose endAt has passed
      - auto-restore screen previews whose window has expired (E2.5)

    All work runs under _STATE_LOCK but the operations are tiny CPU
    passes — no I/O inside the lock. The actual flush of events.json
    and _per_screen happens from _save_events / _save_per_screen_soon
    which this daemon triggers.
    """
    import datetime
    while True:
        time.sleep(_EVENT_SCHEDULER_TICK_SEC)
        try:
            now_dt = _now_utc()
            now_iso = now_dt.isoformat()
            touched_events = False
            touched_per_screen = False
            activity_messages: list[tuple[str, str]] = []  # (text, kind) to log after lock release
            with _STATE_LOCK:
                for ev in _events:
                    state = ev.get("state")
                    # Auto-start
                    if state == "signed-off":
                        start_dt = _parse_iso_utc(ev.get("startAt", ""))
                        if start_dt and start_dt <= now_dt:
                            targets = _target_screen_ids_for_event(ev)
                            # Mirror the /start endpoint's conflict check:
                            # if any target is already in another live event,
                            # SKIP (log + leave in signed-off). Operator must
                            # intervene.
                            conflict = None
                            for other in _events:
                                if other.get("id") == ev.get("id") or other.get("state") != "active":
                                    continue
                                other_t = set(_target_screen_ids_for_event(other))
                                if other_t.intersection(targets):
                                    conflict = other.get("id")
                                    break
                            if conflict:
                                print(f"[event-scheduler] {ev.get('id')} not auto-started: targets conflict with active event {conflict}", file=sys.stderr)
                                continue
                            if not targets:
                                print(f"[event-scheduler] {ev.get('id')} not auto-started: no targets resolved", file=sys.stderr)
                                continue
                            # Splashes already validated at sign-off time;
                            # defensively re-check so a mid-flight PATCH
                            # that cleared one doesn't crash the daemon.
                            sp = ev.get("splashes") or {}
                            if not sp.get("portrait") or not sp.get("landscape"):
                                print(f"[event-scheduler] {ev.get('id')} not auto-started: splashes missing", file=sys.stderr)
                                continue
                            for device_id in targets:
                                _snapshot_screen_for_event(ev, device_id)
                                _apply_event_override_to_screen(ev, device_id)
                            ev["state"] = "active"
                            ev["startedAt"] = now_iso
                            ev["updatedAt"] = now_iso
                            touched_events = True
                            touched_per_screen = True
                            activity_messages.append((
                                f"Auto-started event '{ev.get('name') or ev.get('id')}' on {len(targets)} screen(s)",
                                "event",
                            ))
                    # Auto-stop
                    elif state == "active":
                        end_dt = _parse_iso_utc(ev.get("endAt", ""))
                        if end_dt and end_dt <= now_dt:
                            snaps = dict(ev.get("snapshots") or {})
                            for device_id in snaps.keys():
                                _restore_screen_from_event(ev, device_id)
                            ev["state"] = "ended"
                            ev["endedAt"] = now_iso
                            ev["updatedAt"] = now_iso
                            ev["snapshots"] = {}
                            touched_events = True
                            touched_per_screen = True
                            activity_messages.append((
                                f"Auto-ended event '{ev.get('name') or ev.get('id')}' — {len(snaps)} screen(s) restored",
                                "event",
                            ))
                        else:
                            joined, left = _sync_live_event_targets(ev)
                            if joined or left:
                                ev["updatedAt"] = now_iso
                                touched_events = True
                                touched_per_screen = True
                                name = ev.get("name") or ev.get("id")
                                if joined:
                                    activity_messages.append((f"{len(joined)} screen(s) joined live event '{name}'", "event"))
                                if left:
                                    activity_messages.append((f"{len(left)} screen(s) left live event '{name}', back on their playlists", "event"))

                # E2.5 preview auto-restore. Each per-screen state can
                # carry a `_previewExpiresAtMs` + `_previewSnapshot` set
                # by the preview endpoint; when expiry passes, restore.
                for device_id, s in list(_per_screen.items()):
                    expires_ms = s.get("_previewExpiresAtMs")
                    if not expires_ms:
                        continue
                    if expires_ms > int(now_dt.timestamp() * 1000):
                        continue
                    _cancel_preview_on(s)
                    s["revision"] = int(s.get("revision") or 0) + 1
                    s["pushedAt"] = now_dt.timestamp()
                    touched_per_screen = True
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    activity_messages.append((
                        f"Test on {screen_name} finished — back to its playlist",
                        "preview",
                    ))

                if touched_events:
                    _save_events()
                if touched_per_screen:
                    _save_per_screen_soon()
            # Log activity outside the lock so a slow activity sink
            # (future webhook, etc.) can't stall the daemon.
            for text, kind in activity_messages:
                _log_activity(kind=kind, text=text, icon="check")
        except Exception as e:
            print(f"[event-scheduler] tick failed: {e}", file=sys.stderr)
            # Keep looping — daemon must never die silently.


def _validate_event_payload(body: dict, *, require_name: bool = True) -> tuple[dict | None, str | None]:
    """Shape-check POST/PATCH input. Returns (clean_patch, None) on
    success or (None, error) on invalid. require_name=False lets a
    PATCH update any subset of fields."""
    out: dict = {}

    name = (body.get("name") or "").strip() if isinstance(body.get("name"), str) else ""
    if require_name and not name:
        return None, "Missing 'name'"
    if name:
        if len(name) > 120:
            return None, "name too long (max 120 chars)"
        out["name"] = name

    for date_field in ("startAt", "endAt"):
        if date_field in body:
            raw = body.get(date_field)
            if raw is None:
                out[date_field] = None  # manual-only mode
            else:
                parsed = _parse_iso_utc(raw) if isinstance(raw, str) else None
                if parsed is None:
                    return None, f"Invalid {date_field} (ISO-8601 UTC expected or null)"
                out[date_field] = parsed.isoformat()

    if "targetMode" in body:
        tm = body.get("targetMode")
        if tm not in ("stores", "screens"):
            return None, "targetMode must be 'stores' or 'screens'"
        out["targetMode"] = tm

    if "stores" in body:
        stores = body.get("stores") or []
        if not isinstance(stores, list) or not all(isinstance(s, str) and s for s in stores):
            return None, "stores must be a list of storeId strings"
        out["stores"] = list(dict.fromkeys(stores))

    if "screens" in body:
        screens = body.get("screens") or []
        if not isinstance(screens, list) or not all(isinstance(s, str) and s for s in screens):
            return None, "screens must be a list of deviceId strings"
        out["screens"] = list(dict.fromkeys(screens))

    def _clean_item(item, where):
        if not isinstance(item, dict):
            return None, f"{where} must be an object"
        if not item.get("id") or not item.get("url"):
            return None, f"{where} needs id and url"
        return {
            "id":          item.get("id"),
            "title":       item.get("title") or item.get("id"),
            "brand":       item.get("brand"),
            "product":     item.get("product"),
            "durationSec": item.get("durationSec") or 15,
            "url":         item.get("url"),
            "sizeMb":      item.get("sizeMb"),
            "width":       item.get("width"),
            "height":      item.get("height"),
            "type":        item.get("type") or "video",
        }, None

    # v0.2.15 shape: splashes.portrait + splashes.landscape are the
    # event-wide fallback content. Each is an item shape (same as a
    # playlist item). Both are REQUIRED to /start, but at /create and
    # /patch time either can be unset so the operator can fill them in
    # progressively.
    if "splashes" in body:
        sp = body.get("splashes")
        if sp is None:
            out["splashes"] = {}
        elif not isinstance(sp, dict):
            return None, "splashes must be an object or null"
        else:
            cleaned_sp: dict = {}
            for key in ("portrait", "landscape"):
                if key not in sp:
                    continue
                raw = sp.get(key)
                if raw is None:
                    cleaned_sp[key] = None
                    continue
                item, err = _clean_item(raw, f"splashes.{key}")
                if err:
                    return None, err
                cleaned_sp[key] = item
            out["splashes"] = cleaned_sp

    if "splashOn" in body:
        v = body.get("splashOn")
        if not isinstance(v, bool):
            return None, "splashOn must be a boolean"
        out["splashOn"] = v

    # v0.2.15: per-screen content assignments. Nested shape:
    #   { deviceId: { items: [...], splashOn: null|bool } }
    # Null splashOn means "inherit the master setting"; True/False
    # override just for this screen.
    if "screenAssignments" in body:
        sa = body.get("screenAssignments")
        if sa is None:
            out["screenAssignments"] = {}
        elif not isinstance(sa, dict):
            return None, "screenAssignments must be an object or null"
        else:
            cleaned_sa: dict = {}
            for device_id, entry in sa.items():
                if not isinstance(device_id, str) or not device_id:
                    return None, "screenAssignments keys must be deviceId strings"
                if not isinstance(entry, dict):
                    return None, f"screenAssignments[{device_id}] must be an object"
                items_raw = entry.get("items") or []
                if not isinstance(items_raw, list):
                    return None, f"screenAssignments[{device_id}].items must be a list"
                items_cleaned = []
                for i, raw in enumerate(items_raw):
                    item, err = _clean_item(raw, f"screenAssignments[{device_id}].items[{i}]")
                    if err:
                        return None, err
                    items_cleaned.append(item)
                sp_on = entry.get("splashOn")
                if sp_on is not None and not isinstance(sp_on, bool):
                    return None, f"screenAssignments[{device_id}].splashOn must be bool or null"
                cleaned_sa[device_id] = {"items": items_cleaned, "splashOn": sp_on}
            out["screenAssignments"] = cleaned_sa

    if "overrides" in body:
        ov = body.get("overrides")
        if ov is not None and not isinstance(ov, dict):
            return None, "overrides must be an object or null"
        out["overrides"] = ov or {}

    # endAt > startAt when both set.
    if "startAt" in out and "endAt" in out and out["startAt"] and out["endAt"]:
        s_dt = _parse_iso_utc(out["startAt"]) ; e_dt = _parse_iso_utc(out["endAt"])
        if s_dt and e_dt and e_dt <= s_dt:
            return None, "endAt must be after startAt"

    return out, None


def _public_event(event: dict) -> dict:
    """CMS-shape projection. Strips snapshots (not useful on the wire)
    and attaches a computed `effectiveScreenCount` so the list view
    can show how many screens an event targets right now (resolving
    stores against the live fleet for targetMode='stores')."""
    # Snapshots can hold a web page screen's token URL; `controlled` is
    # internal restore bookkeeping. Neither goes to the CMS.
    out = {k: v for k, v in event.items() if k not in ("snapshots", "controlled")}
    try:
        with _STATE_LOCK:
            # v0.2.20: the deviceIds too, so the Events page can list each
            # screen and give it its own content. While live that's the
            # screens the event actually holds (the ones it'll restore).
            if event.get("state") == "active" and event.get("snapshots"):
                ids = list(event["snapshots"].keys())
            else:
                ids = _target_screen_ids_for_event(event)
            out["targetScreenIds"] = ids
            out["effectiveScreenCount"] = len(ids)
    except Exception:
        out["effectiveScreenCount"] = len(event.get("screens") or []) or len(event.get("stores") or [])
    return out


# _parse_iso_utc + _now_utc are defined by the campaigns PR when it
# lands; include a local alternative here so the events branch builds
# standalone if campaigns hasn't merged yet. The campaigns version
# wins at import time if both are present (Python's "last wins" rule).
try:
    _parse_iso_utc  # noqa: F821
except NameError:
    def _parse_iso_utc(value):
        import datetime
        if not isinstance(value, str) or not value:
            return None
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
try:
    _now_utc  # noqa: F821
except NameError:
    def _now_utc():
        import datetime
        return datetime.datetime.now(datetime.timezone.utc)


# v0.1.96 — the self-containment check. This is the rule that makes a guided
# experience work OFFLINE: the tablet caches ONE html file, so anything the page
# pulls from the network at render time is a blank box on a shop-floor screen
# the moment wifi blips. A README can't enforce that; this does, at upload.
#
# Deliberately conservative — we reject rather than try to rewrite/inline. A
# false reject costs the uploader an inline-your-assets pass; a false accept
# costs a dead screen in front of a customer.
_EXTERNAL_REF_PATTERNS = [
    # <script src="…">, <link href="…">, <img src="…">, <iframe src="…">, …
    (re.compile(r"""<[^>]+\b(?:src|href)\s*=\s*["']\s*(?:https?:)?//""", re.I),
     "an external src/href (script, link, image, iframe...)"),
    # CSS @import url(…) and url(…) pointing off-box
    (re.compile(r"""@import\s+(?:url\()?\s*["']?\s*(?:https?:)?//""", re.I),
     "an external CSS @import"),
    (re.compile(r"""url\(\s*["']?\s*(?:https?:)?//""", re.I),
     "an external url() (font or image)"),
    # fetch()/XHR to an absolute URL — the page would hang offline
    (re.compile(r"""\b(?:fetch|XMLHttpRequest|importScripts)\b[^;\n]{0,80}["']\s*(?:https?:)?//""", re.I),
     "a network call (fetch/XHR) to an external URL"),
]

# A guided experience is text; 5 MB is already enormous for inline HTML+CSS+SVG
# and keeps a bad upload from filling the state bucket.
_EXPERIENCE_MAX_BYTES = 5 * 1024 * 1024


def _validate_experience_html(raw: bytes) -> tuple[str | None, str | None]:
    """Return (text, error). `error` non-None means reject the upload."""
    if not raw:
        return None, "File is empty."
    if len(raw) > _EXPERIENCE_MAX_BYTES:
        return None, f"File is too large ({len(raw)} bytes; cap {_EXPERIENCE_MAX_BYTES})."
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "File must be UTF-8 HTML."
    low = text.lower()
    if "<html" not in low and "<!doctype html" not in low and "<body" not in low:
        return None, "That doesn't look like an HTML page."
    for pattern, what in _EXTERNAL_REF_PATTERNS:
        m = pattern.search(text)
        if m:
            snippet = text[m.start():m.start() + 70].replace("\n", " ").strip()
            return None, (
                f"Rejected: the page references something off-device — {what}. "
                f"Found near: “{snippet}…”. A guided experience must be fully "
                "self-contained (everything inline) so it keeps working when the "
                "screen has no network."
            )
    return text, None


# v0.2.6 — the oldest WebView on the fleet.
#
# MEASURED, not assumed. A probe page run on a real legacy signage box reported
# **"Chrome 83 (WebView)"** — Android 6/7-era hardware whose WebView stopped
# updating in 2020 and never will again (Google dropped WebView support for
# those OS versions). Before measuring, we'd assumed ~106; the gap between the
# assumption and the truth is exactly where the bugs lived.
#
# CSS newer than this doesn't error on those boxes. The declaration is simply
# **dropped**, silently, and the layout quietly breaks — no console, no crash,
# nothing in any log. That is how a WHOOP deck that looked perfect in every
# browser rendered small and clipped on a shop floor: `#fit{inset:0}` (Chrome
# 87) was ignored, so the element whose whole job was to fill the screen
# shrink-wrapped to its content instead.
LEGACY_WEBVIEW_CHROME = 83

# (regex, min Chrome, human name, what to use instead)
_LEGACY_CSS_CHECKS = [
    (re.compile(r"color-mix\s*\(", re.I), 111, "color-mix()",
     "use rgba(var(--your-colour-rgb), .14) — define the colour as an "
     "'R,G,B' triplet variable and rgba() it"),
    (re.compile(r"(?<![\w-])inset\s*:", re.I), 87, "the `inset` shorthand",
     "write top/right/bottom/left in full"),
    (re.compile(r"(?<![\w-])aspect-ratio\s*:", re.I), 88, "aspect-ratio",
     "use the padding-top percentage trick, or fixed sizes"),
    (re.compile(r":has\s*\(", re.I), 105, "the :has() selector",
     "restructure with a class toggled in JS"),
    (re.compile(r"(?<![\w-])@container(?![\w-])", re.I), 105, "container queries",
     "use a media query or size in JS"),
    (re.compile(r"(?<![\w-])@layer(?![\w-])", re.I), 99, "@layer",
     "order your rules by specificity instead"),
    (re.compile(r"(?<![\w-])accent-color\s*:", re.I), 93, "accent-color",
     "style the control directly"),
    (re.compile(r"text-wrap\s*:\s*(balance|pretty)", re.I), 114, "text-wrap: balance/pretty",
     "hard-wrap the copy, or accept the default wrapping"),
    (re.compile(r":is\s*\(", re.I), 88, "the :is() selector",
     "write the selectors out in full"),
    (re.compile(r"\.\s*replaceAll\s*\(", re.I), 85, "String.replaceAll()",
     "use .replace(/x/g, …)"),
]


def _strip_comments(text: str) -> str:
    """Blank out /* … */ and <!-- … --> so a checker can't match prose.

    Not cosmetic. The first run of the legacy check reported "color-mix() used
    2x" against a file with zero color-mix RULES — it was matching the comment
    that explained the color-mix fix. A checker that cries wolf gets ignored,
    and an ignored checker is worse than none: it spends the operator's trust
    and still lets the real thing through.
    """
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    return text


def _legacy_css_warnings(text: str) -> list[str]:
    """Things this page uses that the oldest screens can't render.

    Warnings, NOT rejections: a fleet of modern screens can use modern CSS
    quite happily, and it isn't this function's place to decide that a brand's
    experience is wrong. But a silent break on a customer-facing screen is the
    worst way to find out, so the upload says it plainly and up front.
    """
    text = _strip_comments(text)
    out: list[str] = []
    for pattern, need, name, hint in _LEGACY_CSS_CHECKS:
        hits = pattern.findall(text)
        if not hits:
            continue
        out.append(
            f"{name} is used {len(hits)}x but needs Chrome {need}. The oldest "
            f"screens run Chrome {LEGACY_WEBVIEW_CHROME}, which ignores it — "
            f"the rule is dropped and the layout breaks with no error. "
            f"Instead: {hint}."
        )

    # `gap` needs splitting by container: grid gap is Chrome 57 (fine), but
    # FLEX gap is Chrome 84 and silently collapses the spacing on a legacy box.
    # Only the flex ones are worth warning about, so parse the rule rather than
    # grepping for "gap:" and crying wolf on every grid.
    flex_gap = 0
    for block in re.findall(r"<style[^>]*>(.*?)</style>", text, re.S | re.I):
        for _sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", block):
            if re.search(r"(?<![\w-])gap\s*:", body) and \
               re.search(r"display\s*:\s*(inline-)?flex", body):
                flex_gap += 1
    if flex_gap:
        out.append(
            f"`gap` inside a flex container is used {flex_gap}x but needs "
            f"Chrome 84. The oldest screens run Chrome {LEGACY_WEBVIEW_CHROME}, "
            "where it's ignored and the spacing collapses. Instead: use margins "
            "(`.parent > * + * {margin-left: …}`). Note grid gap is fine — "
            "that's supported back to Chrome 57."
        )
    return out


def _experience_public_url(filename: str) -> str:
    public = (auth.PUBLIC_URL or "").rstrip("/")
    path = f"/interactive/{filename}"
    return f"{public}{path}" if public else path


def _list_experiences() -> list[dict]:
    """Every guided experience the CMS/tablet can choose from: the vendored
    interactive/*.html that ship with the code, plus anything uploaded.

    `builtin` marks the vendored ones — they can't be deleted from the CMS
    because they're part of the repo, not the uploads bucket.
    """
    out: list[dict] = []
    try:
        for f in sorted(INTERACTIVE_DIR.glob("*.html")):
            out.append({
                "id": f.stem,
                "name": f.stem.replace("-", " ").replace("_", " ").title(),
                "brand": None,
                "filename": f.name,
                "url": _experience_public_url(f.name),
                "sizeBytes": f.stat().st_size,
                "builtin": True,
                "uploadedAt": None,
                "uploadedBy": None,
            })
    except OSError:
        pass
    with _STATE_LOCK:
        uploaded = list(_experiences)
    for e in uploaded:
        fn = e.get("filename") or ""
        path = EXPERIENCE_UPLOADS_DIR / fn
        if not path.is_file():
            continue    # index/file drifted — don't advertise a 404
        out.append({
            "id": e.get("id"),
            "name": e.get("name") or fn,
            "brand": e.get("brand"),
            "filename": fn,
            "url": _experience_public_url(fn),
            "sizeBytes": e.get("sizeBytes") or path.stat().st_size,
            "builtin": False,
            "uploadedAt": e.get("uploadedAt"),
            "uploadedBy": e.get("uploadedBy"),
        })
    return out


def _save_secrets() -> None:
    """Persist _secrets. Call inside _STATE_LOCK after any mutation.

    v0.1.58: contains integration credentials (Brand Asset Manager API
    key etc.). Lives on the same FUSE-mounted state bucket as the other
    JSON files — a Cloud Run redeploy must not wipe credentials."""
    _atomic_write_json(SECRETS_JSON, dict(_secrets))


# v0.1.63: brand logo map from the tm:rw index /brands feed. Cached
# in-memory with a TTL and refreshed lazily on /api/library reads, so
# we don't add a tm:rw round-trip to every poll. Keyed by lowercased
# brand name. tm:rw carries casing-duplicate brand rows (e.g. "Anker"
# with no logo + "ANKER" with one); we keep the row that actually has
# a logoUrl, breaking ties on higher liveCount.
_BRAND_LOGO_CACHE: dict = {"fetchedAt": 0.0, "map": {}, "hash": "0"}
_BRAND_LOGO_TTL = 6 * 60 * 60   # 6 hours
# v0.2.15: non-blocking refresh. Request threads NEVER hold the Cloud Run
# instance while this cache is being hydrated — if the TTL has expired, the
# caller returns the stale map immediately and a single background thread
# refreshes. Fixes the 2026-10-16 incident where N screens polling in
# parallel each ran a synchronous `/brands` fetch under `_STATE_LOCK`, and
# with the tm:rw index API 429-ing, every one of them held the lock for
# ~8s × retry chain → fleet-wide pile-up → Cloud Run 300s timeouts.
_BRAND_LOGO_REFRESH_LOCK = threading.Lock()
# Timestamp of the last 429 from tm:rw; if we got rate-limited, wait at
# least this long before trying again (seconds). Prevents the caller's own
# refresh storms from compounding the problem we're mitigating.
_TMRW_RATE_LIMIT_BACKOFF_SEC = 300.0   # 5 min
_BRAND_LOGO_429_UNTIL = 0.0


def _brand_logo_map() -> dict:
    """Return {brandNameLower: logoUrl}. Non-blocking: on TTL expiry
    returns the current (stale) map and kicks a background refresh.
    Best-effort: a missing key, network error, or unexpected shape
    leaves the previous map in place (or an empty one) so the library
    still serves — brands just render their generated letter mark."""
    now = time.time()
    cached = _BRAND_LOGO_CACHE["map"]
    fresh_enough = cached and (now - _BRAND_LOGO_CACHE["fetchedAt"]) < _BRAND_LOGO_TTL
    if fresh_enough:
        return cached
    # Need to refresh. Return current cache immediately; a background
    # thread does the slow HTTP work. First-ever call (no cache at all)
    # waits for the synchronous one-shot hydrate so startup doesn't
    # serve a totally empty map — subsequent calls return instantly.
    if cached:
        _schedule_brand_logo_refresh()
        return cached
    # Cold hydrate — one-shot, synchronous, serialised so N parallel
    # callers don't all fire a /brands request.
    with _BRAND_LOGO_REFRESH_LOCK:
        if _BRAND_LOGO_CACHE["map"]:
            return _BRAND_LOGO_CACHE["map"]
        _brand_logo_refresh_now()
    return _BRAND_LOGO_CACHE["map"]


def _schedule_brand_logo_refresh() -> None:
    """Fire a one-shot background refresh if nothing's running already.
    Request threads never block on this — they continue with the stale
    map."""
    if not _BRAND_LOGO_REFRESH_LOCK.acquire(blocking=False):
        return
    def _worker():
        try:
            _brand_logo_refresh_now()
        except Exception as e:
            print(f"[brandlogos] background refresh crashed: {e}", file=sys.stderr)
        finally:
            _BRAND_LOGO_REFRESH_LOCK.release()
    threading.Thread(target=_worker, daemon=True).start()


def _brand_logo_refresh_now() -> None:
    """Does the actual /brands fetch + map rebuild. Must only be called
    with _BRAND_LOGO_REFRESH_LOCK held (either the cold-hydrate path
    above or the background worker)."""
    global _BRAND_LOGO_429_UNTIL
    now = time.time()
    cached = _BRAND_LOGO_CACHE["map"]
    # Honour 429 backoff — don't hammer tm:rw while it's rate-limiting us.
    if now < _BRAND_LOGO_429_UNTIL:
        _BRAND_LOGO_CACHE["fetchedAt"] = now
        return
    entry = _secrets.get("brandApiKey") or {}
    key = (entry.get("value") or "").strip()
    if not key:
        _BRAND_LOGO_CACHE["fetchedAt"] = now   # don't retry every poll
        return
    req = urllib.request.Request(
        f"{BRAND_API_BASE}/brands",
        headers={"X-API-Key": key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            rows = json.loads(resp.read().decode("utf-8") or "[]")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _BRAND_LOGO_429_UNTIL = now + _TMRW_RATE_LIMIT_BACKOFF_SEC
            print(f"[brandlogos] /brands rate-limited; backing off {_TMRW_RATE_LIMIT_BACKOFF_SEC:.0f}s", file=sys.stderr)
        else:
            print(f"[brandlogos] /brands fetch failed: HTTP {e.code}", file=sys.stderr)
        _BRAND_LOGO_CACHE["fetchedAt"] = now
        return
    except Exception as e:
        print(f"[brandlogos] /brands fetch failed: {e}", file=sys.stderr)
        _BRAND_LOGO_CACHE["fetchedAt"] = now
        return
    best: dict[str, dict] = {}
    for r in rows if isinstance(rows, list) else []:
        name = (r.get("name") or "").strip()
        if not name:
            continue
        logo = r.get("logoUrl") or None
        live = r.get("liveCount") or 0
        k = name.lower()
        cur = best.get(k)
        if cur is None:
            best[k] = {"logoUrl": logo, "live": live}
            continue
        cur_has, cand_has = bool(cur["logoUrl"]), bool(logo)
        if (cand_has and not cur_has) or (cand_has == cur_has and live > cur["live"]):
            best[k] = {"logoUrl": logo, "live": live}
    new_map = {k: v["logoUrl"] for k, v in best.items() if v["logoUrl"]}
    import hashlib
    new_hash = hashlib.sha1(
        json.dumps(new_map, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]
    _BRAND_LOGO_CACHE.update({"map": new_map, "fetchedAt": now, "hash": new_hash})
    print(f"[brandlogos] {len(new_map)} brand logo(s) from tm:rw", file=sys.stderr)


# v0.1.64: assigned-video map from the tm:rw index /videos feed. Lets
# the Content Library split a brand's Drive videos into "active" (the
# asset manager has registered them as an assigned/marketing video) and
# "orphan" (present in the Drive folder but unknown to tm:rw). Keyed by
# brandLower -> { fileNameLower: {productName, active} }. Fetched
# per-brand (GET /videos?brand=) for only the brands the library
# actually has, cached on the same 6h TTL as logos.
_TMRW_VIDEOS_CACHE: dict = {"fetchedAt": 0.0, "byBrand": {}, "hash": "0"}
# v0.1.65: dropped from 6h to 5min. The fetch is now a single GET
# /videos call (cheap), and 6h was painfully slow while the asset
# manager is actively having videos added. "Sync now" also force-
# resets this (see _reset_tmrw_caches), so changes can be pulled on
# demand without waiting out the TTL.
_TMRW_VIDEOS_TTL = 5 * 60   # 5 minutes

# v0.2.8: most products a single family/brand video's shopper card will cycle
# through. Family scope is naturally small (variants of one product); brand
# scope can be a whole catalogue, which is too many to rotate meaningfully — so
# the card takes the first N and stops.
_CARD_PRODUCTS_CAP = 8


def _reset_tmrw_caches() -> None:
    """Force the next /api/library to re-pull tm:rw brands + videos.
    Wired to the 'Sync now' action so an operator can pull a freshly
    added assigned video immediately instead of waiting out the TTL."""
    _BRAND_LOGO_CACHE["fetchedAt"] = 0.0
    _TMRW_VIDEOS_CACHE["fetchedAt"] = 0.0


def _drive_thumb_url(file_path: str | None) -> str | None:
    """v0.1.77: turn a tm:rw imagery `filePath` into a small, public,
    render-friendly thumbnail URL for the Content Library packshot.

    tm:rw stores the main image as a Drive link
    (`https://drive.google.com/uc?export=view&id=<ID>`). The
    `lh3.googleusercontent.com/d/<ID>=w512` form serves the same file as a
    ~10 KB JPEG with no auth and no virus-scan interstitial, so both an
    <img> tag (CMS) and Coil (APK) can load it directly. Returns None if we
    can't find a Drive id (and passes through a plain http(s) image URL)."""
    if not file_path:
        return None
    m = re.search(r"[?&]id=([A-Za-z0-9_-]+)", file_path) \
        or re.search(r"/d/([A-Za-z0-9_-]+)", file_path)
    if m:
        return f"https://lh3.googleusercontent.com/d/{m.group(1)}=w512"
    return file_path if file_path.startswith("http") else None


# v0.1.86: per-currency prices for the shopper-facing product card. The tm:rw
# API exposes region-specific price fields (priceGbp/rrpGbp = GBP/London,
# rrpBerlinEur = Berlin, rrpRomeEur = Rome, priceUsd = NYC, priceEur). Read
# defensively — the schema uses additionalProperties and a given row may carry
# only some. Returns {gbp,usd,eur,berlinEur,romeEur} with the values present,
# or None if there's no price at all. The player picks the field for its store's
# region.
_PRICE_FIELDS = {
    "gbp":       ("priceGbp", "rrpGbp"),
    "usd":       ("priceUsd",),
    "eur":       ("priceEur",),
    "berlinEur": ("rrpBerlinEur",),
    "romeEur":   ("rrpRomeEur",),
    # v0.2.24: Toronto. The index doesn't use these names itself: see
    # _toronto_price. A row without one shows no price on a Toronto screen.
    "cad":       ("priceCad", "rrpCad"),
}


def _toronto_price(row: dict | None) -> float | None:
    """v0.2.26: the Canadian till price on an index product: its automatic
    (iVend) Toronto price, as the sales dashboard reads it. None when there's
    none, or it isn't sold there any more. Always a number: the player can't
    read a price sent as text, and would ignore the whole playlist."""
    if not isinstance(row, dict) or row.get("dead") is True or row.get("hidden") is True:
        return None
    retired = row.get("retiredStores")
    if isinstance(retired, list) and "toronto" in retired:
        return None
    store = (row.get("pricing") or {}).get("toronto") if isinstance(row.get("pricing"), dict) else None
    val = store.get("auto") if isinstance(store, dict) else None
    try:
        n = float(val) if not isinstance(val, bool) else 0.0
    except (TypeError, ValueError):
        return None
    return round(n, 2) if 0 < n < 1e7 else None


def _canadian_sku(sku: str) -> str:
    """Many products are a separate record in Canada: "SP0AH015" and
    "SP0AH015 - EU" are "SP0AH015 CA" there."""
    return re.sub(r"\s*-?\s+(EU|UK|US|CA)$", "", sku.strip(), flags=re.I) + " CA"


def _extract_prices(row: dict) -> dict | None:
    if not isinstance(row, dict):
        return None
    out: dict = {}
    cad = _toronto_price(row)
    if cad is not None:
        out["cad"] = cad
    for cur, fields in _PRICE_FIELDS.items():
        if cur in out:
            continue
        for f in fields:
            val = row.get(f)
            if val not in (None, "", 0):
                out[cur] = val
                break
    return out or None


# v0.2.15: non-blocking refresh for _tmrw_videos_map, same pattern as
# _brand_logo_map above. The refresh is particularly brutal — one GET
# /videos + N × 2 GET /product + /description calls (per unique SKU) each
# with a 6s timeout. On 2026-10-16, when tm:rw's index API started 429-ing
# us, a single refresh ran for minutes while holding _STATE_LOCK on the
# fleet-wide /api/state path. The whole Cloud Run instance stalled, every
# request hit the 300s request timeout, service dark. Fix: request threads
# NEVER wait for the refresh — they get the stale map immediately; a
# single background worker rebuilds; 429s trigger a 5-min backoff so we
# don't hammer tm:rw while it's catching its breath.
_TMRW_VIDEOS_REFRESH_LOCK = threading.Lock()
_TMRW_VIDEOS_429_UNTIL = 0.0

# v0.2.26: what the index said about each product, kept between refreshes and
# restarts. A refresh used to ask about every product again every five minutes.
# The index rate-limited it part way, every product after that was saved blank
# over what was known, and the next refresh started from the top again: 75 of
# 80 single-product videos never got a description. Now a refresh only asks for
# the list of videos, and one background thread (_tmrw_fill) asks about the
# products it doesn't know or last asked about long ago, the ones with a video
# of their own first, waiting when told to. Nothing known is ever blanked by a
# failed call.
_tmrw_details: dict[str, dict] = {"sku": {}, "brand": {}}   # persisted
_TMRW_DETAIL_TTL = 6 * 3600.0
_TMRW_DETAIL_V = 2                       # raise to have everything asked for again
_TMRW_ERROR_RETRY = 1800.0
_TMRW_PACE_SEC = 0.3
_tmrw_wanted: dict[tuple, int] = {}      # ("sku" | "brand", key) -> priority
_tmrw_rows: list = []                    # the last /videos answer
_tmrw_build_lock = threading.Lock()
_tmrw_fill_lock = threading.Lock()
_EMPTY_DETAIL = {"brand": None, "packshot": None, "descShort": None, "descLong": None, "prices": None}


class _TmrwLimited(Exception):
    def __init__(self, wait: float):
        super().__init__(f"rate-limited, {wait:.0f}s")
        self.wait = wait


def _tmrw_get(path: str, key: str, timeout: float = 8):
    """JSON from the index, or None for a 404."""
    req = urllib.request.Request(f"{BRAND_API_BASE}{path}", headers={"X-API-Key": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                wait = float(e.headers.get("Retry-After") or 0)
            except (TypeError, ValueError, AttributeError):
                wait = 0.0
            raise _TmrwLimited(min(max(wait, 0.0), 600.0))
        if e.code == 404:
            return None
        raise


def _desc_text(v) -> str | None:
    """Plain text of a description that may be HTML."""
    t = str(v or "")
    if "<" in t:
        t = re.sub(r"(?i)<(br|/p|/li|/h[1-6]|/div)[^>]*>", "\n", t)
        t = re.sub(r"(?i)</?(b|strong|i|em|u|span|a|sup|sub|small)\b[^>]*>", "", t)
        t = re.sub(r"</?[A-Za-z!][^>]*>", " ", t)
    t = html.unescape(t)
    t = "\n".join(re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in t.splitlines())
    return re.sub(r"\n{2,}", "\n", t).strip() or None


def _short_desc(long: str | None, limit: int = 180) -> str | None:
    """The first sentence or two of a long description."""
    t = re.sub(r"\s+", " ", long or "").strip()
    if len(t) <= limit:
        return t or None
    cut = t[:limit + 1]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= 40:
        return cut[:end + 1]
    return cut[:cut.rfind(" ")].rstrip(" ,;:-") + "…" if " " in cut else cut[:limit] + "…"


def _tmrw_fetch_sku(sku: str, key: str) -> dict:
    q = urllib.parse.quote(sku, safe="")
    d = dict(_EMPTY_DETAIL)
    pdata = _tmrw_get(f"/product?sku={q}", key) or {}
    prod = pdata.get("product") or {}
    d["brand"] = (prod.get("brand") or "").strip() or None
    # v0.1.86: per-currency prices may ride on the product record (the caller
    # also checks the /videos row as a fallback).
    d["prices"] = _extract_prices(prod)
    imagery = pdata.get("imagery") or []
    main = next((im for im in imagery if (im.get("role") or "").lower() == "main"), None) \
        or (imagery[0] if imagery else None)
    if main:
        # Prefer `driveUrl` (the servable Drive link) over `filePath`: for many
        # products (e.g. TCL Global) filePath is a local CloudStorage *sync
        # path* and the Drive URL lives in driveUrl; for others (e.g. Foreo)
        # filePath itself is the Drive URL and driveUrl is null.
        d["packshot"] = _drive_thumb_url(main.get("driveUrl") or main.get("filePath"))
    time.sleep(_TMRW_PACE_SEC)
    # v0.1.86: short/long marketing copy for the product card. v0.2.26: some
    # products only have an HTML one, and some only a long one.
    ddata = _tmrw_get(f"/description?sku={q}", key) or {}
    d["descLong"] = _desc_text(ddata.get("long")) or _desc_text(ddata.get("html"))
    d["descShort"] = _desc_text(ddata.get("short")) or _short_desc(d["descLong"])
    if "cad" not in (d["prices"] or {}):
        time.sleep(_TMRW_PACE_SEC)
        cad = _tmrw_find_cad(sku, key)
        if cad is not None:
            d["prices"] = {**(d["prices"] or {}), "cad": cad}
    return d


def _tmrw_find_cad(sku: str, key: str) -> float | None:
    """The Canadian price of a product, on its own record or its Canadian one."""
    ca = _canadian_sku(sku)
    rows = _tmrw_get(f"/search?q={urllib.parse.quote(ca[:-3], safe='')}", key)
    by_sku = {str(r.get("ivendSku") or "").strip().lower(): r for r in rows or [] if isinstance(r, dict)} \
        if isinstance(rows, list) else {}
    for want in (sku.strip().lower(), ca.lower()):
        cad = _toronto_price(by_sku.get(want))
        if cad is not None:
            return cad
    return None


_TMRW_PRODUCT_KEEP = ("name", "productName", "ivendSku", "sku", "familyId") \
    + tuple(f for fields in _PRICE_FIELDS.values() for f in fields)


def _tmrw_fetch_brand(brand: str, key: str) -> list:
    got = _tmrw_get(f"/products?brand={urllib.parse.quote(brand, safe='')}", key)
    out = []
    for p in got if isinstance(got, list) else []:
        if isinstance(p, dict):
            row = {k: p[k] for k in _TMRW_PRODUCT_KEEP if p.get(k) not in (None, "")}
            cad = _toronto_price(p)
            if cad is not None:
                row["priceCad"] = cad
            out.append(row)
    return out


def _tmrw_due(now: float) -> list[tuple]:
    """What to ask about, most useful first."""
    out = []
    for k, prio in list(_tmrw_wanted.items()):
        e = _tmrw_details[k[0]].get(k[1]) or {}
        old = now - (e.get("at") or 0) >= _TMRW_DETAIL_TTL or e.get("v") != _TMRW_DETAIL_V
        if old and now >= (e.get("tryAt") or 0):
            # Never known comes before known but old.
            out.append((prio + (0 if e.get("at") is None else 10), k))
    out.sort(key=lambda t: t[0])
    return [k for _, k in out]


def _tmrw_save_details() -> None:
    try:
        _atomic_write_json(TMRW_DETAILS_JSON, _tmrw_details)
    except Exception as e:
        print(f"[tmrwvideos] saving details failed: {e}", file=sys.stderr)


def _tmrw_fill() -> int:
    """Ask about everything due. Returns how many answers were saved. One at a
    time, and only ever on its own thread."""
    global _TMRW_VIDEOS_429_UNTIL
    done = since_build = 0
    limited = 0
    saved_at = time.monotonic()
    while True:
        key = ((_secrets.get("brandApiKey") or {}).get("value") or "").strip()
        due = _tmrw_due(time.time()) if key else []
        if not due:
            if since_build:
                _tmrw_build_videos(_tmrw_rows)      # may want more
                since_build = 0
                continue
            break
        kind, k = due[0]
        old = _tmrw_details[kind].get(k) or {}
        try:
            if kind == "sku":
                _tmrw_details["sku"][k] = {**_tmrw_fetch_sku(k, key), "at": time.time(), "v": _TMRW_DETAIL_V}
            else:
                _tmrw_details["brand"][k] = {"rows": _tmrw_fetch_brand(k, key), "at": time.time(), "v": _TMRW_DETAIL_V}
            limited = 0
            done += 1
            since_build += 1
        except _TmrwLimited as e:
            limited += 1
            wait = e.wait or min(600.0, 30.0 * 2 ** (limited - 1))
            _TMRW_VIDEOS_429_UNTIL = max(_TMRW_VIDEOS_429_UNTIL, time.time() + wait)
            print(f"[tmrwvideos] rate-limited with {len(due)} to go; waiting {wait:.0f}s", file=sys.stderr)
            if since_build:
                _tmrw_build_videos(_tmrw_rows)
                since_build = 0
            if done:
                _tmrw_save_details()
                saved_at = time.monotonic()
            time.sleep(wait)
            continue
        except Exception as e:
            # Keep what's known; look again later.
            _tmrw_details[kind][k] = {**old, "tryAt": time.time() + _TMRW_ERROR_RETRY}
            print(f"[tmrwvideos] {kind} {k}: {e}", file=sys.stderr)
        if since_build >= 25:
            _tmrw_build_videos(_tmrw_rows)
            since_build = 0
        if time.monotonic() - saved_at > 60:
            _tmrw_save_details()
            saved_at = time.monotonic()
        time.sleep(_TMRW_PACE_SEC)
    if done:
        _tmrw_save_details()
        print(f"[tmrwvideos] {done} product details updated", file=sys.stderr)
    return done


def _tmrw_fill_start() -> None:
    if not _tmrw_due(time.time()) or not _tmrw_fill_lock.acquire(blocking=False):
        return

    def _worker():
        try:
            _tmrw_fill()
        except Exception as e:
            print(f"[tmrwvideos] fill crashed: {e}", file=sys.stderr)
        finally:
            _tmrw_fill_lock.release()
    threading.Thread(target=_worker, daemon=True).start()


def _tmrw_videos_map() -> dict:
    """Non-blocking entry point. Returns the current (possibly stale)
    brand → videos map immediately; on TTL expiry fires a background
    refresh. First call ever cold-hydrates once (serialised across
    callers) so we don't serve an empty map at startup."""
    now = time.time()
    cached = _TMRW_VIDEOS_CACHE["byBrand"]
    fresh_enough = cached and (now - _TMRW_VIDEOS_CACHE["fetchedAt"]) < _TMRW_VIDEOS_TTL
    if fresh_enough:
        return cached
    if cached:
        _schedule_tmrw_videos_refresh()
        return cached
    # Cold hydrate — serialised so N parallel callers run ONE refresh.
    with _TMRW_VIDEOS_REFRESH_LOCK:
        if _TMRW_VIDEOS_CACHE["byBrand"]:
            return _TMRW_VIDEOS_CACHE["byBrand"]
        _tmrw_videos_refresh_now()
    return _TMRW_VIDEOS_CACHE["byBrand"]


def _schedule_tmrw_videos_refresh() -> None:
    """Fire a one-shot background refresh if nothing's running. Request
    threads NEVER block on this — they continue with the stale map."""
    if not _TMRW_VIDEOS_REFRESH_LOCK.acquire(blocking=False):
        return
    def _worker():
        try:
            _tmrw_videos_refresh_now()
        except Exception as e:
            print(f"[tmrwvideos] background refresh crashed: {e}", file=sys.stderr)
        finally:
            _TMRW_VIDEOS_REFRESH_LOCK.release()
    threading.Thread(target=_worker, daemon=True).start()


def _tmrw_videos_refresh_now() -> None:
    """Fetch /videos and rebuild the map. Must only be called with
    _TMRW_VIDEOS_REFRESH_LOCK held (cold-hydrate or background worker).
    Writes into _TMRW_VIDEOS_CACHE in place."""
    global _TMRW_VIDEOS_429_UNTIL, _tmrw_rows
    now = time.time()
    cached = _TMRW_VIDEOS_CACHE["byBrand"]
    # Honour 429 backoff — don't hammer tm:rw while it's rate-limiting us.
    if now < _TMRW_VIDEOS_429_UNTIL:
        _TMRW_VIDEOS_CACHE["fetchedAt"] = now
        return
    entry = _secrets.get("brandApiKey") or {}
    key = (entry.get("value") or "").strip()
    if not key:
        _TMRW_VIDEOS_CACHE["fetchedAt"] = now
        return
    req = urllib.request.Request(
        f"{BRAND_API_BASE}/videos",
        headers={"X-API-Key": key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            rows = json.loads(resp.read().decode("utf-8") or "[]")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _TMRW_VIDEOS_429_UNTIL = now + _TMRW_RATE_LIMIT_BACKOFF_SEC
            print(f"[tmrwvideos] /videos rate-limited; backing off {_TMRW_RATE_LIMIT_BACKOFF_SEC:.0f}s", file=sys.stderr)
        else:
            print(f"[tmrwvideos] /videos fetch failed: HTTP {e.code}", file=sys.stderr)
        _TMRW_VIDEOS_CACHE["fetchedAt"] = now
        return
    except Exception as e:
        print(f"[tmrwvideos] /videos fetch failed: {e}", file=sys.stderr)
        _TMRW_VIDEOS_CACHE["fetchedAt"] = now
        return
    _tmrw_rows = rows if isinstance(rows, list) else []
    _tmrw_build_videos(_tmrw_rows)
    _tmrw_fill_start()


def _tmrw_build_videos(rows: list) -> None:
    """Rebuild _TMRW_VIDEOS_CACHE from /videos rows and what's known about
    their products. Makes no calls: what isn't known is put on _tmrw_wanted."""
    with _tmrw_build_lock:
        _tmrw_build_videos_locked(rows)


def _tmrw_build_videos_locked(rows: list) -> None:
    global _tmrw_wanted
    now = time.time()
    wanted: dict[tuple, int] = {}

    def _want(kind: str, k: str, prio: int) -> None:
        wanted[(kind, k)] = min(prio, wanted.get((kind, k), prio))

    # v0.1.70: brand attribution. Brand-scope rows carry the brand in
    # scopeKey, but product/family-scope rows carry the SKU / familyId
    # there and have NO brand field — so the old "group by scopeKey"
    # filed product-scope videos under the SKU (a TCL product video
    # vanished). Resolve those to the real brand: prefer an explicit
    # `brand` field, then the product's own brand, then the familyId
    # prefix, and only fall back to scopeKey as a last resort.
    # v0.1.77: the same per-SKU detail (brand + packshot image) serves both
    # brand resolution AND the Content Library packshot thumbnails.
    def _product_detail(sku: str, prio: int = 2) -> dict:
        _want("sku", sku, prio)
        return {**_EMPTY_DETAIL, **(_tmrw_details["sku"].get(sku) or {})}

    # v0.2.8: expand a family/brand-scope video into the list of products it
    # represents, so the shopper card can cycle through them. A product-scope
    # video already resolves to one product and skips all this. Everything here
    # is best-effort and capped: if it can't resolve at least two real
    # products, it returns None and the card keeps its single-product
    # behaviour, so there's no regression where tm:rw data is thin or a brand
    # name doesn't match cleanly.
    def _brand_products(brand: str) -> list:
        b = (brand or "").strip()
        if not b:
            return []
        _want("brand", b, 1)
        return (_tmrw_details["brand"].get(b) or {}).get("rows") or []

    def _card_from_product(p: dict) -> dict | None:
        """One tm:rw product row → the shopper-card shape, or None if it's too
        empty to be worth a slide."""
        name = (p.get("name") or p.get("productName") or "").strip() or None
        if not name:
            return None
        sku = (p.get("ivendSku") or p.get("sku") or "").strip() or None
        detail = _product_detail(sku) if sku else {
            "packshot": None, "descShort": None, "descLong": None, "prices": None}
        prices = {**(detail.get("prices") or {}), **(_extract_prices(p) or {})} or None
        card = {
            "product": name,
            "sku": sku,                      # v0.2.26: matches a promotion
            "prices": prices,
            "description": detail.get("descShort"),
            "descriptionLong": detail.get("descLong"),
            "packshotUrl": detail.get("packshot"),
        }
        # A name alone is a blank card. Only cycle to products that also carry a
        # price, a description, or an image — something a shopper can read.
        if not (prices or card["description"] or card["descriptionLong"] or card["packshotUrl"]):
            return None
        return {k: v for k, v in card.items() if v is not None}

    def _expand_card_products(r: dict, brand: str | None, scope: str) -> list | None:
        if scope not in ("family", "brand") or not brand:
            return None
        prods = _brand_products(brand)
        if not prods:
            return None
        if scope == "family":
            fam = (r.get("familyId") or r.get("scopeKey") or "").strip().lower()
            members = [p for p in prods
                       if (p.get("familyId") or "").strip().lower() == fam] if fam else []
        else:  # brand scope — the whole brand, capped below
            members = list(prods)
        cards: list = []
        seen: set = set()
        for p in members:
            key_id = (p.get("ivendSku") or p.get("sku") or p.get("name") or "").strip().lower()
            if not key_id or key_id in seen:
                continue
            seen.add(key_id)
            c = _card_from_product(p)
            if c:
                cards.append(c)
            if len(cards) >= _CARD_PRODUCTS_CAP:
                break
        # Only a cycling widget if there are ≥2; one falls through to the
        # existing single-product path unchanged.
        return cards if len(cards) >= 2 else None

    def _resolve_brand(r: dict) -> str | None:
        if r.get("brand"):
            return r["brand"].strip() or None
        scope = (r.get("scope") or "").strip().lower()
        scope_key = (r.get("scopeKey") or "").strip()
        if scope == "brand":
            return scope_key or None
        # product / family scope — find the real brand.
        sku = (r.get("sku") or (scope_key if scope == "product" else "")).strip()
        if sku and _product_detail(sku, 0)["brand"]:
            return _product_detail(sku, 0)["brand"]
        fam = (r.get("familyId") or "").strip()
        if fam and "|" in fam:
            # familyId is "<brandslug>|pgid:..." — slug, not display,
            # but matches a library brand case-insensitively.
            return fam.split("|", 1)[0] or None
        if sku and sku not in _tmrw_details["sku"]:
            return None                  # not asked yet: not a brand called "<sku>"
        return scope_key or None

    by_brand: dict[str, dict] = {}
    for r in rows if isinstance(rows, list) else []:
        fn = (r.get("fileName") or "").strip()
        if not fn:
            continue
        brand = (_resolve_brand(r) or "").strip()
        if not brand:
            continue
        _row_scope = (r.get("scope") or "").strip().lower()
        # v0.1.71: SKU surfaced as a Content Library list column.
        # Product-scope rows carry the SKU in scopeKey when there's no
        # explicit `sku` field; brand/family rows usually have none.
        sku_val = (r.get("sku") or (r.get("scopeKey") if _row_scope == "product" else "") or "").strip() or None
        bucket = by_brand.setdefault(brand.lower(), {"display": brand, "videos": {}})
        bucket["videos"][fn.lower()] = {
            "fileName": fn,
            "productName": (r.get("productName") or "").strip() or None,
            "active": bool(r.get("active")),
            "orientation": (r.get("orientation") or "").strip() or None,
            "resolution": (r.get("resolution") or "").strip() or None,
            "sku": sku_val,
            # v0.1.69: scope drives the Content Library sectioning —
            # "brand" → Brand Global Videos; "family"/"product" → grouped
            # under their product. Normalised to lowercase.
            "scope": _row_scope or None,
            # v0.1.77: product packshot (tm:rw main image) for the Content
            # Library thumbnail. Only product-scope rows resolve to a SKU →
            # product → main image; brand/family rows stay null and fall
            # back to the generated thumbnail / brand logo.
            "packshotUrl": (_product_detail(sku_val, 0)["packshot"] if sku_val else None),
            # v0.1.86: product-card fields — short/long description (tm:rw
            # /description) + per-currency prices (row first, product fallback,
            # each currency by itself: a row never carries the Canadian one).
            "description": (_product_detail(sku_val)["descShort"] if sku_val else None),
            "descriptionLong": (_product_detail(sku_val)["descLong"] if sku_val else None),
            "prices": ({**((_product_detail(sku_val)["prices"] if sku_val else None) or {}),
                        **(_extract_prices(r) or {})} or None),
            # v0.2.8: for a family/brand video, the products it represents, so
            # the shopper card can cycle through them. None for a single-product
            # video (or when fewer than two resolve) — the card then keeps its
            # existing single-product behaviour.
            "products": _expand_card_products(r, brand, _row_scope),
        }
    _tmrw_wanted = wanted
    import hashlib
    # v0.1.77: fold the packshot URL into the hash (not just the file set)
    # so a newly-resolved product image busts the /api/library ETag and
    # reaches clients instead of serving a stale, packshot-less 304.
    new_hash = hashlib.sha1(
        json.dumps({k: [(fk, vv.get("packshotUrl"), vv.get("description"), vv.get("prices"),
                         vv.get("products"))
                    for fk, vv in sorted(v["videos"].items())]
                    for k, v in by_brand.items()}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]
    _TMRW_VIDEOS_CACHE.update({"byBrand": by_brand, "fetchedAt": now, "hash": new_hash})
    total = sum(len(v["videos"]) for v in by_brand.values())
    print(f"[tmrwvideos] {total} assigned video(s) across {len(by_brand)} brand(s) from tm:rw", file=sys.stderr)


def _build_library_payload() -> dict:
    """Library payload enriched with tm:rw data. Builds a fresh dict and
    never changes the shared library cache. Callers go through
    _library_payload, which builds this once per change.

    Per brand: `logoUrl` (case-insensitive name match).
    Per video: `tmrwAssigned` (bool — tm:rw knows this file as an
    assigned video, matched by basename), `tmrwActive` (bool — assigned
    AND its product/brand is live), and `productLine` (the tm:rw product
    name for grouping). Unmatched videos get tmrwAssigned=false so the
    CMS can bucket them as orphans.

    The ETag (see _library_payload) comes from the finished payload, so a
    tm:rw refresh invalidates client caches without waiting for a Drive
    re-sync."""
    data = _load_library()
    logos = _brand_logo_map()
    vids = _tmrw_videos_map()
    out = dict(data)

    brands = data.get("brands")
    if logos and isinstance(brands, list):
        out["brands"] = [
            ({**b, "logoUrl": logos.get((b.get("name") or "").lower())}
             if logos.get((b.get("name") or "").lower()) else b)
            for b in brands
        ]
    # Every brand carries a products list: the upload path used to auto-add
    # brands without one (the Events splash uploads' "Events" brand), and the
    # Settings page reads b.products.length.
    if isinstance(out.get("brands"), list):
        out["brands"] = [
            b if isinstance(b.get("products"), list) else {**b, "products": []}
            for b in out["brands"] if isinstance(b, dict)
        ]

    # Tag scanned videos + track which assigned videos we matched, so
    # the rest can be surfaced as "active, pending sync" entries below.
    videos = data.get("videos")
    matched: dict[str, set] = {}   # brandLower -> {fileNameLower matched}

    def _tag(v: dict, row: dict) -> dict:
        nv = {**v, "tmrwAssigned": True, "tmrwActive": row["active"],
              "tmrwScope": row.get("scope")}
        if row.get("productName"):
            nv["productLine"] = row["productName"]
        # v0.1.71: SKU + tm:rw orientation/resolution feed the
        # Content Library list columns. The scan already has
        # width/height for matched files; tm:rw fills the gaps
        # (and is the only source for the SKU).
        if row.get("sku"):
            nv["sku"] = row["sku"]
        if row.get("orientation"):
            nv["tmrwOrientation"] = row["orientation"]
        if row.get("resolution"):
            nv["tmrwResolution"] = row["resolution"]
        # v0.1.77: product packshot thumbnail for the Content Library.
        if row.get("packshotUrl"):
            nv["packshotUrl"] = row["packshotUrl"]
        # v0.1.86: product-card fields (shopper-facing card).
        if row.get("description"):
            nv["description"] = row["description"]
        if row.get("descriptionLong"):
            nv["descriptionLong"] = row["descriptionLong"]
        if row.get("prices"):
            nv["prices"] = row["prices"]
        if row.get("products"):
            nv["products"] = row["products"]      # v0.2.8: cycle list
        return nv

    if isinstance(videos, list):
        new_videos = []
        for v in videos:
            bkey = (v.get("brand") or "").lower()
            fnkey = (v.get("filename") or "").lower()
            bucket = vids.get(bkey)
            row = bucket["videos"].get(fnkey) if bucket else None
            if row:
                matched.setdefault(bkey, set()).add(fnkey)
                new_videos.append(_tag(v, row))
            else:
                new_videos.append({**v, "tmrwAssigned": False, "tmrwActive": False})

        # v0.2.27: a second look for assigned videos the exact match missed.
        # The file is often there under a slightly different name, or in
        # another brand's folder (B.BOX's video sits in "B BOX FOR KIDS").
        # In order: the same name ignoring case, spaces and punctuation in
        # the brand's own folder; then the exact name, then that loose name,
        # in any folder. Only a Drive file nothing else has claimed counts,
        # and only when exactly one fits, so a common name never grabs the
        # wrong video.
        def _loose(name) -> str:
            return re.sub(r"[^a-z0-9]", "", (name or "").lower())

        free = [i for i, v in enumerate(new_videos)
                if not v.get("tmrwAssigned") and (v.get("mediaUrl") or "").startswith("/media/")]

        def _only(pred):
            hits = [i for i in free if pred(new_videos[i])]
            return hits[0] if len(hits) == 1 else None

        for bkey, bucket in vids.items():
            done = matched.setdefault(bkey, set())
            for fnkey, row in bucket["videos"].items():
                if fnkey in done:
                    continue
                loose = _loose(fnkey)
                i = None
                if loose:
                    i = _only(lambda v: (v.get("brand") or "").lower() == bkey
                              and _loose(v.get("filename")) == loose)
                if i is None:
                    i = _only(lambda v: (v.get("filename") or "").lower() == fnkey)
                if i is None and loose:
                    i = _only(lambda v: _loose(v.get("filename")) == loose)
                if i is None:
                    continue
                done.add(fnkey)
                free.remove(i)
                new_videos[i] = {**_tag(new_videos[i], row), "tmrwFilename": row["fileName"]}

        # Which Drive folder each brand's files came from, and the files in it
        # that no tm:rw video claims. A stuck video shows both, so the person
        # fixing it sees where the CMS looked and can spot a misnamed file.
        drive_folder: dict[str, str] = {}
        unclaimed: dict[str, list] = {}
        for v in new_videos:
            if (v.get("mediaUrl") or "").startswith("/media/"):
                k = (v.get("brand") or "").lower()
                drive_folder.setdefault(k, v.get("brand"))
                if not v.get("tmrwAssigned") and v.get("filename"):
                    unclaimed.setdefault(k, []).append(v["filename"])

        # v0.1.65: surface assigned videos tm:rw knows about but that
        # aren't in the Drive scan yet (e.g. a brand-wide video for a
        # brand with no Brand Content folder). They show in the library
        # as active, flagged `pendingSync` — the CMS renders them but
        # blocks push since there's no streamable mediaUrl until the
        # file lands in the scanned folder. mediaUrl=None on purpose.
        for bkey, bucket in vids.items():
            done = matched.get(bkey, set())
            for fnkey, row in bucket["videos"].items():
                if fnkey in done:
                    continue
                folder = drive_folder.get(bkey)
                new_videos.append({
                    "id": f"tmrw-{_slug(bkey)}-{_slug(row['fileName'])}",
                    "title": row.get("productName") or row["fileName"],
                    "brand": bucket["display"],
                    "product": row.get("productName"),
                    "productLine": row.get("productName"),
                    "filename": row["fileName"],
                    "mediaUrl": None,
                    "sizeMb": None,
                    "durationSec": None,
                    "duration": "—",
                    "width": None,
                    "height": None,
                    "screens": 0,
                    "tmrwAssigned": True,
                    "tmrwActive": row["active"],
                    "tmrwScope": row.get("scope"),
                    # v0.1.71: pending videos aren't in the Drive scan, so
                    # tm:rw is the only source for these list columns.
                    "sku": row.get("sku"),
                    "tmrwOrientation": row.get("orientation"),
                    "tmrwResolution": row.get("resolution"),
                    "packshotUrl": row.get("packshotUrl"),  # v0.1.77
                    "description": row.get("description"),        # v0.1.86
                    "descriptionLong": row.get("descriptionLong"),
                    "prices": row.get("prices"),
                    "products": row.get("products"),             # v0.2.8
                    "pendingSync": True,
                    "source": "tmrw",
                    # v0.2.27: where the CMS looked (None = the brand has no
                    # folder with files in Brand Content) and what's there.
                    "expectedFolder": folder,
                    "folderFiles": sorted(unclaimed.get(bkey, []), key=str.lower)[:8] if folder else [],
                })
        out["videos"] = new_videos

    # Ensure brands that only exist in tm:rw (have assigned videos but no
    # Drive folder) appear in the brand rail, and bump video counts to
    # include surfaced assigned videos.
    brands_out = out.get("brands")
    if isinstance(brands_out, list) and vids:
        by_name = {(b.get("name") or "").lower(): b for b in brands_out}
        for bkey, bucket in vids.items():
            if bkey in by_name:
                continue
            display = bucket["display"]
            brands_out.append({
                "id": _slug(bkey),
                "name": display,
                "videos": len(bucket["videos"]),
                "products": [],
                "logoUrl": logos.get(bkey),
            })
        out["brands"] = brands_out

    # Screen copies: the size and dimensions a screen actually downloads.
    if _COPY_MAP is not None and isinstance(out.get("videos"), list):
        overlaid = []
        for v in out["videos"]:
            did = _drive_id_from_media(v.get("mediaUrl")) if v.get("type", "video") == "video" else None
            rec = _copy_for_drive_id(did) if did else None
            if rec:
                v = {**v, "heavy": None,
                     "screenCopy": {"method": rec.get("method"), "recipeVersion": rec.get("recipeVersion"),
                                    "originalMb": v.get("sizeMb")}}
                if rec.get("bytes"):
                    v["sizeMb"] = round(rec["bytes"] / (1024 * 1024), 1)
                if rec.get("width") and rec.get("height"):
                    v["width"], v["height"] = rec["width"], rec["height"]
            overlaid.append(v)
        out["videos"] = overlaid
    return out


# 05/12/2026: every screen pulls /api/library every 5 minutes for the staff
# menu (about 0.9 a second across the fleet), and each pull rebuilt the whole
# payload: about a tenth of the CMS's one CPU, and while it ran every other
# request waited for the interpreter. Product-card screens rebuilt it once per
# playlist item on every /api/state, inside _STATE_LOCK. The payload only
# changes when one of its inputs does, so it's built once per change and the
# same copy (already serialised and gzipped) is handed to everyone.
_LIBRARY_PAYLOAD: dict = {"key": None, "data": None, "etag": None, "raw": b"", "gzip": None}
_LIBRARY_PAYLOAD_LOCK = threading.Lock()


def _library_payload_key() -> tuple:
    """What the payload is built from: the library file (its reload count),
    the tm:rw logo + videos maps (content hashes) and the screen-copies map.
    Cheap: every part is already cached."""
    lib = _load_library()
    _brand_logo_map()
    _tmrw_videos_map()
    # A missing library file gives a fresh empty dict, not the cached one.
    gen = _LIBRARY_CACHE.get("gen") if lib is _LIBRARY_CACHE.get("data") else -1
    copies = (_COPY_MAP, _COPY_MAP.version) if _COPY_MAP is not None else None
    return (gen, _BRAND_LOGO_CACHE["hash"], _TMRW_VIDEOS_CACHE["hash"], copies)


def _library_payload() -> dict:
    """The built /api/library payload: {"data", "etag", "raw", "gzip"}.
    Shared by every caller, so nothing may change it. The ETag is a hash of
    the bytes, so it moves exactly when the content does and survives a
    restart."""
    global _LIBRARY_PAYLOAD
    key = _library_payload_key()
    p = _LIBRARY_PAYLOAD
    if p["key"] == key:
        return p
    with _LIBRARY_PAYLOAD_LOCK:
        if _LIBRARY_PAYLOAD["key"] == key:   # built by another thread while we waited
            return _LIBRARY_PAYLOAD
        import gzip as _gzip
        import hashlib
        data = _build_library_payload()
        raw = json.dumps(data).encode("utf-8")
        p = {"key": key, "data": data, "raw": raw,
             "etag": f'"lib-{hashlib.sha1(raw).hexdigest()[:20]}"',
             "gzip": _gzip.compress(raw, compresslevel=5)}
        _LIBRARY_PAYLOAD = p
    return p


def _library_with_logos() -> tuple[dict, str]:
    """(payload, etag) for the enriched library. The dict is shared: read it,
    never change it."""
    p = _library_payload()
    return p["data"], p["etag"]


# v0.1.86: card data for the shopper-facing product card — the tm:rw-enriched
# product name + description + per-currency prices + packshot, plus the brand
# logo (for the image fallback: packshot → brand logo → nothing). Cached by the
# library ETag so /api/state polls don't rebuild the index each time; only
# screens with the productCard toggle on ever call this.
#
# Keyed by the video's file, not its library id: a Drive id like "hoverair-4" is
# the file's position in its brand, so it moves to another video when one is
# added. Going by id put one product's price on another's video.
_ENRICHED_CARD_CACHE: dict = {"etag": None, "byPath": {}, "byIdTitle": {}, "skuByPath": {}, "skuByIdTitle": {}}


def _media_path(url: str | None) -> str:
    """A media URL's path. The CMS saves playlists with relative URLs, tablets
    with absolute ones; both name the same file."""
    try:
        return urllib.parse.unquote(urllib.parse.urlsplit(url or "").path)
    except ValueError:
        return ""


# ── Screen copies (storage plan steps 1-2, approved 04/12/2026) ──────────
# The screen-copies job (jobs/screen_copies/) keeps a recipe-made copy of every
# Drive video in a Cloud Storage bucket (see media_copies.py). /media/<driveId>
# serves the copy instead of the Drive original, behind the same link every
# screen already has, so every app version gets it with no update. Drive stays
# the fallback: no copy yet, or Drive has a newer version of the file than the
# copy was made from (library `md5` vs the record's `sourceMd5`).
_COPY_MAP = media_copies.CopyMap() if media_copies.is_configured() else None
MEDIA_DELIVERY_MODES = ("proxy", "redirect")


def _drive_id_from_media(url: str | None) -> str | None:
    path = _media_path(url)
    if not path.startswith("/media/"):
        return None
    seg = path[len("/media/"):].strip("/")
    if not seg or "/" in seg:
        return None
    if drive_client is not None and not drive_client.looks_like_drive_id(seg):
        return None
    return seg


def _copy_for_drive_id(file_id: str | None) -> dict | None:
    """The screen copy to serve for this Drive file, or None for Drive."""
    if _COPY_MAP is None or not file_id:
        return None
    rec = _COPY_MAP.get(file_id)
    if not rec or not rec.get("object"):
        return None
    md5 = (_library_lookup_by_drive_id(file_id) or {}).get("md5")
    if md5 and rec.get("sourceMd5") and md5 != rec["sourceMd5"]:
        return None          # the file changed on Drive since; the job will catch up
    return rec


def _delivery_mode_for(device_id: str | None, store_id: str | None) -> str:
    """"redirect" or "proxy" for this screen: its own setting, else its store's.
    Redirect needs public bucket links (SCREENS_MEDIA_LINKS=public)."""
    if _COPY_MAP is None or media_copies.links_mode() != "public":
        return "proxy"
    mode = (_media_delivery.get("screens") or {}).get(device_id) if device_id else None
    if mode not in MEDIA_DELIVERY_MODES:
        mode = (_media_delivery.get("stores") or {}).get(store_id) if store_id else None
    return mode if mode in MEDIA_DELIVERY_MODES else "proxy"


def _with_screen_copy(item: dict, mode: str) -> dict:
    """A playlist item with its screen copy's size and dimensions (the player's
    decoder guard reads sizeMb). For a "redirect" screen its link gains
    ?via=bucket, so /media answers with a 302 to the copy. Never the bucket URL
    itself: the player sends its device token as an Authorization header on
    every request, which Cloud Storage would refuse; OkHttp drops Authorization
    when it follows a redirect to another host, and keeps Range."""
    did = _drive_id_from_media(item.get("url"))
    rec = _copy_for_drive_id(did) if did else None
    if not rec:
        return item
    out = dict(item)
    if rec.get("bytes"):
        out["sizeMb"] = round(rec["bytes"] / (1024 * 1024), 1)
    if rec.get("width") and rec.get("height"):
        out["width"], out["height"] = rec["width"], rec["height"]
    if mode == "redirect":
        base = (item.get("url") or "").split("#", 1)[0]
        if "via=bucket" not in base:
            out["url"] = base + ("&" if "?" in base else "?") + "via=bucket"
    return out


def _screen_copies_status() -> dict:
    """Counts for Settings > Drive and GET /api/screen-copies/status."""
    out: dict = {"configured": _COPY_MAP is not None,
                 "bucket": media_copies.bucket(), "links": media_copies.links_mode()}
    if _COPY_MAP is None:
        return out
    out.update(_COPY_MAP.stats())
    videos = [v for v in (_load_library().get("videos") or [])
              if v.get("type", "video") == "video" and (v.get("mediaUrl") or "").startswith("/media/")]
    with_copy = stale = 0
    for v in videos:
        did = _drive_id_from_media(v.get("mediaUrl"))
        if not did:
            continue
        rec = _COPY_MAP.get(did)
        if rec and _copy_for_drive_id(did):
            with_copy += 1
        elif rec:
            stale += 1
    out["library"] = {"videos": len(videos), "withCopy": with_copy, "stale": stale}
    return out


# v0.2.26: whether each product photo can actually be loaded by a screen. A
# photo on Google Drive that isn't shared publicly answers with a sign-in page,
# and the player then shows the brand logo in its place, which may not even be
# the right company's (FORM at Holt, 25/11/2026). Checked in the background,
# never on a poll; a photo not checked yet is sent as before.
_PHOTO_OK_RECHECK = 6 * 3600.0
_PHOTO_BAD_RECHECK = 1800.0
_photo_checks: dict[str, dict] = {}      # url -> {ok, at}
_photo_queue: set[str] = set()
_photo_check_lock = threading.Lock()


def _photo_usable(url: str | None) -> bool | None:
    """True / False once checked; None while it isn't known (queued)."""
    if not url:
        return None
    c = _photo_checks.get(url)
    if c is None or time.time() - c["at"] >= (_PHOTO_OK_RECHECK if c["ok"] else _PHOTO_BAD_RECHECK):
        _photo_queue.add(url)
    return None if c is None else c["ok"]


def _check_photo(url: str) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": "okhttp/4.12.0", "Range": "bytes=0-1023"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status in (200, 206) and (r.headers.get("Content-Type") or "").lower().startswith("image/")
    except urllib.error.HTTPError:
        return False


def _check_photos() -> int:
    """Check what's queued. Returns how many answers changed."""
    changed = 0
    while _photo_queue:
        url = _photo_queue.pop()
        try:
            ok = _check_photo(url)
        except Exception as e:
            # Can't tell (no network?): leave it as it was, look again later.
            print(f"[photos] couldn't check one: {e}", file=sys.stderr)
            old = _photo_checks.get(url)
            _photo_checks[url] = {"ok": old["ok"] if old else True, "at": time.time() - _PHOTO_OK_RECHECK + 600}
            continue
        if (_photo_checks.get(url) or {}).get("ok") != ok:
            changed += 1
        _photo_checks[url] = {"ok": ok, "at": time.time()}
    if changed:
        _ENRICHED_CARD_CACHE["etag"] = None          # rebuild the cards
    return changed


def _check_photos_soon() -> None:
    if not _photo_queue or not _photo_check_lock.acquire(blocking=False):
        return

    def _worker():
        try:
            _check_photos()
        except Exception as e:
            print(f"[photos] check crashed: {e}", file=sys.stderr)
        finally:
            _photo_check_lock.release()
    threading.Thread(target=_worker, daemon=True).start()


# v0.2.26: prices typed in by hand, for a product the index has no price for,
# or the wrong one (Holt Yorkdale's opening, 26/11/2026). Kept by the video's
# file, like the card cache, so a re-scan that moves library ids can't put one
# product's price on another's video. A typed price wins over the index's,
# currency by currency; a currency left blank shows the index's as before.
# The player already reads every one of these, so no app update is needed.
_PRICE_KEYS = ("cad", "gbp", "usd", "eur", "berlinEur", "romeEur")


def _clean_prices(raw) -> dict:
    """{currency: amount} from the CMS. Blank amounts are dropped; anything
    else that isn't a price raises ValueError. Always numbers: the player
    can't read a price sent as text, and would ignore the whole playlist."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("prices must be an object")
    out = {}
    for k, val in raw.items():
        if k not in _PRICE_KEYS:
            raise ValueError(f"unknown currency {k!r}")
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if isinstance(val, bool):
            raise ValueError(f"{k}: not a price")
        if isinstance(val, str):
            val = re.sub(r"[\s,$£€]|CA|US", "", val)
        try:
            n = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"{k}: not a price") from None
        if not (0 < n < 1e7):
            raise ValueError(f"{k}: must be more than 0")
        out[k] = round(n, 2)
    return out


def _player_prices(raw) -> dict | None:
    """Prices as the player can read them: numbers only, under the keys it
    knows. Anything else is left out, because one price the player can't read
    makes it ignore the whole playlist (v0.2.29 reads family products too)."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for k in _PRICE_KEYS:
        v = raw.get(k)
        if isinstance(v, bool) or v is None:
            continue
        try:
            n = float(str(v).replace(",", "").strip()) if isinstance(v, str) else float(v)
        except (TypeError, ValueError):
            continue
        if 0 < n < 1e7:
            out[k] = round(n, 2)
    return out or None


def _player_products(products) -> list | None:
    """A family video's products, each with only fields the player reads in
    the types it expects."""
    out = []
    for p in products if isinstance(products, list) else []:
        if not isinstance(p, dict):
            continue
        q = {k: p[k] for k in ("product", "sku", "description", "descriptionLong", "packshotUrl")
             if isinstance(p.get(k), str)}
        prices = _player_prices(p.get("prices"))
        if prices:
            q["prices"] = prices
        if q.get("product"):
            out.append(q)
    return out or None


def _with_manual_prices(card: dict, path: str) -> dict:
    mp = _manual_prices.get(path) if path else None
    if not mp:
        return card
    card = dict(card)
    if mp.get("prices"):
        card["prices"] = {**(card.get("prices") or {}), **mp["prices"]}
    by_product = mp.get("products") or {}
    if by_product and card.get("products"):
        card["products"] = [
            {**p, "prices": {**(p.get("prices") or {}), **by_product[p["product"]]}}
            if p.get("product") in by_product else p
            for p in card["products"]
        ]
    return card


def _card_source(path: str) -> str:
    """The media path whose product card a video shows: the library video it's
    linked to, or its own."""
    if not path:
        return path
    return (_card_links.get(path) or {}).get("from") or path


def _library_video_by_path(path: str) -> dict | None:
    data, _ = _library_with_logos()
    for v in data.get("videos") or []:
        if path and _media_path(v.get("mediaUrl")) == path:
            return v
    return None


def _price_sheet(path: str) -> dict:
    """What the CMS price editor needs for one video: its products, what the
    index says for each, and what's been typed in. A video linked to another's
    card shows that video's sheet, plus `cardFrom`."""
    src = _card_source(path)
    v = _library_video_by_path(src) or {}
    names = [p.get("product") for p in v.get("products") or [] if (p.get("product") or "").strip()]
    single = len(names) < 2
    rows = ([{"product": None, "name": v.get("productLine") or v.get("title"), "index": v.get("prices") or {},
              "sku": v.get("sku")}]
            if single else
            [{"product": p["product"], "name": p["product"], "index": p.get("prices") or {}, "sku": p.get("sku")}
             for p in v["products"] if (p.get("product") or "").strip()])
    skus = {str(s).strip().lower() for s in [v.get("sku")] + [p.get("sku") for p in v.get("products") or []] if s}
    promos = sorted(
        ({**{k: e.get(k) for k in ("id", "source", "by", "sku", "name", "city", "currency", "start", "end",
                                   "price", "was")},
          "active": _promo_active(e), "removable": e.get("source") != _SQUARE_SOURCE}
         for e in _promotions.get("entries") or []
         if e["sku"].strip().lower() in skus and e["end"] >= _city_today(e["city"])),
        key=lambda e: (e["start"], e["sku"]))
    return {
        "mediaUrl": path,
        "title": v.get("title"),
        "brand": v.get("brand"),
        "known": bool(v),
        "rows": rows,
        "manual": _manual_prices.get(src) or {},
        "promos": promos,
        "cardFrom": ({"mediaUrl": src, "title": v.get("productLine") or v.get("title") or src,
                      "updatedBy": (_card_links.get(path) or {}).get("updatedBy")}
                     if src != path else None),
    }


def _push_price_change(path: str) -> list[str]:
    """Bump the revision of every screen showing the product card with this
    video on it: the player only re-reads its playlist when that changes.
    Returns the screens' names. Caller holds _STATE_LOCK."""
    names = []
    for dev, s in _per_screen.items():
        if not s.get("productCard"):
            continue
        # The video itself, or one showing its card (see _card_links).
        if any(isinstance(it, dict) and path in (_media_path(it.get("url")), _card_source(_media_path(it.get("url"))))
               for it in s.get("items") or []):
            s["revision"] = int(s.get("revision") or 0) + 1
            meta = _screens.get(dev) or {}
            names.append((meta.get("location") or {}).get("screenCode") or meta.get("name") or dev[:8])
    if names:
        _save_per_screen_soon()
    return sorted(names)


# v0.2.26: dated promotions, e.g. a brand's Black Friday prices for one city,
# imported from its promotions sheet. During its dates a promotion's price
# replaces the card's price for that currency, and a line above the product
# name reads "Black Friday · Was CA$319.99": the player shows one price, so the
# old one goes in the text until an app release can strike it through. Only
# screens in the promotion's city see it. A background check refreshes the
# affected screens when one starts or ends (at midnight in the store's city).
# A promotion wins over a typed price, which wins over the index's.
_CITY_ZONES = {"TOR": "America/Toronto", "NYC": "America/New_York",
               "LDN": "Europe/London", "BER": "Europe/Berlin", "ROM": "Europe/Rome"}
# The same symbols the player puts in front of the price (resolveRegionPrice):
# plain "$" in Toronto and New York, so the "Was" line matches the price below.
_CUR_SYMBOL = {"cad": "$", "usd": "$", "gbp": "£", "eur": "€", "berlinEur": "€", "romeEur": "€"}
_PROMO_INDEX: dict = {"v": None, "by": {}}
# The one price each city's screens read (the player's resolveRegionPrice). A
# Berlin promotion priced in "eur" would never show on a Berlin screen.
_CITY_CURRENCY = {"TOR": "cad", "NYC": "usd", "LDN": "gbp", "BER": "berlinEur", "ROM": "romeEur"}
# Where promotions come from: New York's Square till (through the tm:rw index,
# refreshed hourly), the CMS's own form, or a sheet loaded by POST /api/promotions.
_SQUARE_SOURCE = "Square (New York)"
_CMS_SOURCE = "CMS"
# Today's players show a promotion as a line above the product name. The card's
# first line holds about 26 characters on a 1080p landscape screen; a longer
# line wraps and pushes the product name off the card.
_NAME_LINE_MAX = 26


def _last_sunday(y: int, m: int) -> int:
    import calendar
    last = calendar.monthrange(y, m)[1]
    return last - (calendar.weekday(y, m, last) + 1) % 7


def _nth_sunday(y: int, m: int, n: int) -> int:
    import calendar
    first = (6 - calendar.weekday(y, m, 1)) % 7 + 1
    return first + 7 * (n - 1)


def _city_today(city: str, now: float | None = None) -> str:
    """Today's date (YYYY-MM-DD) in a store city."""
    import datetime as _dt
    now = time.time() if now is None else now
    try:
        from zoneinfo import ZoneInfo
        return _dt.datetime.fromtimestamp(now, ZoneInfo(_CITY_ZONES[city])).date().isoformat()
    except Exception:
        pass
    # No time zone database: the cities' own summer-time rules.
    utc = _dt.datetime.fromtimestamp(now, _dt.timezone.utc)
    y = utc.year
    if city in ("TOR", "NYC"):
        off = -5
        start = _dt.datetime(y, 3, _nth_sunday(y, 3, 2), 7, tzinfo=_dt.timezone.utc)
        end = _dt.datetime(y, 11, _nth_sunday(y, 11, 1), 6, tzinfo=_dt.timezone.utc)
    else:
        off = 0 if city == "LDN" else 1
        start = _dt.datetime(y, 3, _last_sunday(y, 3), 1, tzinfo=_dt.timezone.utc)
        end = _dt.datetime(y, 10, _last_sunday(y, 10), 1, tzinfo=_dt.timezone.utc)
    if start <= utc < end:
        off += 1
    return (utc + _dt.timedelta(hours=off)).date().isoformat()


def _promo_active(e: dict, now: float | None = None) -> bool:
    return e["start"] <= _city_today(e["city"], now) <= e["end"]


def _promo_for(sku: str | None, city: str | None, now: float | None = None) -> dict | None:
    """The promotion live now for a product in a city; the latest-starting one
    if two overlap."""
    if not sku or not city:
        return None
    if _PROMO_INDEX["v"] != _promotions.get("v"):
        by: dict = {}
        for e in _promotions.get("entries") or []:
            by.setdefault((e["city"], e["sku"].strip().lower()), []).append(e)
        _PROMO_INDEX.update({"v": _promotions.get("v"), "by": by})
    live = [e for e in _PROMO_INDEX["by"].get((city, str(sku).strip().lower()), []) if _promo_active(e, now)]
    # Two at once: the later-starting one, and of two starting together the
    # lower price (what the till charges when two Square rules match).
    return max(live, key=lambda e: (e["start"], -e["price"])) if live else None


def _money(cur: str, n: float) -> str:
    s = f"{n:,.2f}"
    return _CUR_SYMBOL.get(cur, "") + (s[:-3] if s.endswith(".00") else s)


def _promo_name_line(e: dict, name: str | None) -> str:
    """The line today's players show above the product name. Kept short enough
    for one line ("Black Friday · Was $319.99"); a longer offer name becomes
    "Sale", so the product name stays on the card."""
    label = e.get("name") or "Offer"
    if e.get("was"):
        was = f"Was {_money(e['currency'], e['was'])}"
        head = f"{label} · {was}"
        if len(head) > _NAME_LINE_MAX:
            head = f"Sale · {was}"
    else:
        head = label if len(label) <= _NAME_LINE_MAX else "Sale"
    return f"{head}\n{name}" if name else head


def _save_pct(e: dict) -> int | None:
    """How much a promotion takes off, in whole percent, rounded down so the
    card never claims more than the saving."""
    was, price = e.get("was"), e.get("price")
    if not was or not price or was <= price:
        return None
    pct = int((was - price) / was * 100 + 1e-6)
    return pct if pct >= 1 else None


def _promo_payload(e: dict, name: str | None) -> dict:
    """What a player that draws promotions itself (v0.2.29+) reads: the offer,
    its price, the genuine earlier price, the saving and the last day, plus the
    plain product name, because `product` carries today's players' text line.
    Older players ignore it."""
    out = {k: e.get(k) for k in ("name", "currency", "price", "was", "end")}
    out["product"] = name
    pct = _save_pct(e)
    if pct:
        out["savePct"] = pct
    return out


def _with_promos(card: dict, sku: str | None, city: str | None, title: str | None = None,
                 now: float | None = None) -> dict:
    if not city or not _promotions.get("entries"):
        return card
    out = card
    e = _promo_for(sku, city, now)
    if e:
        name = card.get("product") or title
        out = {**card,
               "prices": {**(card.get("prices") or {}), e["currency"]: e["price"]},
               "product": _promo_name_line(e, name),
               "promo": _promo_payload(e, name)}
    if card.get("products"):
        prods, hit = [], False
        for p in card["products"]:
            pe = _promo_for(p.get("sku"), city, now)
            if pe:
                hit = True
                p = {**p, "prices": {**(p.get("prices") or {}), pe["currency"]: pe["price"]},
                     "product": _promo_name_line(pe, p.get("product")),
                     "promo": _promo_payload(pe, p.get("product"))}
            prods.append(p)
        if hit:
            out = {**out, "products": prods}
    return out


def _clean_promotion(raw: dict, source: str, by: str | None = None) -> dict:
    """One promotion from the CMS / an import, or ValueError. `by` is who
    confirmed the "was" price, for one added in the CMS."""
    import datetime as _dt
    if not isinstance(raw, dict):
        raise ValueError("each promotion must be an object")
    sku = str(raw.get("sku") or "").strip()
    if not sku:
        raise ValueError("a promotion has no SKU")
    city = str(raw.get("city") or "").strip().upper()
    if city not in _CITY_ZONES:
        raise ValueError(f"{sku}: unknown city {city!r}")
    # The city's own price, which is the only one its screens read. "eur" for
    # Berlin or Rome means that city's euro price.
    currency = str(raw.get("currency") or "").strip() or _CITY_CURRENCY[city]
    if currency == "eur" and city in ("BER", "ROM"):
        currency = _CITY_CURRENCY[city]
    if currency not in _PRICE_KEYS:
        raise ValueError(f"{sku}: unknown currency {currency!r}")
    if currency != _CITY_CURRENCY[city]:
        raise ValueError(f"{sku}: {city} screens show {_CITY_CURRENCY[city]} prices, not {currency}")
    try:
        start = _dt.date.fromisoformat(str(raw.get("start"))[:10]).isoformat()
        end = _dt.date.fromisoformat(str(raw.get("end"))[:10]).isoformat()
    except ValueError:
        raise ValueError(f"{sku}: dates must be YYYY-MM-DD") from None
    if end < start:
        raise ValueError(f"{sku}: ends before it starts")
    price = _clean_prices({currency: raw.get("price")}).get(currency)
    if price is None:
        raise ValueError(f"{sku}: no price")
    was = _clean_prices({currency: raw.get("was")}).get(currency) if raw.get("was") not in (None, "") else None
    name = str(raw.get("name") or "Offer").strip()[:40] or "Offer"
    pid = f"{source}|{city}|{sku}|{start}|{end}|{name}".lower()
    out = {"id": pid, "source": source, "sku": sku, "name": name, "city": city, "currency": currency,
           "start": start, "end": end, "price": price, "was": was if was and was > price else None}
    if by:
        out["by"] = str(by)[:80]
    return out


def _replace_promotions(source: str, new: dict) -> tuple[int, int, list[str], str]:
    """Put `new` ({id: promotion}) in place of every promotion from `source`.
    Refreshes the screens whose price changes right now. Returns (saved, on
    now, screens refreshed, the file's new text). Caller holds _STATE_LOCK and
    writes the text."""
    old = [e for e in _promotions.get("entries") or [] if e.get("source") == source]
    keep = [e for e in _promotions.get("entries") or [] if e.get("source") != source]
    before = {e["id"]: e for e in old}
    touched = [e for e in old if e["id"] not in new or new[e["id"]] != e] + \
              [e for e in new.values() if before.get(e["id"]) != e]
    keys = {(e["city"], e["sku"].strip().lower()) for e in touched if _promo_active(e)}
    _promotions["entries"] = keep + sorted(new.values(), key=lambda e: (e["start"], e["sku"]))
    _promotions["v"] = time.time()
    _promotions["lastActive"] = sorted(e["id"] for e in _promotions["entries"] if _promo_active(e))
    screens = _push_promo_change(keys)
    live = sum(1 for e in new.values() if _promo_active(e))
    return len(new), live, screens, json.dumps(_promotions, indent=2)


# Square names a promotion for the till ("HOVERAIR - X1 PRO RETAIL COMBO -
# Christmas Promo", "PS5 GHOST OF YOTEI - Peak Gifting Promo"). Shoppers see a
# short label taken from it, or "Offer".
_OFFER_LABELS = (("black friday", "Black Friday"), ("cyber", "Cyber Monday"),
                 ("christmas", "Christmas offer"), ("xmas", "Christmas offer"),
                 ("holiday", "Holiday offer"), ("gift", "Gift offer"),
                 ("new year", "New Year offer"), ("boxing", "Boxing Day"),
                 ("clearance", "Clearance"), ("summer", "Summer offer"),
                 ("spring", "Spring offer"), ("easter", "Easter offer"))


def _offer_label(name: str | None) -> str:
    low = str(name or "").lower()
    for word, label in _OFFER_LABELS:
        if word in low:
            return label
    return "Offer"


def _square_promotions(rows) -> dict:
    """Promotions ({id: promotion}) from the index's list of New York's Square
    pricing rules. The "was" price is Square's own catalogue price, which the
    till charges outside the promotion. A rule with no dates is left out: a
    "was" price needs a time when the product sold at it."""
    out: dict = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("start") or not r.get("end"):
            continue
        try:
            e = _clean_promotion({"sku": r.get("sku"), "city": "NYC", "currency": "usd",
                                  "name": _offer_label(r.get("name")),
                                  "start": r.get("start"), "end": r.get("end"),
                                  "price": r.get("promoPrice"), "was": r.get("price")}, _SQUARE_SOURCE)
        except ValueError:
            continue
        if not e["was"]:
            continue                      # no saving to show
        # Two rules on one product with the same dates and label: the lower price.
        if e["id"] not in out or e["price"] < out[e["id"]]["price"]:
            out[e["id"]] = e
    return out


def _square_promo_sync() -> str:
    """Fetch New York's Square promotions from the index and put them in place
    of the last lot. Network outside the lock; the file is written only when
    something changed. Returns what happened, for the log."""
    key = ((_secrets.get("brandApiKey") or {}).get("value") or "").strip()
    if not key:
        return "no index key"
    try:
        data = _tmrw_get("/promotions?store=nyc", key, timeout=20)
    except _TmrwLimited:
        return "index busy"
    except Exception as e:                  # index down: keep the last lot
        return f"index unreachable ({type(e).__name__})"
    if data is None:
        return "index has no /promotions yet"
    rows = data.get("promotions") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return "unexpected answer"
    new = _square_promotions(rows)
    with _STATE_LOCK:
        old = {e["id"]: e for e in _promotions.get("entries") or [] if e.get("source") == _SQUARE_SOURCE}
        if old == new:
            return "no change"
        saved, live, screens, text = _replace_promotions(_SQUARE_SOURCE, new)
    _atomic_write_text(PROMOTIONS_JSON, text)
    _log_activity(kind="settings", icon="edit",
                  text=f"Square promotions for New York: {saved} saved, {live} on now"
                       + (f", on {', '.join(screens)}" if screens else ""))
    return f"{saved} saved, {live} on now"


def _item_skus(item: dict) -> set:
    """The SKUs a playlist item's card is about: its own and its products'."""
    _product_card_for(item)                       # makes sure the cache is built
    path = _card_source(_media_path(item.get("url")))
    sku = _ENRICHED_CARD_CACHE["skuByPath"].get(path) if path in _ENRICHED_CARD_CACHE["byPath"] \
        else _ENRICHED_CARD_CACHE["skuByIdTitle"].get((item.get("id"), item.get("title")))
    card = _ENRICHED_CARD_CACHE["byPath"].get(path) \
        or _ENRICHED_CARD_CACHE["byIdTitle"].get((item.get("id"), item.get("title"))) or {}
    out = {str(s).strip().lower() for s in [sku] + [p.get("sku") for p in card.get("products") or []] if s}
    return out


def _push_promo_change(keys: set) -> list[str]:
    """Bump every product-card screen in a city whose playlist shows a product
    in `keys` ({(city, sku)}). Returns their names. Caller holds _STATE_LOCK."""
    names = []
    if not keys:
        return names
    for dev, s in _per_screen.items():
        if not s.get("productCard"):
            continue
        meta = _screens.get(dev) or {}
        city = ((meta.get("location") or {}).get("city") or "").upper()
        if not any(c == city for c, _ in keys):
            continue
        if any(isinstance(it, dict) and any((city, k) in keys for k in _item_skus(it))
               for it in s.get("items") or []):
            s["revision"] = int(s.get("revision") or 0) + 1
            names.append((meta.get("location") or {}).get("screenCode") or meta.get("name") or dev[:8])
    if names:
        _save_per_screen_soon()
    return sorted(names)


def _promo_tick(now: float | None = None) -> tuple[bool, list[str]]:
    """Refresh the screens whose price changes because a promotion started or
    ended since the last check. Returns (anything changed, screens bumped).
    Caller holds _STATE_LOCK."""
    entries = _promotions.get("entries") or []
    active = sorted(e["id"] for e in entries if _promo_active(e, now))
    last = list(_promotions.get("lastActive") or [])
    if active == last:
        return False, []
    flipped = set(active) ^ set(last)
    keys = {(e["city"], e["sku"].strip().lower()) for e in entries if e["id"] in flipped}
    _promotions["lastActive"] = active
    return True, _push_promo_change(keys)


# ── Advertising ───────────────────────────────────────────────────────
# Brands booked on our screens (advertising.py says what a placement, a
# booking and a loop are). In the background, _ads_thread keeps the screens on
# the loop their bookings call for, has the screen-copies job make loops
# before they're needed, and saves the proof of play.
#
# The loop goes in a screen's own playlist, so an event still plays over it.
# What the screen had before is kept in _ads["live"] and comes back when the
# bookings end. A playlist someone pushes by hand meanwhile is left alone.
_ADS_TICK_SEC = 15
_ADS_LOOP_MAX_SEC = 45 * 60       # a loop not made by now isn't coming
_ADS_PROOF_SAVE_SEC = 120
_ADS_PHOTO_MAX_BYTES = 6 * 1024 * 1024
_ADS_VIDEO_PIECE = 8 * 1024 * 1024   # a video comes up this much at a time (a multiple of 256 KiB)
_ADS_VIDEO_MAX_SEC = 60 * 60      # a conversion not done by now isn't coming
_ADS_UPLOAD_TTL_SEC = 6 * 3600
_ads_uploads: dict[str, dict] = {}   # video uploads under way, in memory only
_ads_uploads_lock = threading.Lock()
_ADS_BILLBOARD = "times-square"   # the billboard's name in the proof records
_PROOF_KEY_IN_PATH = re.compile(r"(/proof/)[0-9a-f]{32}")
_ADS_KEPT = ("items", "mixSplash", "contentMode")   # of a screen, under a loop
_ads_save_lock = threading.Lock()
_ads_wake = threading.Event()


def _ads_proof_read(placement: str, date: str) -> dict | None:
    try:
        return json.loads((ADS_PROOF_DIR / placement / f"{date}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_ad_proof = advertising.Proof(read=_ads_proof_read)


def _ads_save() -> None:
    """Write advertising.json. Not inside _STATE_LOCK: the disk can be slow."""
    with _ads_save_lock:
        with _STATE_LOCK:
            text = json.dumps(_ads)
        _atomic_write_text(ADS_JSON, text)


def _ads_save_proof() -> None:
    for placement, date, text in _ad_proof.to_save():
        _atomic_write_text(ADS_PROOF_DIR / placement / f"{date}.json", text)


def _ads_find(kind: str, wanted: str) -> dict | None:
    return next((x for x in _ads[kind] if x.get("id") == wanted), None)


# Videos filmed in store (advertising.proof_object) live in the media bucket,
# not under /data: they're big, and writes there are rate-limited.
def _ads_local() -> Path | None:
    """With no media bucket (a local run), a folder laid out like the bucket."""
    return None if media_copies.is_configured() else ADS_PROOF_DIR / "bucket"


def _ads_store_read(name: str) -> bytes | None:
    """A small object, or None if there isn't one (yet)."""
    local = _ads_local()
    if local is not None:
        try:
            return (local / name).read_bytes()
        except OSError:
            return None
    try:
        return b"".join(chunk for *_rest, chunk in media_copies.stream_object(name))
    except Exception as e:
        if getattr(e, "code", None) != 404:
            print(f"[ads] couldn't read a proof video's {name.rsplit('/', 1)[-1]}: {e}", file=sys.stderr)
        return None


def _ads_store_delete(names: list[str]) -> None:
    """Best effort: an object left behind costs pennies."""
    local = _ads_local()
    for name in names:
        try:
            if local is not None:
                (local / name).unlink(missing_ok=True)
            else:
                media_copies.delete(name)
        except Exception as e:
            print(f"[ads] couldn't delete a proof video's {name.rsplit('/', 1)[-1]}: {e}", file=sys.stderr)


def _ads_upload_start(name: str, ctype: str, size: int) -> str:
    """Where the pieces of a new upload go."""
    local = _ads_local()
    if local is not None:
        (local / name).parent.mkdir(parents=True, exist_ok=True)
        (local / name).write_bytes(b"")
        return "local"
    # Never cached: deleted in the CMS means gone, not kept for an hour.
    return media_copies.start_upload(name, ctype, size, "no-store")


def _ads_upload_piece(up: dict, data: bytes, offset: int) -> int:
    """Pass one piece on. Returns how many bytes are kept so far."""
    if up["session"] == "local":
        with open(_ads_local() / up["object"], "r+b") as fh:
            fh.seek(offset)
            fh.write(data)
            fh.truncate()
        return offset + len(data)
    return media_copies.send_piece(up["session"], data, offset, up["size"])


def _ads_source(video: dict) -> dict:
    """A booked video, for advertising.loop_spec: what to stitch and how long
    it runs, or why it can't be used yet."""
    url = _media_path(video.get("url"))
    drive_id = _drive_id_from_media(url)
    if drive_id:
        rec = _copy_for_drive_id(drive_id)
        if rec and rec.get("durationSec"):
            return {"src": rec["object"], "seconds": stitched_loop.whole_seconds(rec["durationSec"])}
        bad = _COPY_MAP.snapshot()[1].get(drive_id) if _COPY_MAP is not None else None
        if bad:
            return {"why": f"it can't be prepared for the screens ({bad.get('error') or 'no reason given'})."}
        return {"why": "it's still being prepared for the screens. That takes up to an hour after it's added."}
    if url.startswith("/uploaded/"):
        v = next((v for v in _load_library().get("videos") or [] if _media_path(v.get("mediaUrl")) == url), None)
        if v and not v.get("durationSec"):
            return {"why": "the library doesn't know how long it is."}
        if v:
            return {"src": auth.PUBLIC_URL.rstrip("/") + urllib.parse.quote(url, safe="/%"),
                    "seconds": stitched_loop.whole_seconds(float(v["durationSec"]))}
    return {"why": "it isn't in the library any more."}


def _ads_spec(p: dict, entries: list[dict]) -> tuple[str, dict]:
    """(loop key, what to stitch) for a day's mix, or AdError if it can't be done."""
    spec = advertising.loop_spec(entries, p["orientation"], _ads_source)
    advertising.plan(spec)
    return advertising.loop_key(spec), spec


def _ads_screens(p: dict) -> list[str]:
    """The screens a placement plays on. Caller must hold _STATE_LOCK."""
    return [d for d, st in _per_screen.items() if st.get("syncGroup") == p["group"] and d in _screens]


def _ads_change(device_id: str, now: float, **fields) -> dict | None:
    """Edit a screen's own playlist. Returns the event holding the screen, if
    one is (it keeps playing). Caller must hold _STATE_LOCK."""
    st = _ensure_screen_state(device_id)
    _cancel_preview_on(st)
    dest, ev = _edit_target(device_id, _ADS_KEPT)
    dest.update(fields)
    st["revision"] = int(st.get("revision") or 0) + 1
    st["pushedAt"] = now
    return ev


def _ads_give_back(device_id: str, before: dict, now: float) -> bool:
    """Put back what a screen had before the loop, unless something else has
    been put on it since. Caller must hold _STATE_LOCK."""
    if device_id not in _per_screen or not advertising.is_loop(_own_items(device_id)):
        return False
    fields = {"items": list(before.get("items") or []), "mixSplash": before.get("mixSplash") is not False}
    if before.get("contentMode") == "web":
        fields["contentMode"] = "web"
    _ads_change(device_id, now, **fields)
    return True


def _ads_put_back(p: dict, now: float, log: list[str]) -> bool:
    """The bookings are over: every screen gets its own playlist back.
    Caller must hold _STATE_LOCK."""
    live = _ads["live"].pop(p["id"])
    back = [d for d, before in live["before"].items() if _ads_give_back(d, before, now)]
    if back:
        _reset_group_loop_epoch(p["group"], now)
        _save_per_screen_soon()
        _save_events()
        log.append(f"{p['name']}: advertising finished, {len(back)} screens back on their own playlists")
    return True


def _ads_put_on(p: dict, key: str, entries: list[dict], now: float, log: list[str]) -> bool:
    """Put a placement's screens on a loop that's ready. Caller must hold
    _STATE_LOCK."""
    item = advertising.playlist_item(p, key, _ads["loops"][key])
    keys = [e["key"] for e in entries]
    live = _ads["live"].get(p["id"])
    changed = live is None or live["loop"] != key or live["keys"] != keys
    if live is None:
        live = _ads["live"][p["id"]] = {"before": {}}
    if changed:
        live.update(loop=key, keys=keys, since=round(now))
        log.append(f"{p['name']}: now playing " + ", ".join(f"{e['brand']} {e['share']:g}%" for e in entries))
    before = live["before"]
    members = _ads_screens(p)
    restart = moved = False
    for d in members:
        have = _own_items(d)
        if advertising.is_loop(have):
            if d not in before:
                before[d] = {}                 # it joined the group and was handed the loop
                changed = True
            if have[0]["id"] == item["id"]:
                continue
        elif d in before:
            continue                           # someone has put something else on it by hand
        if d not in before:
            _cancel_preview_on(_ensure_screen_state(d))
            own, _ev = _edit_target(d, _ADS_KEPT)
            before[d] = {k: own.get(k) for k in _ADS_KEPT}
        fields = {"items": [item], "mixSplash": False}
        if before[d].get("contentMode") == "web":
            fields["contentMode"] = "playlist"
        restart |= _ads_change(d, now, **fields) is None
        moved = True
    for d in [d for d in before if d not in members]:     # left the group
        moved |= _ads_give_back(d, before.pop(d), now)
        changed = True
    if moved:
        _save_per_screen_soon()
        _save_events()
    if restart:
        _reset_group_loop_epoch(p["group"], now)
    for e in entries:
        b = _ads_find("bookings", e["key"])
        if b is not None and not b.get("firstOnAt"):
            b["firstOnAt"] = round(now)
            changed = True
    return changed or moved


def _ads_check(p: dict, now: float, wanted: list, log: list[str]) -> bool:
    """Bring one placement's screens into line with its bookings, and add the
    loops it needs to `wanted`, soonest first. True if anything to save
    changed. Caller must hold _STATE_LOCK."""
    today = _city_today(p["city"], now)
    entries = None if p.get("paused") else advertising.mix(p, _ads["bookings"], today)
    key = None
    for day in [] if p.get("paused") else [today] + advertising.coming_up(p["id"], _ads["bookings"], today):
        mixed = advertising.mix(p, _ads["bookings"], day)
        try:
            found = _ads_spec(p, mixed) if mixed else None
        except advertising.AdError:
            continue                           # the Advertising page says what's wrong
        if found:
            wanted.append(found)
            if day == today:
                key = found[0]
    if not entries:
        return _ads_put_back(p, now, log) if p["id"] in _ads["live"] else False
    if key is None or (_ads["loops"].get(key) or {}).get("state") != "ready":
        return False                           # what's on stays on until the right loop is ready
    return _ads_put_on(p, key, entries, now, log)


def _ads_loop_record(key: str) -> dict | None:
    """How the screen-copies job got on with a loop, if it has said yet."""
    try:
        raw = b"".join(chunk for *_rest, chunk in media_copies.stream_object(f"loops/{key}.json"))
        return advertising.clean_result(json.loads(raw))
    except Exception as e:
        if getattr(e, "code", None) != 404:
            print(f"[ads] couldn't read loop {key}: {e}", file=sys.stderr)
        return None


def _ads_run_job(spec: dict) -> None:
    """Ask the screen-copies job to make one loop."""
    _run_screen_copies_job("AD_LOOP_SPEC", spec)


def _ads_run_video_job(spec: dict) -> None:
    """Ask the screen-copies job to convert one proof video."""
    local = _ads_local()
    if local is not None:
        print("[ads] there's no media bucket, so proof videos aren't converted by themselves. To convert this one: "
              f"python jobs/screen_copies/proof_video_job.py --local \"{local}\" '{json.dumps(spec)}'", file=sys.stderr)
        return
    _run_screen_copies_job("AD_PROOF_VIDEO_SPEC", spec)


def _run_screen_copies_job(env: str, spec: dict) -> None:
    """Run the screen-copies job once, with `env` set to `spec` (see
    jobs/screen_copies/main.py)."""
    if _COPY_MAP is None:
        raise RuntimeError("the job is only run from the live server")
    job = os.environ.get("SCREENS_LOOP_JOB", "").strip()      # projects/…/locations/…/jobs/…
    if not job:
        # The job sits in the same project and region as this server.
        req = urllib.request.Request("http://metadata.google.internal/computeMetadata/v1/instance/region",
                                     headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=10) as r:
            job = r.read().decode().strip().replace("/regions/", "/locations/") + "/jobs/screen-copies"
    body = {"overrides": {"taskCount": 1, "containerOverrides": [
        {"env": [{"name": env, "value": json.dumps(spec)}]}]}}
    req = urllib.request.Request(f"https://run.googleapis.com/v2/{job}:run", data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {media_copies.token()}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def _ads_loops(wanted: list, now: float) -> bool:
    """Move loop-making along by one step: one loop at a time, soonest needed
    first. Talks to the network, so not inside _STATE_LOCK."""
    def put(key, rec):
        with _STATE_LOCK:
            _ads["loops"][key] = rec
        return True

    with _STATE_LOCK:
        busy = next(((k, dict(r)) for k, r in _ads["loops"].items() if r.get("state") == "building"), None)
        todo = [(k, s) for k, s in wanted if k not in _ads["loops"]]
    if busy:
        key, rec = busy
        got = _ads_loop_record(key)
        # A finished loop is good whoever asked for it: two servers can both ask
        # for a moment while a new version goes live.
        if got and (got["state"] == "ready" or got.get("run") == rec.get("run")):
            return put(key, {**got, "at": round(now)})
        if now - rec["at"] > _ADS_LOOP_MAX_SEC:
            return put(key, {"state": "failed", "at": round(now), "error": "It took too long."})
        return False
    if not todo:
        return False
    key, spec = todo[0]
    got = _ads_loop_record(key)
    if got and got["state"] == "ready":
        return put(key, {**got, "at": round(now)})
    run = secrets.token_hex(8)
    try:
        _ads_run_job({"key": key, "run": run, **spec})
    except Exception as e:
        print(f"[ads] couldn't start making loop {key}: {e}", file=sys.stderr)
        return put(key, {"state": "failed", "at": round(now), "error": f"Couldn't start: {e}"[:200]})
    return put(key, {"state": "building", "run": run, "at": round(now)})


def _ads_videos_step(now: float) -> bool:
    """Have new proof videos converted, and pick up the ones the job has
    finished. Talks to the network, so not inside _STATE_LOCK. True if a
    record changed."""
    with _STATE_LOCK:
        todo = [dict(v) for v in _ads["videos"] if v.get("state") in ("waiting", "converting")]
    changed = False
    for v in todo:
        if v["state"] == "waiting":
            run = secrets.token_hex(8)
            fields = {"state": "converting", "run": run, "startedAt": round(now)}
            try:
                _ads_run_video_job({"id": v["id"], "run": run, "src": advertising.proof_object(v, "original")})
            except Exception as e:
                print(f"[ads] couldn't start converting {v['id']}: {e}", file=sys.stderr)
                fields = {"state": "failed", "error": f"Couldn't start converting it: {e}"[:200]}
        else:
            raw = _ads_store_read(advertising.proof_object(v, "result"))
            try:
                got = advertising.clean_video_result(json.loads(raw)) if raw else None
            except ValueError:
                got = None
            if got and got["run"] == v.get("run"):
                fields = got
            elif now - (v.get("startedAt") or now) > _ADS_VIDEO_MAX_SEC:
                fields = {"state": "failed", "error": "Converting it took too long."}
            else:
                continue
        with _STATE_LOCK:
            cur = _ads_find("videos", v["id"])
            if cur is None or cur.get("state") != v["state"] or cur.get("run") != v.get("run"):
                continue                       # deleted, or tried again, meanwhile
            cur.update(fields)
            if cur["state"] != "failed":
                cur.pop("error", None)
            changed = True
    return changed


def _ads_tick(now: float) -> None:
    wanted: list = []
    log: list[str] = []
    changed = False
    with _STATE_LOCK:
        for p in _ads["placements"]:
            changed |= _ads_check(p, now, wanted, log)
    if _ads_loops(wanted, now):
        changed = True
        _ads_wake.set()                        # go straight on to the next step
    changed |= _ads_videos_step(now)
    if changed:
        _ads_save()
    for text in log:
        _log_activity(kind="push", text=text, icon="upload")


def _ads_thread() -> None:
    """Background daemon."""
    saved = time.monotonic()
    while True:
        _ads_wake.wait(_ADS_TICK_SEC)
        _ads_wake.clear()
        try:
            _ads_tick(time.time())
            if time.monotonic() - saved >= _ADS_PROOF_SAVE_SEC:
                saved = time.monotonic()
                _ads_save_proof()
        except Exception as e:
            print(f"[ads] check failed: {e}", file=sys.stderr)
            time.sleep(2)


def _ads_note_playing(device_id: str, report: dict) -> None:
    """A screen's heartbeat said what it's playing: count it if it's a loop."""
    item = str(report.get("itemId") or "")
    at = report.get("positionMs")
    found = None
    if item.startswith(advertising.LOOP_PREFIX) and report.get("state") == "playing" and at is not None:
        with _STATE_LOCK:
            for p in _ads["placements"]:
                live = _ads["live"].get(p["id"])
                if live and item == advertising.item_id(live["loop"]):
                    meta = _screens.get(device_id) or {}
                    found = (p["id"], _city_today(p["city"], report["receivedAt"]), device_id,
                             meta.get("name") or device_id,
                             {"key": live["loop"], **_ads["loops"][live["loop"]]}, list(live["keys"]))
    if found:
        _ad_proof.playing(*found, at / 1000, report["receivedAt"])
    else:
        _ad_proof.stopped(device_id)


def _ads_billboard_seen(now: float, shot: bytes | None = None) -> None:
    """The billboard's player checked in, or its Mac sent a picture. One
    picture an hour is kept."""
    date = _city_today("NYC", now)
    if shot is None:
        _ad_proof.beat(_ADS_BILLBOARD, date, now, gap=180)
        return
    name = f"{int(now // 3600)}.jpg"
    kept = _ad_proof.day(_ADS_BILLBOARD, date).get("pictures") or []
    if any(x["name"] == name for x in kept):
        return
    path = ADS_PROOF_DIR / _ADS_BILLBOARD / "pictures" / name
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(shot)
    except OSError as e:
        print(f"[ads] couldn't keep a billboard picture: {e}", file=sys.stderr)
        return
    _ad_proof.picture(_ADS_BILLBOARD, date, name, now)


def _ads_when(ts: float, zone: str) -> str:
    import datetime as _dt
    try:
        from zoneinfo import ZoneInfo
        d = _dt.datetime.fromtimestamp(ts, ZoneInfo(zone))
    except Exception:
        d = _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
    return f"{d.day} {d:%B %Y, %H:%M}"


def _ads_day(p: dict, bookings: list[dict], day: str) -> dict | None:
    """One day on one placement, for the CMS: who's in the loop, what it
    looks like, and how far along it is. None when nothing's booked."""
    entries = advertising.mix(p, bookings, day)
    if not entries:
        return None
    out = {"day": day, "brands": [{k: e[k] for k in ("key", "brand", "share")} for e in entries],
           "plan": None, "problem": None, "loop": None}
    try:
        key, spec = _ads_spec(p, entries)
        out["plan"] = advertising.show_plan(advertising.plan(spec), entries)
    except advertising.AdError as e:
        out["problem"] = str(e)
        return out
    rec = _ads["loops"].get(key) or {}
    out["loop"] = {"key": key, "state": rec.get("state") or "waiting", "error": rec.get("error"),
                   "url": f"/media/loop/{rec['sha256']}.mp4" if rec.get("sha256") else None}
    return out


def _ads_booking_state(b: dict, today: str) -> str:
    if b.get("status") != "confirmed":
        return "draft"
    return "coming" if today < b["startDate"] else "done" if today > b["endDate"] else "on"


def _ads_payload(user: dict) -> dict:
    """Everything the Advertising page shows."""
    now = time.time()
    with _STATE_LOCK:
        bookings = _ads["bookings"]
        today = {p["id"]: _city_today(p["city"], now) for p in _ads["placements"]}
        groups: dict[str, int] = {}
        for d, st in _per_screen.items():
            if st.get("syncGroup") and d in _screens:
                groups[st["syncGroup"]] = groups.get(st["syncGroup"], 0) + 1
        places = []
        for p in _ads["placements"]:
            live = _ads["live"].get(p["id"])
            item = advertising.item_id(live["loop"]) if live else None
            screens = []
            for d in _ads_screens(p):
                meta = _screens[d]
                own = _own_items(d)
                screens.append({"id": d, "name": meta.get("name") or d,
                                "online": _presence(meta.get("lastHeartbeat"), _per_screen[d].get("pollMode"), now)[1],
                                "on": bool(item and own and own[0].get("id") == item)})
            # The changes in the week ahead, whose loops are made by now, or
            # else the next one after that.
            later = advertising.coming_up(p["id"], bookings, today[p["id"]]) or sorted(
                b["startDate"] for b in bookings if b["placementId"] == p["id"]
                and b.get("status") == "confirmed" and b["startDate"] > today[p["id"]])[:1]
            places.append({**p, "screens": sorted(screens, key=lambda s: s["name"]),
                           "date": today[p["id"]], "liveSince": live["since"] if live else None,
                           "today": _ads_day(p, bookings, today[p["id"]]),
                           "coming": [_ads_day(p, bookings, d) for d in later]})
        return {
            "placements": places,
            "bookings": [{**b, "state": _ads_booking_state(b, today.get(b["placementId"], ""))} for b in bookings],
            "groups": [{"id": g, "screens": n} for g, n in sorted(groups.items())],
            "cities": sorted(_CITY_ZONES),
            "canEdit": auth.has_permission(user, "ads.edit"),
        }


# v0.2.29: a price that changes in the index (iVend or Square, synced hourly)
# reaches the screens showing it. Players only re-read a playlist whose
# revision changed, so without this a screen kept the old price until its
# playlist next changed: a sale price could stay up after the sale. Compares
# the index's own prices (not typed ones, which refresh screens themselves)
# each time the library changes. A price that disappears refreshes nothing: a
# blank from the index is more often a hiccup than a change.
_PRICE_WATCH: dict = {"etag": None, "prints": None}
# More videos than this changing at once looks like a glitch in the index, not
# a repricing; refreshing every card screen at once would restart their loops
# in trading hours. Logged, and those screens take it at their next change.
_PRICE_WATCH_MAX = 200


def _index_price_prints(data: dict) -> dict:
    out = {}
    for v in data.get("videos") or []:
        path = _media_path(v.get("mediaUrl"))
        if not path:
            continue
        prods = [[p.get("product"), p.get("prices")] for p in v.get("products") or [] if p.get("prices")]
        if v.get("prices") or prods:
            out[path] = json.dumps([v.get("prices"), prods], sort_keys=True, default=str)
    return out


def _price_watch_tick() -> list[str]:
    """Refresh the card screens showing a video whose index price changed since
    the last look. Returns their names. Caller holds _STATE_LOCK."""
    data, etag = _library_with_logos()
    if etag == _PRICE_WATCH["etag"]:
        return []
    prints = _index_price_prints(data)
    old = _PRICE_WATCH["prints"]
    _PRICE_WATCH.update({"etag": etag, "prints": prints})
    if old is None:                               # first look since a restart
        return []
    changed = [path for path, f in prints.items() if old.get(path) != f]
    if len(changed) > _PRICE_WATCH_MAX:
        print(f"[prices] {len(changed)} index prices changed at once; not refreshing screens", file=sys.stderr)
        return []
    names: set = set()
    for path in changed:
        names.update(_push_price_change(path))
    return sorted(names)


def _promo_loop() -> None:
    """Background daemon: once a minute, start and end promotions on screen and
    pass on index price changes; once an hour, fetch New York's Square
    promotions."""
    next_square = time.monotonic() + 120
    while True:
        time.sleep(60)
        try:
            with _STATE_LOCK:
                changed, screens = _promo_tick()
                text = json.dumps(_promotions, indent=2) if changed else None
                priced = _price_watch_tick()
            if text is not None:
                _atomic_write_text(PROMOTIONS_JSON, text)
                if screens:
                    _log_activity(kind="settings", icon="edit",
                                  text=f"Promotion prices changed on {', '.join(screens)}")
            if priced:
                _log_activity(kind="settings", icon="edit",
                              text=f"Index prices changed on {', '.join(priced)}")
        except Exception as e:
            print(f"[promotions] check failed: {e}", file=sys.stderr)
        if time.monotonic() >= next_square:
            next_square = time.monotonic() + 3600
            try:
                msg = _square_promo_sync()
                if msg != "no change":
                    print(f"[promotions] Square: {msg}", file=sys.stderr)
            except Exception as e:
                print(f"[promotions] Square sync failed: {e}", file=sys.stderr)


def _product_card_for(item: dict, city: str | None = None, now: float | None = None) -> dict | None:
    data, etag = _library_with_logos()
    if _ENRICHED_CARD_CACHE["etag"] != etag:
        logos = _brand_logo_map()
        by_path: dict[str, dict] = {}
        by_id_title: dict[tuple, dict] = {}
        sku_by_path: dict[str, str] = {}
        sku_by_id_title: dict[tuple, str] = {}
        for v in data.get("videos") or []:
            vid = v.get("id")
            if not vid:
                continue
            card: dict = {}
            # The player falls back to the video's title without this.
            if v.get("productLine"):
                card["product"] = v["productLine"]
            if v.get("description"):
                card["description"] = v["description"]
            if v.get("descriptionLong"):
                card["descriptionLong"] = v["descriptionLong"]
            if _player_prices(v.get("prices")):
                card["prices"] = _player_prices(v.get("prices"))
            # v0.2.26: a photo a screen can't load isn't sent, and nor is the
            # brand logo for a video that has a product photo at all: the
            # player shows the logo only in place of a photo that failed.
            if v.get("packshotUrl") and _photo_usable(v["packshotUrl"]) is not False:
                card["packshotUrl"] = v["packshotUrl"]
            if _player_products(v.get("products")):
                card["products"] = [                  # v0.2.8: multi-product cycle
                    p if not p.get("packshotUrl") or _photo_usable(p["packshotUrl"]) is not False
                    else {k: x for k, x in p.items() if k != "packshotUrl"}
                    for p in _player_products(v.get("products"))
                ]
            has_photo = bool(v.get("packshotUrl")) or any(p.get("packshotUrl") for p in v.get("products") or [])
            blogo = logos.get((v.get("brand") or "").lower())
            if blogo and not has_photo:
                card["brandLogoUrl"] = blogo
            path = _media_path(v.get("mediaUrl"))
            card = _with_manual_prices(card, path)
            if path:
                by_path[path] = card
                sku_by_path[path] = v.get("sku")
            by_id_title[(vid, v.get("title"))] = card
            sku_by_id_title[(vid, v.get("title"))] = v.get("sku")
        _ENRICHED_CARD_CACHE.update({"etag": etag, "byPath": by_path, "byIdTitle": by_id_title,
                                     "skuByPath": sku_by_path, "skuByIdTitle": sku_by_id_title})
        _check_photos_soon()
    path = _card_source(_media_path(item.get("url")))
    card = _ENRICHED_CARD_CACHE["byPath"].get(path)
    sku = _ENRICHED_CARD_CACHE.get("skuByPath", {}).get(path)
    if card is None:
        # The file was replaced since the push. The id alone isn't enough to say
        # it's the same video; the id and the title together are.
        key = (item.get("id"), item.get("title"))
        card = _ENRICHED_CARD_CACHE["byIdTitle"].get(key)
        sku = _ENRICHED_CARD_CACHE.get("skuByIdTitle", {}).get(key)
    if card is not None and city:
        card = _with_promos(card, sku, city, item.get("title"), now)
    return card


def _test_brand_api_key() -> dict:
    """v0.1.59: probe the tm:rw index API with the stored Brand Asset
    Manager API key. Returns a structured result the CMS renders inline
    next to the key field:

      ok=true                  status=ok           — /counts returned 200
      ok=false  status=no_key                     — no key set yet
      ok=false  status=unauthorized               — key rejected (401/403)
      ok=false  status=unreachable                — couldn't reach server
      ok=false  status=server_error               — 5xx from upstream
      ok=false  status=unexpected                 — other non-2xx

    v0.1.61: switched ping from /me (doesn't exist on the tm:rw index
    API — returns 404 for valid keys) to /counts. It's lightweight,
    auth-required, and returns the brand / product / asset roll-up
    which we echo back so the operator sees they're talking to the
    right catalogue. /health stays unused: it's publicly reachable
    so a 200 there only proves the network, not the key."""
    entry = _secrets.get("brandApiKey") or {}
    key = (entry.get("value") or "").strip()
    if not key:
        return {"ok": False, "status": "no_key", "detail": "No key saved yet"}

    started = time.time()
    url = f"{BRAND_API_BASE}/counts"
    req = urllib.request.Request(url, headers={"X-API-Key": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            elapsed_ms = int((time.time() - started) * 1000)
            try:
                payload = json.loads(resp.read().decode("utf-8") or "{}")
            except Exception:
                payload = {}
            # Echo top-level scalar fields so the operator sees the
            # catalogue shape (brand count, product count, etc.).
            # Cap at 6 entries so a chatty endpoint can't bloat the
            # response card.
            identity = {}
            if isinstance(payload, dict):
                for k, v in payload.items():
                    if len(identity) >= 6:
                        break
                    if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                        identity[k] = v
            return {
                "ok": True, "status": "ok", "latencyMs": elapsed_ms,
                "detail": "API key accepted by tm:rw index",
                "identity": identity,
            }
    except urllib.error.HTTPError as e:
        elapsed_ms = int((time.time() - started) * 1000)
        body_text = ""
        upstream_msg = None
        try:
            body_text = e.read().decode("utf-8", errors="replace")
            upstream_msg = (json.loads(body_text) or {}).get("error")
        except Exception:
            pass
        if e.code in (401, 403):
            return {
                "ok": False, "status": "unauthorized", "latencyMs": elapsed_ms,
                "httpStatus": e.code,
                "detail": upstream_msg or "API key rejected by tm:rw index",
            }
        if 500 <= e.code < 600:
            return {
                "ok": False, "status": "server_error", "latencyMs": elapsed_ms,
                "httpStatus": e.code,
                "detail": upstream_msg or f"Upstream {e.code} — tm:rw index reported an error",
            }
        return {
            "ok": False, "status": "unexpected", "latencyMs": elapsed_ms,
            "httpStatus": e.code,
            "detail": upstream_msg or f"Unexpected HTTP {e.code}",
        }
    except urllib.error.URLError as e:
        return {
            "ok": False, "status": "unreachable",
            "detail": f"Couldn't reach {BRAND_API_BASE}: {e.reason}",
        }
    except Exception as e:
        return {
            "ok": False, "status": "unreachable",
            "detail": f"Network error: {e!s}",
        }


def _load_state_from_disk() -> None:
    """One-shot loader, called once on module import. Best-effort —
    a missing or corrupt file just means we start with empty state,
    same as fresh boot before persistence existed."""
    global _per_screen, _screens, _sync_groups, _custom_stores
    with _STATE_LOCK:
        for path, target_name in [
            (PER_SCREEN_JSON, "_per_screen"),
            (SCREENS_JSON, "_screens"),
            (SYNC_GROUPS_JSON, "_sync_groups"),
            (CUSTOM_STORES_JSON, "_custom_stores"),
            (CITY_BRAND_JSON, "_city_brand"),
            (SECRETS_JSON, "_secrets"),
            (TMRW_DETAILS_JSON, "_tmrw_details"),
            (MANUAL_PRICES_JSON, "_manual_prices"),
            (PROMOTIONS_JSON, "_promotions"),
            (CARD_LINKS_JSON, "_card_links"),
            (MEDIA_DELIVERY_JSON, "_media_delivery"),
            (BILLBOARD_JSON, "_billboard"),
            (ADS_JSON, "_ads"),
        ]:
            if not path.is_file():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    print(f"[state] {path}: top-level isn't a dict, skipping", file=sys.stderr)
                    continue
                if target_name == "_per_screen":
                    _per_screen = raw
                elif target_name == "_screens":
                    _screens = raw
                elif target_name == "_custom_stores":
                    _custom_stores = raw
                elif target_name == "_city_brand":
                    # v0.1.56: don't clobber the _city_brand global —
                    # other code holds references to it. Merge in place.
                    # A city added to the defaults after the file was saved
                    # isn't in it, so it keeps its default. A city set to
                    # "(no splash)" is in it, as "".
                    _city_brand.clear()
                    _city_brand.update({**DEFAULT_CITY_BRAND, **raw})
                elif target_name == "_secrets":
                    _secrets.clear()
                    _secrets.update(raw)
                elif target_name == "_tmrw_details":
                    for part in ("sku", "brand"):
                        if isinstance(raw.get(part), dict):
                            _tmrw_details[part].update(raw[part])
                elif target_name == "_manual_prices":
                    _manual_prices.clear()
                    _manual_prices.update(raw)
                elif target_name == "_promotions":
                    _promotions.clear()
                    _promotions.update({"entries": [], "lastActive": [], **raw})
                elif target_name == "_card_links":
                    _card_links.clear()
                    _card_links.update(raw)
                elif target_name == "_billboard":
                    _billboard.clear()
                    _billboard.update(raw)
                elif target_name == "_ads":
                    _ads.clear()
                    _ads.update(advertising.load(raw))
                elif target_name == "_media_delivery":
                    _media_delivery["stores"] = dict(raw.get("stores") or {})
                    _media_delivery["screens"] = dict(raw.get("screens") or {})
                else:
                    _sync_groups = raw
                print(f"[state] loaded {len(raw)} entries from {path}", file=sys.stderr)
            except Exception as e:
                print(f"[state] load {path} failed: {e}", file=sys.stderr)

        # v0.1.96: the experiences index is a LIST, so it can't ride the
        # dict-only loop above.
        global _experiences
        if EXPERIENCES_JSON.is_file():
            try:
                raw = json.loads(EXPERIENCES_JSON.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    _experiences = raw
                    print(f"[state] loaded {len(raw)} experiences from {EXPERIENCES_JSON}", file=sys.stderr)
                else:
                    print(f"[state] {EXPERIENCES_JSON}: top-level isn't a list, skipping", file=sys.stderr)
            except Exception as e:
                print(f"[state] load {EXPERIENCES_JSON} failed: {e}", file=sys.stderr)

        # v0.2.15: events — same list-shaped pattern. Active events
        # carry their snapshots inline, so a crash/restart mid-event
        # restores the full event state (including which screens are
        # overridden and what to restore them to).
        global _events
        if EVENTS_JSON.is_file():
            try:
                raw = json.loads(EVENTS_JSON.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    _events = raw
                    print(f"[state] loaded {len(raw)} events from {EVENTS_JSON}", file=sys.stderr)
                else:
                    print(f"[state] {EVENTS_JSON}: top-level isn't a list, skipping", file=sys.stderr)
            except Exception as e:
                print(f"[state] load {EVENTS_JSON} failed: {e}", file=sys.stderr)


# ── Activity log ─────────────────────────────────────────────────────
# In-memory ring buffer of API events for the CMS Activity page and the
# Dashboard's recent-activity panel. Keeps the last N entries; oldest fall
# off the back when the deque hits its cap. State is non-persistent — a
# server restart clears the log. Acceptable for a demo; replace with a
# proper store when persistence lands.
import collections  # local-scope to keep the imports section above untouched

_ACTIVITY_LOG: collections.deque = collections.deque(maxlen=200)

# Billboard reports (see Handler._serve_billboard_report). Memory only.
_billboard_reports: collections.deque = collections.deque(maxlen=200)
_BILLBOARD_LOCK = threading.Lock()
_BILLBOARD_REPORT_MAX_BYTES = 16 * 1024
_BILLBOARD_MIN_GAP_S = 2.0
_BILLBOARD_BEAT_LOG_EVERY_S = 15 * 60
_billboard_last_report_at = 0.0
_billboard_last_logged_beat = 0.0
# The Mac watcher: last 100 check-ins and the newest screenshot, memory only.
_billboard_watch: collections.deque = collections.deque(maxlen=100)
_billboard_shot: dict = {"data": b"", "at": 0.0}
_BILLBOARD_SHOT_MAX_BYTES = 3 * 1024 * 1024
_BILLBOARD_WATCH_LOG_EVERY_S = 30 * 60
_billboard_watch_logged: dict = {"at": 0.0, "sedna": None}


def _log_activity(
    kind: str,
    text: str,
    *,
    who: str | None = None,
    icon: str | None = None,
    tone: str | None = None,
    target: str | None = None,
) -> None:
    """Append a single event to the in-memory activity log.

    `kind` is the canonical event type the frontend keys icon/tone off
    (push, register, command, sync, splash, settings, etc.). `text` is
    the human-readable line shown in the UI. `who` defaults to "system"
    for events not associated with a CMS user — registration, heartbeat
    timeouts, scheduled syncs.
    """
    entry = {
        "id":     f"act-{int(time.time() * 1000)}-{len(_ACTIVITY_LOG)}",
        "kind":   kind,
        "text":   text,
        "who":    who or "system",
        "icon":   icon or kind,
        "tone":   tone,
        "target": target,
        "at":     time.time(),
    }
    _ACTIVITY_LOG.append(entry)


POLL_MODES = ("fast", "normal", "slow")
DEFAULT_POLL_MODE = "normal"

# v0.1.60: presence rules scale with how often a screen is expected
# to call in. The old code used a fixed 15-second cut-off, which
# marked SLOW-mode tablets (5-minute interval) offline the moment
# they hung up the last poll — they hadn't gone anywhere, they
# just weren't due back for another 4 minutes. Now we read the
# screen's pollMode and derive both thresholds from it:
#
#   live   — currently in active contact (just polled, next one is
#            imminent). Within ~1.25 × poll interval, with a 5 s
#            grace floor for network jitter on FAST mode.
#   online — recently in contact, expected to check back in soon.
#            Within ~2.5 × poll interval. A screen that misses one
#            poll cycle still counts as online; missing two flips
#            it to offline.
POLL_INTERVAL_SEC: dict[str, int] = {
    "fast":   10,
    "normal": 60,
    "slow":   300,
}
LIVE_MULTIPLIER   = 1.25   # one poll cycle + 25 % jitter
ONLINE_MULTIPLIER = 2.5    # two cycles + half — survives one missed beat


def _poll_interval_sec(poll_mode: str | None) -> int:
    return POLL_INTERVAL_SEC.get(poll_mode or DEFAULT_POLL_MODE,
                                 POLL_INTERVAL_SEC[DEFAULT_POLL_MODE])


def _live_threshold_sec(poll_mode: str | None) -> float:
    """Hb-age cutoff under which a screen counts as actively connected
    right now. Adds a 5 s floor so FAST-mode jitter (10 s ✕ 1.25 = 12.5)
    leaves room for the actual round-trip."""
    return max(15.0, _poll_interval_sec(poll_mode) * LIVE_MULTIPLIER)


def _online_threshold_sec(poll_mode: str | None) -> float:
    """Hb-age cutoff under which a screen is still considered online.
    Tolerates one fully-missed poll cycle so a single dropped request
    doesn't briefly mark the fleet red on the dashboard."""
    return max(30.0, _poll_interval_sec(poll_mode) * ONLINE_MULTIPLIER)


def _presence(last_heartbeat: float | None, poll_mode: str | None,
              now: float | None = None) -> tuple[bool, bool]:
    """Return (live, online) for one screen given its last heartbeat
    timestamp and its pollMode. Both False when last_heartbeat is
    falsy — a screen with no heartbeat at all is offline by definition,
    regardless of pollMode."""
    if not last_heartbeat:
        return (False, False)
    age = (now if now is not None else time.time()) - last_heartbeat
    return (age < _live_threshold_sec(poll_mode),
            age < _online_threshold_sec(poll_mode))


# ── Platform metrics (Claude Projects Dashboard) ─────────────────────
# Powers GET /api/metrics: read-only, aggregate, no-PII usage counts for the
# founders' dashboard. Cached so a few-minute poll never recomputes hot.
_METRICS_CACHE: dict = {"data": None, "at": 0.0}
_METRICS_TTL_SEC = 60.0


def _metrics_payload() -> dict:
    """Build the /api/metrics response. All numbers come from in-memory live
    state (no external calls, sub-ms), so this is fast; the cache just spares
    us recomputing on every dashboard poll. Wrapped fail-soft: if the compute
    throws we still return a valid 200 with whatever metrics we have."""
    now = time.time()
    cached = _METRICS_CACHE.get("data")
    if cached is not None and (now - _METRICS_CACHE.get("at", 0.0)) < _METRICS_TTL_SEC:
        return cached

    metrics: list[dict] = []

    def add(key: str, label: str, value, period: str, unit: str | None = None) -> None:
        m = {"key": key, "label": label, "value": value, "period": period}
        if unit is not None:
            m["unit"] = unit
        metrics.append(m)

    try:
        # Everything reads _screens / _per_screen — snapshot under the lock,
        # but the work is trivial so we just compute inside it (no I/O here).
        with _STATE_LOCK:
            total = len(_screens)
            online = 0
            stores: set[str] = set()
            for dev, meta in _screens.items():
                st = _per_screen.get(dev, {})
                last = meta.get("lastHeartbeat") or 0
                pm = st.get("pollMode") or DEFAULT_POLL_MODE
                _, online_flag = _presence(last, pm, now)
                if online_flag:
                    online += 1
                sid = ((meta.get("location") or {}).get("storeId") or "").strip()
                if sid:
                    stores.add(sid)
            cutoff = now - 7 * 86400
            updated_7d = sum(
                1 for st in _per_screen.values()
                if isinstance(st.get("pushedAt"), (int, float)) and st["pushedAt"] >= cutoff
            )
        add("screens_online", "Screens online", online, "now", unit="screens")
        add("screens_total", "Screens deployed", total, "now", unit="screens")
        add("stores_live", "Stores running the platform", len(stores), "now", unit="stores")
        add("screens_updated_7d", "Screens given new content", updated_7d, "7d", unit="screens")
    except Exception as e:
        print(f"[metrics] compute failed: {e}", file=sys.stderr)

    payload = {
        "platform": "screens-app",
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "metrics": metrics[:8],
    }
    _METRICS_CACHE["data"] = payload
    _METRICS_CACHE["at"] = now
    return payload


# ── Offline-screen alerting ──────────────────────────────────────────
def _alert_label(s: dict) -> str:
    name = s.get("name") or s.get("deviceId") or "?"
    store = (s.get("location") or {}).get("storeId")
    return f"{name} ({store})" if store else name


def _send_alert(text: str) -> None:
    """Post an alert to the configured webhook. Slack/Discord/Mattermost
    incoming webhooks all accept {"text": ...}. No-op when the webhook isn't
    configured (the event is still in the activity log). Never raises."""
    if not ALERT_WEBHOOK:
        return
    try:
        data = json.dumps({"text": text}).encode("utf-8")
        req = urllib.request.Request(
            ALERT_WEBHOOK, data=data,
            headers={"Content-Type": "application/json", "User-Agent": "screens-app-v2"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
    except Exception as e:
        print(f"[alerts] webhook post failed: {e}", file=sys.stderr)


def _maybe_post_daily_digest(now: float) -> None:
    """Post ONE Slack summary per day (at [ALERT_DIGEST_HOUR_UTC]) covering every
    offline/recovery since the last summary, plus what's still down — instead of
    a webhook message per transition (v0.2.13). Silent on a quiet day. Snapshots
    under the lock, posts outside it; best-effort, never raises."""
    global _digest_last_date
    if not ALERT_WEBHOOK:
        return
    tm = time.gmtime(now)
    today = time.strftime("%Y-%m-%d", tm)
    # One digest opportunity per day, once the target hour has passed.
    if tm.tm_hour < ALERT_DIGEST_HOUR_UTC or _digest_last_date == today:
        return
    _digest_last_date = today
    with _STATE_LOCK:
        downs = list(_digest_downs.values())
        ups = list(_digest_ups.values())
        _digest_downs.clear()
        _digest_ups.clear()
        currently: list[str] = []
        for d in sorted(_alerted_offline):
            s = _screens.get(d)
            if not s:
                currently.append(_alert_label({"deviceId": d}))
                continue
            last = s.get("lastHeartbeat") or 0
            mins = int((now - last) // 60) if last else 0
            dur = f"~{mins // 60}h{mins % 60:02d}m" if mins >= 60 else f"~{mins}m"
            currently.append(f"{_alert_label(s)} ({dur})")
    if not downs and not ups and not currently:
        return  # nothing to report — no noise on a quiet day
    lines = [f"📋 *Screens daily summary — {today}*"]
    if currently:
        lines.append(f"🔴 Offline now ({len(currently)}): " + ", ".join(currently))
    if downs:
        events = sum(d["count"] for d in downs)
        labels = ", ".join(
            d["label"] + (f" ×{d['count']}" if d["count"] > 1 else "")
            for d in sorted(downs, key=lambda x: x["label"])
        )
        lines.append(
            f"⚠️ Dropped offline since the last summary — "
            f"{len(downs)} screen(s), {events} event(s): {labels}"
        )
    if ups:
        labels = ", ".join(u["label"] for u in sorted(ups, key=lambda x: x["label"]))
        lines.append(f"🟢 Recovered ({len(ups)}): {labels}")
    _send_alert("\n".join(lines))


def _offline_monitor_loop() -> None:
    """Watch for screens going offline / recovering and alert once per
    transition. A screen is alerted as down only after (a) it was seen online
    at least once this run — so stale rows don't alert on boot — and (b) it's
    been offline past its normal online threshold + ALERT_OFFLINE_AFTER_SEC,
    which debounces flapping."""
    print(f"[alerts] offline monitor started (webhook {'on' if ALERT_WEBHOOK else 'off'}"
          f", Slack batched into a daily digest at {ALERT_DIGEST_HOUR_UTC:02d}:00 UTC)",
          file=sys.stderr)
    while True:
        time.sleep(60)
        try:
            now = time.time()
            downs: list[tuple[str, str]] = []
            ups: list[tuple[str, str]] = []
            with _STATE_LOCK:
                for device_id, s in _screens.items():
                    last = s.get("lastHeartbeat") or 0
                    pm = (_per_screen.get(device_id) or {}).get("pollMode", DEFAULT_POLL_MODE)
                    _, online = _presence(last, pm, now)
                    if online:
                        _ever_online.add(device_id)
                        if device_id in _alerted_offline:
                            _alerted_offline.discard(device_id)
                            ups.append((_alert_label(s), device_id))
                        continue
                    if device_id not in _ever_online:
                        continue  # never connected this run — don't alert
                    down_for = (now - last) if last else None
                    threshold = _online_threshold_sec(pm) + ALERT_OFFLINE_AFTER_SEC
                    if (down_for is not None and down_for >= threshold
                            and device_id not in _alerted_offline):
                        _alerted_offline.add(device_id)
                        downs.append((_alert_label(s), device_id))
            # Every transition is logged to the activity feed live; the Slack
            # alerts are batched into a once-a-day digest (v0.2.13) so flapping
            # store wifi doesn't spam the channel. Done outside the lock.
            for label, dev in downs:
                _log_activity(kind="offline", text=f"{label} went offline",
                              icon="offline", tone="err", target=dev)
                e = _digest_downs.setdefault(dev, {"label": label, "count": 0})
                e["label"] = label
                e["count"] += 1
            for label, dev in ups:
                _log_activity(kind="back", text=f"{label} is back online",
                              icon="check", tone="ok", target=dev)
                e = _digest_ups.setdefault(dev, {"label": label, "count": 0})
                e["label"] = label
                e["count"] += 1
            _maybe_post_daily_digest(now)
        except Exception as e:
            print(f"[alerts] monitor iteration failed: {e}", file=sys.stderr)


def _ensure_screen_state(device_id: str) -> dict:
    """Lazily create a per-screen state record. Caller must hold _STATE_LOCK."""
    s = _per_screen.get(device_id)
    if s is None:
        s = {
            "revision": 0,
            "items": [],
            "pushedAt": None,
            "mixSplash": True,                    # bundled splash mixed in by default
            "productCard": False,                 # v0.1.86: shopper-facing product info card — opt-in per screen via /api/screens/<id>/product-card
            # v0.2.8: physical-mount display rotation in degrees (0/90/180/270).
            # For a panel mounted rotated where Android reports the wrong way up;
            # the player rotates its whole output to match. 0 = no rotation (the
            # default for every screen — nothing changes). Set via
            # /api/screens/<id>/rotation.
            "rotation": 0,
            # v0.1.92: guided brand experience. When set to an https URL the
            # screen keeps playing its normal loop to attract, but shows a
            # "tap to explore" prompt; a tap opens that URL fullscreen in a
            # locked-down kiosk WebView, and it returns to the loop after an
            # idle timeout. None = ordinary video-only screen. Set via
            # /api/screens/<id>/experience.
            "experienceUrl": None,
            # v0.1.95: where the "tap to explore" attract prompt sits —
            # "top" (default) or "bottom". Never a corner: those are the
            # staff-unlock zones. Set via /api/screens/<id>/experience.
            "experiencePromptPos": "top",
            # v0.1.98: customer-facing "next video" control on the screen.
            # Off by default — it puts a visible tappable arrow on a
            # shop-floor screen, so it's opt-in per screen like productCard
            # rather than a fleet-wide change. Forced off in a sync group
            # (see /api/state): skipping one member alone would visibly break
            # the lockstep the group exists to provide.
            "tapNext": False,
            # v0.2.0: slim playback progress bar along the bottom of the video.
            # Opt-in per screen for the same reason as tapNext — it puts visible
            # chrome on a shop-floor screen. Unlike tapNext this is NOT forced
            # off in a sync group: it's read-only decoration, and every member
            # is at the same position anyway, so the bars agree.
            "progressBar": False,
            "audioOn": False,                     # screen-wide audio is muted by default — see /api/screens/<id>/audio
            "pollMode": DEFAULT_POLL_MODE,        # "fast" | "normal" | "slow" — see /api/screens/<id>/poll-mode
            "syncGroup": None,                    # see _compute_playback / /api/screens/<id>/sync-group
            # v0.1.14: per-screen display mode override. When set, the
            # tablet calls Window.LayoutParams.preferredDisplayModeId =
            # <int> so the system picks the matching HDMI mode at the
            # next surface attach. Value is the Display.Mode.modeId
            # reported by the device's own heartbeat (see
            # supportedModes there). None = auto, let the box keep its
            # current mode. Boxes like the TX3 Mini boot in 720p but
            # support 1080p — this override is how the CMS flips them.
            "displayMode": None,
            # v0.1.15: wall-clock ms at which the calibration overlay
            # (giant synchronised clock) should stop showing. Null or
            # past = no overlay. Set by POST /api/sync-groups/<id>/
            # calibrate to (now + duration). The tablet renders the
            # overlay until `correctedNow()` passes this value.
            "calibrateUntilMs": None,
            # v0.2.16: what the screen shows. "playlist" (default, every
            # existing screen) or "web" — one live URL full screen, for
            # dashboards like the London office board. `web` holds
            # {url, reloadEveryMin}; it survives a switch back to
            # playlist so flipping to web again doesn't need the URL
            # re-pasted. The URL carries a display token: it is only ever
            # sent to the screen itself (device secret required, see
            # /api/state) and never to the CMS or the logs. Modern player
            # only. Set via /api/screens/<id>/content-mode.
            "contentMode": "playlist",
            "web": None,
            "pendingCommands": [],                 # list of pending commands for this screen
        }
        _per_screen[device_id] = s
        _save_per_screen_soon()
    # Back-fill any fields persisted before they shipped so older records
    # get sane defaults without a migration script.
    #
    # Migration v0.1.8: the old `lowDataMode: bool` collapses into one
    # of two pollMode values — slow when it was on, normal otherwise.
    # Newer code reads pollMode; the old field stays in the dict so
    # rollbacks don't lose information.
    if "pollMode" not in s:
        legacy_low_data = bool(s.get("lowDataMode"))
        s["pollMode"] = "slow" if legacy_low_data else DEFAULT_POLL_MODE
    if "lowDataMode" not in s:
        s["lowDataMode"] = (s.get("pollMode") == "slow")
    if "syncGroup" not in s:
        s["syncGroup"] = None
    if "displayMode" not in s:
        s["displayMode"] = None
    if "calibrateUntilMs" not in s:
        s["calibrateUntilMs"] = None
    return s


# ── Web page mode (v0.2.16) ──────────────────────────────────────────
# The web URL carries a display token, so it's treated like a secret:
# stored server-side, sent only to the screen that owns it, and shown to
# the CMS (and the activity log) as host + a short tail hint only.
WEB_RELOAD_DEFAULT_MIN = 240           # full reload every 4h unless set
WEB_RELOAD_MAX_MIN = 1440
# v0.2.17: the width (CSS px) the player lays the page out at before scaling
# it to fit. Without it Android uses the box's density-adjusted width (960 px
# on a 1080p box at 2x), which crops a page built for 1920x1080. 0 = no
# override (the device's own width, like a tablet browser).
WEB_PAGE_WIDTH_DEFAULT = 1920
WEB_PAGE_WIDTH_MIN = 640
WEB_PAGE_WIDTH_MAX = 3840
# v0.2.23: dashboard boxes (the office Elo) fell to Android's lock screen
# after a while. "always" = the player holds the screen on and shows the page
# over the lock screen; "hours" = only between awakeFrom and awakeTo (store
# local time), letting the box sleep and lock outside them; "off" = the box's
# own sleep/lock settings apply.
WEB_KEEP_AWAKE_MODES = ("always", "hours", "off")
WEB_KEEP_AWAKE_DEFAULT = "always"
WEB_AWAKE_FROM_DEFAULT = "08:00"
WEB_AWAKE_TO_DEFAULT = "19:00"
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _web_host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return urllib.parse.urlparse(url).hostname or None
    except ValueError:
        return None


def _web_url_hint(url: str | None) -> str | None:
    """Host plus the last 4 characters, so an operator can tell two
    pasted URLs apart without the CMS ever holding the token."""
    if not url:
        return None
    host = _web_host(url) or "?"
    return f"{host}/…{url[-4:]}" if len(url) > len(host) + 12 else host


def _web_public(state: dict) -> dict:
    """CMS-safe view of a screen's web settings — never the URL."""
    web = state.get("web") or {}
    return {
        "contentMode": state.get("contentMode") or "playlist",
        "webHost": _web_host(web.get("url")),
        "webUrlHint": _web_url_hint(web.get("url")),
        "webReloadEveryMin": web.get("reloadEveryMin", WEB_RELOAD_DEFAULT_MIN) if web else None,
        "webPageWidth": web.get("pageWidth", WEB_PAGE_WIDTH_DEFAULT) if web else None,
        "webKeepAwake": web.get("keepAwake", WEB_KEEP_AWAKE_DEFAULT) if web else None,
        "webAwakeFrom": web.get("awakeFrom", WEB_AWAKE_FROM_DEFAULT) if web else None,
        "webAwakeTo": web.get("awakeTo", WEB_AWAKE_TO_DEFAULT) if web else None,
    }


# ── Sync groups ──────────────────────────────────────────────────────
# When two or more screens share a `syncGroup` value, the server hands
# them an identical "playback" block on every /api/state poll — same
# item, same position-within-item, computed from a fixed group epoch
# and the playlist's per-item durations. The tablet seeks ExoPlayer to
# that position on every poll if it drifts past a threshold.
#
# `_sync_groups[groupId]` = {
#   "loopStartedAt": float (epoch seconds),
#   "lastRevision":  int,
# }
#
# We reset `loopStartedAt` to `now` whenever the group's playlist
# revision moves forward (so a new push restarts the loop in lockstep
# across every screen in the group). Persisted alongside _per_screen so
# the alignment survives Cloud Run redeploys.

_sync_groups: dict[str, dict] = {}

# v0.1.15: coordinated-start lookahead. When the loop epoch resets
# (new revision, fresh group), we anchor `loopStartedAt` to a moment
# in the near future rather than the current instant. That gives
# every screen in the group time to:
#   • Receive the next /api/state poll (cadence depends on pollMode —
#     fast=10 s, normal=60 s).
#   • See the bumped revision and the future epoch.
#   • Prepare ExoPlayer (queue media items, prepare(), seek to 0).
# When wall-clock reaches `loopStartedAt`, every prepared tablet is
# already sitting on frame 0 of item 0 and starts together.
#
# Previously the epoch was `now`. The first tablet to poll saw the
# new epoch and started immediately; the second tablet, polling a few
# seconds later, saw the same epoch but with N seconds already
# elapsed, so its first snap-on-transition was already mid-item. The
# new behaviour eliminates that staircase.
#
# 5 s is a balance: long enough for one slow-poll-mode tick (Fast is
# 10 s — but the staff "Calibrate / push" flow forces a refresh
# command so tablets re-poll immediately), short enough that a push
# still feels responsive in the CMS.
COORDINATED_START_DELAY_SEC = 5.0


def _save_sync_groups() -> None:
    """Persist _sync_groups. Call inside _STATE_LOCK after any mutation."""
    _atomic_write_json(SYNC_GROUPS_JSON, _sync_groups)


def _group_loop_epoch(items: list, group_id: str, current_revision: int, now: float) -> dict | None:
    """Return the group's loop anchor as `{groupId, loopStartedAtMs}` —
    nothing more. The tablet computes "which item am I on?" locally
    using this epoch + the item durations it already has.

    Lazily initialises the group record on first sight (loop anchored
    to `now` so the group starts immediately, no pause).

    **Does NOT reset the epoch based on `current_revision` changes.**
    Different members of the same group can carry different revision
    counters (the fan-out endpoint INCREMENTS each member rather than
    syncing them to a shared value, so two screens that joined the
    group at different times stay out of step forever). The old
    revision-based reset interpreted that as "the playlist just
    changed" on every poll and re-anchored the epoch to the future,
    so each tablet hit the coordinated-start pause on its own poll
    cadence — visible as both screens pausing at slightly different
    moments. Resets now happen explicitly via [_reset_group_loop_epoch]
    from the playlist push endpoint, which is the actual "the content
    for this group changed" signal.

    Caller must hold _STATE_LOCK."""
    if not items:
        return None
    group = _sync_groups.get(group_id)
    if group is None:
        # First time we've seen this group at all — start the loop
        # running from `now`. No coordinated-start delay: this branch
        # fires on lazy initialisation (e.g. first poll after a Cloud
        # Run cold start re-read state from disk and the group record
        # didn't make it through), not on a real content change.
        # Anchoring in the future here would cause an unnecessary
        # pause for tablets that have already been playing the loop.
        group = {
            "loopStartedAt": now,
            "lastRevision": current_revision,
        }
        _sync_groups[group_id] = group
        _save_sync_groups()
    return {
        "groupId":          group_id,
        "loopStartedAtMs":  int(float(group["loopStartedAt"]) * 1000),
    }


def _reset_group_loop_epoch(group_id: str, now: float) -> float:
    """Anchor the group's loop epoch a few seconds ahead (see
    _group_start_delay) so every member gets the new loop before it starts
    and they begin together. Called when the content for the group changes
    (a push) or an operator restarts the group, the only legitimate
    triggers for a reset. Returns the start time (epoch seconds).

    Caller must hold _STATE_LOCK."""
    starts_at = now + _group_start_delay(group_id, now)
    _sync_groups[group_id] = {
        "loopStartedAt": starts_at,
        # lastRevision kept for back-compat with on-disk records but
        # no longer used by the lookup path. Stored as 0 to make it
        # obvious in the JSON that revision tracking is dead code.
        "lastRevision": 0,
    }
    _save_sync_groups()
    return starts_at


# v0.2.25: the coordinated start used to be a flat 5 s, shorter than any
# screen's check-in, so after a push only the screens that happened to check
# in within 5 s started together. The rest kept playing the old playlist and
# then jumped in part-way through a video. Now the start waits for the
# slowest online member's check-in (plus a margin), capped so a push never
# feels stuck. Only for groups whose screens can all keep their old loop
# playing while they wait (web players, and Android from v0.2.25): a group
# with an older player keeps the 5 s.
COORDINATED_START_MAX_SEC = 20.0
# A web player in a sync group checks in at least every 15 s (app/tv/player.js).
WEB_SYNC_POLL_SEC = 15
# Android players from this version re-check their playlist as soon as a
# heartbeat reports a new revision, so they see a push within one heartbeat.
ANDROID_FAST_PICKUP_MIN_APP = "0.2.25"
ANDROID_HEARTBEAT_SEC = 10


def _holds_old_loop(meta: dict) -> bool:
    """Can this player keep its current loop playing until a later start?
    Older Android players can't: they freeze on the first frame of the new
    one for the whole wait, so a longer wait would be a longer freeze."""
    return (meta.get("appFlavor") == "web"
            or _version_tuple(meta.get("appVersion") or "0")
            >= _version_tuple(ANDROID_FAST_PICKUP_MIN_APP))


def _member_checkin_sec(meta: dict, st: dict) -> float:
    """How long a screen can take to notice a change to its playlist."""
    poll = _poll_interval_sec(st.get("pollMode"))
    if meta.get("appFlavor") == "web":
        return min(poll, WEB_SYNC_POLL_SEC)
    if _holds_old_loop(meta):
        return min(poll, ANDROID_HEARTBEAT_SEC)
    return poll


def _group_start_delay(group_id: str, now: float) -> float:
    """Seconds between a push and the group's coordinated start. Caller must
    hold _STATE_LOCK."""
    slowest = 0.0
    for d, st in _per_screen.items():
        if st.get("syncGroup") != group_id:
            continue
        meta = _screens.get(d) or {}
        _, online = _presence(meta.get("lastHeartbeat") or 0, st.get("pollMode"), now)
        if not online:
            continue
        if not _holds_old_loop(meta):
            # One older player in the group keeps the original 5 s for all.
            return COORDINATED_START_DELAY_SEC
        slowest = max(slowest, _member_checkin_sec(meta, st))
    return max(COORDINATED_START_DELAY_SEC, min(COORDINATED_START_MAX_SEC, slowest + 3.0))


def _own_items(device_id: str) -> list:
    """The screen's own playlist, not an event's or a content test's.
    Caller must hold _STATE_LOCK."""
    st = _per_screen.get(device_id) or {}
    ev = _event_holding(device_id)
    snap = (ev.get("snapshots") or {}).get(device_id) if ev else None
    real = snap or st.get("_previewSnapshot") or st
    return list(real.get("items") or [])


# v0.2.25: each player reports how its sync is going on every heartbeat, so
# the CMS can show whether a group is actually in step instead of guessing.
def _starts_in_sec(starts_ms) -> float | None:
    """Seconds until a coordinated start, for the CMS to count down."""
    if not starts_ms:
        return None
    return max(0.0, round(starts_ms / 1000 - time.time(), 1))


_SYNC_REPORT_INTS = ("anchorMs", "itemIndex", "positionMs", "driftMs", "offsetMs",
                     "rttMs", "samples", "seeks", "missing", "items",
                     "trimMs", "startLeadMs", "startErrMs")
_SYNC_REPORT_STRS = ("group", "itemId", "state", "measure")


def _clean_sync_report(raw) -> dict | None:
    """Keep only the known, sane fields of a player's sync report."""
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    for k in _SYNC_REPORT_INTS:
        v = raw.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1e15:
            continue
        out[k] = int(round(v))
    v = raw.get("speed")
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 10:
        out["speed"] = round(float(v), 3)
    for k in _SYNC_REPORT_STRS:
        v = raw.get(k)
        if isinstance(v, str) and v:
            out[k] = v[:120]
    out["receivedAt"] = time.time()
    return out


def _compute_playback(items: list, group_id: str, current_revision: int, now: float) -> dict | None:
    """Legacy: returns the same epoch info plus a server-computed
    `(item, position)` block for older tablets that haven't picked up
    the v0.1.12 client-side sync logic. Newer tablets read
    `loopStartedAtMs` directly and ignore everything else here."""
    epoch = _group_loop_epoch(items, group_id, current_revision, now)
    if epoch is None:
        return None
    # Coerce durations to a sensible default — 15 s for any item that's
    # missing durationSec keeps the loop math from blowing up.
    durations = [max(1.0, float(item.get("durationSec") or 15)) for item in items]
    total = sum(durations)
    if total <= 0:
        return None
    loop_started_at = epoch["loopStartedAtMs"] / 1000.0
    elapsed = max(0.0, now - loop_started_at)
    offset = elapsed % total
    cumulative = 0.0
    for i, dur in enumerate(durations):
        if offset < cumulative + dur:
            position_in_item = offset - cumulative
            return {
                **epoch,
                "itemId":           items[i].get("id"),
                "itemIndex":        i,
                "positionMs":       int(position_in_item * 1000),
                "itemStartedAtMs":  int((now - position_in_item) * 1000),
                "loopDurationSec":  total,
            }
        cumulative += dur
    return {
        **epoch,
        "itemId":           items[-1].get("id"),
        "itemIndex":        len(items) - 1,
        "positionMs":       int(durations[-1] * 1000) - 1,
        "itemStartedAtMs":  int((now - durations[-1]) * 1000),
        "loopDurationSec":  total,
    }


# Library cache. scan-videos.py writes app/components/library.json; we read
# it on demand and serve via /api/library so the tablet's staff overlay can
# list the same brands and videos as the CMS.
# Also indexed by Drive file ID so /media/<id> can answer size/mimetype
# requests without a redundant Drive API call (Drive throttles those
# aggressively when tablets + CMS all stream concurrently after a scan).
_LIBRARY_CACHE: dict = {"mtime": 0.0, "data": None, "by_drive_id": None, "checkedAt": 0.0, "gen": 0}

# How often to look at library.json for a newer version. On Cloud Run /data is
# a gcsfuse mount, where one look costs about 0.1 ms of the CMS's single CPU.
# Callers look videos up one at a time: /api/library once per video (screen
# copies, 04/12/2026) and /api/state once or twice per playlist item, so looking
# at the file on every call cost 3,148 looks per library request and pinned the
# CPU at 100%. Our own writes reset "mtime" to 0, which forces a look, so an
# edit still shows at once; this only delays a change made by something else.
_LIBRARY_RECHECK_SECS = 2.0


def _load_library() -> dict:
    """Cached library read. Re-loads only when the file's mtime bumps,
    and rebuilds the drive-id → entry index alongside the videos list.
    Looks at the file at most every _LIBRARY_RECHECK_SECS."""
    now = time.monotonic()
    if (_LIBRARY_CACHE["data"] is not None and _LIBRARY_CACHE["mtime"]
            and now - _LIBRARY_CACHE.get("checkedAt", 0.0) < _LIBRARY_RECHECK_SECS):
        return _LIBRARY_CACHE["data"]
    if not LIBRARY_JSON.is_file():
        return {"brands": [], "videos": []}
    mtime = LIBRARY_JSON.stat().st_mtime
    if _LIBRARY_CACHE["mtime"] != mtime or _LIBRARY_CACHE["data"] is None:
        with open(LIBRARY_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Build the drive-id index from `mediaUrl` (cloud-mode shape is
        # "/media/<drive_file_id>"). Skip filesystem-mode entries where
        # mediaUrl points at "/media/<brand>/<file.mp4>".
        index: dict[str, dict] = {}
        for v in data.get("videos") or []:
            url = v.get("mediaUrl") or ""
            if not url.startswith("/media/"):
                continue
            tail = url[len("/media/"):].strip("/")
            if "/" in tail:
                continue   # filesystem-shape URL, not a Drive ID
            if not tail:
                continue
            index[tail] = v
        _LIBRARY_CACHE["data"] = data
        _LIBRARY_CACHE["by_drive_id"] = index
        _LIBRARY_CACHE["mtime"] = mtime
        # Moves on every reload, so the built /api/library payload (see
        # _library_payload) knows the file changed, even within one second.
        _LIBRARY_CACHE["gen"] = _LIBRARY_CACHE.get("gen", 0) + 1
    _LIBRARY_CACHE["checkedAt"] = now
    return _LIBRARY_CACHE["data"]


def _library_lookup_by_drive_id(drive_file_id: str) -> dict | None:
    """Return the cached library entry for a Drive file ID, or None.
    Side-effect: ensures the library cache is warm."""
    _load_library()
    idx = _LIBRARY_CACHE.get("by_drive_id") or {}
    return idx.get(drive_file_id)


# v0.2.16: Content-Type by media extension. The Drive media proxy used to
# hard-code video/mp4 for every library-indexed file ("all our brand content
# is video") — but still images now flow through the same /media/<id> route,
# so a .jpg logo was being served as video/mp4. That broke direct browser
# preview and is just wrong; the tablet is unaffected (its image decoder
# sniffs the actual bytes). Map by extension instead, defaulting to mp4 so
# an unknown/extensionless file behaves exactly as before.
_MEDIA_CONTENT_TYPES = {
    ".mp4":  "video/mp4",
    ".mov":  "video/quicktime",
    ".jpg":  "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png":  "image/png",
    ".webp": "image/webp",
}


def _media_content_type(filename: str | None, fallback: str = "video/mp4") -> str:
    """Best-effort Content-Type from a filename's extension."""
    if filename:
        ext = os.path.splitext(filename)[1].lower()
        if ext in _MEDIA_CONTENT_TYPES:
            return _MEDIA_CONTENT_TYPES[ext]
    return fallback


def _library_lookup_by_id(video_id: str) -> dict | None:
    """Return the cached library entry for the synthetic video ID
    (e.g. "sonos-1"). Used to merge per-video flags (defaultUnmute,
    etc.) into per-screen pushed playlist items at /api/state time."""
    _load_library()
    data = _LIBRARY_CACHE.get("data") or {}
    for v in (data.get("videos") or []):
        if v.get("id") == video_id:
            return v
    return None


def _update_video_in_library(video_id: str, patch: dict) -> dict | None:
    """Mutate library.json in-place: find the video with matching id,
    apply patch (skipping None values), atomic-rewrite the file. Bumps
    the in-memory cache mtime sentinel so the next /api/library read
    re-loads from disk. Returns the updated entry, or None if id missing."""
    _load_library()
    data = _LIBRARY_CACHE.get("data") or {}
    target = None
    for v in (data.get("videos") or []):
        if v.get("id") == video_id:
            for key, value in patch.items():
                if value is None:
                    continue
                v[key] = value
            target = v
            break
    if target is None:
        return None
    LIBRARY_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIBRARY_JSON.with_suffix(LIBRARY_JSON.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(LIBRARY_JSON)
    # Force cache reload on next access.
    _LIBRARY_CACHE["mtime"] = 0.0
    return dict(target)


# ── Splash registry ──────────────────────────────────────────────────
# Folders on Drive named `Splash - <Brand>` or `Splash - <Concept>`. The
# server scans for the first MP4 in each on startup and exposes them via
# `/api/splashes`. Resolution: concept overrides brand; brand picked by
# city (NYC/ROM/TOR → tm:rw, LDN/BER → Smartech).
SPLASH_FOLDERS = [
    # (kind, name, folder_name)
    ("brand",   "tmrw",       "Splash - tmrw"),
    ("brand",   "smartech",   "Splash - Smartech"),
    # v0.1.81: "tmrw" as a selectable *concept* (not just a brand), backed by
    # the same "Splash - tmrw" folder — so a screen whose concept is "tmrw"
    # resolves to the tm:rw splash directly (concept beats city). Sharing the
    # folder means an uploaded tm:rw splash propagates to both brand:tmrw and
    # concept:tmrw (see _apply_uploaded_splashes sibling-key logic).
    ("concept", "tmrw",       "Splash - tmrw"),
    ("concept", "Smartech",   "Splash - Smartech"),
    ("concept", "Bikeshop",   "Splash - Bike Shop"),
    ("concept", "7EVN",       "Splash - 7EVN"),
    ("concept", "Playhouse",  "Splash - Playhouse"),
    ("concept", "Sanctuary",  "Splash - Sanctuary"),
    ("concept", "The Track",  "Splash - The Track"),
    ("concept", "Cornershop", "Splash - Cornershop"),
    ("concept", "tm:rw Cafe", "Splash - tm-rw Cafe"),
]

# Reverse maps so a CMS-uploaded splash for one (kind, name) propagates to
# every registry key backed by the same Drive folder — e.g. brand:smartech
# and concept:Smartech both use "Splash - Smartech", so an upload to either
# updates both (and thus screens keyed by city-brand OR by concept).
_splash_folder_by_target = {(k, n): fn for (k, n, fn) in SPLASH_FOLDERS}
_splash_keys_by_folder: dict = {}
for _sk, _sn, _sfn in SPLASH_FOLDERS:
    _splash_keys_by_folder.setdefault(_sfn, []).append((_sk, _sn))

# Default city → brand mapping. NYC and ROM run tm:rw; LDN and BER run
# Smartech. Editable at runtime via /api/splashes/mapping.
DEFAULT_CITY_BRAND: dict = {
    "NYC": "tmrw",
    "ROM": "tmrw",
    "LDN": "smartech",
    "BER": "smartech",
    "TOR": "tmrw",    # v0.2.24: Holt Renfrew Yorkdale
}

_splash_registry: dict = {}     # key "brand:tmrw" / "concept:7EVN" -> meta
_city_brand: dict = {}          # mutable copy of DEFAULT_CITY_BRAND

# v0.1.84: device-token auth for the tablet's own self-edit calls.
# SELF_EDIT_ACTIONS are the actions a tablet performs on its OWN screen with
# no CMS login (staff overlay playlist editor, audio/poll/sync toggles). An
# authenticated CMS caller is always permission-checked instead (so a
# read-only viewer can't push via this path). A cookieless caller must present
# the screen's deviceSecret (issued at /register). ENFORCE flips grace→required
# once the fleet is on the APK that sends the header — until then a pre-secret
# tablet (no header) is grace-allowed (and logged); a *wrong* secret is always
# rejected.
SELF_EDIT_ACTIONS = (
    "playlist", "mix-splash", "product-card", "tap-next", "progress-bar", "audio",
    "poll-mode", "low-data-mode", "sync-group", "display-mode", "rotation",
)
ENFORCE_DEVICE_SECRET = os.environ.get("SCREENS_ENFORCE_DEVICE_SECRET", "0") == "1"

# Phone setup. A tablet on its first-run setup screen asks for a short code
# and shows it as a QR. Someone signed in to the CMS scans it, picks the store
# and screen name on their phone, and the tablet collects that and carries on
# exactly as if the form had been filled in on the tablet. Codes live in
# memory only: they last 30 minutes, the CMS runs as a single instance, and a
# restart just means the tablet asks for a new code. Nothing here writes to
# disk on the poll path (/data is gcsfuse, and a write per poll would hit
# GCS's per-object rate limit); the only save is the one _save_screens() when
# a setup completes.
#
# Built for slow store Wi-Fi: the tablet long-polls (the server holds its
# request until the phone finishes or SETUP_POLL_HOLD_SEC passes), so it makes
# a couple of tiny requests a minute and hears about the setup at once. The
# phone page is a few KB of plain HTML with its data inline, not the CMS app.
SETUP_CODE_TTL_SEC = 30 * 60
SETUP_DONE_KEEP_SEC = 10 * 60      # a finished setup waits this long for the tablet
SETUP_POLL_HOLD_SEC = 20           # under the player's 30 s read timeout
SETUP_MAX_HELD_POLLS = 8           # beyond this, answer at once (keeps request slots free)
_SETUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I: read off a screen
_SETUP_CODE_LEN = 6
_SETUP_FIELDS = ("region", "city", "storeId", "concept", "floor", "table", "screenCode")
_setup_codes: dict[str, dict] = {}   # code -> {deviceId, createdAt, expiresAt, location?, doneAt?, doneBy?}
_SETUP_LOCK = threading.Lock()
_SETUP_COND = threading.Condition(_SETUP_LOCK)   # notified when a setup completes
_setup_held = {"polls": 0}         # long-polls currently being held

# Built-in locations, for the phone-setup page (which doesn't load the CMS
# app). Mirrors LOCATION_TAXONOMY in app/components/data.jsx and
# LocationTaxonomy.kt in the player: keep the three in step. CMS-added stores
# and offices come from _custom_stores.
BUILTIN_CITIES = (
    ("NYC", "USA"), ("LDN", "UK"), ("BER", "EU"), ("ROM", "EU"),
    ("TOR", "CANADA"), ("GLB", "GLOBAL"),
)
BUILTIN_STORES = (
    {"id": "tmrw-times-square",   "name": "tm:rw Times Square",            "city": "NYC"},
    {"id": "smartech-selfridges", "name": "Smartech · Selfridges LDN",     "city": "LDN"},
    {"id": "smartech-kadewe",     "name": "Smartech · KaDeWe",             "city": "BER"},
    {"id": "tmrw-rinascente",     "name": "tm:rw · La Rinascente",         "city": "ROM"},
    {"id": "tmrw-holt-yorkdale",  "name": "tm:rw · Holt Renfrew Yorkdale", "city": "TOR"},
    {"id": "events",              "name": "Events",                        "city": "GLB"},
    {"id": "test",                "name": "Test",                          "city": "GLB"},
)
BUILTIN_CONCEPTS = ("tmrw", "Smartech", "Playhouse", "Sanctuary", "Bikeshop",
                    "The Track", "7EVN", "Cornershop", "tm:rw Cafe")
BUILTIN_FLOORS = ("GF", "MEZ", "TF")
BUILTIN_TABLES = ("GF.A", "MEZ.A", "TF.A", "GF.B")   # "<floor>.<letter>"
MULTI_CONCEPT_CITIES = ("NYC", "LDN")                 # concept only asked for here
FLOOR_CITIES = ("NYC",)                               # floor/table only asked for here


def _setup_prune(now: float) -> None:
    """Drop expired codes. Caller holds _SETUP_LOCK."""
    for code in [c for c, e in _setup_codes.items() if e["expiresAt"] <= now]:
        _setup_codes.pop(code, None)


def _setup_code_for_device(device_id: str, now: float) -> tuple[str, dict]:
    """The device's live code, or a fresh one. Caller holds _SETUP_LOCK."""
    for code, entry in _setup_codes.items():
        if entry["deviceId"] == device_id:
            return code, entry
    while True:
        code = "".join(secrets.choice(_SETUP_ALPHABET) for _ in range(_SETUP_CODE_LEN))
        if code not in _setup_codes:
            break
    entry = {"deviceId": device_id, "createdAt": now, "expiresAt": now + SETUP_CODE_TTL_SEC}
    _setup_codes[code] = entry
    return code, entry


def _normalise_setup_code(raw: str) -> str:
    """Accept 'abc-123', ' ABC123 ' etc. as typed on a phone."""
    return re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()


def _clean_setup_location(body: dict) -> tuple[dict | None, str | None]:
    """Validate a phone-setup location. Returns (location, error)."""
    loc: dict = {}
    for f in _SETUP_FIELDS:
        v = body.get(f)
        if v is None:
            continue
        if not isinstance(v, str):
            return None, f"{f} must be a string"
        v = v.strip()
        if len(v) > (40 if f == "screenCode" else 80):
            return None, f"{f} is too long"
        if v:
            loc[f] = v
    for f in ("region", "city", "storeId", "screenCode"):
        if f not in loc:
            return None, f"{f} is required"
    return loc, None


def _setup_taxonomy() -> dict:
    """Everything the phone page needs to draw the location form."""
    builtin_ids = {st["id"] for st in BUILTIN_STORES}
    with _STATE_LOCK:
        custom = [
            {"id": c.get("id"), "name": c.get("name") or c.get("id"),
             "city": c.get("city") or "GLB", "kind": c.get("kind") or "retail"}
            for c in _custom_stores.values()
            if c.get("id") and c.get("id") not in builtin_ids
        ]
    return {
        "cities":   [{"code": c, "region": r} for c, r in BUILTIN_CITIES],
        "stores":   [dict(st, kind="retail") for st in BUILTIN_STORES]
                    + sorted(custom, key=lambda c: c["name"].lower()),
        "concepts": list(BUILTIN_CONCEPTS),
        "floors":   list(BUILTIN_FLOORS),
        "tables":   list(BUILTIN_TABLES),
        "multiConceptCities": list(MULTI_CONCEPT_CITIES),
        "floorCities": list(FLOOR_CITIES),
    }


def _setup_info(code: str) -> dict | None:
    """What the phone shows for a code: which tablet it is (so you can check
    it's the one in front of you) and the screen names already used at each
    store, for a duplicate warning. None for an unknown or expired code."""
    now = time.time()
    with _SETUP_LOCK:
        _setup_prune(now)
        entry = dict(_setup_codes.get(code) or {})
    if not entry:
        return None
    device_id = entry["deviceId"]
    taken: dict[str, set] = {}
    with _STATE_LOCK:
        s = dict(_screens.get(device_id) or {})
        for other_id, other in _screens.items():
            if other_id == device_id:
                continue
            oloc = other.get("location") or {}
            if oloc.get("storeId") and oloc.get("screenCode"):
                taken.setdefault(oloc["storeId"], set()).add(oloc["screenCode"])
    last = s.get("lastHeartbeat") or 0
    return {
        "code":      code,
        "deviceId":  device_id,     # so the phone page can open the screen in the CMS
        "status":    "done" if entry.get("location") else "waiting",
        "expiresIn": int(entry["expiresAt"] - now),
        "doneBy":    entry.get("doneBy"),
        "location":  entry.get("location"),
        "screen": {
            "deviceModel":  s.get("deviceModel"),
            "appVersion":   s.get("appVersion"),
            "appFlavor":    s.get("appFlavor"),
            "screenWidth":  s.get("screenWidth"),
            "screenHeight": s.get("screenHeight"),
            "orientation":  s.get("orientation"),
            "online":       bool(last) and (now - last) < 120,
        },
        "takenCodes": {k: sorted(v) for k, v in taken.items()},
    }


# v0.1.85: offline-screen alerting. When a screen that was online drops offline
# past a grace window it's logged to the activity feed and (if a webhook is
# configured) pushed to Slack/Discord/Mattermost; a recovery notice fires when
# it comes back. Webhook is optional — unset means activity-log only.
ALERT_WEBHOOK = os.environ.get("SCREENS_ALERT_WEBHOOK", "").strip()
try:
    ALERT_OFFLINE_AFTER_SEC = int(os.environ.get("SCREENS_ALERT_OFFLINE_AFTER_SEC", "300"))
except ValueError:
    ALERT_OFFLINE_AFTER_SEC = 300
_alerted_offline: set[str] = set()   # deviceIds we've already flagged as down
_ever_online: set[str] = set()       # deviceIds seen online at least once this run
# v0.2.13: Slack alerts are collapsed into ONE summary per day (at
# ALERT_DIGEST_HOUR_UTC, server/UTC time) instead of a webhook post per
# offline/recovery transition — flapping store wifi (PH.* etc.) was spamming
# the channel. The activity feed still records every transition live; only the
# webhook is batched. Buffers are in-memory (reset on redeploy — losing a day's
# batched events on a rare restart is acceptable for non-critical alerts).
try:
    ALERT_DIGEST_HOUR_UTC = int(os.environ.get("SCREENS_ALERT_DIGEST_HOUR_UTC", "8"))
except ValueError:
    ALERT_DIGEST_HOUR_UTC = 8
_digest_downs: dict[str, dict] = {}   # deviceId -> {"label": str, "count": int}
_digest_ups: dict[str, dict] = {}     # deviceId -> {"label": str, "count": int}
_digest_last_date: str | None = None  # UTC date the daily digest last fired
# v0.1.58: integration secrets, {name: {value, updatedAt, updatedBy}}.
# Currently holds the Brand Asset Manager API key; structured as a dict
# so adding more keys later doesn't require an endpoint change. Only the
# Owner can read or write this map.
_secrets: dict = {}
# Whitelist of accepted secret slugs + their human labels (used in
# activity-log lines). Endpoints 404 for any name not in this map so a
# typo or crafted URL can't be used to fish around the secrets file.
_INTEGRATION_SECRETS: dict[str, str] = {
    "brandApiKey": "Brand Asset Manager API key",
}

# v0.1.59: tm:rw index API — Brand Asset Manager backend. Override with
# SCREENS_BRAND_API_BASE for staging. The /me endpoint is the canonical
# "is this key valid" check (the publicly-reachable /health probe only
# tells us the server is up, not whether we can authenticate).
BRAND_API_BASE = os.environ.get(
    "SCREENS_BRAND_API_BASE",
    # v0.1.64: tm:rw index redeployed to a new Cloud Run revision URL.
    # The old "-6dgw63xeaa-" host still answers (slightly stale) but is
    # being retired. Override with SCREENS_BRAND_API_BASE if it moves
    # again.
    "https://tmrw-index-api-izdr7go5hq-nw.a.run.app",
).rstrip("/")

# ── Library sync (scan-videos.py runner) ────────────────────────────
# The CMS doesn't keep its own copy of any video — `/media/...` streams
# them in place from the local Drive Desktop sync at
# `G:\Shared drives\Smartech\Screens\Brand Content`. The "Drive sync"
# UI re-runs scan-videos.py to refresh `library.json` (titles, brands,
# durations, dimensions). Auto-runs once a day in a background thread.

import subprocess

_SYNC_LOCK = threading.RLock()
_sync_state: dict = {
    "lastRunAt":       None,    # epoch seconds of the last scan completion
    "lastSuccess":     None,    # bool
    "lastCount":       None,    # int videos
    "lastError":       None,    # error string when lastSuccess=False
    "running":         False,
    "progressCurrent": None,    # int — folders processed so far this run
    "progressTotal":   None,    # int — total folders in this run
    "progressLabel":   None,    # str — current brand folder name
    # 18/12/2026: one-brand refreshes asked for while a scan was running.
    # They run straight after it, in order, instead of being dropped.
    "queuedBrands":    [],
}

_PROGRESS_RE = re.compile(r"^PROGRESS:\s+(\d+)/(\d+)\s+(.*)$")


def _library_digest() -> str | None:
    """Hash of library.json's bytes (None if unreadable). A forced scan
    rewrites the file even when nothing changed, so compare content."""
    import hashlib
    try:
        return hashlib.sha1(LIBRARY_JSON.read_bytes()).hexdigest()
    except OSError:
        return None


def run_library_scan(force_full: bool = False, only_brand: str | None = None,
                     auto: bool = False) -> dict:
    """Run a library scan now, or queue it (see _run_library_scan_once).

    18/12/2026: a one-brand refresh (`only_brand`) asked for while another
    scan is running is queued and runs as soon as that scan ends, so
    "Refresh folder" and "Look again now" are never silently dropped. The
    hand-over keeps `running` true throughout, so a page waiting for the
    refresh can't mistake the end of the first scan for its own. Any other
    scan asked for while one is running is skipped, as before.

    Returns the result of the scan this call asked for, or
    {"ok": True, "queued": True} when it was queued."""
    with _SYNC_LOCK:
        if _sync_state["running"]:
            if only_brand:
                queue = _sync_state["queuedBrands"]
                if only_brand.lower() not in {b.lower() for b in queue}:
                    queue.append(only_brand)
                print(f"[sync] run_library_scan: busy, queued folder refresh {only_brand!r}",
                      file=sys.stderr, flush=True)
                return {"ok": True, "queued": True}
            print("[sync] run_library_scan: already running — skip", file=sys.stderr, flush=True)
            return {"ok": False, "error": "already running"}
        _sync_state["running"] = True
    result, next_brand = _run_library_scan_once(force_full, only_brand, auto)
    while next_brand:
        _, next_brand = _run_library_scan_once(True, next_brand, False)
    return result


def _end_scan_locked() -> str | None:
    """Call with _SYNC_LOCK held when a scan ends. Hands over to the next
    queued one-brand refresh (returning its brand, `running` stays true)
    or marks the scanner idle (returning None)."""
    _sync_state["progressCurrent"] = None
    _sync_state["progressTotal"] = None
    _sync_state["progressLabel"] = None
    queue = _sync_state["queuedBrands"]
    if queue:
        return queue.pop(0)
    _sync_state["running"] = False
    return None


def _run_library_scan_once(force_full: bool, only_brand: str | None,
                           auto: bool) -> tuple[dict, str | None]:
    """Synchronously re-run scan-videos.py. Streams progress lines into
    _sync_state so the Drive Sync UI can render a live count.

    v0.2.27: `auto=True` is the 10-minute background check. It only adds
    an activity-feed line when the library actually changed (or the first
    time it fails), so the feed isn't a "sync complete" every 10 minutes.

    v0.1.46: pass `force_full=True` from manual "Sync now" requests so
    the change-token short-circuit in scan-videos.py is bypassed.
    Auto-sync (daily timer + initial-on-empty) defaults to False — if
    Drive reports zero changes since the last cursor, the scan exits
    in ~1 s without re-walking the inventory.

    v0.1.68: pass `only_brand` to re-scan just one brand folder and
    merge it into the existing library (CMS "Refresh this folder").

    The caller has set `running`. Returns (result, the next queued brand
    to refresh or None); see run_library_scan.
    """
    with _SYNC_LOCK:
        _sync_state["progressCurrent"] = None
        _sync_state["progressTotal"] = None
        _sync_state["progressLabel"] = None
        failed_before = _sync_state["lastSuccess"] is False
    digest_before = _library_digest()
    tail: list[str] = []        # last few lines for error reporting
    ended = False               # _end_scan_locked has run for this scan
    next_brand: str | None = None
    try:
        scan_script = PROJECT / "scan-videos.py"
        print(f"[sync] launching {scan_script} (force_full={force_full}, only_brand={only_brand!r})", file=sys.stderr, flush=True)
        env = os.environ.copy()
        if force_full:
            env["SCREENS_FORCE_FULL_SCAN"] = "1"
        if only_brand:
            env["SCREENS_SCAN_ONLY_BRAND"] = only_brand
        proc = subprocess.Popen(
            [sys.executable, "-u", str(scan_script)],   # -u = unbuffered stdout
            cwd=str(PROJECT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,                                  # line-buffered
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        print(f"[sync] scan-videos.py subprocess started (pid={proc.pid})", file=sys.stderr, flush=True)
        assert proc.stdout is not None

        # Watchdog: forcibly kill the subprocess if it goes too long
        # without emitting *any* line. Drive API hangs do happen
        # (network blip, paged listing on a huge folder), and without
        # this the for-loop below would block forever and the
        # _sync_state["running"] flag would stay True indefinitely.
        def _watchdog():
            deadline = time.time() + 900   # 15 min total budget
            while proc.poll() is None and time.time() < deadline:
                time.sleep(15)
            if proc.poll() is None:
                print(f"[sync] watchdog: subprocess pid={proc.pid} exceeded 15m budget — killing", file=sys.stderr, flush=True)
                try: proc.kill()
                except Exception: pass
        threading.Thread(target=_watchdog, daemon=True).start()

        last_progress_at = time.time()
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            m = _PROGRESS_RE.match(line)
            if m:
                with _SYNC_LOCK:
                    _sync_state["progressCurrent"] = int(m.group(1))
                    _sync_state["progressTotal"] = int(m.group(2))
                    _sync_state["progressLabel"] = m.group(3)
                # Mirror PROGRESS lines too — but only every 20 brands
                # so the log stream doesn't get spammed. Lets us see
                # forward motion in Cloud Run during a long scan.
                cur = int(m.group(1))
                if cur == 1 or cur % 20 == 0 or cur == int(m.group(2)):
                    print(f"[sync] progress: {cur}/{m.group(2)} ({m.group(3)})", file=sys.stderr, flush=True)
                last_progress_at = time.time()
                continue
            # Keep a rolling tail of regular log lines so we can surface
            # the script's stderr if something goes wrong AND echo each
            # line to our own stderr so it shows up in Cloud Run logs
            # while the scan is running.
            tail.append(line)
            if len(tail) > 30:
                tail.pop(0)
            print(f"[sync] {line}", file=sys.stderr, flush=True)
        proc.wait(timeout=60)   # subprocess.stdout already exhausted; this is just the reap
        ok = proc.returncode == 0
        print(f"[sync] subprocess exited rc={proc.returncode}", file=sys.stderr, flush=True)

        count = None
        if ok:
            try:
                with open(LIBRARY_JSON, "r", encoding="utf-8") as f:
                    count = len(json.load(f).get("videos", []))
            except Exception:
                count = None
            _LIBRARY_CACHE["mtime"] = 0.0    # force reload on next /api/library

        err = None if ok else "\n".join(tail[-15:]) or f"scan failed (exit {proc.returncode})"

        with _SYNC_LOCK:
            _sync_state["lastRunAt"] = time.time()
            _sync_state["lastSuccess"] = ok
            _sync_state["lastCount"] = count
            _sync_state["lastError"] = err
            next_brand = _end_scan_locked()
            ended = True
        changed = _library_digest() != digest_before
        if ok:
            print(f"[sync] scan-videos.py OK - {count} videos"
                  f"{'' if changed else ' (no change)'}", file=sys.stderr)
            if not auto or changed:
                _log_activity(
                    kind="sync",
                    text=(f"Drive sync complete · {count} video{'' if count == 1 else 's'}" if not auto
                          else f"New or changed files picked up from Drive · {count} video{'' if count == 1 else 's'}"),
                    icon="sync",
                    tone="ok",
                )
        else:
            print(f"[sync] scan-videos.py FAILED - exit {proc.returncode}", file=sys.stderr)
            if not auto or not failed_before:
                _log_activity(
                    kind="sync",
                    text=f"Drive sync failed (exit {proc.returncode})",
                    icon="warning",
                    tone="err",
                )
        return {"ok": ok, "count": count, "error": err}, next_brand
    except Exception as e:
        with _SYNC_LOCK:
            _sync_state["lastSuccess"] = False
            _sync_state["lastError"] = str(e)
            _sync_state["lastRunAt"] = time.time()
            if not ended:
                next_brand = _end_scan_locked()
        _log_activity(
            kind="sync",
            text=f"Drive sync errored: {e}",
            icon="warning",
            tone="err",
        )
        return {"ok": False, "error": str(e)}, next_brand


def _trigger_initial_sync_if_needed() -> None:
    """Fire one library scan in the background if the cached file is
    missing or empty. The CMS shows "no content" until library.json
    has videos in it — without this, a fresh container shows nothing
    until the 10-minute background check first runs.

    Cheap to call: a few stat() calls + maybe a JSON parse.
    """
    needs_sync = False
    try:
        if not LIBRARY_JSON.is_file():
            needs_sync = True
        else:
            data = json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
            if not data.get("videos"):
                needs_sync = True
    except Exception as e:
        print(f"[sync] initial-check failed, will sync: {e}", file=sys.stderr)
        needs_sync = True
    if not needs_sync:
        print(f"[sync] library already populated ({LIBRARY_JSON}) — skipping initial sync", file=sys.stderr)
        return
    print(f"[sync] library empty at boot — kicking off initial sync", file=sys.stderr)
    threading.Thread(target=run_library_scan, daemon=True).start()


LIBRARY_POLL_SEC = max(60, int(os.environ.get("SCREENS_LIBRARY_POLL_SEC") or 600))


def library_sync_loop() -> None:
    """v0.2.27: check Drive for new or changed files every 10 minutes
    (SCREENS_LIBRARY_POLL_SEC), so a video dropped into a brand folder
    reaches the library without anyone pressing Refresh. Most checks end
    in about a second: the scan asks Drive what changed since its last
    cursor and stops unless a video, still or folder did. Once a day it
    re-scans everything anyway, as a safety net for anything the change
    feed missed. Was a scan every 24 hours. Runs in a daemon thread."""
    last_full = time.time()
    while True:
        time.sleep(LIBRARY_POLL_SEC)
        full = time.time() - last_full >= 24 * 60 * 60
        try:
            res = run_library_scan(force_full=full, auto=True)
            if full and res.get("ok"):
                last_full = time.time()
        except Exception as e:
            print(f"[sync] background check failed: {e}", file=sys.stderr)


def _build_splash_registry() -> None:
    """Scan SPLASH_DIR for the configured folders and pick a landscape
    splash plus an optional portrait splash so the server can serve the
    right aspect per screen orientation (see [resolve_splash_for]).

    Matching is by TOP-LEVEL filename — the only level the Drive hydrator
    pulls (`_hydrate_splashes_from_drive` doesn't recurse), so portrait
    variants must live alongside the landscape file, not in a subfolder:
      • a name containing "portrait"  → the portrait variant
      • a name containing "landscape" → the explicit landscape pick
      • neither marker                → largest top-level file is landscape
        (legacy single-splash behaviour; portrait stays absent and
        portrait screens fall back to the landscape file)
    Files under Old/Compressed/NoLogo/Portrait subfolders stay ignored."""
    skip_segments = ("/old/", "/compressed/", "/nologo/", "/portrait/")

    def _url_for(f) -> str:
        rel_path = f.relative_to(SPLASH_DIR)
        base = "/splash/" + "/".join(urllib.parse.quote(p) for p in rel_path.parts)
        # Cache-bust on file size so that *replacing* a splash (same filename,
        # new content) changes the URL — the tablet keys its splash cache off
        # the URL, so without this a content update to an existing file would
        # never reach screens that already cached the old bytes. Size is stable
        # across Drive re-hydrations for unchanged content (mtime is not).
        try:
            return f"{base}?v={f.stat().st_size}"
        except OSError:
            return base

    def _by_size(ps):
        return sorted(ps, key=lambda p: p.stat().st_size, reverse=True)

    out: dict = {}
    for kind, name, folder_name in SPLASH_FOLDERS:
        folder = SPLASH_DIR / folder_name
        if not folder.is_dir():
            continue
        candidates = []
        for ext in ("*.mp4", "*.mov"):
            for f in folder.rglob(ext):
                rel = str(f).lower().replace("\\", "/")
                if any(seg in rel for seg in skip_segments):
                    continue
                candidates.append(f)
        if not candidates:
            continue
        # Prefer files at the top level of the folder; fall back to deepest
        # filesystem find.
        pool = [c for c in candidates if c.parent == folder] or candidates
        portrait_pool = [c for c in pool if "portrait" in c.stem.lower()]
        landscape_pool = [c for c in pool if c not in portrait_pool]
        explicit_ls = [c for c in landscape_pool if "landscape" in c.stem.lower()]
        # Explicit "landscape" name wins; else largest non-portrait; else
        # largest of anything (degenerate all-portrait folder).
        ls_ranked = _by_size(explicit_ls) or _by_size(landscape_pool) or _by_size(pool)
        chosen = ls_ranked[0]
        meta = {
            "kind":     kind,
            "name":     name,
            "filename": chosen.name,
            "url":      _url_for(chosen),
            "sizeMb":   round(chosen.stat().st_size / (1024 * 1024), 1),
        }
        portrait_ranked = _by_size(portrait_pool)
        if portrait_ranked:
            p = portrait_ranked[0]
            meta["filenamePortrait"] = p.name
            meta["urlPortrait"]      = _url_for(p)
            meta["sizePortraitMb"]   = round(p.stat().st_size / (1024 * 1024), 1)
        out[f"{kind}:{name}"] = meta
    _splash_registry.clear()
    _splash_registry.update(out)
    _city_brand.clear()
    _city_brand.update(DEFAULT_CITY_BRAND)
    # Overlay any CMS-uploaded splashes on top of the Drive-scanned set.
    _apply_uploaded_splashes()


def _apply_uploaded_splashes() -> None:
    """Overlay CMS-uploaded splashes (under SPLASH_UPLOADS_DIR) on top of
    the Drive-scanned registry. An uploaded file wins *per orientation* —
    an orientation without an upload keeps whatever the Drive scan found.
    Idempotent; called at the end of _build_splash_registry and again after
    each upload so the change is live on the next screen poll."""
    root = SPLASH_UPLOADS_DIR
    if not root.is_dir():
        return

    def _uploaded_url(f) -> str:
        rel = f.relative_to(UPLOADS_DIR)
        base = "/uploaded/" + "/".join(urllib.parse.quote(p) for p in rel.parts)
        try:
            return f"{base}?v={f.stat().st_size}"
        except OSError:
            return base

    for sub in sorted(root.iterdir()):
        if not sub.is_dir():
            continue
        meta_file = sub / "meta.json"
        if not meta_file.is_file():
            continue
        try:
            info = json.loads(meta_file.read_text(encoding="utf-8"))
            kind = str(info["kind"]); name = str(info["name"])
        except Exception:
            continue

        def _find(orient: str):
            for f in sorted(sub.glob(f"{orient}.*")):
                if f.is_file() and f.suffix.lower() in (".mp4", ".mov"):
                    return f
            return None

        ls = _find("landscape")
        pt = _find("portrait")
        if not (ls or pt):
            continue
        # Apply to every registry key backed by the same Drive folder, so an
        # upload for brand "smartech" also lands on concept "Smartech" (both
        # back "Splash - Smartech"). resolve_splash_for checks concept before
        # brand, so without this a brand upload would miss concept screens.
        folder = _splash_folder_by_target.get((kind, name))
        sibling_keys = (_splash_keys_by_folder.get(folder)
                        if folder else None) or [(kind, name)]
        for sk, sn in sibling_keys:
            reg_key = f"{sk}:{sn}"
            meta = dict(_splash_registry.get(reg_key) or {"kind": sk, "name": sn})
            if ls:
                meta["url"]      = _uploaded_url(ls)
                meta["filename"] = ls.name
                meta["sizeMb"]   = round(ls.stat().st_size / (1024 * 1024), 1)
                meta["uploadedLandscape"] = True
            if pt:
                meta["urlPortrait"]      = _uploaded_url(pt)
                meta["filenamePortrait"] = pt.name
                meta["sizePortraitMb"]   = round(pt.stat().st_size / (1024 * 1024), 1)
                meta["uploadedPortrait"] = True
            meta["source"] = "upload"
            _splash_registry[reg_key] = meta


# Cached Drive folder name lookup. The /api/library/info endpoint shows
# the brand-content folder's display name in the Drive Sync settings
# card, but Drive's files().get() call costs a quota unit per request —
# the UI polls library/info every 2-30s, so we cache the resolved name
# in module state and re-fetch only on miss / failure.
_drive_folder_name_cache: dict[str, str | None] = {}


def _drive_folder_name_cached(folder_id: str) -> str | None:
    """Resolve a Drive folder ID to its human-readable name, with cache.

    Returns the cached name if known, otherwise hits the Drive API and
    stores the result. Failures cache `None` so we don't keep retrying
    a broken lookup on every poll — set _drive_folder_name_cache to
    {} explicitly to force a refresh.
    """
    if folder_id in _drive_folder_name_cache:
        return _drive_folder_name_cache[folder_id]
    if drive_client is None:
        _drive_folder_name_cache[folder_id] = None
        return None
    try:
        meta = drive_client.get_metadata(folder_id)
        name = meta.get("name")
        _drive_folder_name_cache[folder_id] = name
        return name
    except Exception as e:
        print(f"[drive] folder-name lookup failed for {folder_id}: {e}", file=sys.stderr)
        _drive_folder_name_cache[folder_id] = None
        return None


def _hydrate_splashes_from_drive() -> Path | None:
    """If we're in Drive cloud mode, download splash files into a local
    cache once at boot. Returns the cache directory, which the caller
    points SPLASH_DIR at so the existing filesystem-based registry-build
    logic walks the cache as if it were the local Drive mount.

    Why bake them in via cache rather than streaming on demand:
      • Splashes are small (1–80 MB total across all brands/concepts).
      • They're hit on every screen, every loop — streaming through
        Drive on every request would be wasteful and rate-limited.
      • Once cached they "live in the system" — `/splash/<file>` is
        served from local disk with full Range support, identical to
        baked-into-image performance.

    Cache layout mirrors the upstream Drive structure:
        <cache_dir>/Splash - tmrw/tmrw_logoanimation.mp4
        <cache_dir>/Splash - Smartech/Smartech_vid4web.mp4
        ...

    Errors here don't crash the server — splashes will just be missing
    until the next restart.
    """
    if drive_client is None or not drive_client.is_configured():
        return None
    splash_root_id = os.environ.get("SCREENS_DRIVE_SPLASHES_ID")
    if not splash_root_id:
        return None

    # /tmp on Cloud Run is a tmpfs (in-memory). For a few dozen MB of
    # splash MP4s that's fine and survives the lifetime of the instance.
    cache_dir = Path("/tmp/screens-splash-cache")
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"[splash] couldn't create cache dir: {e}", file=sys.stderr)
        return None

    # Names of the splash subfolders we care about, from SPLASH_FOLDERS.
    wanted = {f[2] for f in SPLASH_FOLDERS}

    try:
        subfolders = drive_client.list_subfolders(splash_root_id)
    except Exception as e:
        print(f"[splash] Drive listSubfolders failed: {e}", file=sys.stderr)
        return None

    cached_count = 0
    for folder in subfolders:
        if folder["name"] not in wanted:
            continue
        local_subdir = cache_dir / folder["name"]
        local_subdir.mkdir(exist_ok=True)
        try:
            files = drive_client.list_files_in(folder["id"])
        except Exception as e:
            print(f"[splash] list {folder['name']} failed: {e}", file=sys.stderr)
            continue
        for f in files:
            if f.get("mimeType") == "application/vnd.google-apps.folder":
                continue
            name = f.get("name", "")
            if not (name.lower().endswith(".mp4") or name.lower().endswith(".mov")):
                continue
            local_path = local_subdir / name
            # Skip if already cached this run (idempotent restart).
            expected_size = int(f.get("size", "0") or 0)
            if local_path.is_file() and (
                expected_size == 0 or local_path.stat().st_size == expected_size
            ):
                cached_count += 1
                continue
            # Download. Buffered through drive_client.stream_file —
            # acceptable for splash-sized files; brand content goes
            # through a different streaming path.
            try:
                with open(local_path, "wb") as out:
                    for status, _, _, _, chunk in drive_client.stream_file(f["id"]):
                        if status >= 400:
                            raise RuntimeError(f"HTTP {status}")
                        out.write(chunk)
                cached_count += 1
                print(f"[splash] cached {folder['name']}/{name}", flush=True)
            except Exception as e:
                print(f"[splash] download {name} failed: {e}", file=sys.stderr)
                # Leave a partial file alone — next boot will retry.

    if cached_count == 0:
        print("[splash] no splashes cached from Drive", file=sys.stderr)
        return None
    return cache_dir


def resolve_splash_for(
    city: str | None,
    concept: str | None,
    orientation: str | None = None,
) -> dict | None:
    """Return splash meta for a screen at (city, concept). Concept overrides
    brand. When the screen reports a portrait orientation and the resolved
    splash has a portrait variant, returns a shallow copy whose `url`/`sizeMb`
    point at the portrait file — so callers that just read `url` transparently
    get the right aspect. `variant` records which file was served."""
    m = None
    if concept:
        m = _splash_registry.get(f"concept:{concept}")
    if m is None and city:
        brand = _city_brand.get(city)
        if brand:
            m = _splash_registry.get(f"brand:{brand}")
    if m is None:
        return None
    if (orientation or "").upper().startswith("PORT") and m.get("urlPortrait"):
        m = {
            **m,
            "url":     m["urlPortrait"],
            "sizeMb":  m.get("sizePortraitMb", m.get("sizeMb")),
            "variant": "portrait",
        }
    return m


def lan_ip() -> str:
    """Best-guess LAN IP — the address that would reach 8.8.8.8."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


# Paths under /tv/ that are files, so a missing one 404s instead of getting
# the player page (see Handler.translate_path).
_TV_ASSET_RE = re.compile(r"\.(?:js|css|map|png|jpe?g|gif|svg|ico|json|txt|html?|webmanifest|mp4|webm)$", re.I)


class Handler(http.server.SimpleHTTPRequestHandler):
    """Routes / under app/ and /media/ under the Drive's Brand Content folder."""

    # `directory=` on the constructor is honoured by Python's stdlib but we want
    # a per-request decision, so we override translate_path entirely.
    def translate_path(self, path: str) -> str:
        # Strip query / fragment, then percent-decode.
        path = path.split("?", 1)[0].split("#", 1)[0]
        path = urllib.parse.unquote(path)
        path = path.lstrip("/")

        if path.startswith("media/"):
            sub = path[len("media/") :]
            full = (MEDIA_DIR / sub).resolve()
            try:
                full.relative_to(MEDIA_DIR)
            except ValueError:
                return str(MEDIA_DIR)
            return str(full)

        if path.startswith("splash/"):
            sub = path[len("splash/"):]
            full = (SPLASH_DIR / sub).resolve()
            try:
                full.relative_to(SPLASH_DIR)
            except ValueError:
                return str(SPLASH_DIR)
            return str(full)

        if path.startswith("brand/"):
            sub = path[len("brand/"):]
            full = (BRAND_DIR / sub).resolve()
            try:
                full.relative_to(BRAND_DIR)
            except ValueError:
                return str(BRAND_DIR)
            return str(full)

        # v0.1.20: serve CMS-uploaded videos. Same range-streaming
        # path as /media; just a different root because UPLOADS_DIR
        # lives on the writable FUSE mount whereas MEDIA_DIR points
        # at the read-only Drive folder. Library entries created by
        # the upload endpoint set `mediaUrl: "/uploaded/<file>"`, so
        # the player follows that path to here.
        if path.startswith("uploaded/"):
            sub = path[len("uploaded/"):]
            full = (UPLOADS_DIR / sub).resolve()
            try:
                full.relative_to(UPLOADS_DIR)
            except ValueError:
                return str(UPLOADS_DIR)
            return str(full)

        if not path:
            return str(APP_DIR / "index.html")
        # SECURITY: contain the SPA-fallback path inside APP_DIR. This override
        # replaces the stdlib translate_path (which normalises away `..`), so
        # without this guard a request like `/..%2f..%2fdata/secrets.json`
        # decodes to `../../data/secrets.json` and `resolve()` escapes APP_DIR,
        # serving the auth DB / integration secrets / source. Mirror the
        # containment the media/splash/brand/uploaded branches already do.
        full = (APP_DIR / path).resolve()
        try:
            full.relative_to(APP_DIR)
        except ValueError:
            return str(APP_DIR / "index.html")
        # Samsung web player short addresses: /tv/holt/L1 is the player page,
        # which reads the store and screen from the path. Typed on a TV
        # remote, so no ?, & or = to hunt for. Real files under /tv/ (and
        # any missing asset like a .js) are served or 404 as normal.
        if (path.startswith("tv/") and not full.exists()
                and not _TV_ASSET_RE.search(path)):
            return str(APP_DIR / "tv" / "index.html")
        return str(full)

    # ── /media/ gets range support; /api/ goes to JSON handlers ──

    def _short_host_redirect(self) -> bool:
        """On SCREENS_SHORT_HOST only the public download routes are served
        (GET/HEAD of _SHORT_HOST_PATHS, any case). Anything else goes to the
        same path and query on the main host from SCREENS_PUBLIC_URL, because
        Google sign-in and the session cookie only work there: 301 for GET/HEAD, 308 for other methods so
        the method and body survive. True when the request was answered."""
        short = _short_host()
        if not short:
            return False
        host = (self.headers.get("Host") or "").strip().lower().split(":", 1)[0]
        if host != short:
            return False
        path = self.path.split("?", 1)[0].rstrip("/").lower()
        if self.command in ("GET", "HEAD") and path in _SHORT_HOST_PATHS:
            return False
        m_main = re.match(r"^(https?://[^/]+)", (auth.PUBLIC_URL or "").strip())
        if not m_main or _public_host() == short:
            return False          # nowhere else to send it: serve as normal
        self.send_response(301 if self.command in ("GET", "HEAD") else 308)
        self.send_header("Location", m_main.group(1) + (self.path if self.path.startswith("/") else "/"))
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    def do_GET(self) -> None:
        if self._short_host_redirect():
            return
        if self.path.startswith("/api/"):
            self._serve_api_get()
            return
        if (self.path.startswith("/media/")
                or self.path.startswith("/splash/")
                or self.path.startswith("/uploaded/")):
            self._serve_media(head_only=False)
            return
        # /apk      — modern build (the everyday one)
        # /apk/legacy — legacy build for Android 6/7 boxes
        # Convenience routes so the user can give someone the URL
        # "https://screens.smartechworld.com/apk" and the download
        # starts immediately. No CMS page renders first; we go
        # straight to the proxy. Works on networks that block
        # GitHub's CDN host directly.
        raw_path = self.path.split("?", 1)[0].rstrip("/")
        # v0.1.92: guided brand experiences. Public + read-only: the tablet
        # fetches the HTML once and caches it locally (same deal as /media
        # videos), so this must not sit behind a CMS session.
        if raw_path.startswith("/interactive/"):
            self._serve_interactive(raw_path); return
        # Matched in any case: tablet keyboards often capitalise the first
        # letter ("/D", "/Apk"), and these are typed by hand.
        low_path = raw_path.lower()
        if low_path == "/apk":
            self._serve_release_download("modern"); return
        if low_path == "/apk/legacy":
            self._serve_release_download("legacy"); return
        if low_path == "/apk/modern":
            self._serve_release_download("modern"); return
        # tm:rw Screens for Windows: /download/windows is the page to install
        # a PC from and /win the newest installer, which it links to.
        # /win/latest.json is the PCs' overnight update check and
        # /win/download/<version> the installer that check points at.
        if low_path == WIN_DOWNLOAD_PAGE_PATH:
            self._serve_win_download_page(); return
        if low_path == "/win":
            self._serve_win_download(None); return
        if low_path == "/win/latest.json":
            self._serve_win_manifest(); return
        m_win = re.match(r"^/win/download/(\d+\.\d+\.\d+)$", low_path)
        if m_win:
            self._serve_win_download(m_win.group(1)); return
        # Public, no-sign-in landing page for installing / re-installing the
        # player APK. The point: hand someone (or a tablet's own browser) a
        # single short URL — screens.smartechworld.com/d — where they pick
        # modern vs legacy, see the current version, and can re-tap to
        # re-trigger a download when the in-app updater stalls. /download
        # and /install are kept for links already out there.
        if low_path in _DOWNLOAD_PAGE_PATHS:
            self._serve_download_page(); return
        # Phone setup: the QR on a new tablet's setup screen points here. A
        # few KB of plain HTML with its data inline (see _serve_setup_page),
        # not the CMS app, so it opens quickly on a phone with a weak signal.
        m_setup = re.match(r"^/setup(?:/([A-Za-z0-9-]{1,16}))?$", raw_path)
        if m_setup:
            self._serve_setup_page(_normalise_setup_code(m_setup.group(1) or "")); return
        # Times Square billboard: the page SEDNA Creator plays. Public, but
        # only at the private link (see billboard.py); anything else is 404.
        if raw_path.startswith("/billboard/"):
            self._serve_billboard_page(raw_path[len("/billboard/"):]); return
        # A video filmed in store, from a brand's proof of play report. Public,
        # but only at the video's own random link.
        m_proof = re.match(r"^/proof/([0-9a-f]{32})\.(mp4|jpg)$", raw_path)
        if m_proof:
            self._serve_ads_proof_link(m_proof.group(1), m_proof.group(2)); return
        super().do_GET()

    def do_HEAD(self) -> None:
        if self._short_host_redirect():
            return
        if (self.path.startswith("/media/")
                or self.path.startswith("/splash/")
                or self.path.startswith("/uploaded/")):
            self._serve_media(head_only=True)
            return
        super().do_HEAD()

    def do_POST(self) -> None:
        if self._short_host_redirect():
            return
        # v0.1.20: multipart upload bypasses _serve_api_post because that
        # path eagerly reads the whole body as JSON. Routed here as the
        # only multipart endpoint so we don't have to teach the JSON
        # reader to peek at Content-Type.
        if self.path.split("?", 1)[0] == "/api/library/upload":
            self._serve_api_library_upload()
            return
        m_chunk = re.match(r"^/api/library/upload-chunks/([0-9a-f]{16})(/complete)?$", self.path.split("?", 1)[0])
        if m_chunk:
            self._serve_api_library_upload_chunk(m_chunk.group(1), bool(m_chunk.group(2)))
            return
        if self.path.split("?", 1)[0] == "/api/splashes/upload":
            self._serve_api_splash_upload()
            return
        if self.path.split("?", 1)[0] == "/api/experiences/upload":
            self._serve_api_experience_upload()
            return
        m_bw = re.match(r"^/api/billboard/watcher/([A-Za-z0-9_-]{16,64})/(report|shot)$", self.path.split("?", 1)[0])
        if m_bw:
            if m_bw.group(2) == "shot":
                self._serve_billboard_watch_shot(m_bw.group(1))
            else:
                self._serve_billboard_watch_report(m_bw.group(1))
            return
        if self.path.split("?", 1)[0] == "/api/console/screenshot":
            self._serve_console_screenshot_upload()
            return
        if self.path.split("?", 1)[0] == "/api/ads/photos":
            self._serve_ads_photo()
            return
        m_up = re.match(r"^/api/ads/videos/uploads/([0-9a-f]{16})$", self.path.split("?", 1)[0])
        if m_up:
            self._serve_ads_video_piece(m_up.group(1))
            return
        m_bb = re.match(r"^/api/billboard/([A-Za-z0-9_-]{16,64})/report$", self.path.split("?", 1)[0])
        if m_bb:
            self._serve_billboard_report(m_bb.group(1))
            return
        if self.path.startswith("/api/"):
            self._serve_api_post()
            return
        self.send_error(405)

    def do_PATCH(self) -> None:
        if self._short_host_redirect():
            return
        if self.path.startswith("/api/"):
            self._serve_api_patch()
            return
        self.send_error(405)

    def do_DELETE(self) -> None:
        if self._short_host_redirect():
            return
        if self.path.startswith("/api/"):
            self._serve_api_delete()
            return
        self.send_error(405)

    def do_OPTIONS(self) -> None:
        # Permissive CORS — browser preflights for /api/push from the CMS,
        # and the tablet cares less but it doesn't hurt.
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    def end_headers(self) -> None:
        # v0.1.76: force browsers to revalidate the SPA's static assets
        # (index.html / *.jsx / *.js / *.css) on every load. They previously
        # carried no Cache-Control, so a CMS deploy kept showing a stale
        # cached page (and "fixes don't show up") until a manual hard-refresh.
        # `no-cache` = "always revalidate" — the stdlib file handler answers
        # If-Modified-Since with a 304 when unchanged, so this is cheap; on a
        # deploy the file mtime changes and the browser gets fresh content.
        # API responses set their own Cache-Control (no-store) and media /
        # uploads / splash / apk are served by dedicated handlers, so scope
        # this to the static-file paths only.
        p = self.path.split("?", 1)[0]
        if not (
            p.startswith("/api/") or p.startswith("/media/")
            or p.startswith("/splash/") or p.startswith("/uploaded/")
            or p.startswith("/brand/") or p.startswith("/apk")
        ):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    # ── API handlers ──────────────────────────────────────────────

    def _cors_headers(self) -> None:
        # Allow-Credentials must be set for cookie-bearing fetches from the
        # CMS to work, and that requires a specific origin (not "*").
        # Same-origin requests (CMS served from this server) hit the
        # fallback "*" path and don't need credentials anyway.
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Credentials", "true")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    # v0.2.3: typographic characters that show up in our own operator-facing
    # error messages. Folded to ASCII rather than replaced with "?" so the
    # message still reads properly in the CMS.
    _REASON_ASCII_FOLD = str.maketrans({
        "—": "-", "–": "-", "‘": "'", "’": "'",
        "“": '"', "”": '"', "…": "...", " ": " ",
    })

    def send_error(self, code, message=None, explain=None):
        """Keep non-latin-1 text out of the HTTP status line.

        `http.server` drops `message` straight into the status line and encodes
        that line as **latin-1**. A single character outside that range raises
        UnicodeEncodeError *while the response is half-written*: the handler
        thread dies, Cloud Run sees a malformed HTTP response and kills the
        **instance**, and because this service runs minScale=maxScale=1 there is
        no second instance to take over — the entire CMS goes down until it is
        redeployed, and does not recover on its own.

        That is not hypothetical. An **em dash in our own upload-rejection
        message** ("references something off-device — an external src/href")
        took production offline every single time an operator uploaded an
        experience that failed validation. The status line is a place for a
        short ASCII reason, and nothing else.

        So: fold typography to ASCII, flatten newlines (which would also break
        the status line, or worse, inject headers), and move the full original
        text to `explain`, which lands in the response BODY — built via
        `error_message_format` and encoded UTF-8, so it can safely carry
        anything. The CMS reads its message out of that body (see
        `uploadExperience` in ui.jsx), so operators still get the real reason.

        Applied here, on the Handler, rather than at each call site: there are
        ~18 `send_error` calls that interpolate a filename, brand, Drive error
        or validation message, any of which can carry a non-ASCII character. A
        guard at the boundary can't be forgotten by the next one.
        """
        if message is not None:
            flat = " ".join(str(message).split())          # no CR/LF/tabs
            safe = (flat.translate(self._REASON_ASCII_FOLD)
                        .encode("ascii", "replace").decode("ascii"))
            if explain is None and safe != flat:
                explain = flat                             # true text -> body
            message = safe
        super().send_error(code, message, explain)

    def _client_ip(self) -> str:
        """The caller's address. Behind Cloud Run the socket peer is Google's
        front end, so take the first X-Forwarded-For hop."""
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd or (self.client_address[0] if self.client_address else "")

    def _send_json(
        self,
        payload: dict,
        status: int = 200,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self._send_json_body(json.dumps(payload).encode("utf-8"), None, status, extra_headers)

    def _send_json_body(
        self,
        body: bytes,
        gzipped: bytes | None = None,
        status: int = 200,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        """Send JSON that's already serialised. `gzipped` is the same body
        already compressed (the built library keeps one), else it's done here."""
        # v0.1.20: gzip JSON responses over ~4 KB when the client
        # accepts it. The /api/library response is the biggest by far
        # (~450 kB raw on a typical fleet) and was the slow path the
        # CMS noticed after a Drive sync or upload — every poll
        # downloaded the full payload over the wire. gzip cuts that
        # to ~80 kB. Smaller responses skip compression because the
        # CPU + header overhead isn't worth it.
        accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = len(body) > 4096 and "gzip" in accept_enc
        if use_gzip:
            if gzipped is None:
                import gzip as _gzip
                gzipped = _gzip.compress(body, compresslevel=5)
            body = gzipped
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or []):
            self.send_header(name, value)
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    # ── Auth helpers ────────────────────────────────────────────────
    # Cached on the handler instance so multiple route checks per request
    # don't re-hit the DB. Set on first call to _current_user().

    def _current_user(self) -> dict | None:
        cached = getattr(self, "_user_cache", "MISS")
        if cached != "MISS":
            return cached
        token = auth.session_token_from_cookie_header(self.headers.get("Cookie"))
        user = auth.current_user_for_token(token)
        self._user_cache = user
        return user

    def _require_perm(self, perm: str) -> dict | None:
        """Return the current user if they have `perm`. Otherwise send the
        appropriate error and return None — the caller must early-return."""
        user = self._current_user()
        if user is None:
            self._send_json({"error": "unauthenticated"}, status=401)
            return None
        if not auth.has_permission(user, perm):
            self._send_json({"error": "forbidden", "need": perm}, status=403)
            return None
        return user

    def _console_actor(self, *, people_only: bool = False) -> str | None:
        """Who is using a PC's remote console: a CMS user with console.use
        (Owner, Super Admin) or, unless people_only, the operator key sent as
        "Authorization: Bearer <key>". Sends 401/403 and returns None otherwise."""
        authz = self.headers.get("Authorization") or ""
        if not people_only and OPERATOR_KEY and authz.startswith("Bearer "):
            if hmac.compare_digest(authz[7:].strip().encode("utf-8"), OPERATOR_KEY.encode("utf-8")):
                return "Operator key"
            self._send_json({"error": "bad_operator_key"}, status=401)
            return None
        user = self._require_perm("console.use")
        if user is None:
            return None
        return user.get("display_name") or user.get("email") or "?"

    def _console_known(self, device_id: str) -> bool:
        """True for a registered screen; otherwise sends 404."""
        with _STATE_LOCK:
            known = device_id in _screens
        if not known:
            self._send_json({"error": "unknown_screen"}, status=404)
        return known

    def _serve_console_screenshot_upload(self) -> None:
        """POST /api/console/screenshot?deviceId=<id>: a JPEG from the PC's app
        while someone has the Console panel open. Only the newest is kept, in
        memory. 409 tells the app the panel has closed."""
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        device_id = (params.get("deviceId") or [""])[0]
        key = self.headers.get("X-Console-Key") or ""
        length = int(self.headers.get("Content-Length") or 0)
        if not device_id or not pc_console.valid_key(key):
            self._send_json({"error": "bad_request"}, status=400); return
        if length <= 0 or length > pc_console.SHOT_MAX_BYTES:
            self._send_json({"error": "bad_size"}, status=413); return
        data = self.rfile.read(length)
        if not pc_console.is_jpeg(data):
            self._send_json({"error": "not_jpeg"}, status=400); return
        why = _console.screenshot(device_id, key, data)
        if why == "not_paired":
            self._send_json({"error": "not_paired"}, status=403); return
        if why == "closed":
            self._send_json({"error": "closed"}, status=409); return
        self._send_json({"ok": True})

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            # strict=False accepts raw newlines/tabs inside strings. The
            # player hand-builds its /api/logs + /api/crashes JSON and only
            # escapes \ and ", so a warning carrying a stack trace arrives
            # with literal newlines. Strict parsing 400'd it, and the tablet
            # retried that same batch forever, shipping nothing after it.
            return json.loads(raw.decode("utf-8"), strict=False)
        except Exception:
            return {}

    # ── v0.1.20: in-CMS video upload ─────────────────────────────────
    # Cap on the multipart body size. 1 GiB is enough for any single
    # video any tablet can usefully play (15 s loops aren't 1 GiB).
    # Above this we 413 instead of trying to read the body into RAM —
    # Cloud Run's per-instance memory ceiling is 4 GiB and we share
    # it with library cache + state JSON + Python overhead.
    _UPLOAD_MAX_BYTES = 1024 * 1024 * 1024

    def _serve_api_experience_upload(self) -> None:
        """POST /api/experiences/upload — multipart/form-data:
          file   the .html bytes (required)
          name   human-readable label (optional; defaults to the filename)
          brand  brand id/label (optional)

        Admin+ only: an experience is arbitrary HTML+JS rendered fullscreen on
        a customer-facing screen, a far bigger blast radius than a video.

        The upload is REJECTED unless the page is fully self-contained (no
        external scripts/styles/images/fonts/fetches) — that's what lets the
        tablet cache one file and keep running with no network. Stored in the
        persistent uploads bucket, so it needs no deploy and survives redeploys.
        """
        if self._require_perm("experiences.edit") is None:
            return

        ctype = self.headers.get("Content-Type", "")
        if not ctype.lower().startswith("multipart/form-data"):
            self.send_error(415, "Expected multipart/form-data"); return
        boundary = None
        for piece in ctype.split(";"):
            piece = piece.strip()
            if piece.lower().startswith("boundary="):
                boundary = piece[len("boundary="):].strip().strip('"')
                break
        if not boundary:
            self.send_error(400, "Missing multipart boundary"); return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.send_error(411, "Content-Length required"); return
        if length <= 0:
            self.send_error(411, "Content-Length required"); return
        if length > _EXPERIENCE_MAX_BYTES * 2:      # generous multipart overhead
            self.send_error(413, "Body too large"); return

        raw = self.rfile.read(length)
        try:
            parts = _parse_multipart(raw, boundary.encode("ascii"))
        except Exception as exc:
            self.send_error(400, f"Bad multipart body: {exc}"); return

        file_part = next((p for p in parts if p["name"] == "file" and p.get("filename")), None)

        def _field(field_name: str, default: str = "") -> str:
            return next((p["data"].decode("utf-8", "replace").strip()
                         for p in parts if p["name"] == field_name), default)

        if file_part is None or not file_part.get("data"):
            self.send_error(400, "Missing 'file' field"); return
        text, err = _validate_experience_html(file_part["data"])
        if err:
            # 422: the request is well-formed, the *content* is unusable.
            self.send_error(422, err); return

        orig = file_part.get("filename") or "experience.html"
        stem = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(orig).stem).strip("-").lower()[:48] or "experience"
        name = (_field("name") or Path(orig).stem).strip()[:80]
        brand = _field("brand").strip()[:60] or None

        EXPERIENCE_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        with _STATE_LOCK:
            taken = {e.get("id") for e in _experiences}
        # Vendored names are reachable on the same route, so avoid colliding
        # with them too — first match wins in _serve_interactive.
        taken |= {p.stem for p in INTERACTIVE_DIR.glob("*.html")}
        exp_id = stem
        n = 2
        while exp_id in taken:
            exp_id = f"{stem}-{n}"; n += 1
        filename = f"{exp_id}.html"
        try:
            (EXPERIENCE_UPLOADS_DIR / filename).write_text(text, encoding="utf-8")
        except OSError as e:
            print(f"[experiences] write failed: {e}", file=sys.stderr)
            self.send_error(500, "Could not save the experience"); return

        user = self._current_user() or {}
        entry = {
            "id": exp_id,
            "name": name or exp_id,
            "brand": brand,
            "filename": filename,
            "sizeBytes": len(file_part["data"]),
            # Epoch ms, matching how the rest of the state stores timestamps —
            # avoids pulling datetime in just for this.
            "uploadedAt": int(time.time() * 1000),
            "uploadedBy": user.get("email") or user.get("name"),
        }
        with _STATE_LOCK:
            _experiences.append(entry)
            _save_experiences()
        # v0.2.6: flag CSS the oldest screens can't render. NOT a rejection —
        # a modern-only fleet can use modern CSS, and it isn't the server's
        # place to veto a brand's design. But these break SILENTLY on a Chrome
        # 83 box (rule dropped, no error anywhere), so the alternative to saying
        # it here is finding out from a shop floor. Logged as well as returned,
        # so it's on the record even if nobody reads the toast.
        warnings = _legacy_css_warnings(text)
        _log_activity(
            kind="library",
            text=f"Uploaded guided experience “{entry['name']}”"
                 + (f" — {len(warnings)} legacy-screen warning"
                    f"{'' if len(warnings) == 1 else 's'}" if warnings else ""),
            icon="upload",
        )
        if warnings:
            print(f"[experiences] {filename} legacy warnings: " + " | ".join(warnings),
                  file=sys.stderr)
        self._send_json({
            "ok": True,
            "experience": {**entry, "url": _experience_public_url(filename), "builtin": False},
            "warnings": warnings,
            "legacyChrome": LEGACY_WEBVIEW_CHROME,
        })

    def _serve_api_library_upload(self) -> None:
        """POST /api/library/upload — multipart/form-data with fields:
          file        the video bytes (required)
          brand       brand id, e.g. "sonos" (required)
          title       human-readable name (optional, defaults to filename)
          product     sub-category within the brand (optional)
          durationSec int — caller can pass it if known (optional;
                      defaults to 15 s as a sensible signage loop)
          compress    "1" to run the shared video recipe first (optional;
                      the Events splash uploader sets it)
          orientation "landscape"/"portrait": the splash slot it's for, which
                      forces the recipe's frame (optional)

        Writes the file to UPLOADS_DIR/<safe>.<ext>, appends an entry
        to library.json, returns the new entry. Without `compress` there's
        no transcoding: the uploaded file is what plays back.
        """
        # v0.1.86: uploading a single asset is a content-EDIT action, not a
        # Drive-SYNC action. It was gated on "library.sync" (owner/super_admin/
        # admin only), so the `manager`, `user` and `brand_partner` roles saw
        # the Upload button but got a 403 — "users can't upload." Gate on
        # "library.edit" (everyone except read-only viewers) to match; the
        # heavy global Drive-sync trigger keeps its stricter library.sync.
        if self._require_perm("library.edit") is None:
            return

        ctype = self.headers.get("Content-Type", "")
        if not ctype.lower().startswith("multipart/form-data"):
            self.send_error(415, "Expected multipart/form-data"); return
        # Extract boundary. RFC 2046 allows boundary= with or without quotes.
        boundary = None
        for piece in ctype.split(";"):
            piece = piece.strip()
            if piece.lower().startswith("boundary="):
                boundary = piece[len("boundary="):].strip().strip('"')
                break
        if not boundary:
            self.send_error(400, "Missing multipart boundary"); return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.send_error(411, "Content-Length required"); return
        if length <= 0:
            self.send_error(411, "Content-Length required"); return
        if length > self._UPLOAD_MAX_BYTES:
            self.send_error(413, f"Body too large (cap {self._UPLOAD_MAX_BYTES} bytes)"); return

        # Read the full body. Multipart parsing on a stream is doable
        # but the boundary-detection state machine adds 80+ lines for
        # marginal benefit — we already cap at 1 GiB and Cloud Run has
        # 4 GiB. Keep it simple.
        raw = self.rfile.read(length)
        try:
            parts = _parse_multipart(raw, boundary.encode("ascii"))
        except Exception as exc:
            self.send_error(400, f"Bad multipart body: {exc}"); return

        # Pull out the fields we care about.
        file_part = next((p for p in parts if p["name"] == "file" and p.get("filename")), None)
        brand = next((p["data"].decode("utf-8", "replace").strip()
                      for p in parts if p["name"] == "brand"), "")
        title = next((p["data"].decode("utf-8", "replace").strip()
                      for p in parts if p["name"] == "title"), "")
        product = next((p["data"].decode("utf-8", "replace").strip()
                        for p in parts if p["name"] == "product"), "")
        duration_raw = next((p["data"].decode("utf-8", "replace").strip()
                             for p in parts if p["name"] == "durationSec"), "")
        # v0.2.20: opt-in compression (the Events splash uploader sets it).
        # Off by default so big library uploads don't tie up the instance.
        want_compress = next((p["data"].decode("utf-8", "replace").strip()
                              for p in parts if p["name"] == "compress"), "") in ("1", "true")
        # Optional: the splash slot this upload is for ("landscape"/"portrait"),
        # so compression makes it that frame. Library uploads leave it out.
        orientation = next((p["data"].decode("utf-8", "replace").strip()
                            for p in parts if p["name"] == "orientation"), "")

        if file_part is None:
            self.send_error(400, "Missing 'file' field"); return
        if not brand:
            self.send_error(400, "Missing 'brand' field"); return
        part_ctype = (file_part.get("content_type") or "").lower()
        orig_name = file_part.get("filename") or "upload.mp4"
        file_bytes = file_part["data"]
        # The raw body and the parsed parts are each a full copy of the
        # video. Drop them before the encode so it isn't three copies deep.
        del raw, parts, file_part
        self._library_upload_finish(file_bytes, orig_name, part_ctype, brand, title,
                                    product, duration_raw, want_compress, orientation)

    def _library_upload_finish(self, file_bytes: bytes, orig_name: str, part_ctype: str,
                               brand: str, title: str, product: str,
                               duration_raw: str, want_compress: bool,
                               orientation: str = "") -> None:
        """Validate one uploaded file and store it (or queue its compress job).
        Shared by the one-request multipart upload and the chunked one."""
        # Light mime sniff — Content-Type from the form is taken as
        # best-effort. If absent or wrong, fall back to extension.
        # v0.2.20: stills (jpg/png/webp) are accepted too.
        ext = os.path.splitext(orig_name)[1].lower().lstrip(".") or "mp4"
        is_image = ext in _UPLOAD_IMAGE_EXTS
        if ext not in {"mp4", "mov", "m4v", "webm", "mkv"} and not is_image:
            self.send_error(415, f"Unsupported file extension: .{ext}"); return
        # Don't let a stray text/* or application/* through — they
        # won't play on the tablet and only waste storage.
        if part_ctype and not (
            part_ctype.startswith("image/" if is_image else "video/")
            or part_ctype == "application/octet-stream"
        ):
            self.send_error(415, f"Unsupported content type: {part_ctype}"); return

        duration_sec = _UPLOAD_IMAGE_DWELL_SEC if is_image else 15
        if duration_raw:
            try:
                duration_sec = max(1, min(600, int(float(duration_raw))))
            except ValueError:
                pass

        # Default title from filename stem if blank.
        if not title:
            title = os.path.splitext(orig_name)[0]
        # Slug for the on-disk filename — predictable, URL-safe, no
        # spaces. The library `id` is just `upload-<timestamp>` so
        # IDs never collide with Drive-synced or seeded entries.
        ts_ms = int(time.time() * 1000)
        meta = {
            "video_id":       f"upload-{ts_ms}",
            "slug":           _slug(title) or ("image" if is_image else "video"),
            "title":          title,
            "brand":          brand,
            "product":        product,
            "duration_sec":   duration_sec,
            "duration_given": bool(duration_raw),
            "is_image":       is_image,
            # Only used to pick the compression frame; not stored.
            "orientation":    orientation if orientation in ("landscape", "portrait") else None,
        }

        if want_compress:
            # v0.2.20: compress in the background and hand back a job id the
            # page polls for progress (GET /api/library/upload-jobs/<id>).
            job_id = _start_upload_job(file_bytes, ext, meta)
            self._send_json({"ok": True, "jobId": job_id}, status=202)
            return
        entry = _store_library_upload(file_bytes, ext, meta)
        self._send_json({"ok": True, "video": entry, "compression": None})

    def _serve_api_library_upload_chunk(self, sid: str, complete: bool) -> None:
        """v0.2.20: chunked upload, for files over Cloud Run's 32 MiB request
        cap (its front end answers 413 before the request reaches us).
          POST /api/library/upload-chunks/<sid>?index=N   raw bytes of chunk N
          POST /api/library/upload-chunks/<sid>/complete  JSON {size, filename,
               contentType, brand, title?, product?, durationSec?, compress?,
               orientation?}
        The client picks <sid> (16 hex). Chunks must arrive in order; resending
        the last one is a no-op, so a retried chunk is safe. Complete hands
        the file to the same finish step as a one-request upload."""
        import tempfile
        user = self._require_perm("library.edit")
        if user is None:
            return
        owner = user.get("id") or user.get("email")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.send_error(411, "Content-Length required"); return
        if length < 0 or length > _CHUNK_MAX_BYTES:
            self.send_error(413, f"Chunk too large (cap {_CHUNK_MAX_BYTES} bytes)"); return
        body = self.rfile.read(length) if length else b""

        if complete:
            try:
                fields = json.loads(body or b"{}")
            except ValueError:
                self.send_error(400, "Expected JSON"); return
            with _CHUNK_LOCK:
                sess = _CHUNK_SESSIONS.get(sid)
                if sess is not None and sess["owner"] == owner:
                    _CHUNK_SESSIONS.pop(sid, None)
            if sess is None or sess["owner"] != owner:
                self._send_json({"error": "not_found", "detail": "That upload expired. Try again."}, status=404); return
            try:
                if int(fields.get("size") or -1) != sess["size"]:
                    self._send_json({"error": "incomplete", "detail": "Part of the file didn't arrive. Try again."}, status=400); return
                data = sess["path"].read_bytes()
            finally:
                sess["path"].unlink(missing_ok=True)
            brand = str(fields.get("brand") or "").strip()
            if not brand:
                self.send_error(400, "Missing 'brand' field"); return
            self._library_upload_finish(
                data, str(fields.get("filename") or "upload.mp4"),
                str(fields.get("contentType") or "").lower(), brand,
                str(fields.get("title") or "").strip(), str(fields.get("product") or "").strip(),
                str(fields.get("durationSec") or "").strip(), bool(fields.get("compress")),
                str(fields.get("orientation") or "").strip(),
            )
            return

        try:
            index = int((urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("index") or ["-1"])[0])
        except ValueError:
            index = -1
        with _CHUNK_LOCK:
            now = time.time()
            sess = _CHUNK_SESSIONS.get(sid)
            if sess is None:
                if index != 0:
                    self._send_json({"error": "not_found", "detail": "That upload expired. Try again."}, status=404); return
                for stale_id in [k for k, v in _CHUNK_SESSIONS.items() if now - v["touched"] > _CHUNK_SESSION_TTL_SEC]:
                    _CHUNK_SESSIONS.pop(stale_id)["path"].unlink(missing_ok=True)
                sess = {"owner": owner, "next": 0, "size": 0, "touched": now,
                        "path": Path(tempfile.gettempdir()) / f"chunked-{sid}.part"}
                sess["path"].write_bytes(b"")
                _CHUNK_SESSIONS[sid] = sess
            if sess["owner"] != owner:
                self._send_json({"error": "forbidden"}, status=403); return
            if index == sess["next"] - 1:
                self._send_json({"ok": True, "received": sess["size"]}); return   # a retry
            if index != sess["next"]:
                self._send_json({"error": "out_of_order", "expected": sess["next"]}, status=409); return
            if sess["size"] + len(body) > _CHUNKED_UPLOAD_MAX_BYTES:
                _CHUNK_SESSIONS.pop(sid)["path"].unlink(missing_ok=True)
                self._send_json({"error": "too_large",
                                 "detail": f"That file is over {_CHUNKED_UPLOAD_MAX_BYTES // (1024 * 1024)} MB."}, status=413); return
            with open(sess["path"], "ab") as fh:
                fh.write(body)
            sess["next"] += 1
            sess["size"] += len(body)
            sess["touched"] = now
            received = sess["size"]
        self._send_json({"ok": True, "received": received})

    def _serve_api_splash_upload(self) -> None:
        """POST /api/splashes/upload — multipart/form-data with fields:
          file         splash video bytes (required, .mp4/.mov)
          kind         "brand" | "concept" (optional, default "brand")
          name         splash name matching a known SPLASH_FOLDERS entry
                       (e.g. "smartech", "tmrw", "Smartech")
          orientation  "landscape" | "portrait" (required)

        Writes the file to SPLASH_UPLOADS_DIR/<key>/<orientation>.<ext> on
        the persistent uploads mount, records a meta.json, then overlays it
        on the live splash registry. Screens pick it up on their next poll
        (the URL is cache-busted on size). A CMS upload overrides the Drive
        splash for that orientation only. Routed straight from do_POST so it
        bypasses the JSON body reader, same as the library upload."""
        if self._require_perm("settings.edit") is None:
            return
        ctype = self.headers.get("Content-Type", "")
        if not ctype.lower().startswith("multipart/form-data"):
            self.send_error(415, "Expected multipart/form-data"); return
        boundary = None
        for piece in ctype.split(";"):
            piece = piece.strip()
            if piece.lower().startswith("boundary="):
                boundary = piece[len("boundary="):].strip().strip('"')
                break
        if not boundary:
            self.send_error(400, "Missing multipart boundary"); return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.send_error(411, "Content-Length required"); return
        if length <= 0:
            self.send_error(411, "Content-Length required"); return
        if length > self._UPLOAD_MAX_BYTES:
            self.send_error(413, f"Body too large (cap {self._UPLOAD_MAX_BYTES} bytes)"); return
        raw = self.rfile.read(length)
        try:
            parts = _parse_multipart(raw, boundary.encode("ascii"))
        except Exception as exc:
            self.send_error(400, f"Bad multipart body: {exc}"); return

        file_part = next((p for p in parts if p["name"] == "file" and p.get("filename")), None)

        def _field(field_name: str, default: str = "") -> str:
            return next((p["data"].decode("utf-8", "replace").strip()
                         for p in parts if p["name"] == field_name), default)

        kind = (_field("kind", "brand") or "brand").lower()
        name = _field("name")
        orientation = _field("orientation").lower()

        if file_part is None:
            self.send_error(400, "Missing 'file' field"); return
        if orientation not in ("landscape", "portrait"):
            self.send_error(400, "orientation must be 'landscape' or 'portrait'"); return
        if kind not in ("brand", "concept"):
            self.send_error(400, "kind must be 'brand' or 'concept'"); return
        if not name:
            self.send_error(400, "Missing 'name' field"); return
        if len(name) > 64 or not re.match(r"^[A-Za-z0-9 :+&'./_-]+$", name):
            self.send_error(400, "Invalid splash name"); return
        # Brands are a fixed set (the city->brand mapping keys). Concepts are
        # open-ended so an operator can add a splash for ANY concept in the
        # location taxonomy — even one with no Drive folder yet; the upload
        # just creates a new concept:<name> entry in the registry that
        # screens reporting that concept then resolve to.
        if kind == "brand" and name not in {f[1] for f in SPLASH_FOLDERS if f[0] == "brand"}:
            self.send_error(400, f"Unknown brand '{name}'"); return
        orig_name = file_part.get("filename") or "splash.mp4"
        ext = os.path.splitext(orig_name)[1].lower().lstrip(".") or "mp4"
        if ext not in {"mp4", "mov"}:
            self.send_error(415, f"Splash must be .mp4 or .mov (got .{ext})"); return
        part_ctype = (file_part.get("content_type") or "").lower()
        if part_ctype and not (
            part_ctype.startswith("video/") or part_ctype == "application/octet-stream"
        ):
            self.send_error(415, f"Unsupported content type: {part_ctype}"); return

        file_bytes = file_part["data"]
        del raw, parts, file_part  # see _serve_api_library_upload
        # The slot decides the frame: a landscape clip put in the portrait
        # slot comes out as a padded portrait frame, same as the screen.
        file_bytes, ext, compress_info = _compress_video_for_fleet(file_bytes, ext, orientation=orientation)

        key_slug = re.sub(r"[^a-zA-Z0-9]+", "_", f"{kind}-{name}").strip("_").lower() or "splash"
        dest_dir = SPLASH_UPLOADS_DIR / key_slug
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Drop any prior file for this orientation (maybe a different ext)
        # so we never end up with both landscape.mp4 and landscape.mov.
        for old in dest_dir.glob(f"{orientation}.*"):
            try:
                old.unlink()
            except OSError:
                pass
        target = dest_dir / f"{orientation}.{ext}"
        tmp = target.with_suffix(target.suffix + ".part")
        with open(tmp, "wb") as fh:
            fh.write(file_bytes)
        tmp.replace(target)
        (dest_dir / "meta.json").write_text(
            json.dumps({"kind": kind, "name": name}), encoding="utf-8"
        )

        with _STATE_LOCK:
            _apply_uploaded_splashes()
        meta = _splash_registry.get(f"{kind}:{name}", {})
        _log_activity(
            kind="upload",
            text=f"Uploaded {orientation} splash for {name}",
            icon="upload",
        )
        self._send_json({"ok": True, "splash": meta, "compression": compress_info})

    def _serve_api_get(self) -> None:
        url = urllib.parse.urlparse(self.path)
        path = url.path
        params = urllib.parse.parse_qs(url.query)

        # ── Auth: who am I? ──────────────────────────────────────
        # Returns the current user (if a valid session cookie is present)
        # or {user: null}. Used by the frontend AuthGate on first paint
        # and after every login/logout to decide what to render.
        # v0.2.25: just the time, for a synced screen setting its clock.
        # Nothing else happens here, so the round trip is as short as it gets.
        if path == "/api/time":
            self._send_json({"nowMs": round(time.time() * 1000, 1)},
                            extra_headers=[("Cache-Control", "no-store")])
            return

        # PC remote console, CMS side (see pc_console.py). ?watch=1 marks the
        # panel open, which makes the PC hold a request (commands land in about
        # a second) and send a screenshot every few seconds.
        m_con = re.match(r"^/api/console/([A-Za-z0-9._:-]{1,120})(?:/(screenshot|output/([0-9a-f]{12})))?$", path)
        if m_con:
            if self._console_actor() is None:
                return
            device_id = m_con.group(1)
            if not self._console_known(device_id):
                return
            if m_con.group(2) == "screenshot":
                shot, _at = _console.latest_shot(device_id)
                if not shot:
                    self._send_json({"error": "no_screenshot"}, status=404); return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(shot)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(shot)
                return
            if m_con.group(3):
                out = _console.full_output(device_id, m_con.group(3))
                if out is None:
                    self._send_json({"error": "unknown_id"}, status=404); return
                self._send_json({"output": out}, extra_headers=[("Cache-Control", "no-store")])
                return
            view = _console.view(device_id, (params.get("watch") or [""])[0] == "1")
            view["operatorKey"] = bool(OPERATOR_KEY)
            self._send_json(view, extra_headers=[("Cache-Control", "no-store")])
            return

        # Phone setup: what the phone page shows for a code, as JSON (the page
        # itself gets the same data inline; see _serve_setup_page).
        m_setup = re.match(r"^/api/setup/([A-Za-z0-9-]{4,16})$", path)
        if m_setup:
            if self._require_perm("screens.push") is None:
                return
            info = _setup_info(_normalise_setup_code(m_setup.group(1)))
            if info is None:
                self._send_json({"error": "unknown_code"}, status=404); return
            self._send_json({**info, "taxonomy": _setup_taxonomy()})
            return

        if path == "/api/auth/me":
            user = self._current_user()
            self._send_json({
                "user":             auth.public_user(user) if user else None,
                "googleClientId":   auth.GOOGLE_CLIENT_ID or None,
                "allowedDomains":   sorted(auth.ALLOWED_DOMAINS),
                "appVersion":       APP_VERSION,
                "latestRelease":    _release_info(),
            })
            return

        if path == "/api/ads" or path.startswith("/api/ads/"):
            self._serve_ads_get(path)
            return

        if path == "/api/billboard/watcher/shot":
            if self._require_perm("billboard.view") is None:
                return
            shot = _billboard_shot.get("data") or b""
            if not shot:
                self._send_json({"error": "no_screenshot"}, status=404); return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(shot)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(shot)
            return

        if path == "/api/billboard":
            user = self._require_perm("billboard.view")
            if user is None:
                return
            self._send_json(self._billboard_status(user))
            return

        # ── Platform metrics (founders' dashboard) ───────────────
        # Read-only aggregate usage counts. On the public internet, gated
        # ONLY by the X-Metrics-Key header (NOT a CMS session). Constant-time
        # compare; missing key and wrong key return the identical 401 (no
        # hints). The key is never logged (the request logger records the
        # path + status only, not headers).
        if path == "/api/metrics":
            provided = self.headers.get("X-Metrics-Key", "") or ""
            ok = bool(METRICS_KEY) and hmac.compare_digest(
                provided.encode("utf-8"), METRICS_KEY.encode("utf-8"))
            if not ok:
                self._send_json({"error": "unauthorized"}, status=401)
                return
            self._send_json(_metrics_payload())
            return

        # ── Latest release ──────────────────────────────────────
        # Public — the login screen hits this to render a "Download
        # Player APK" button without sign-in, and the Android player
        # polls it to decide whether to self-update.
        if path == "/api/release/latest":
            info = _release_info() or {"error": "release_lookup_failed"}
            # Strip the internal-only keys (asset IDs) before responding.
            public_info = {k: v for k, v in info.items() if not k.startswith("_")}
            # v0.2.22: automatic-update gate.
            # Players v0.2.22+ read `heldBack`; older ones get a newer version
            # with no file, which they ignore unless someone pressed the button.
            hold = _release_hold_reason(params, self.headers.get("User-Agent") or "",
                                        self._client_ip(), public_info.get("versionName") or "")
            if hold and "versionCode" in public_info:
                who = (params.get("deviceId") or ["a pre-0.2.22 player"])[0]
                print(f"[release] held back v{public_info.get('versionName')} from {who}: {hold}", file=sys.stderr)
                public_info = _held_back_release(public_info, hold, bool(params.get("deviceId")), self._client_ip())
            # The short install address to print, e.g. "s.smartechworld.com/d".
            # The player keeps the last one it saw for when it can't reach us.
            public_info["downloadAddress"] = _download_short_address(self.headers.get("Host") or "")
            self._send_json(public_info)
            return

        # ── APK download proxy ──────────────────────────────────
        # /api/release/download/{modern|legacy}
        # The repo is private so anonymous browsers and tablets without
        # GitHub creds can't pull the asset directly. This handler
        # fetches the binary from GitHub using SCREENS_GITHUB_TOKEN and
        # streams it back to the client.
        m_dl = re.match(r"^/api/release/download/(modern|legacy)$", path)
        if m_dl:
            flavor = m_dl.group(1)
            self._serve_release_download(flavor)
            return

        # ── Auth: list users ──────────────────────────────────────
        if path == "/api/users":
            actor = self._require_perm("users.view")
            if actor is None:
                return
            role_order = {r: i for i, r in enumerate(auth.ROLES)}
            users = sorted(
                db.list_users(),
                key=lambda u: (
                    role_order.get(u.get("role"), 99),
                    (u.get("display_name") or "").lower(),
                ),
            )
            self._send_json({
                "users": [auth.public_user(u) for u in users],
                "roles": list(auth.ROLES),
            })
            return

        # A PC's staff menu reads the screen's own playlist here, to edit it
        # and send it back to POST .../playlist. Not /api/state: that hands
        # out the screen's waiting commands, and dresses the items up for
        # playing. Only with the screen's own device secret.
        m_pl = re.match(r"^/api/screens/([^/]+)/playlist$", path)
        if m_pl:
            device_id = urllib.parse.unquote(m_pl.group(1))
            with _STATE_LOCK:
                expected = (_screens.get(device_id) or {}).get("deviceSecret") or ""
                provided = self.headers.get("X-Device-Secret") or ""
                allowed = bool(expected) and hmac.compare_digest(
                    provided.encode("utf-8"), expected.encode("utf-8"))
                if allowed:
                    group = (_per_screen.get(device_id) or {}).get("syncGroup")
                    ev = _event_holding(device_id)
                    out = {
                        "screenId": device_id,
                        "items": _own_items(device_id),
                        # Saving changes every screen in the group.
                        "groupScreens": sum(1 for s in _per_screen.values()
                                            if s.get("syncGroup") == group) if group else 1,
                        # What's saved plays once this event ends.
                        "event": (ev.get("name") or "An event") if ev else None,
                    }
            if not allowed:
                self._send_json({"error": "bad_device_secret"}, status=403)
                return
            self._send_json(out)
            return

        if path == "/api/state":
            # Per-screen state when ?screenId=<deviceId>; otherwise return a
            # synthetic "default" state (used by the CMS to show "current
            # global push" and by tablets that haven't picked their id yet).
            screen_id = (params.get("screenId") or [None])[0]
            if screen_id:
                _note_player_ip(self._client_ip(), screen_id)
            with _STATE_LOCK:
                if screen_id:
                    s = _ensure_screen_state(screen_id)
                    # Drain pending commands as part of the response so the
                    # tablet sees them in one round-trip.
                    # v0.2.19: a command with `notBefore` (epoch s) waits in
                    # the queue until then — used to send a store's screens an
                    # update after closing time without anyone awake to press it.
                    _now = time.time()
                    _queued = s["pendingCommands"]
                    commands = [
                        {k: v for k, v in c.items() if k != "notBefore"}
                        for c in _queued if (c.get("notBefore") or 0) <= _now
                    ]
                    if commands:
                        s["pendingCommands"] = [c for c in _queued if (c.get("notBefore") or 0) > _now]
                        # v0.2.22: a pre-0.2.22 player asks for the release
                        # anonymously right after this, so let its address
                        # through the automatic-update gate for a while.
                        if any(c.get("command") == "update" for c in commands):
                            _open_manual_update_window(self._client_ip())
                        # Drained queue is a state change worth persisting —
                        # otherwise a redeploy after a command was emitted
                        # but before it was drained could re-fire it.
                        _save_per_screen_soon()
                    # Per-screen splash resolution from the device's location.
                    screen_meta = _screens.get(screen_id, {})
                    location = screen_meta.get("location") or {}
                    splash = resolve_splash_for(
                        location.get("city"),
                        location.get("concept"),
                        _effective_orientation(screen_id),
                    )
                    # Enrich each pushed item with library-side flags
                    # (defaultUnmute) so the player can apply per-video
                    # audio at playback time. The items list is small
                    # per screen (a handful at most) so the lookup is
                    # cheap.
                    enriched_items = []
                    skipped_ids = []
                    want_card = bool(s.get("productCard"))
                    delivery = _delivery_mode_for(screen_id, location.get("storeId"))
                    for it in s["items"]:
                        # An item with no video file would make the player
                        # throw away the whole state (see _playable_item).
                        if not _playable_item(it):
                            skipped_ids.append((it or {}).get("id") if isinstance(it, dict) else None)
                            continue
                        lib = _library_lookup_by_id(it.get("id") or "")
                        merged = dict(it)
                        merged["defaultUnmute"] = bool((lib or {}).get("defaultUnmute"))
                        # v0.2.14: carry the content type + dwell from the
                        # library so the tablet can tell a still from a video
                        # even when the item was pushed before image support (or
                        # by a client that didn't send them). A still needs a
                        # positive durationSec for the player's setImageDurationMs
                        # and the group-sync loop math.
                        if lib:
                            if lib.get("type"):
                                merged["type"] = lib["type"]
                            if not merged.get("durationSec") and lib.get("durationSec"):
                                merged["durationSec"] = lib["durationSec"]
                        # Whole seconds: the Android player reads durationSec
                        # as an Int, so a Drive-scanned length like 14.6 would
                        # fail the whole parse and the screen would ignore
                        # this state. Every member of a sync group gets the
                        # same rounding, so their loop maths still agree.
                        if isinstance(merged.get("durationSec"), float):
                            merged["durationSec"] = max(1, int(round(merged["durationSec"])))
                        # v0.1.86: only screens with the product-card toggle on
                        # get the description / per-currency prices / packshot +
                        # brand logo for the on-screen card. Keeps the payload
                        # lean and the enriched-library lookup off the hot path
                        # for every other screen.
                        if want_card:
                            card = _product_card_for(it, city=(location.get("city") or "").upper() or None)
                            if card:
                                merged.update(card)
                        enriched_items.append(_with_screen_copy(merged, delivery))
                    if skipped_ids and _UNPLAYABLE_LOGGED.get(screen_id) != s["revision"]:
                        _UNPLAYABLE_LOGGED[screen_id] = s["revision"]
                        print(f"[state] {screen_id}: skipped {len(skipped_ids)} playlist item(s) "
                              f"with no video file: {', '.join(str(i) for i in skipped_ids)}",
                              file=sys.stderr)
                    # Sync-group playback hint. When the screen has a
                    # syncGroup set, compute "what every screen in this
                    # group should be playing right now" from the loop's
                    # epoch + per-item durations. Tablet seeks ExoPlayer
                    # to the returned itemId + positionMs on every poll
                    # if it has drifted past a threshold.
                    sync_group_id = s.get("syncGroup")
                    playback = None
                    if sync_group_id:
                        playback = _compute_playback(
                            items=enriched_items,
                            group_id=sync_group_id,
                            current_revision=s["revision"],
                            now=time.time(),
                        )
                    # v0.1.35: list the group's other members so the
                    # tablet's Device admin can render "you're in
                    # group X with Y other screens" without a
                    # second round-trip. Lightweight projection —
                    # just the bits the admin UI displays.
                    group_members: list[dict] = []
                    if sync_group_id:
                        now_ts = time.time()
                        for d, st in _per_screen.items():
                            if st.get("syncGroup") != sync_group_id:
                                continue
                            meta = _screens.get(d) or {}
                            last_hb = meta.get("lastHeartbeat") or 0
                            # v0.1.60: each member's online window scales
                            # with its own pollMode — a SLOW member that
                            # last polled 4 min ago is still considered
                            # online while a FAST member that gap is not.
                            _, mem_online = _presence(last_hb, st.get("pollMode"), now_ts)
                            group_members.append({
                                "deviceId":   d,
                                "name":       meta.get("name") or d,
                                "online":     mem_online,
                                "screenCode": (meta.get("location") or {}).get("screenCode"),
                                "storeId":    (meta.get("location") or {}).get("storeId"),
                                "isSelf":     d == screen_id,
                            })
                        # Sort: self first, then alphabetical for stability.
                        group_members.sort(key=lambda m: (not m["isSelf"], (m.get("name") or "").lower()))
                    # v0.1.36: list every distinct sync group across the
                    # fleet so the tablet's "Join a group" picker has
                    # something to render without typing. Cheap: O(N)
                    # over _per_screen, which is at most a few hundred
                    # screens.
                    # v0.1.60: online cut-off scales per-member with
                    # pollMode rather than a fixed 15 s — see _presence.
                    available_groups: dict[str, dict] = {}
                    now_ts2 = time.time()
                    for d, st in _per_screen.items():
                        gid = st.get("syncGroup")
                        if not gid:
                            continue
                        meta2 = _screens.get(d) or {}
                        last_hb2 = meta2.get("lastHeartbeat") or 0
                        bucket = available_groups.setdefault(gid, {
                            "id": gid, "memberCount": 0, "onlineCount": 0, "_stores": set(),
                        })
                        bucket["memberCount"] += 1
                        bucket["_stores"].add((meta2.get("location") or {}).get("storeId"))
                        _, ag_online = _presence(last_hb2, st.get("pollMode"), now_ts2)
                        if ag_online:
                            bucket["onlineCount"] += 1
                    # v0.2.25: the tablet's Join picker lists groups in its own
                    # location. A wall elsewhere isn't one it could ever join,
                    # and "Join" replaces this screen's videos.
                    own_store = ((screen_meta or {}).get("location") or {}).get("storeId")
                    available_sync_groups = sorted(
                        ({k: v for k, v in g.items() if k != "_stores"}
                         for g in available_groups.values()
                         if not own_store or own_store in g["_stores"]),
                        key=lambda g: g["id"],
                    )
                    poll_mode = s.get("pollMode", DEFAULT_POLL_MODE)
                    # v0.2.16: web page mode. /api/state is readable by
                    # anyone who knows a deviceId (CMS viewers can list
                    # them), so the token-bearing URL is only included when
                    # the caller is the screen itself — i.e. it presents the
                    # deviceSecret issued at /register. Everyone else gets
                    # the mode + host, never the URL.
                    web_cfg = s.get("web") or None
                    web_payload = None
                    if web_cfg:
                        provided = self.headers.get("X-Device-Secret") or ""
                        expected = screen_meta.get("deviceSecret") or ""
                        is_device = bool(expected) and hmac.compare_digest(
                            provided.encode(), expected.encode(),
                        )
                        web_payload = {
                            "url":            web_cfg.get("url") if is_device else None,
                            "host":           _web_host(web_cfg.get("url")),
                            "reloadEveryMin": int(web_cfg.get("reloadEveryMin", WEB_RELOAD_DEFAULT_MIN)),
                            "pageWidth":      int(web_cfg.get("pageWidth", WEB_PAGE_WIDTH_DEFAULT)),   # v0.2.17
                            # v0.2.23: hold the box awake + over the lock screen.
                            "keepAwake":      web_cfg.get("keepAwake", WEB_KEEP_AWAKE_DEFAULT),
                            "awakeFrom":      web_cfg.get("awakeFrom", WEB_AWAKE_FROM_DEFAULT),
                            "awakeTo":        web_cfg.get("awakeTo", WEB_AWAKE_TO_DEFAULT),
                        }
                    payload = {
                        "screenId":    screen_id,
                        "contentMode": s.get("contentMode") or "playlist",   # v0.2.16: "playlist" | "web"
                        "web":         web_payload,                          # v0.2.16: see above
                        "revision":    s["revision"],
                        "items":       enriched_items,
                        "pushedAt":    s["pushedAt"],
                        # mixSplash forced off in sync groups: the
                        # server's loop math sees [items] but the
                        # tablet's queue would be [splash, items...] —
                        # the extra splash duration per loop drifts the
                        # tablet steadily out of sync and triggers a
                        # visible mid-item seek on every poll. Stored
                        # value is preserved; we just override what we
                        # tell the tablet so it doesn't mix splash
                        # while it's a group member.
                        "mixSplash":   False if sync_group_id else s["mixSplash"],
                        "productCard": bool(s.get("productCard")),   # v0.1.86: on-screen product info card
                        "rotation":    int(s.get("rotation") or 0),  # v0.2.8: physical-mount display rotation (deg)
                        "syncTrimMs":  int(s.get("syncTrimMs") or 0),  # v0.2.25: web player only
                        "experienceUrl": s.get("experienceUrl"),     # v0.1.92: guided brand experience (kiosk WebView), null = off
                        "experiencePromptPos": s.get("experiencePromptPos") or "top",   # v0.1.95: "top" | "bottom"
                        # v0.1.98: tap-to-skip. Forced OFF for a screen in a
                        # sync group, the same way mixSplash is: the group
                        # plays in lockstep off shared loop math, and letting
                        # one screen jump ahead would visibly break it (and the
                        # next sync tick would yank it back mid-video anyway).
                        # Enforced here, not just hidden in the UI, so an older
                        # tablet can't skip either. Stored value is preserved,
                        # so leaving the group restores the operator's choice.
                        "tapNext":     False if sync_group_id else bool(s.get("tapNext")),
                        # v0.2.0: playback progress bar. Deliberately NOT
                        # group-gated like tapNext above — it doesn't drive
                        # playback, and group members share a position, so
                        # their bars match rather than fight.
                        "progressBar": bool(s.get("progressBar")),
                        "audioOn":     s.get("audioOn", False),
                        "pollMode":    poll_mode,
                        # lowDataMode kept in the payload for old tablets
                        # that still read this field; new tablets read
                        # pollMode instead.
                        "lowDataMode": (poll_mode == "slow"),
                        "syncGroup":   sync_group_id,
                        "syncGroupMembers": group_members,
                        # v0.1.36: every distinct group on the fleet so
                        # tablets can render a Join picker without typing.
                        "availableSyncGroups": available_sync_groups,
                        "playback":    playback,
                        # v0.2.15: preload — a cache hint, not a playlist.
                        # Items from signed-off events this screen will be
                        # in during the next 24h; tablet downloads them
                        # off the hot path so when the event activates
                        # there's no download gap. Empty list is the
                        # common case (no signed-off events relevant to
                        # this screen); older tablets ignore the field.
                        "preload":     [_with_screen_copy(p, delivery) for p in _preload_items_for_screen(
                            screen_id,
                            (location or {}).get("storeId"),
                        )],
                        "serverNowMs": int(time.time() * 1000),
                        # Display mode override (v0.1.14). null means
                        # "leave it alone." Non-null is a modeId the
                        # tablet previously reported in its heartbeat
                        # under supportedModes — the tablet sets
                        # Window.LayoutParams.preferredDisplayModeId to
                        # this value, which makes the system switch
                        # HDMI output to the matching mode.
                        "displayMode": s.get("displayMode"),
                        # v0.1.15: wall-clock cutoff for the giant-clock
                        # calibration overlay. Tablet renders the overlay
                        # until correctedNow() passes this; null = no
                        # overlay. Cleared automatically the moment the
                        # value falls into the past — we don't bother
                        # writing it back to null until the next time
                        # the field is set.
                        "calibrateUntilMs": s.get("calibrateUntilMs"),
                        "commands":    commands,
                        "splashUrl":   splash["url"] if splash else None,
                        "splashName":  splash["name"] if splash else None,
                    }
                else:
                    # Aggregate view for the CMS: sum across all screens.
                    revisions = [s["revision"] for s in _per_screen.values()]
                    items_any = next((s["items"] for s in _per_screen.values() if s["items"]), [])
                    payload = {
                        "revision": max(revisions) if revisions else 0,
                        "items":    items_any,
                        "screensWithContent": sum(1 for s in _per_screen.values() if s["items"]),
                    }
            self._send_json(payload)
            return

        # v0.1.38: custom stores. Public read so the tablet's
        # LocationTaxonomy can merge in additions at app launch
        # without needing a user session. The CMS reads it on boot
        # too. POST + DELETE are gated below in the write section.
        if path == "/api/stores":
            with _STATE_LOCK:
                stores = sorted(_custom_stores.values(), key=lambda s: s.get("id", ""))
            self._send_json({"stores": stores})
            return

        if path == "/api/screens":
            if self._require_perm("screens.view") is None:
                return
            now = time.time()
            with _STATE_LOCK:
                screens = []
                for device_id, s in _screens.items():
                    state = _per_screen.get(device_id, {})
                    last = s.get("lastHeartbeat") or 0
                    # v0.1.60: presence is per-screen-pollMode now —
                    # a SLOW (5 min) tablet doesn't go offline just
                    # because it hasn't polled in 16 s. `live` and
                    # `online` are both exposed so the CMS can show
                    # "● Live" vs "● Online" vs "● Offline" if it
                    # wants the distinction; `online` keeps its
                    # existing semantics ("status pill should be
                    # green") so old consumers keep working.
                    pm = state.get("pollMode", DEFAULT_POLL_MODE)
                    live_flag, online_flag = _presence(last, pm, now)
                    # While a content test runs, the live items are the test
                    # clip. Report the screen's real playlist as currentItems
                    # (what the CMS shows and edits) and the test separately.
                    preview_snap = state.get("_previewSnapshot")
                    preview_exp_ms = state.get("_previewExpiresAtMs")
                    # v0.2.18: same idea for an event. The screen's own
                    # playlist (where CMS edits land during the event) lives
                    # in the event's snapshot; the live items are the event.
                    held_ev = _event_holding(device_id)
                    event_snap = (held_ev.get("snapshots") or {}).get(device_id) if held_ev else None
                    real_state = event_snap or preview_snap or state
                    record = {
                        **s,
                        "online":                online_flag,
                        "live":                  live_flag,
                        "pollIntervalSec":       _poll_interval_sec(pm),
                        # v0.2.22: whether this screen gets automatic updates
                        # ("on"), has the accessibility setting off ("off"),
                        # or runs a player too old to finish one unattended
                        # ("old"). The CMS flags anything but "on".
                        # A web player updates itself on every page load.
                        "autoUpdate":            ("on" if s.get("appFlavor") == "web" else
                                                  "old" if _version_tuple(s.get("appVersion") or "0")
                                                  < _version_tuple(AUTO_UPDATE_MIN_APP)
                                                  else "on" if s.get("autoConfirmEnabled") else "off"),
                        "autoUpdateMinApp":      AUTO_UPDATE_MIN_APP,
                        "deviceType":            _device_type(s),
                        "deviceTypeDetected":    _detected_device_type(s),
                        "onlineThresholdSec":    int(_online_threshold_sec(pm)),
                        "liveThresholdSec":      int(_live_threshold_sec(pm)),
                        "secondsSinceHeartbeat": round(now - last, 1) if last else None,
                        "currentRevision":       state.get("revision", 0),
                        # v0.2.25: what the screen itself last said it was
                        # playing (its heartbeat), so the CMS can tell "has it
                        # yet" from "has been sent it".
                        "deviceRevision":        s.get("currentRevision"),
                        "syncStatusAgeSec":      (round(now - s["syncStatus"]["receivedAt"], 1)
                                                  if isinstance(s.get("syncStatus"), dict)
                                                  and s["syncStatus"].get("receivedAt") else None),
                        "syncLoopStartedAtMs":   (int(float(_sync_groups[state["syncGroup"]]["loopStartedAt"]) * 1000)
                                                  if state.get("syncGroup") in _sync_groups else None),
                        "currentItems":          real_state.get("items") or [],
                        "previewItems":          (state.get("items") or []) if preview_snap else None,
                        "previewRemainingSec":   (max(0, int(round(preview_exp_ms / 1000 - now)))
                                                  if preview_exp_ms else None),
                        "event":                 ({"id": held_ev.get("id"), "name": held_ev.get("name"),
                                                   "endAt": held_ev.get("endAt"),
                                                   "items": (preview_snap or state).get("items") or []}
                                                  if held_ev else None),
                        "mixSplash":             real_state.get("mixSplash", True),
                        "productCard":           bool(state.get("productCard")),   # v0.1.86
                        "rotation":              int(state.get("rotation") or 0),  # v0.2.8
                        "syncTrimMs":            int(state.get("syncTrimMs") or 0),
                        "experienceUrl":         state.get("experienceUrl"),       # v0.1.92
                        "experiencePromptPos":   state.get("experiencePromptPos") or "top",   # v0.1.95
                        # Raw stored value (NOT the sync-group-forced one) so the
                        # CMS toggle shows what the operator actually chose and
                        # can explain why it's locked.
                        "tapNext":               bool(state.get("tapNext")),        # v0.1.98
                        "progressBar":           bool(state.get("progressBar")),    # v0.2.0
                        "audioOn":               state.get("audioOn", False),
                        "pollMode":              pm,
                        "lowDataMode":           pm == "slow",
                        "syncGroup":             state.get("syncGroup"),
                        "pushedAt":              state.get("pushedAt"),   # v0.2.25: newest push = a group's reference playlist
                        # The override the CMS most recently chose (or
                        # null for auto). The heartbeat carries the
                        # current ACTUAL active mode separately
                        # (activeDisplayMode in the **s spread above)
                        # — useful when the override hasn't taken
                        # effect yet because the tablet hasn't seen
                        # the new /api/state poll.
                        "displayMode":           state.get("displayMode"),
                        # v0.2.16: content mode + masked web settings. The
                        # URL itself carries a display token and is never
                        # sent to the CMS — host + tail hint only. The screen's
                        # own mode, not a test's or an event's temporary one.
                        **_web_public(real_state),
                    }
                    # v0.1.84: never expose the per-device secret to CMS
                    # clients (the **s spread above would otherwise include it).
                    record.pop("deviceSecret", None)
                    screens.append(record)
            self._send_json({"screens": screens})
            return

        # v0.1.25: per-device warning/error log stream. Same auth
        # gate as /api/crashes. Default returns the most recent
        # entries across all devices; ?deviceId=X narrows. ?limit=N
        # caps the result (default 200, max 2000).
        if path == "/api/logs":
            if self._require_perm("activity.view") is None:
                return
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            want_dev = (params.get("deviceId") or [None])[0]
            try:
                limit = int((params.get("limit") or ["200"])[0])
            except ValueError:
                limit = 200
            limit = max(1, min(2000, limit))
            files = (
                [LOGS_DIR / f"{want_dev}.jsonl"] if want_dev
                else sorted(LOGS_DIR.glob("*.jsonl"))
            )
            collected: list[dict] = []
            for f in files:
                if not f.is_file():
                    continue
                # Read last ~limit*200 bytes; way more than enough
                # for `limit` entries even with long messages.
                try:
                    size = f.stat().st_size
                    read_bytes = min(size, limit * 400)
                    with open(f, "rb") as fh:
                        fh.seek(size - read_bytes)
                        chunk = fh.read()
                except Exception:
                    continue
                for line in chunk.splitlines():
                    if not line.strip():
                        continue
                    try:
                        collected.append(json.loads(line))
                    except Exception:
                        continue
            # Newest first.
            collected.sort(key=lambda r: r.get("time") or 0, reverse=True)
            collected = collected[:limit]
            self._send_json({"entries": collected, "total": len(collected)})
            return

        # v0.1.21: crash reports collected from the tablets.
        # GET /api/crashes              → { crashes: [{file, ...summary}], total }
        # GET /api/crashes?file=<name>  → full crash record (stack + log)
        # Gated on the activity-view permission since crashes contain
        # the device + screen-code, same sensitivity as a heartbeat.
        if path == "/api/crashes":
            if self._require_perm("activity.view") is None:
                return
            CRASHES_DIR.mkdir(parents=True, exist_ok=True)
            want_file = (params.get("file") or [None])[0]
            if want_file:
                # Single-file read. Validate the filename can't escape
                # the directory.
                safe = re.sub(r"[^a-zA-Z0-9_.-]+", "", want_file)
                if not safe or safe != want_file or not safe.endswith(".json"):
                    self.send_error(400, "Bad crash file name"); return
                target = CRASHES_DIR / safe
                if not target.is_file():
                    self.send_error(404, "No such crash file"); return
                try:
                    payload = json.loads(target.read_text(encoding="utf-8"))
                except Exception:
                    self.send_error(500, "Crash file unreadable"); return
                self._send_json({"file": safe, "crash": payload})
                return
            # List view — newest first, summary only.
            files = sorted(
                (f for f in CRASHES_DIR.glob("*.json") if f.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:200]
            out: list[dict] = []
            for f in files:
                try:
                    rec = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                out.append({
                    "file":           f.name,
                    "timeMs":         rec.get("timeMs"),
                    "appVersion":     rec.get("appVersion"),
                    "deviceModel":    rec.get("deviceModel"),
                    "deviceId":       rec.get("deviceId"),
                    "screenCode":     rec.get("screenCode"),
                    "exceptionClass": rec.get("exceptionClass"),
                    "exceptionMessage": rec.get("exceptionMessage"),
                    "threadName":     rec.get("threadName"),
                })
            self._send_json({"crashes": out, "total": len(out)})
            return

        # v0.2.20: progress of a compressed upload (see _start_upload_job).
        m_job = re.match(r"^/api/library/upload-jobs/([0-9a-f]{16})$", path)
        if m_job:
            if self._require_perm("library.edit") is None:
                return
            with _UPLOAD_JOBS_LOCK:
                job = dict(_UPLOAD_JOBS.get(m_job.group(1)) or {})
            if not job:
                self._send_json({"error": "not_found", "detail": "That upload isn't running any more."}, status=404)
                return
            job.pop("createdAt", None)
            self._send_json(job)
            return

        # v0.2.26: GET /api/promotions -> every promotion, with whether it's on.
        if path == "/api/promotions":
            if self._require_perm("library.view") is None:
                return
            with _STATE_LOCK:
                out = [{**e, "active": _promo_active(e)} for e in _promotions.get("entries") or []]
            out.sort(key=lambda e: (e["start"], e["sku"]))
            self._send_json({"promotions": out})
            return

        # v0.2.26: GET /api/library/prices?mediaUrl=/media/<id> -> one video's
        # price sheet (see _price_sheet); with no mediaUrl, every typed price.
        if path == "/api/library/prices":
            if self._require_perm("library.view") is None:
                return
            want = (params.get("mediaUrl") or [None])[0]
            with _STATE_LOCK:
                if want:
                    out = _price_sheet(_media_path(want))
                else:
                    out = {"prices": dict(_manual_prices)}
            self._send_json(out)
            return

        # Storage plan step 1-2 (04/12/2026): how far the screen copies have
        # got, for Settings > Drive. Signed-in only.
        if path == "/api/screen-copies/status":
            if self._current_user() is None:
                self._send_json({"error": "unauthenticated"}, status=401)
                return
            self._send_json(_screen_copies_status())
            return

        # How each store / screen downloads screen copies (proxy | redirect).
        if path == "/api/media-delivery":
            if self._current_user() is None:
                self._send_json({"error": "unauthenticated"}, status=401)
                return
            with _STATE_LOCK:
                cfg = {"stores": dict(_media_delivery.get("stores") or {}),
                       "screens": dict(_media_delivery.get("screens") or {})}
            self._send_json({**cfg, "modes": list(MEDIA_DELIVERY_MODES),
                             "available": _COPY_MAP is not None and media_copies.links_mode() == "public"})
            return

        if path == "/api/library":
            # Library responses are ~450 kB on a typical fleet
            # (1,300+ videos). The CMS polls this every 30 s; without
            # an ETag every poll re-downloads the full payload even
            # when nothing's changed. ETag keyed on the library file's
            # mtime — Drive Sync bumps that on every scan, which is
            # exactly when the response actually changes.
            # v0.1.63: brands enriched with tm:rw logoUrl; the ETag
            # folds in the logo-map hash so a logo refresh also
            # invalidates client caches.
            # Built once per change (see _library_payload), so a poll costs
            # a lookup, not a rebuild.
            lib_payload = _library_payload()
            etag = lib_payload["etag"]
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self._cors_headers()
                self.end_headers()
                return
            self._send_json_body(lib_payload["raw"], lib_payload["gzip"],
                                 extra_headers=[("ETag", etag)])
            return

        if path == "/api/experiences":
            # v0.1.96: list guided experiences (vendored + uploaded). No
            # permission gate, matching /api/library above — the tablet reads
            # this with no CMS session to build its Add-content Experiences
            # section, and the HTML itself is already served publicly at
            # /interactive/. Uploading/deleting IS gated (experiences.edit).
            self._send_json({"experiences": _list_experiences()})
            return

        if path == "/api/events":
            # v0.2.15: list events, newest first. Permission-gated: events
            # viewing is admin+manager only because it reveals pending
            # takeovers (the window-display pop-up on the 14th) that a
            # regular user shouldn't be privy to.
            if self._require_perm("events.view") is None:
                return
            with _STATE_LOCK:
                items = [_public_event(e) for e in _events]
            items.sort(key=lambda e: e.get("createdAt", ""), reverse=True)
            self._send_json({"events": items})
            return

        if path == "/api/library/info":
            if self._require_perm("library.sync") is None:
                return
            # Sync metadata for the Drive Sync settings tab.
            with _SYNC_LOCK:
                state = dict(_sync_state)
                state["queuedBrands"] = list(_sync_state["queuedBrands"])
            # Library file mtime as a fallback "last refreshed" indicator —
            # useful when the server has just started and lastRunAt is None.
            try:
                state["fileMtime"] = LIBRARY_JSON.stat().st_mtime if LIBRARY_JSON.is_file() else None
            except Exception:
                state["fileMtime"] = None

            # Source identity differs by mode. The Drive Sync UI keys its
            # copy off `mode`:
            #   • drive-api  — cloud deploy, content fetched via Drive API
            #     using a service account. driveFolderId is the configured
            #     Brand Content folder; driveFolderName is fetched once on
            #     demand from the API for nicer display, falls back to id.
            #   • filesystem — dev laptop with a Drive-for-Desktop mount.
            #     `folder` is the local path serve.py walks.
            cloud = drive_client is not None and drive_client.is_configured()
            brands_id = os.environ.get("SCREENS_DRIVE_BRANDS_ID") if cloud else None
            if cloud and brands_id:
                state["mode"] = "drive-api"
                state["driveFolderId"] = brands_id
                # Best-effort folder name. Cached to avoid hitting Drive on
                # every poll (the UI hits /api/library/info every 2-30s).
                state["driveFolderName"] = _drive_folder_name_cached(brands_id)
                # Keep `folder` populated as a human-readable label so any
                # caller that just shows "folder" gets something sane.
                state["folder"] = state["driveFolderName"] or brands_id
            else:
                state["mode"] = "filesystem"
                state["folder"] = str(MEDIA_DIR)
            self._send_json(state)
            return

        if path == "/api/splashes":
            # Sorted lists make the CMS UI deterministic. Snapshot under the
            # lock — a concurrent splash upload (_apply_uploaded_splashes) or
            # mapping edit mutates these dicts, and iterating them unlocked
            # would raise "dictionary changed size during iteration" → 500.
            with _STATE_LOCK:
                brands = sorted(
                    [v for k, v in _splash_registry.items() if k.startswith("brand:")],
                    key=lambda m: m["name"],
                )
                concepts = sorted(
                    [v for k, v in _splash_registry.items() if k.startswith("concept:")],
                    key=lambda m: m["name"],
                )
                city_brand_snapshot = dict(_city_brand)
            self._send_json({
                "brands":   brands,
                "concepts": concepts,
                "cityBrand": city_brand_snapshot,  # current city → brand mapping
            })
            return

        if path == "/api/activity":
            if self._require_perm("activity.view") is None:
                return
            # Newest first so the CMS doesn't have to reverse client-side.
            with _STATE_LOCK:
                items = list(_ACTIVITY_LOG)
            items.reverse()
            self._send_json({"items": items})
            return

        # v0.1.58: integration secrets — Brand Asset Manager API key,
        # etc. Owner only, on both read and write. Returns the raw value
        # so the Owner can copy it; the UI masks by default and reveals
        # on demand. A 403 for non-owners is enforced server-side so a
        # crafted fetch can't lift the key by spoofing the UI.
        m_sec = re.match(r"^/api/integrations/([a-zA-Z0-9_-]+)$", path)
        if m_sec:
            user = self._current_user()
            if user is None:
                self._send_json({"error": "unauthenticated"}, status=401); return
            if user.get("role") != "owner":
                self._send_json({"error": "owner_only"}, status=403); return
            name = m_sec.group(1)
            if name not in _INTEGRATION_SECRETS:
                self._send_json({"error": "unknown_secret"}, status=404); return
            entry = _secrets.get(name) or {}
            self._send_json({
                "name":      name,
                "value":     entry.get("value", ""),
                "updatedAt": entry.get("updatedAt"),
                "updatedBy": entry.get("updatedBy"),
            })
            return

        self.send_error(404, "Unknown API endpoint")

    def _serve_api_post(self) -> None:
        path = self.path.split("?", 1)[0]
        body = self._read_json()

        # PC remote console, the PC's side (see pc_console.py). The app proves
        # itself with its console key, which a person allows once in the CMS.
        if path in ("/api/console/poll", "/api/console/result"):
            device_id = body.get("deviceId")
            key = self.headers.get("X-Console-Key") or ""
            if not isinstance(device_id, str) or not device_id or not pc_console.valid_key(key):
                self._send_json({"error": "bad_request"}, status=400); return
            with _STATE_LOCK:
                known = device_id in _screens
            if not known:
                self._send_json({"error": "not_registered"}, status=404); return
            if path == "/api/console/poll":
                try:
                    wait = max(0.0, min(float(body.get("waitSec") or 0), pc_console.POLL_HOLD_SEC))
                except (TypeError, ValueError):
                    wait = 0.0
                answer = _console.poll(device_id, key, str(body.get("appVersion") or ""), wait)
                self._send_json(answer, extra_headers=[("Cache-Control", "no-store")])
                return
            ok, err = _console.result(device_id, key, body)
            if not ok:
                self._send_json({"error": err}, status=403 if err == "not_paired" else 400); return
            self._send_json({"ok": True})
            return

        # PC remote console, CMS side: run something, or allow / forget the
        # PC's console key (people only: the operator key can't pair).
        m_con = re.match(r"^/api/console/([A-Za-z0-9._:-]{1,120})/(run|pairing)$", path)
        if m_con:
            device_id, what = m_con.group(1), m_con.group(2)
            who = self._console_actor(people_only=(what == "pairing"))
            if who is None:
                return
            if not self._console_known(device_id):
                return
            with _STATE_LOCK:
                screen_name = (_screens.get(device_id) or {}).get("name") or device_id
            if what == "run":
                spec, err = pc_console.clean_spec(body)
                if err:
                    self._send_json({"error": "bad_command", "detail": err}, status=400); return
                entry, err = _console.enqueue(device_id, spec, who)
                if err:
                    self._send_json({"error": err}, status=409); return
                label = spec.get("check") or spec.get("action") or f"PowerShell ({len(spec.get('command') or '')} chars)"
                print(f"[console] {screen_name}: {spec['kind']} {label} by {who}", file=sys.stderr)
                try:
                    wait = float(body.get("waitSec") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                if wait > 0:
                    entry = _console.wait_result(device_id, entry["id"], wait) or entry
                self._send_json({"ok": True, "entry": entry})
                return
            action = body.get("action")
            if action == "allow":
                done, err = _console.allow(device_id, str(body.get("fingerprint") or ""), who)
                if err:
                    self._send_json({"error": err}, status=409); return
                _log_activity(kind="settings", text=f"Allowed the remote console on {screen_name} (code {done['fingerprint']})",
                              who=who, icon="check", tone="ok", target=device_id)
                self._send_json({"ok": True, **done})
                return
            if action == "forget":
                if not _console.forget(device_id, who):
                    self._send_json({"error": "not_paired"}, status=409); return
                _log_activity(kind="settings", text=f"Switched off the remote console on {screen_name}",
                              who=who, icon="close", target=device_id)
                self._send_json({"ok": True})
                return
            self._send_json({"error": "bad_action"}, status=400)
            return

        if path == "/api/ads/plan":
            self._serve_ads_plan(body)
            return
        if path == "/api/ads/videos":
            self._serve_ads_video_start(body)
            return
        if path.startswith("/api/ads/"):
            self._serve_ads_write("POST", path, body)
            return

        # Billboard: make (or replace) the private link Creator plays. The
        # old link stops working straight away.
        if path == "/api/billboard/watcher-key":
            user = self._require_perm("billboard.edit")
            if user is None:
                return
            replacing = bool(_billboard.get("watcherKey"))
            with _STATE_LOCK:
                _billboard.update({"watcherKey": billboard.new_key(), "watcherCreatedAt": time.time()})
                snapshot = dict(_billboard)
            _atomic_write_json(BILLBOARD_JSON, snapshot)
            _log_activity("settings",
                          "Made a new install command for the billboard Mac watcher" if replacing
                          else "Set up the billboard Mac watcher",
                          who=user.get("display_name"), icon="settings")
            self._send_json(self._billboard_status(user))
            return

        if path == "/api/billboard/link":
            user = self._require_perm("billboard.edit")
            if user is None:
                return
            replacing = bool(_billboard.get("feedKey"))
            with _STATE_LOCK:
                _billboard.update({
                    "feedKey":   billboard.new_key(),
                    "createdAt": time.time(),
                    "createdBy": user.get("display_name") or user.get("email") or "",
                })
                snapshot = dict(_billboard)
            _atomic_write_json(BILLBOARD_JSON, snapshot)
            _log_activity("settings",
                          "Made a new billboard link (the old one stopped working)" if replacing
                          else "Made the billboard link for SEDNA Creator",
                          who=user.get("display_name"), icon="settings")
            self._send_json(self._billboard_status(user))
            return

        # v0.1.59: connection test for an integration secret. Calls the
        # remote API server-side so the key never leaves the CMS server
        # (it isn't even read into the request body — we just hit the
        # stored value). Owner-only, same as the read/write endpoints.
        # Currently only "brandApiKey" is wired; the route stays a
        # regex so adding more integrations later is a small add.
        m_test = re.match(r"^/api/integrations/([a-zA-Z0-9_-]+)/test$", path)
        if m_test:
            user = self._current_user()
            if user is None:
                self._send_json({"error": "unauthenticated"}, status=401); return
            if user.get("role") != "owner":
                self._send_json({"error": "owner_only"}, status=403); return
            name = m_test.group(1)
            if name not in _INTEGRATION_SECRETS:
                self._send_json({"error": "unknown_secret"}, status=404); return
            if name == "brandApiKey":
                result = _test_brand_api_key()
                self._send_json(result)
            else:
                self._send_json({"ok": False, "status": "not_implemented",
                                 "detail": "No test handler for this secret"}, status=501)
            return

        # ── Auth: login ────────────────────────────────────────
        # body: { credential: "<google-jwt>" }. Returns the public user
        # shape and sets the HttpOnly session cookie.
        if path == "/api/auth/login":
            credential = (body.get("credential") or "").strip()
            if not credential:
                self._send_json({"error": "missing_credential"}, status=400)
                return
            try:
                user, token = auth.login_with_google_credential(
                    credential, self.headers.get("User-Agent")
                )
            except RuntimeError as e:
                # Server-side misconfiguration (no GOOGLE_CLIENT_ID).
                self._send_json({"error": "server_misconfigured", "detail": str(e)}, status=503)
                return
            except ValueError as e:
                # Verification or policy reject. The frontend keys off this
                # short error string for the message it shows the user.
                code = str(e)
                self._send_json({"error": code}, status=401)
                return
            _log_activity(
                kind="auth",
                text=f"{user['display_name']} signed in",
                icon="check",
                tone="ok",
                who=user["display_name"],
            )
            self._send_json(
                {"user": auth.public_user(user)},
                extra_headers=[("Set-Cookie", auth.session_cookie_value(token))],
            )
            return

        # ── Auth: logout ───────────────────────────────────────
        if path == "/api/auth/logout":
            token = auth.session_token_from_cookie_header(self.headers.get("Cookie"))
            user = self._current_user()
            if token:
                auth.logout(token)
            if user:
                _log_activity(
                    kind="auth",
                    text=f"{user['display_name']} signed out",
                    icon="close",
                    who=user["display_name"],
                )
            self._send_json(
                {"ok": True},
                extra_headers=[("Set-Cookie", auth.clear_cookie_value())],
            )
            return

        # ── Users: invite ──────────────────────────────────────
        # body: { email, displayName, role }. The invited user has to sign
        # in with Google before they actually appear in the workspace —
        # this just creates the row that login_with_google_credential will
        # match on email.
        if path == "/api/users":
            actor = self._require_perm("users.invite")
            if actor is None:
                return
            email = (body.get("email") or "").strip().lower()
            display_name = (body.get("displayName") or "").strip()
            role = (body.get("role") or "user").strip()
            if not email or not display_name:
                self._send_json({"error": "missing_fields"}, status=400)
                return
            if role not in auth.ROLES:
                self._send_json({"error": "bad_role"}, status=400)
                return
            if not auth.email_domain_allowed(email):
                self._send_json({"error": "domain_blocked"}, status=400)
                return
            if not auth.role_can_be_assigned_by(actor["role"], role):
                self._send_json({"error": "role_above_actor"}, status=403)
                return
            if role == "owner":
                # Owner is singular and never created via invite.
                self._send_json({"error": "cannot_invite_owner"}, status=400)
                return
            if db.find_user_by_email(email):
                self._send_json({"error": "already_exists"}, status=409)
                return
            user_id = auth._new_id()
            now = int(time.time())
            new_user = {
                "id":            user_id,
                "email":         email,
                "display_name":  display_name,
                "role":          role,
                "status":        "active",
                "created_at":    now,
                "invited_by":    actor["id"],
                "google_sub":    None,
                "picture_url":   None,
                "last_login_at": None,
            }
            db.insert_user(new_user)
            _log_activity(
                kind="auth",
                text=f"Invited {display_name} ({role})",
                icon="check",
                tone="ok",
                who=actor["display_name"],
            )
            self._send_json({"user": auth.public_user(new_user)})
            return

        # ── Push to one or more screens ──────────────────────────
        # body: { deviceIds: [...], items: [...], mode: "replace"|"append" }
        # If deviceIds is empty/missing, push to every registered screen.
        if path == "/api/push":
            if self._require_perm("screens.push") is None:
                return
            items, skipped = _split_playable(body.get("items") or [])
            if skipped and not items:
                self._send_json({"error": "no_playable_items",
                                 "detail": "None of these videos has a video file yet (still syncing from tm:rw).",
                                 "skipped": [x.get("id") if isinstance(x, dict) else None for x in skipped]},
                                status=400)
                return
            mode = body.get("mode") or "replace"
            requested = body.get("deviceIds") or []
            # Same fan-out semantics as /api/screens/<id>/playlist —
            # selecting one member of a sync group implicitly selects
            # all members, so the group doesn't fracture on the next
            # poll. Opt out with `fanOutToGroup: false`.
            fan_out = body.get("fanOutToGroup", True) is not False
            with _STATE_LOCK:
                base_targets = [d for d in requested if d in _screens] or list(_screens.keys())
                if fan_out:
                    expanded: set[str] = set()
                    for d in base_targets:
                        st = _per_screen.get(d) or {}
                        gid = st.get("syncGroup")
                        if gid:
                            expanded.update(
                                k for k, v in _per_screen.items()
                                if v.get("syncGroup") == gid
                            )
                        expanded.add(d)
                    targets = sorted(expanded)
                else:
                    targets = base_targets
                pushed = 0
                held = 0
                live_groups: set[str] = set()   # groups whose playing loop changed
                for device_id in targets:
                    s = _ensure_screen_state(device_id)
                    # A real push ends any content test on this screen first,
                    # so it lands on the real playlist (and appends to it,
                    # not to the test clip) instead of being undone at expiry.
                    _cancel_preview_on(s)
                    # During an event the push goes to the screen's own
                    # (post-event) playlist; the event keeps playing.
                    dest, ev = _edit_target(device_id, ("items",))
                    if mode == "append":
                        # Dedupe by id when appending so the same clip can't
                        # show up twice in a row.
                        existing_ids = {x.get("id") for x in dest["items"]}
                        for v in items:
                            if v.get("id") not in existing_ids:
                                dest["items"].append(v)
                    else:
                        dest["items"] = list(items)
                    if ev is not None:
                        held += 1
                    elif fan_out and s.get("syncGroup"):
                        live_groups.add(s["syncGroup"])
                    s["revision"] += 1
                    s["pushedAt"] = time.time()
                    pushed += 1
                starts_at = {}
                for gid in sorted(live_groups):
                    starts_at[gid] = int(_reset_group_loop_epoch(gid, time.time()) * 1000)
                top_rev = max((s["revision"] for s in _per_screen.values()), default=0)
                if pushed:
                    _save_per_screen()
                if held:
                    _save_events()
            print(f"[push] mode={mode} items={len(items)} -> {pushed} screens ({held} held by an event)", file=sys.stderr)
            verb = "Replaced playlist on" if mode == "replace" else "Added to"
            held_note = f" ({held} in an event, applies when it ends)" if held else ""
            _log_activity(
                kind="push",
                text=f"{verb} {pushed} screen{'' if pushed == 1 else 's'} · {len(items)} video{'' if len(items) == 1 else 's'}{held_note}",
                icon="upload",
            )
            self._send_json({"ok": True, "screensTargeted": pushed, "screensInEvent": held,
                             "revision": top_rev, "items": len(items),
                             "groupStartsAtMs": starts_at,
                             "startsInSec": _starts_in_sec(max(starts_at.values(), default=0) or None),
                             "skipped": [x.get("id") if isinstance(x, dict) else None for x in skipped]})
            return

        # Phone setup, tablet side. Body: { deviceId, code?, waitSec?, ack? }.
        # The tablet calls this in a loop while its setup screen is showing. It
        # must present the deviceSecret it was issued at /register (it
        # registers before setup, so it always has one); new endpoint, so no
        # grace for older tablets. Answers with the code to show as a QR while
        # waiting, or the location once someone has filled it in on a phone.
        # Long-poll: when the tablet is already showing the current code
        # (`code` matches) and asks for waitSec, the request is held until the
        # setup completes or the wait runs out, so a slow link carries a couple
        # of tiny requests a minute instead of one every few seconds. The
        # tablet acks with { ack: <code> } once it has saved the location.
        if path == "/api/setup/poll":
            device_id = body.get("deviceId")
            if not isinstance(device_id, str) or not device_id:
                self._send_json({"error": "missing_device_id"}, status=400); return
            with _STATE_LOCK:
                expected = (_screens.get(device_id) or {}).get("deviceSecret") or ""
            provided = self.headers.get("X-Device-Secret") or ""
            if not expected:
                # Not registered (yet) on this server: the tablet re-registers
                # and tries again.
                self._send_json({"error": "not_registered"}, status=404); return
            if not hmac.compare_digest(provided.encode(), expected.encode()):
                self._send_json({"error": "bad_device_secret"}, status=403); return
            try:
                wait = max(0.0, min(float(body.get("waitSec") or 0), SETUP_POLL_HOLD_SEC))
            except (TypeError, ValueError):
                wait = 0.0
            shown = _normalise_setup_code(body.get("code") or "")
            now = time.time()
            with _SETUP_COND:
                _setup_prune(now)
                ack = _normalise_setup_code(body.get("ack") or "")
                if ack:
                    entry = _setup_codes.get(ack)
                    if entry and entry["deviceId"] == device_id:
                        _setup_codes.pop(ack, None)
                    self._send_json({"status": "acked"}); return
                code, entry = _setup_code_for_device(device_id, now)
                if (wait and shown == code and not entry.get("location")
                        and _setup_held["polls"] < SETUP_MAX_HELD_POLLS):
                    _setup_held["polls"] += 1
                    try:
                        _SETUP_COND.wait_for(
                            lambda: bool(entry.get("location")) or _setup_codes.get(code) is not entry,
                            timeout=min(wait, max(0.0, entry["expiresAt"] - now)),
                        )
                    finally:
                        _setup_held["polls"] -= 1
                    now = time.time()
                    _setup_prune(now)
                    # Expired while held: hand out the next code straight away.
                    code, entry = _setup_code_for_device(device_id, now)
                if entry.get("location"):
                    self._send_json({"status": "done", "code": code,
                                     "location": entry["location"]}); return
                expires_at = entry["expiresAt"]
            public = (auth.PUBLIC_URL or "").rstrip("/") \
                or f"http://{self.headers.get('Host') or 'localhost'}"
            self._send_json({
                "status":    "waiting",
                "code":      code,
                "url":       f"{public}/setup/{code}",
                "expiresIn": int(expires_at - now),
            })
            return

        # Phone setup, CMS side. Body: the location (region, city, storeId,
        # screenCode required; concept, floor, table optional). Needs the same
        # permission as editing a screen's location in the CMS.
        m_setup = re.match(r"^/api/setup/([A-Za-z0-9-]{4,16})$", path)
        if m_setup:
            user = self._require_perm("screens.push")
            if user is None:
                return
            code = _normalise_setup_code(m_setup.group(1))
            loc, err = _clean_setup_location(body)
            if err:
                self._send_json({"error": "bad_location", "detail": err}, status=400); return
            now = time.time()
            with _SETUP_COND:
                _setup_prune(now)
                entry = _setup_codes.get(code)
                if not entry:
                    self._send_json({"error": "unknown_code"}, status=404); return
                if entry.get("location"):
                    self._send_json({"error": "already_done"}, status=409); return
                entry["location"] = loc
                entry["doneAt"] = now
                entry["doneBy"] = user.get("display_name")
                # Leave the tablet a short window to collect it.
                entry["expiresAt"] = now + SETUP_DONE_KEEP_SEC
                device_id = entry["deviceId"]
                _SETUP_COND.notify_all()       # answers the tablet's held poll now
            # The screen's name is its screen code (one value, edited in one
            # place). Any older CMS rename or location override is replaced:
            # the tablet reports this same location from now on.
            name = loc["screenCode"]
            with _STATE_LOCK:
                s = _screens.get(device_id)
                if s is not None:
                    s["location"] = dict(loc)
                    s.pop("locationSetByOperator", None)
                    s.pop("nameSetByOperator", None)
                    s["name"] = name
                    _save_screens()
            _log_activity(
                kind="register",
                text=f"{name} set up from a phone",
                who=user.get("display_name"),
                icon="check",
                tone="ok",
                target=device_id,
            )
            # deviceId + storeId let the phone page go straight to the
            # screen's page in the CMS (#/screens/<storeId>/<deviceId>).
            self._send_json({"ok": True, "name": name, "deviceId": device_id,
                             "storeId": loc.get("storeId") or ""})
            return

        if path == "/api/screens/register":
            device_id = body.get("deviceId") or "unknown"
            _note_player_start(self._client_ip())
            with _STATE_LOCK:
                prev = _screens.get(device_id, {})
                # v0.1.81: if an operator has renamed this screen from the
                # CMS (nameSetByOperator), keep that name across re-
                # registration. A tablet re-registers on every app relaunch
                # / update with its *local* name — without this, the operator
                # rename would silently revert on the next restart.
                # v0.1.81: a CMS location edit (locationSetByOperator) wins over
                # whatever the tablet re-reports on re-registration too.
                location = (
                    prev.get("location") if prev.get("locationSetByOperator")
                    else body.get("location")
                )
                # The name is the screen code. A screen renamed in the CMS
                # before name and code were merged keeps that name until it's
                # next edited.
                name = (
                    (prev.get("name") if prev.get("nameSetByOperator") else None)
                    or ((location or {}).get("screenCode") if isinstance(location, dict) else None)
                    or body.get("name")
                    or device_id
                )
                _screens[device_id] = {
                    **prev,
                    "deviceId":        device_id,
                    "name":            name,
                    "location":        location,
                    "registeredAt":    time.time(),
                    "lastHeartbeat":   time.time(),
                    "appVersion":      body.get("appVersion"),
                    "appFlavor":       body.get("appFlavor"),
                    "deviceModel":     body.get("deviceModel"),
                    "ramMb":           body.get("ramMb"),
                    "screenWidth":     body.get("screenWidth"),
                    "screenHeight":    body.get("screenHeight"),
                    "orientation":     body.get("orientation"),
                }
                # v0.1.84: per-device secret for authenticating the tablet's
                # own self-edit calls. Issued once, preserved across re-
                # registration (the tablet stores it) — never regenerated, or
                # the tablet's stored copy would stop matching.
                device_secret = prev.get("deviceSecret") or secrets.token_urlsafe(24)
                _screens[device_id]["deviceSecret"] = device_secret
                is_new = "registeredAt" not in (_screens.get(device_id, {}))
                was_fresh = device_id not in _per_screen
                state = _ensure_screen_state(device_id)
                # v0.1.37: same legacy-flavor default the heartbeat
                # path applies — first-time-seen tablet starts SLOW
                # when it's the legacy build.
                if was_fresh and body.get("appFlavor") == "legacy":
                    state["pollMode"] = "slow"
                    state["lowDataMode"] = True
                    _save_per_screen()
                # v0.1.50: auto-group-by-storeId removed entirely.
                #
                # The v0.1.11 default was "tablet registers with
                # storeId → server drops it into store:<storeId>." That
                # was helpful when every screen at a store needed to be
                # in sync, but it kept biting users in the opposite
                # case: tablets at unrelated stores ending up grouped
                # purely because they happened to share a storeId, and
                # — after an APK update or fresh registration — tablets
                # silently re-joining a group the operator had
                # explicitly left.
                #
                # Sync groups are now strictly opt-in. The on-tablet
                # Join picker (staff overlay → content / device admin
                # → Sync group card, added in v0.1.36) and the CMS
                # Screen detail are the only ways a screen gets
                # grouped. Existing groups stay intact; the migration
                # below clears any auto-set "store:*" groups so the
                # current install resets cleanly.
                _save_screens()
            print(f"[register] {device_id} ({name})", file=sys.stderr)
            _log_activity(
                kind="register",
                text=f"{name} {'registered' if is_new else 're-registered'}",
                icon="check",
                tone="ok",
                target=device_id,
            )
            self._send_json({"ok": True, "screenId": device_id, "deviceSecret": device_secret})
            return

        # v0.1.15: light up every member of a sync group with a giant
        # synchronised clock so staff can stand in front of two screens
        # and visually confirm they tick on the same wall-clock second.
        # Body: { durationSec?: int (default 60) }. Returns the list of
        # screens affected.
        if path.startswith("/api/sync-groups/") and path.endswith("/calibrate"):
            group_id = urllib.parse.unquote(path[len("/api/sync-groups/"):-len("/calibrate")])
            # v0.2.9.1: auth. A CMS user with screens.command, OR a tablet
            # calibrating ITSELF — cookieless, presenting its own device secret,
            # where group_id is that screen's deviceId. Mirrors the self-edit
            # auth on /api/screens/<id>/<action> so the Device-admin Calibrate
            # button works on a no-login kiosk. Calibrating a whole multi-screen
            # group (group_id isn't a known deviceId) stays user-only.
            _cal_user = self._current_user()
            if _cal_user is not None:
                if self._require_perm("screens.command") is None:
                    return
            elif group_id in _screens:
                _provided = self.headers.get("X-Device-Secret")
                _expected = (_screens.get(group_id) or {}).get("deviceSecret")
                if _expected and _provided == _expected:
                    pass  # the device calibrating itself
                elif _provided and _provided != _expected:
                    self.send_error(403, "Invalid device secret"); return
                elif ENFORCE_DEVICE_SECRET:
                    self.send_error(403, "Device secret required"); return
                else:
                    print(f"[self-edit] {group_id} calibrate without device secret (grace)", file=sys.stderr)
            else:
                # v0.2.25: a tablet may light up the group it belongs to.
                _provided = self.headers.get("X-Device-Secret") or ""
                _member_ok = bool(_provided) and any(
                    (_per_screen.get(d) or {}).get("syncGroup") == group_id
                    and hmac.compare_digest(_provided.encode(), (m.get("deviceSecret") or "").encode())
                    for d, m in _screens.items())
                if not _member_ok and self._require_perm("screens.command") is None:
                    return
            try:
                duration_sec = int(body.get("durationSec") or 60)
            except (TypeError, ValueError):
                self.send_error(400, "durationSec must be an integer"); return
            duration_sec = max(5, min(600, duration_sec))   # clamp 5 s – 10 min
            until_ms = int((time.time() + duration_sec) * 1000)
            with _STATE_LOCK:
                # Match every screen currently tagged with this group.
                # Also accept a single-screen group_id (deviceId) so the
                # CMS can calibrate a lone screen for an eye-check of
                # the clock-sync math.
                targets = [
                    d for d, s in _per_screen.items()
                    if s.get("syncGroup") == group_id
                ]
                if not targets and group_id in _per_screen:
                    targets = [group_id]
                for tid in targets:
                    st = _ensure_screen_state(tid)
                    st["calibrateUntilMs"] = until_ms
                    # Queue a refresh command so the tablet picks up the
                    # new field on its very next /api/state poll rather
                    # than waiting up to the poll interval. The tablet's
                    # poll loop drains pendingCommands and re-fetches.
                    st["pendingCommands"].append({"command": "refresh", "at": time.time()})
                _save_per_screen()
            _log_activity(
                kind="settings",
                text=f"Calibration started on {len(targets)} screen(s) in '{group_id}' ({duration_sec}s)",
                icon="settings",
                target=group_id,
            )
            self._send_json({"ok": True, "calibrateUntilMs": until_ms, "screensTargeted": len(targets)})
            return

        # v0.2.25: start a group's loop again from the first video, together.
        if path.startswith("/api/sync-groups/") and path.endswith("/restart"):
            if self._require_perm("screens.push") is None:
                return
            group_id = urllib.parse.unquote(path[len("/api/sync-groups/"):-len("/restart")])
            with _STATE_LOCK:
                members = [d for d, st in _per_screen.items() if st.get("syncGroup") == group_id]
                if members:
                    # No revision bump: players older than v0.2.25 rebuild
                    # their queue on one and start playing straight away,
                    # which undoes the coordinated start. Newer players see
                    # the new start time on their next heartbeat reply.
                    starts_ms = int(_reset_group_loop_epoch(group_id, time.time()) * 1000)
            if not members:
                self.send_error(404, "No screens in that group"); return
            n = len(members)
            _log_activity(kind="settings", icon="refresh", target=group_id,
                          text=f"Restarted sync group '{group_id}' ({n} screen{'' if n == 1 else 's'})")
            self._send_json({"ok": True, "screensTargeted": n, "groupStartsAtMs": starts_ms,
                             "startsInSec": _starts_in_sec(starts_ms)})
            return

        # v0.2.25: rename a group. The name IS the id, so this moves every
        # member and the loop start across together; nothing restarts.
        if path.startswith("/api/sync-groups/") and path.endswith("/rename"):
            if self._require_perm("screens.push") is None:
                return
            group_id = urllib.parse.unquote(path[len("/api/sync-groups/"):-len("/rename")])
            new_name = " ".join(str(body.get("name") or "").split())[:60]
            if not new_name:
                self.send_error(400, "A name is needed"); return
            with _STATE_LOCK:
                members = [d for d, st in _per_screen.items() if st.get("syncGroup") == group_id]
                taken = new_name != group_id and any(
                    st.get("syncGroup") == new_name for st in _per_screen.values())
                if members and not taken and new_name != group_id:
                    for d in members:
                        _per_screen[d]["syncGroup"] = new_name
                    if group_id in _sync_groups:
                        _sync_groups[new_name] = _sync_groups.pop(group_id)
                        _save_sync_groups()
                    _save_per_screen_soon()
            if not members:
                self.send_error(404, "No screens in that group"); return
            if taken:
                self.send_error(409, "Another group already has that name"); return
            _log_activity(kind="settings", icon="settings", target=new_name,
                          text=f"Renamed sync group '{group_id}' to '{new_name}'")
            self._send_json({"ok": True, "name": new_name, "screensTargeted": len(members)})
            return

        if path == "/api/screens/heartbeat":
            # Rich heartbeat — tablet streams device info every tick so the
            # CMS can render a true "Status" panel on screen detail.
            device_id = body.get("deviceId") or "unknown"
            with _STATE_LOCK:
                s = _screens.get(device_id)
                if not s:
                    s = {
                        "deviceId": device_id,
                        "name": body.get("name") or device_id,
                        "registeredAt": time.time(),
                    }
                    _screens[device_id] = s
                # Merge anything the tablet sent. None values mean "no change".
                for key in (
                    "name", "location", "appVersion", "appFlavor", "deviceModel",
                    "ramMb", "screenWidth", "screenHeight", "orientation",
                    "tier", "cachedVideoIds", "cacheBytes", "freeStorageBytes",
                    "currentRevision", "status",
                    # v0.1.14: HDMI modes the box can output. Tablet
                    # enumerates Display.getSupportedModes() and pushes
                    # them up so the CMS can render a picker. Shape:
                    # [{"id": <int>, "w": <int>, "h": <int>, "hz": <float>}, ...]
                    # plus "activeDisplayMode": <int> for the currently-
                    # selected mode id (useful for showing a checkmark
                    # in the picker without the tablet first acking the
                    # override).
                    "supportedModes", "activeDisplayMode",
                    # v0.1.23: decoder-class tier (low|medium|high) and
                    # the per-item safe bitrate ceiling (Mbps) derived
                    # from RAM. CMS uses these to flag library entries
                    # that would crash a particular screen before the
                    # operator pushes them. The tablet itself enforces
                    # the cap; reporting it is just so the CMS can warn.
                    "decoderTier", "safeBitrateMbps",
                    # v0.2.16: OS + WebView versions (the office-board ask:
                    # we couldn't tell remotely which WebView a box had),
                    # and web page mode health. playerContentMode is what
                    # the player is ACTUALLY showing, vs contentMode which
                    # is what the CMS asked for. Host only — never the URL.
                    "androidVersion", "androidSdk", "webViewPackage", "webViewVersion",
                    "playerContentMode", "webStatus", "webLoadedHost", "webLastLoadAt",
                    "webLastError", "webLastErrorAt",
                    # v0.2.17: the size the page actually sees ("1920x1080"),
                    # after the player's page-width scaling.
                    "webViewport",
                    # v0.2.22: is the auto-confirm accessibility service on?
                    # Off (or not reported, pre-0.2.22) = no automatic
                    # updates, and the CMS flags the screen.
                    "autoConfirmEnabled",
                    # v0.2.23: is the screen on, is Android's lock screen up,
                    # and is the player holding the box awake right now.
                    "screenOn", "keyguardLocked", "awakeHeld",
                    # v0.2.25: one line from the web player about what its
                    # video is doing (stored or streaming, frozen, why).
                    "videoReport",
                    # A PC running tm:rw Screens for Windows (web player
                    # 1.3.2+): app version, Windows edition, graphics, uptime.
                    "windows",
                ):
                    val = body.get(key)
                    if key == "windows":
                        val = _clean_windows_report(val)
                    if val is None:
                        continue
                    if key in ("screenOn", "keyguardLocked", "awakeHeld"):
                        val = bool(val)
                    # Belt and braces: the player already reports errors
                    # without the page URL, but strip any URL that slips
                    # into the error text so a display token can't end up
                    # in the CMS.
                    if key == "webLastError" and isinstance(val, str):
                        val = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "<url>", val)[:300]
                    if key == "webViewport":
                        val = str(val)[:32]
                    if key == "videoReport":
                        val = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "<url>", str(val))[:420]
                    # v0.1.81: a CMS rename sets nameSetByOperator. The tablet
                    # keeps reporting its *local* name on every heartbeat, so
                    # skip the name merge once an operator has overridden it —
                    # otherwise the rename would be clobbered seconds later.
                    if key == "name" and s.get("nameSetByOperator"):
                        continue
                    # v0.1.81: same override for location — once an operator
                    # edits region/city/store/concept from the CMS, don't let
                    # the tablet's reported location overwrite it.
                    if key == "location" and s.get("locationSetByOperator"):
                        continue
                    s[key] = val
                # The name is the screen code (see register).
                if not s.get("nameSetByOperator"):
                    _loc = s.get("location")
                    _code = _loc.get("screenCode") if isinstance(_loc, dict) else None
                    if _code:
                        s["name"] = _code
                # v0.2.25: how the player's sync is going (see _clean_sync_report).
                sync_report = _clean_sync_report(body.get("sync"))
                if sync_report is not None:
                    s["syncStatus"] = sync_report
                s["lastHeartbeat"] = time.time()
                # v0.1.37: pick the right pollMode default for a brand-
                # new tablet. Legacy flavor (Android 6/7 hardware on
                # event wifi) starts SLOW (5 min); modern stays NORMAL
                # (60 s). Only applies on first registration — we never
                # clobber a value the CMS or staff overlay has already
                # chosen. `was_fresh` checks _per_screen membership
                # before _ensure_screen_state lazily creates it.
                was_fresh = device_id not in _per_screen
                state = _ensure_screen_state(device_id)
                if was_fresh and body.get("appFlavor") == "legacy":
                    state["pollMode"] = "slow"
                    state["lowDataMode"] = True
                    _save_per_screen()
                # Coalesced, NOT _save_screens(): this fires for every beat of
                # every screen, and a full-object rewrite per beat put the fleet
                # permanently over the GCS ~1/sec per-object write cap, which is
                # what took the whole CMS down. See _save_screens_soon.
                _save_screens_soon()
                # v0.2.25: the group's loop start, so a player can notice a
                # restart within one heartbeat (compare with the anchor it
                # holds) and re-check without waiting for its next poll.
                sg = state.get("syncGroup")
                loop_ms = (int(float(_sync_groups[sg]["loopStartedAt"]) * 1000)
                           if sg and sg in _sync_groups else None)
            if sync_report is not None and _ads["live"]:
                _ads_note_playing(device_id, sync_report)
            self._send_json({
                "ok":          True,
                "revision":    state["revision"],
                "mixSplash":   state["mixSplash"],
                "syncLoopStartedAtMs": loop_ms,
            })
            return

        # v0.1.25: tablets ship batches of warning/error log entries
        # here on every heartbeat tick. Stored as JSON lines in
        # <logs_dir>/<deviceId>.jsonl so the file grows monotonically
        # without a per-entry-file fan-out. Auth-free for the same
        # reason as /api/crashes — a tablet shipping diagnostics
        # might not have a valid CMS session at the moment it's
        # uploading. Size-cap below keeps a flapping tablet from
        # filling disk.
        if path == "/api/logs":
            # NB: do NOT call self._read_json() again here. The body is
            # already read once at the top of _serve_api_post (the shared
            # `body = self._read_json()`). A second read calls
            # rfile.read(Content-Length) on an already-drained stream and
            # blocks until the socket times out on any keep-alive client
            # (OkHttp on the tablets, browsers, .NET) — which silently
            # broke log shipping fleet-wide from v0.1.25 until v0.1.74.
            # Reuse the parsed body from above.
            if not isinstance(body, dict) or not body:
                self.send_error(400, "Empty or non-JSON body"); return
            device_id = (body.get("deviceId") or "unknown")[:80]
            safe_dev = re.sub(r"[^a-zA-Z0-9_.-]+", "_", device_id) or "unknown"
            entries = body.get("entries")
            if not isinstance(entries, list) or not entries:
                self._send_json({"ok": True, "wrote": 0}); return
            target = LOGS_DIR / f"{safe_dev}.jsonl"
            app_version = body.get("appVersion") or "unknown"
            lines = []
            for e in entries:
                if not isinstance(e, dict):
                    continue
                record = {
                    "deviceId":   device_id,
                    "appVersion": app_version,
                    "time":       e.get("time"),
                    "level":      e.get("level"),
                    "tag":        e.get("tag"),
                    "message":    e.get("message"),
                }
                if e.get("cause"):
                    record["cause"] = e.get("cause")
                lines.append(json.dumps(record).encode("utf-8") + b"\n")
            # Written by a background thread: on gcsfuse an append
            # re-uploads the whole file (up to 2 MB), about 256 ms that the
            # tablet used to wait for. See _queue_device_log.
            _queue_device_log(target, b"".join(lines))
            self._send_json({"ok": True, "wrote": len(entries)})
            return

        # v0.1.21: tablets POST crash reports here on the launch
        # after they crash. Authentication is intentionally
        # tablet-friendly — the device might not have a valid user
        # session at the moment it's shipping a crash (e.g. the
        # crash itself wiped the session). We do not gate this on
        # _require_perm; the only abuse vector is filling disk,
        # which we cap below.
        if path == "/api/crashes":
            # Same fix as /api/logs above: reuse the body already read at
            # the top of _serve_api_post. Re-reading drained rfile here
            # hung every crash upload on keep-alive clients, so crash
            # reports never reached the server from v0.1.21 until v0.1.74.
            if not isinstance(body, dict) or not body:
                self.send_error(400, "Empty or non-JSON body"); return
            CRASHES_DIR.mkdir(parents=True, exist_ok=True)
            # Trim runaway spool: keep at most 500 files. Drop the
            # oldest when we'd exceed it. Generous cap so a flapping
            # tablet has room to log, low enough to fit comfortably
            # on /data.
            existing = sorted(CRASHES_DIR.glob("*.json"))
            while len(existing) >= 500:
                try:
                    existing[0].unlink()
                except Exception:
                    pass
                existing.pop(0)
            device_id = (body.get("deviceId") or "unknown")[:80]
            time_ms = int(body.get("timeMs") or time.time() * 1000)
            # Sanitise the deviceId chunk so it can't escape the
            # directory or contain shell-unfriendly characters.
            safe_dev = re.sub(r"[^a-zA-Z0-9_.-]+", "_", device_id) or "unknown"
            target = CRASHES_DIR / f"{safe_dev}-{time_ms}.json"
            target.write_text(json.dumps(body, indent=2), encoding="utf-8")
            screen_name = (_screens.get(device_id) or {}).get("name") or device_id
            _log_activity(
                kind="crash",
                text=f"Crash reported by {screen_name}: {body.get('exceptionClass') or 'unknown'}",
                icon="warning",
                tone="err",
                target=device_id,
            )
            self._send_json({"ok": True})
            return

        # ── Manually trigger a library scan (Drive Sync → Sync now) ─
        if path == "/api/library/refresh":
            if self._require_perm("library.sync") is None:
                return
            # v0.1.65: also drop the tm:rw brand/video caches so the next
            # /api/library re-pulls assigned videos + logos immediately.
            # "Sync now" is the operator's "go get the latest" button —
            # it should reflect a video they just registered in the asset
            # manager without waiting out the 5-min TTL.
            _reset_tmrw_caches()
            # Run on a background thread so the HTTP request doesn't hold up
            # the response. The UI polls /api/library/info to see when it's done.
            # v0.1.46: manual triggers always force a full scan — the
            # short-circuit is for the daily auto-sync, not for an
            # operator who just clicked Sync now expecting fresh data.
            threading.Thread(
                target=run_library_scan, kwargs={"force_full": True}, daemon=True,
            ).start()
            _log_activity(
                kind="sync",
                text="Drive sync started",
                icon="sync",
            )
            self._send_json({"ok": True, "queued": True})
            return

        # v0.2.26: POST /api/promotions { source, promotions: [{sku, name, city,
        # currency, start, end, price, was}] } replaces every promotion from
        # that source (an empty list removes them). Screens showing a product
        # whose price changes right now are refreshed straight away; the rest
        # change on their dates.
        if path == "/api/promotions":
            actor = self._require_perm("prices.edit")
            if actor is None:
                return
            source = str(body.get("source") or "").strip()[:80]
            if not source:
                self._send_json({"error": "bad_source", "detail": "Name the promotions sheet (source)."}, status=400)
                return
            if source in (_SQUARE_SOURCE, _CMS_SOURCE):
                self._send_json({"error": "bad_source",
                                 "detail": f"'{source}' promotions can't be loaded as a sheet."}, status=400)
                return
            raw = body.get("promotions")
            if not isinstance(raw, list) or len(raw) > 5000:
                self._send_json({"error": "bad_promotions", "detail": "promotions must be a list"}, status=400)
                return
            try:
                new = {}
                for r in raw:
                    e = _clean_promotion(r, source)
                    new[e["id"]] = e
            except ValueError as e:
                self._send_json({"error": "bad_promotion", "detail": str(e)}, status=400)
                return
            with _STATE_LOCK:
                saved, live, screens, text = _replace_promotions(source, new)
            _atomic_write_text(PROMOTIONS_JSON, text)
            _log_activity(
                kind="settings", icon="edit", who=actor.get("display_name"),
                text=(f"Promotions '{source}': {len(new)} saved, {live} on now"
                      + (f", on {', '.join(screens)}" if screens else "")) if new
                     else f"Promotions '{source}' removed",
            )
            self._send_json({"ok": True, "saved": len(new), "liveNow": live, "screens": screens})
            return

        # v0.2.29: POST /api/promotions/add { mediaUrl, sku, city, name, start,
        # end, price, was, wasConfirmed } adds one promotion from a video's
        # price box. A "was" price shows crossed out on the card, so whoever
        # adds one confirms it's the price the store charged before the offer
        # (a made-up one is against the law in the UK and elsewhere); the CMS
        # keeps their name with it. The same product, city, dates and name
        # again replaces the first.
        if path == "/api/promotions/add":
            actor = self._require_perm("prices.edit")
            if actor is None:
                return
            mpath = _media_path(body.get("mediaUrl"))
            if body.get("was") not in (None, "") and body.get("wasConfirmed") is not True:
                self._send_json({"error": "was_unconfirmed",
                                 "detail": "Tick to confirm the store charged the was price before the offer."},
                                status=400)
                return
            try:
                e = _clean_promotion({k: body.get(k) for k in
                                      ("sku", "city", "currency", "name", "start", "end", "price", "was")},
                                     _CMS_SOURCE, by=actor.get("display_name") if body.get("was") else None)
            except ValueError as err:
                self._send_json({"error": "bad_promotion", "detail": str(err)}, status=400)
                return
            if body.get("was") not in (None, "") and not e["was"]:
                self._send_json({"error": "bad_promotion",
                                 "detail": "The was price must be more than the offer price."}, status=400)
                return
            with _STATE_LOCK:
                mine = {x["id"]: x for x in _promotions.get("entries") or [] if x.get("source") == _CMS_SOURCE}
                mine[e["id"]] = e
                saved, live, screens, text = _replace_promotions(_CMS_SOURCE, mine)
                sheet = _price_sheet(mpath) if mpath else None
            _atomic_write_text(PROMOTIONS_JSON, text)
            _log_activity(kind="settings", icon="edit", who=actor.get("display_name"),
                          text=f"Promotion '{e['name']}' for {e['sku']} in {e['city']}, {e['start']} to {e['end']}"
                               + (f", on {', '.join(screens)}" if screens else ""))
            self._send_json({"ok": True, "promotion": e, "on": _promo_active(e), "screens": screens,
                             "sheet": sheet})
            return

        # v0.2.29: POST /api/promotions/remove { id, mediaUrl } takes one
        # promotion off. New York's Square ones come back with the next sync,
        # so they're changed in Square instead.
        if path == "/api/promotions/remove":
            actor = self._require_perm("prices.edit")
            if actor is None:
                return
            pid = str(body.get("id") or "")
            mpath = _media_path(body.get("mediaUrl"))
            with _STATE_LOCK:
                hit = next((x for x in _promotions.get("entries") or [] if x["id"] == pid), None)
                if hit is None:
                    self._send_json({"error": "not_found", "detail": "That promotion has gone already."},
                                    status=404)
                    return
                if hit.get("source") == _SQUARE_SOURCE:
                    self._send_json({"error": "from_square",
                                     "detail": "This promotion comes from Square. Change it there."}, status=400)
                    return
                rest = {x["id"]: x for x in _promotions.get("entries") or []
                        if x.get("source") == hit.get("source") and x["id"] != pid}
                _, _, screens, text = _replace_promotions(hit.get("source"), rest)
                sheet = _price_sheet(mpath) if mpath else None
            _atomic_write_text(PROMOTIONS_JSON, text)
            _log_activity(kind="settings", icon="edit", who=actor.get("display_name"),
                          text=f"Promotion '{hit['name']}' for {hit['sku']} in {hit['city']} removed"
                               + (f", on {', '.join(screens)}" if screens else ""))
            self._send_json({"ok": True, "screens": screens, "sheet": sheet})
            return

        # v0.2.26: POST /api/library/prices
        #   { mediaUrl, prices: {cad: 199, ...}, products: {"<name>": {...}} }
        # Sets the prices typed in for one video, replacing what was there;
        # nothing left in either means "use the index's again". Every screen
        # showing that video's product card gets it on its next poll.
        if path == "/api/library/prices":
            actor = self._require_perm("prices.edit")
            if actor is None:
                return
            mpath = _media_path(body.get("mediaUrl"))
            if not mpath.startswith(("/media/", "/uploaded/")):
                self._send_json({"error": "bad_media", "detail": "Which video? mediaUrl is missing."}, status=400)
                return
            try:
                prices = _clean_prices(body.get("prices"))
                raw_products = body.get("products") or {}
                if not isinstance(raw_products, dict):
                    raise ValueError("products must be an object")
                products = {}
                for name, pr in raw_products.items():
                    cleaned = _clean_prices(pr)
                    if str(name).strip() and cleaned:
                        products[str(name)] = cleaned
            except ValueError as e:
                self._send_json({"error": "bad_price", "detail": str(e)}, status=400)
                return
            # A video showing another's card shares its prices (see _card_links).
            own, mpath = mpath, _card_source(mpath)
            v = _library_video_by_path(mpath) or {}
            title = v.get("productLine") or v.get("title") or mpath
            with _STATE_LOCK:
                if prices or products:
                    _manual_prices[mpath] = {
                        "prices": prices,
                        "products": products,
                        "title": v.get("title"),
                        "brand": v.get("brand"),
                        "updatedAt": _now_utc().isoformat(timespec="seconds"),
                        "updatedBy": actor.get("display_name"),
                    }
                else:
                    _manual_prices.pop(mpath, None)
                text = json.dumps(_manual_prices, indent=2)
                _ENRICHED_CARD_CACHE["etag"] = None     # rebuild the cards
                screens = _push_price_change(mpath)
                sheet = _price_sheet(own)
            _atomic_write_text(MANUAL_PRICES_JSON, text)
            shown = ", ".join(f"{k} {n:g}" for k, n in prices.items())
            if products:
                shown = ", ".join(x for x in (shown, f"{len(products)} product(s)") if x)
            _log_activity(
                kind="settings",
                text=(f"Price for '{title}' set: {shown}" if shown
                      else f"Price for '{title}' back to the index's"),
                icon="edit",
                who=actor.get("display_name"),
            )
            self._send_json({"ok": True, "sheet": sheet, "screens": screens})
            return

        # v0.2.26: POST /api/library/card-link { mediaUrl, from }
        # Shows a library video's product card (name, description, photo,
        # prices, promotions) on another video, such as a CMS upload a Drive
        # re-scan has dropped from the library. An empty `from` removes it.
        # Storage plan step 2: POST /api/media-delivery
        #   { storeId | deviceId, mode: "proxy" | "redirect" | null }
        # null clears it (a screen then follows its store; a store, proxy).
        if path == "/api/media-delivery":
            actor = self._require_perm("settings.edit")
            if actor is None:
                return
            store_id = (body.get("storeId") or "").strip() if isinstance(body.get("storeId"), str) else ""
            device_id = (body.get("deviceId") or "").strip() if isinstance(body.get("deviceId"), str) else ""
            mode = body.get("mode")
            if bool(store_id) == bool(device_id) or (mode is not None and mode not in MEDIA_DELIVERY_MODES):
                self._send_json({"error": "bad_request",
                                 "detail": "Send one of storeId or deviceId, and mode proxy, redirect or null."},
                                status=400)
                return
            with _STATE_LOCK:
                part = _media_delivery.setdefault("screens" if device_id else "stores", {})
                key = device_id or store_id
                if mode is None:
                    part.pop(key, None)
                else:
                    part[key] = mode
                text = json.dumps(_media_delivery, indent=2)
            _atomic_write_text(MEDIA_DELIVERY_JSON, text)
            _log_activity(
                kind="settings",
                text=(f"Video delivery for {'screen' if device_id else 'store'} {key}: "
                      f"{mode or 'default'}"),
                icon="edit",
                who=actor.get("display_name"),
            )
            self._send_json({"ok": True, **_media_delivery})
            return

        if path == "/api/library/card-link":
            actor = self._require_perm("prices.edit")
            if actor is None:
                return
            mpath = _media_path(body.get("mediaUrl"))
            src = _media_path(body.get("from")) if body.get("from") else ""
            if not mpath.startswith(("/media/", "/uploaded/")):
                self._send_json({"error": "bad_media", "detail": "Which video? mediaUrl is missing."}, status=400)
                return
            v = _library_video_by_path(src) if src else None
            with _STATE_LOCK:
                if src and (v is None or src == mpath or src in _card_links
                            or any(l.get("from") == mpath for l in _card_links.values())):
                    bad = True
                else:
                    bad = False
                    if src:
                        _card_links[mpath] = {
                            "from": src,
                            "title": v.get("title"),
                            "updatedAt": _now_utc().isoformat(timespec="seconds"),
                            "updatedBy": actor.get("display_name"),
                        }
                    else:
                        _card_links.pop(mpath, None)
                    text = json.dumps(_card_links, indent=2)
                    screens = _push_price_change(mpath)
                    sheet = _price_sheet(mpath)
            if bad:
                self._send_json({"error": "bad_link",
                                 "detail": "Pick a video from the library that doesn't use another video's card."},
                                status=400)
                return
            _atomic_write_text(CARD_LINKS_JSON, text)
            name = (v or {}).get("productLine") or (v or {}).get("title")
            _log_activity(
                kind="settings",
                text=(f"Product card for '{mpath.rsplit('/', 1)[-1]}' now from '{name}'" if src
                      else f"Product card link removed from '{mpath.rsplit('/', 1)[-1]}'"),
                icon="edit",
                who=actor.get("display_name"),
            )
            self._send_json({"ok": True, "sheet": sheet, "screens": screens})
            return

        # v0.1.68: refresh a single brand folder. Body: { brand }.
        # Re-scans just that folder and merges into library.json,
        # skipping the full-tree walk — fast when one brand changed.
        if path == "/api/library/refresh-folder":
            if self._require_perm("library.sync") is None:
                return
            brand = (body.get("brand") or "").strip()
            if not brand:
                self._send_json({"error": "missing_brand"}, status=400); return
            _reset_tmrw_caches()   # the brand's tm:rw videos may have changed too
            with _SYNC_LOCK:
                after_current = bool(_sync_state["running"])
            # Runs now, or straight after a scan that's already running
            # (run_library_scan queues it).
            threading.Thread(
                target=run_library_scan,
                kwargs={"force_full": True, "only_brand": brand},
                daemon=True,
            ).start()
            _log_activity(
                kind="sync",
                text=(f"Refreshing folder '{brand}' after the scan that's running" if after_current
                      else f"Refreshing folder '{brand}'"),
                icon="sync",
            )
            self._send_json({"ok": True, "queued": True, "afterCurrent": after_current, "brand": brand})
            return

        # ── Custom stores (v0.1.38) ──────────────────────────────
        # POST /api/stores  { id, name, address, city, kind? }
        # Adds a store to the dynamic taxonomy used by both clients.
        # Built-ins live in app/components/data.jsx + LocationTaxonomy.kt
        # and can't be edited from here — the form just appends.
        # v0.2.15: kind "office" marks a non-retail location; the tablet
        # skips the concept question for it at setup.
        if path == "/api/stores":
            if self._require_perm("settings.edit") is None:
                return
            raw_id = (body.get("id") or "").strip().lower()
            name = (body.get("name") or "").strip()
            address = (body.get("address") or "").strip()
            city = (body.get("city") or "").strip()
            kind = (body.get("kind") or "retail").strip().lower()
            if kind not in _STORE_KINDS:
                self._send_json({"error": "bad_kind", "detail": "kind must be 'retail' or 'office'"}, status=400); return
            # Slug: only kebab-case lowercase alnum + hyphens. Anything
            # else would clash with existing built-in ids that this
            # shape expects ("smartech-selfridges", "tmrw-rinascente").
            slug_ok = bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", raw_id))
            if not slug_ok:
                self._send_json({"error": "bad_id", "detail": "id must be kebab-case lowercase, 2-63 chars"}, status=400); return
            if not name:
                self._send_json({"error": "bad_name"}, status=400); return
            if not city:
                self._send_json({"error": "bad_city"}, status=400); return
            # Reject collisions with known built-in ids so a custom
            # entry can't shadow a real retail store the picker
            # already shows.
            builtin_ids = {st["id"] for st in BUILTIN_STORES}
            with _STATE_LOCK:
                if raw_id in builtin_ids:
                    self._send_json({"error": "reserved_id"}, status=409); return
                if raw_id in _custom_stores:
                    self._send_json({"error": "duplicate_id"}, status=409); return
                store = {"id": raw_id, "name": name, "address": address, "city": city, "kind": kind}
                _custom_stores[raw_id] = store
                _save_custom_stores()
            _log_activity(
                kind="settings",
                text=f"Added {'office' if kind == 'office' else 'store'} '{name}' ({raw_id})",
                icon="plus",
            )
            self._send_json({"ok": True, "store": store})
            return

        # v0.2.15: create an event. Admin-scoped (events.edit); starts in
        # state="draft" and does nothing to the fleet until POST
        # /api/events/<id>/start fires. targetMode defaults to "stores"
        # with an empty list — the operator fills in details via PATCH
        # before activating. Deliberately permissive on create to support
        # multi-step wizards in the CMS; the real validation happens at
        # start-time (empty playlist / empty targets refused there).
        if path == "/api/events":
            if self._require_perm("events.edit") is None:
                return
            patch, err = _validate_event_payload(body, require_name=True)
            if err:
                self._send_json({"error": "invalid", "detail": err}, status=400); return
            patch.setdefault("targetMode", "stores")
            patch.setdefault("stores", [])
            patch.setdefault("screens", [])
            patch.setdefault("splashes", {})
            patch.setdefault("splashOn", True)
            patch.setdefault("screenAssignments", {})
            patch.setdefault("overrides", {})
            patch.setdefault("startAt", None)
            patch.setdefault("endAt", None)
            base_slug = _slug(patch["name"]) or "event"
            actor = self._current_user() or {}
            with _STATE_LOCK:
                existing_ids = {e.get("id") for e in _events}
                ev_id = base_slug
                suffix = 2
                while ev_id in existing_ids:
                    ev_id = f"{base_slug}-{suffix}"
                    suffix += 1
                now_iso = _now_utc().isoformat()
                record = {
                    "id":                ev_id,
                    "name":              patch["name"],
                    "startAt":           patch["startAt"],
                    "endAt":             patch["endAt"],
                    "targetMode":        patch["targetMode"],
                    "stores":            patch["stores"],
                    "screens":           patch["screens"],
                    "splashes":          patch["splashes"],
                    "splashOn":          patch["splashOn"],
                    "screenAssignments": patch["screenAssignments"],
                    "overrides":         patch["overrides"],
                    "state":             "draft",
                    "snapshots":         {},
                    "createdBy":         actor.get("email") or actor.get("display_name"),
                    "createdAt":         now_iso,
                    "updatedAt":         now_iso,
                    "startedAt":         None,
                    "endedAt":           None,
                }
                _events.append(record)
                _save_events()
            _log_activity(
                kind="event",
                text=f"Created event '{record['name']}'",
                icon="plus",
                who=actor.get("display_name"),
            )
            self._send_json({"event": _public_event(record)})
            return

        # v0.2.15 E2.5: Preview content on one screen. Snapshots the
        # screen's current state, overrides with the supplied items,
        # sets an expiry timestamp that the event-scheduler daemon
        # watches — on expiry the snapshot is restored automatically.
        # Lets operators verify a new clip plays correctly on real
        # hardware before pushing it to the fleet.
        #
        # Body: { items: [{id, url, durationSec, type?, ...}, ...],
        #         durationSec: int (how long to run the preview; capped
        #                           at 1800 so a forgotten preview can't
        #                           hold a screen hostage) }
        # Refuses if the screen is currently in an active event
        # (preview over a takeover would double-snapshot).
        m_screen_preview = re.match(r"^/api/screens/([^/]+)/preview$", path)
        if m_screen_preview:
            if self._require_perm("screens.push") is None:
                return
            device_id = m_screen_preview.group(1)
            raw_items = body.get("items") or []
            if not isinstance(raw_items, list) or not raw_items:
                self._send_json({"error": "no_items",
                                 "detail": "items[] is required (at least one)"},
                                status=400); return
            try:
                run_sec = int(body.get("durationSec") or 60)
            except (TypeError, ValueError):
                run_sec = 60
            run_sec = max(10, min(1800, run_sec))
            # Validate the items.
            cleaned_items = []
            for i, raw in enumerate(raw_items):
                if not isinstance(raw, dict) or not raw.get("url"):
                    self._send_json({"error": "invalid_item",
                                     "detail": f"items[{i}] needs a url"},
                                    status=400); return
                cleaned_items.append({
                    "id":          raw.get("id") or f"preview-{int(time.time()*1000)}-{i}",
                    "title":       raw.get("title") or "Preview",
                    "brand":       raw.get("brand"),
                    "product":     raw.get("product"),
                    "durationSec": raw.get("durationSec") or 15,
                    "url":         raw.get("url"),
                    "sizeMb":      raw.get("sizeMb"),
                    "width":       raw.get("width"),
                    "height":      raw.get("height"),
                    "type":        raw.get("type") or "video",
                })
            actor = self._current_user() or {}
            with _STATE_LOCK:
                if device_id not in _screens:
                    self._send_json({"error": "unknown_screen"}, status=404); return
                # Refuse while a real event is active for this screen —
                # preview overriding an event would corrupt the event's
                # snapshot. Operator must stop the event first.
                active = _active_event_for_screen(
                    device_id,
                    (_screens.get(device_id, {}).get("location") or {}).get("storeId"),
                )
                if active:
                    self._send_json({"error": "event_active",
                                     "detail": f"'{active.get('name')}' is live on this screen; stop it first."},
                                    status=409); return
                s = _ensure_screen_state(device_id)
                # If a preview is ALREADY in progress on this screen,
                # keep the ORIGINAL snapshot (so restore still works)
                # and just swap the live items — the operator is
                # iterating on the test, not nesting.
                if not s.get("_previewSnapshot"):
                    s["_previewSnapshot"] = {k: s.get(k) for k in _EVENT_SNAPSHOT_FIELDS}
                s["items"] = cleaned_items
                s["mixSplash"] = False  # test content alone, no splash interleave
                s["contentMode"] = "playlist"  # a web page screen shows the clip too; restore flips it back
                s["revision"] = int(s.get("revision") or 0) + 1
                now_s = time.time()
                s["pushedAt"] = now_s
                expires_at_ms = int(now_s * 1000) + run_sec * 1000
                s["_previewExpiresAtMs"] = expires_at_ms
                _save_per_screen_soon()
                screen_name = (_screens.get(device_id) or {}).get("name") or device_id
            _log_activity(
                kind="preview",
                text=f"Testing {len(cleaned_items)} clip{'' if len(cleaned_items) == 1 else 's'} on {screen_name} for {run_sec}s",
                icon="check",
                who=actor.get("display_name"),
                target=device_id,
            )
            self._send_json({
                "ok": True,
                "deviceId": device_id,
                "expiresAtMs": expires_at_ms,
                "durationSec": run_sec,
            })
            return

        # v0.2.15: sign off an event. Flips state draft -> signed-off,
        # locks the record as ready-to-run, and starts advertising its
        # content as a preload hint to targeted screens in their
        # /api/state response (see _preload_items_for_screen). Caches
        # ahead of startAt so there's no download gap when the event
        # auto-activates. Validation mirrors /start: splashes required,
        # at least one target, no overlap with another already-live
        # event.
        m_ev_signoff = re.match(r"^/api/events/([a-z0-9][a-z0-9-]*)/sign-off$", path)
        if m_ev_signoff:
            if self._require_perm("events.edit") is None:
                return
            ev_id = m_ev_signoff.group(1)
            actor = self._current_user() or {}
            with _STATE_LOCK:
                ev = next((e for e in _events if e.get("id") == ev_id), None)
                if ev is None:
                    self._send_json({"error": "not_found"}, status=404); return
                if ev.get("state") == "active":
                    self._send_json({"error": "already_active"}, status=409); return
                if ev.get("state") == "signed-off":
                    self._send_json({"error": "already_signed_off"}, status=409); return
                sp = ev.get("splashes") or {}
                if not sp.get("portrait") or not sp.get("landscape"):
                    self._send_json({"error": "missing_splashes",
                                     "detail": "Both portrait and landscape splashes must be set before sign-off."},
                                    status=400); return
                targets = _target_screen_ids_for_event(ev)
                if not targets:
                    self._send_json({"error": "no_targets",
                                     "detail": "No screens match this event's target"},
                                    status=400); return
                ev["state"] = "signed-off"
                ev["signedOffAt"] = _now_utc().isoformat()
                ev["signedOffBy"] = actor.get("email") or actor.get("display_name")
                ev["updatedAt"] = ev["signedOffAt"]
                _save_events()
            _log_activity(
                kind="event",
                text=f"Signed off event '{ev['name']}' — content will preload to {len(targets)} screen(s)",
                icon="check",
                tone="ok",
                who=actor.get("display_name"),
            )
            self._send_json({"event": _public_event(ev)})
            return

        # v0.2.15: un-sign-off an event. Flips signed-off -> draft so
        # the operator can edit targets/dates again. Refuses if already
        # active (operator should /stop + edit + sign-off again).
        m_ev_unsign = re.match(r"^/api/events/([a-z0-9][a-z0-9-]*)/un-sign-off$", path)
        if m_ev_unsign:
            if self._require_perm("events.edit") is None:
                return
            ev_id = m_ev_unsign.group(1)
            actor = self._current_user() or {}
            with _STATE_LOCK:
                ev = next((e for e in _events if e.get("id") == ev_id), None)
                if ev is None:
                    self._send_json({"error": "not_found"}, status=404); return
                if ev.get("state") != "signed-off":
                    self._send_json({"error": "not_signed_off"}, status=409); return
                ev["state"] = "draft"
                ev["updatedAt"] = _now_utc().isoformat()
                ev.pop("signedOffAt", None)
                ev.pop("signedOffBy", None)
                _save_events()
            _log_activity(
                kind="event",
                text=f"Un-signed-off event '{ev['name']}'",
                icon="check",
                who=actor.get("display_name"),
            )
            self._send_json({"event": _public_event(ev)})
            return

        # v0.2.15: start an event. Takes a snapshot of every targeted
        # screen's state, overrides each with the event's playlist +
        # settings, flips the event to state="active". Operator-friendly
        # permission (events.activate) so a store manager can trigger a
        # pre-staged event without having edit rights on the record.
        # Accepts events in state="draft" (manual) OR "signed-off"
        # (operator chose to start early, before the scheduler would).
        m_ev_start = re.match(r"^/api/events/([a-z0-9][a-z0-9-]*)/start$", path)
        if m_ev_start:
            if self._require_perm("events.activate") is None:
                return
            ev_id = m_ev_start.group(1)
            actor = self._current_user() or {}
            with _STATE_LOCK:
                ev = next((e for e in _events if e.get("id") == ev_id), None)
                if ev is None:
                    self._send_json({"error": "not_found"}, status=404); return
                if ev.get("state") == "active":
                    self._send_json({"error": "already_active"}, status=409); return
                # v0.2.15: splashes are the universal fallback; both
                # orientations must be set before an event can go live
                # so NO screen in the target set can end up with an
                # empty loop. Per-screen assignments are optional.
                sp = ev.get("splashes") or {}
                if not sp.get("portrait") or not sp.get("landscape"):
                    self._send_json({
                        "error": "missing_splashes",
                        "detail": "Both portrait and landscape splashes must be set before starting an event.",
                    }, status=400); return
                targets = _target_screen_ids_for_event(ev)
                if not targets:
                    self._send_json({"error": "no_targets",
                                     "detail": "No screens match this event's target"},
                                    status=400); return
                # Reject if any target screen is already in another live
                # event — events can't nest. Operator gets a readable
                # error naming the conflict so they can resolve it.
                for other in _events:
                    if other.get("id") == ev_id or other.get("state") != "active":
                        continue
                    other_targets = set(_target_screen_ids_for_event(other))
                    overlap = other_targets.intersection(targets)
                    if overlap:
                        self._send_json({
                            "error": "target_conflict",
                            "detail": f"{len(overlap)} screen(s) already in event '{other.get('name') or other.get('id')}'",
                            "conflictingEventId": other.get("id"),
                        }, status=409); return
                # Snapshot + apply override, per target.
                for device_id in targets:
                    _snapshot_screen_for_event(ev, device_id)
                    _apply_event_override_to_screen(ev, device_id)
                ev["state"] = "active"
                ev["startedAt"] = _now_utc().isoformat()
                ev["updatedAt"] = ev["startedAt"]
                _save_events()
                _save_per_screen_soon()
            _log_activity(
                kind="event",
                text=f"Started event '{ev['name']}' on {len(targets)} screen(s)",
                icon="check",
                tone="ok",
                who=actor.get("display_name"),
            )
            self._send_json({"event": _public_event(ev)})
            return

        # v0.2.15: stop an event. Restores every targeted screen's
        # pre-event state from the snapshots stored on the event
        # record, flips the event to state="ended". Idempotent on
        # already-ended events (no-op + 409 so the operator knows).
        m_ev_stop = re.match(r"^/api/events/([a-z0-9][a-z0-9-]*)/stop$", path)
        if m_ev_stop:
            if self._require_perm("events.activate") is None:
                return
            ev_id = m_ev_stop.group(1)
            actor = self._current_user() or {}
            with _STATE_LOCK:
                ev = next((e for e in _events if e.get("id") == ev_id), None)
                if ev is None:
                    self._send_json({"error": "not_found"}, status=404); return
                if ev.get("state") != "active":
                    self._send_json({"error": "not_active"}, status=409); return
                snaps = dict(ev.get("snapshots") or {})
                for device_id in snaps.keys():
                    _restore_screen_from_event(ev, device_id)
                ev["state"] = "ended"
                ev["endedAt"] = _now_utc().isoformat()
                ev["updatedAt"] = ev["endedAt"]
                ev["snapshots"] = {}
                _save_events()
                _save_per_screen_soon()
            _log_activity(
                kind="event",
                text=f"Ended event '{ev['name']}' — {len(snaps)} screen(s) restored",
                icon="check",
                who=actor.get("display_name"),
            )
            self._send_json({"event": _public_event(ev)})
            return

        # ── Splash mapping update ────────────────────────────────
        # POST /api/splashes/mapping  { city: "NYC", brand: "tmrw"|"smartech"|null }
        if path == "/api/splashes/mapping":
            if self._require_perm("settings.edit") is None:
                return
            city = (body.get("city") or "").strip()
            brand = body.get("brand")
            if not city:
                self.send_error(400, "Missing city"); return
            with _STATE_LOCK:
                if brand is None or brand == "":
                    _city_brand[city] = ""   # "(no splash)", kept over a restart
                else:
                    _city_brand[city] = brand
                # v0.1.56: persist to disk. Pre-v0.1.56 this dict lived
                # only in memory, so every Cloud Run redeploy silently
                # reset operator choices.
                _save_city_brand()
                # Bump revisions on every screen so they re-fetch and pick up
                # the new splash without needing a poll-induced delay.
                for s in _per_screen.values():
                    s["revision"] += 1
                _save_per_screen()
            self._send_json({"ok": True, "cityBrand": dict(_city_brand)})
            return

        # ── Device type ──────────────────────────────────────────
        # POST /api/screens/device-type  { deviceIds: [...], deviceType: "tablet" | null }
        # Staff saying what one or more screens are, for models the server
        # can't tell apart. null goes back to automatic. Heartbeats and
        # re-registering never touch it.
        if path == "/api/screens/device-type":
            if self._require_perm("screens.push") is None:
                return
            kind = body.get("deviceType")
            device_ids = body.get("deviceIds")
            if kind is not None and kind not in DEVICE_TYPES:
                self._send_json({"error": "unknown_device_type"}, status=400); return
            if not isinstance(device_ids, list) or not device_ids:
                self._send_json({"error": "no_screens"}, status=400); return
            done: list[str] = []
            with _STATE_LOCK:
                for did in dict.fromkeys(str(d) for d in device_ids):
                    s = _screens.get(did)
                    if s is None:
                        continue   # gone since the CMS listed it
                    if kind is None:
                        s.pop("deviceTypeOverride", None)
                    else:
                        s["deviceTypeOverride"] = kind
                    done.append(did)
                names = [_screens[d].get("name") or d for d in done]
                if done:
                    _save_screens_soon()
            if done:
                n = len(done)
                _log_activity(
                    kind="settings",
                    text=f"Set the device type of {names[0] if n == 1 else f'{n} screens'}",
                    icon="settings",
                    target=done[0] if n == 1 else None,
                )
            self._send_json({"ok": True, "deviceType": kind, "screensTargeted": len(done)})
            return

        # ── Bulk screen command (v0.2.15) ────────────────────────
        # POST /api/screens/command  { deviceIds: [...], command: "update"|"refresh"|"reboot"|"restartPlayer"|"clearCache"|"sendLogs" }
        # Queues the same command to many screens in one call — backs the
        # Screens list's multi-select "Update / Refresh / Reboot" bar so an
        # operator can mass-update (e.g. every screen in a store/city) without
        # clicking into each one. CMS-only (screens.command); `unregister` is
        # deliberately NOT bulk-able (it deletes the screen — too destructive
        # to fan out). One segment after /screens, so it doesn't collide with
        # the /api/screens/<id>/<action> regex below.
        if path == "/api/screens/command":
            if self._require_perm("screens.command") is None:
                return
            BULK_COMMANDS = ("reboot", "restartPlayer", "clearCache", "update", "refresh", "sendLogs")
            cmd = body.get("command")
            device_ids = body.get("deviceIds")
            if cmd not in BULK_COMMANDS:
                self.send_error(400, "Unknown or non-bulk command"); return
            if not isinstance(device_ids, list) or not device_ids:
                self._send_json({"error": "no_screens"}, status=400); return
            targeted: list[str] = []
            with _STATE_LOCK:
                for did in device_ids:
                    did = str(did)
                    if did not in _screens:
                        continue   # skip unknown/stale ids rather than failing the batch
                    state = _ensure_screen_state(did)
                    state["pendingCommands"].append({"command": cmd, "at": time.time()})
                    targeted.append(did)
                if targeted:
                    # Defer the disk write to the background flusher (v0.2.12) —
                    # never hold _STATE_LOCK across a gcsfuse write on a request.
                    _save_per_screen_soon()
            label = {
                "reboot":        "Rebooted",
                "restartPlayer": "Restarted player on",
                "clearCache":    "Cleared cache on",
                "update":        "Triggered update on",
                "refresh":       "Forced refresh on",
                "sendLogs":      "Requested logs from",
            }[cmd]
            n = len(targeted)
            _log_activity(
                kind="command",
                text=f"{label} {n} screen{'' if n == 1 else 's'} (bulk)",
                icon={
                    "reboot":        "schedule",
                    "restartPlayer": "play",
                    "clearCache":    "trash",
                    "update":        "download",
                    "refresh":       "refresh",
                    "sendLogs":      "list",
                }[cmd],
            )
            print(f"[command] bulk {cmd} -> {n} screen(s)", file=sys.stderr)
            self._send_json({"ok": True, "command": cmd, "screensTargeted": n})
            return

        # ── Per-screen controls ──────────────────────────────────
        # POST /api/screens/<deviceId>/command         { command: "reboot"|"clearCache"|"unregister"|"update"|"refresh" }
        # POST /api/screens/<deviceId>/playlist        { items: [...], mode: "replace"|"append" }
        # POST /api/screens/<deviceId>/mix-splash      { mixSplash: bool }
        # POST /api/screens/<deviceId>/product-card    { productCard: bool }
        # POST /api/screens/<deviceId>/experience      { experienceUrl?: string|null, promptPosition?: "top"|"bottom" }
        # POST /api/screens/<deviceId>/tap-next        { tapNext: bool }
        # POST /api/screens/<deviceId>/progress-bar    { progressBar: bool }
        # POST /api/screens/<deviceId>/audio           { audioOn: bool }
        # POST /api/screens/<deviceId>/poll-mode       { pollMode: "fast"|"normal"|"slow" }
        # POST /api/screens/<deviceId>/low-data-mode   { lowDataMode: bool }   (legacy — writes pollMode)
        # POST /api/screens/<deviceId>/sync-group      { syncGroup: string | null }
        # POST /api/screens/<deviceId>/sync-trim       { trimMs: -500..500 }   (web player)
        # POST /api/screens/<deviceId>/display-mode    { displayMode: int | null }
        # POST /api/screens/<deviceId>/rotation        { rotation: 0|90|180|270 }
        # POST /api/screens/<deviceId>/name            { name: string }
        # POST /api/screens/<deviceId>/location        { region?, city?, storeId?, concept?, screenCode?, floor?, table? }
        # POST /api/screens/<deviceId>/content-mode    { mode: "playlist"|"web", url?, reloadEveryMin?, pageWidth?,
        #                                                keepAwake?: "always"|"hours"|"off", awakeFrom?, awakeTo? }
        m = re.match(r"^/api/screens/([^/]+)/(command|playlist|mix-splash|product-card|experience|tap-next|progress-bar|audio|poll-mode|low-data-mode|sync-group|sync-trim|display-mode|rotation|content-mode|name|location)$", path)
        if m:
            device_id = urllib.parse.unquote(m.group(1))
            action = m.group(2)
            # Two callers hit these endpoints:
            #   • CMS users (push from the web admin) — gated on the
            #     `screens.push` / `screens.command` permission.
            #   • The tablet itself (staff overlay's playlist editor,
            #     mix-splash toggle, audio toggle) — no user session.
            #     We let the tablet edit *its own* state when the
            #     URL's deviceId matches a registered screen.
            # `command` is privileged either way (reboot, unregister)
            # and stays user-only.
            # v0.1.84: authenticate the caller.
            #  • A CMS session is ALWAYS permission-checked — a read-only
            #    viewer (who can list /api/screens and learn deviceIds) must
            #    not be able to push/audio/sync via the tablet self-edit path.
            #  • A cookieless caller is the tablet editing its own screen; it
            #    must present the screen's deviceSecret (issued at /register).
            #    Grace during rollout: a pre-secret tablet that sends no header
            #    is allowed + logged; a *wrong* secret is always rejected;
            #    ENFORCE_DEVICE_SECRET flips grace→required once the fleet ships
            #    the header.
            # content-mode replaces everything on the screen with a live web
            # page, so it sits with the privileged actions (and, like
            # `command`, is never a tablet self-edit).
            need = "screens.command" if action in ("command", "mix-splash", "content-mode") else "screens.push"
            user = self._current_user()
            if user is not None:
                if self._require_perm(need) is None:
                    return
            elif action in SELF_EDIT_ACTIONS and device_id in _screens:
                provided = self.headers.get("X-Device-Secret")
                expected = (_screens.get(device_id) or {}).get("deviceSecret")
                if expected and provided == expected:
                    pass  # authenticated device
                elif provided and provided != expected:
                    self.send_error(403, "Invalid device secret"); return
                elif ENFORCE_DEVICE_SECRET:
                    self.send_error(403, "Device secret required"); return
                else:
                    print(f"[self-edit] {device_id} {action} without device secret (grace)", file=sys.stderr)
            else:
                # Cookieless and not a valid self-edit (e.g. `command`) — 401.
                if self._require_perm(need) is None:
                    return
            with _STATE_LOCK:
                # Any edit to what the screen plays or how (playlist, toggles,
                # rotation, sync group...) ends a running content test first.
                # Otherwise the timed restore would overwrite the edit. Commands,
                # renames and location changes don't touch playback state.
                if action not in ("command", "name", "location"):
                    _ps = _per_screen.get(device_id)
                    if _ps is not None and _cancel_preview_on(_ps):
                        _ps["revision"] = int(_ps.get("revision") or 0) + 1
                        _save_per_screen_soon()
                        print(f"[preview] {device_id}: test ended early by a {action} edit", file=sys.stderr)
                if action == "command":
                    cmd = body.get("command")
                    if cmd not in ("reboot", "restartPlayer", "clearCache", "unregister", "update", "refresh", "sendLogs"):
                        self.send_error(400, "Unknown command"); return
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id

                    # v0.1.57: unregister is now a server-side delete,
                    # not a queued command. The previous behaviour
                    # ("queued for next reconnect") was confusing —
                    # if the tablet was offline forever, the screen
                    # row hung around on the CMS list indefinitely.
                    # Now: the screen disappears from /api/screens
                    # immediately. If the tablet is online, its next
                    # /api/state poll returns "unknown screen" and
                    # it falls back to onboarding; if it's offline,
                    # the row just stays gone.
                    if cmd == "unregister":
                        _per_screen.pop(device_id, None)
                        _screens.pop(device_id, None)
                        _save_per_screen()
                        _save_screens()
                        print(f"[command] {device_id} -> unregister (deleted)", file=sys.stderr)
                        _log_activity(
                            kind="command",
                            text=f"Unregistered {screen_name}",
                            icon="close",
                            tone="err",
                            target=device_id,
                        )
                        self._send_json({"ok": True, "deleted": True})
                        return

                    # v0.2.19: optional `notBefore` (epoch seconds) holds the
                    # command on the server until then, up to 48 h ahead.
                    not_before = body.get("notBefore")
                    if not_before is not None:
                        if (not isinstance(not_before, (int, float)) or isinstance(not_before, bool)
                                or not (time.time() < not_before <= time.time() + 48 * 3600)):
                            self.send_error(400, "notBefore must be a time within the next 48 hours"); return
                    state = _ensure_screen_state(device_id)
                    entry = {"command": cmd, "at": time.time()}
                    if not_before is not None:
                        entry["notBefore"] = float(not_before)
                    state["pendingCommands"].append(entry)
                    _save_per_screen_soon()
                    print(f"[command] {device_id} -> {cmd}"
                          + (f" (not before {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(not_before))})" if not_before else ""),
                          file=sys.stderr)
                    label = {
                        "reboot":        "Rebooted",
                        "restartPlayer": "Restarted player on",
                        "clearCache":    "Cleared cache on",
                        "update":        "Triggered update on",
                        "refresh":       "Forced refresh on",
                        "sendLogs":      "Requested logs from",
                    }[cmd]
                    _log_activity(
                        kind="command",
                        text=f"{label} {screen_name}"
                             + (f" (scheduled for {time.strftime('%H:%M UTC', time.gmtime(not_before))})" if not_before else ""),
                        icon={
                            "reboot":        "schedule",
                            "restartPlayer": "play",
                            "clearCache":    "trash",
                            "update":        "download",
                            "refresh":       "refresh",
                            "sendLogs":      "list",
                        }[cmd],
                        target=device_id,
                    )
                    self._send_json({"ok": True, "queued": cmd})
                    return
                if action == "playlist":
                    mode = body.get("mode") or "replace"
                    # Strip items with no video file (see _playable_item).
                    # A replace still applies the rest, even if that's
                    # nothing: removing a good clip from a list whose other
                    # items are unsynced must still work. An append of only
                    # unsynced videos is refused rather than a silent no-op.
                    items, skipped = _split_playable(body.get("items") or [])
                    skipped_ids = [x.get("id") if isinstance(x, dict) else None for x in skipped]
                    if mode == "append" and skipped and not items:
                        self._send_json({"error": "no_playable_items",
                                         "detail": "None of these videos has a video file yet (still syncing from tm:rw).",
                                         "skipped": skipped_ids},
                                        status=400)
                        return
                    # If the target screen belongs to a sync group, fan
                    # out the push to every member. Sync only works when
                    # every member is on the same playlist + revision —
                    # pushing to a lone member would break the group on
                    # the next poll, which is almost never what the user
                    # actually wants. Caller can pass `fanOutToGroup:
                    # false` to opt out and push to just this screen.
                    fan_out = body.get("fanOutToGroup", True) is not False
                    base_state = _ensure_screen_state(device_id)
                    group_id = base_state.get("syncGroup") if fan_out else None
                    if group_id:
                        targets = [
                            d for d, s in _per_screen.items()
                            if s.get("syncGroup") == group_id
                        ]
                        # Defensive: make sure the original is included
                        # even if it hasn't shown up in the dict yet.
                        if device_id not in targets:
                            targets.append(device_id)
                    else:
                        targets = [device_id]
                    held_by_event = 0
                    group_changed = False   # did any member's playing loop change?
                    for tid in targets:
                        st = _ensure_screen_state(tid)
                        _cancel_preview_on(st)  # sync-group fan-out: same rule as above
                        # During an event this edits the screen's own
                        # (post-event) playlist; the event keeps playing.
                        dest, ev = _edit_target(tid, ("items",))
                        if ev is not None:
                            held_by_event += 1
                        else:
                            group_changed = True
                        if mode == "append":
                            existing = {x.get("id") for x in dest["items"]}
                            for v in items:
                                if v.get("id") not in existing:
                                    dest["items"].append(v)
                        else:
                            dest["items"] = list(items)
                        st["revision"] += 1
                        st["pushedAt"] = time.time()
                    if held_by_event:
                        _save_events()
                    # v0.1.16: when this push hits a sync group, anchor
                    # the loop epoch at now + COORDINATED_START_DELAY_SEC
                    # so every member's tablet does the coordinated-
                    # start pause-and-resume dance on the next poll.
                    # This is the ONLY legitimate trigger for a reset —
                    # _group_loop_epoch no longer ping-pongs the epoch
                    # based on per-screen revision counters that
                    # naturally diverge across group members.
                    group_starts_ms = None
                    if group_id and group_changed:
                        group_starts_ms = int(_reset_group_loop_epoch(group_id, time.time()) * 1000)
                    _save_per_screen()
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    verb = "Replaced playlist on" if mode == "replace" else "Added to"
                    if group_id and len(targets) > 1:
                        log_text = (
                            f"{verb} {len(targets)} screens in sync group "
                            f"'{group_id}' · {len(items)} video"
                            f"{'' if len(items) == 1 else 's'}"
                        )
                    else:
                        log_text = (
                            f"{verb} {screen_name} · {len(items)} video"
                            f"{'' if len(items) == 1 else 's'}"
                        )
                    _log_activity(
                        kind="push",
                        text=log_text,
                        icon="upload",
                        target=device_id,
                    )
                    self._send_json({
                        "ok": True,
                        "revision": base_state["revision"],
                        "screensTargeted": len(targets),
                        "screensInEvent": held_by_event,
                        "syncGroup": group_id,
                        "groupStartsAtMs": group_starts_ms,
                        "startsInSec": _starts_in_sec(group_starts_ms),
                        "skipped": skipped_ids,
                    })
                    return
                if action == "mix-splash":
                    live = _ensure_screen_state(device_id)
                    state, ev = _edit_target(device_id, ("mixSplash",))
                    state["mixSplash"] = bool(body.get("mixSplash", True))
                    live["revision"] += 1                   # bump so player picks up flag change
                    _save_per_screen_soon()
                    if ev is not None:
                        _save_events()
                    self._send_json({"ok": True, "mixSplash": state["mixSplash"], "heldByEvent": ev is not None})
                    return
                if action == "product-card":
                    # v0.1.86: toggle the shopper-facing product info card for
                    # this screen. Bump revision so the tablet re-polls and
                    # starts / stops rendering the card on its next tick.
                    state = _ensure_screen_state(device_id)
                    state["productCard"] = bool(body.get("productCard", False))
                    state["revision"] += 1
                    _save_per_screen_soon()
                    self._send_json({"ok": True, "productCard": state["productCard"]})
                    return
                if action == "rotation":
                    # v0.2.8: physical-mount display rotation for this screen, in
                    # degrees. The player rotates its whole output to match a
                    # panel mounted rotated. 0 = no rotation (every screen's
                    # default). Only 0/90/180/270 are valid. Bump revision so the
                    # tablet re-polls and applies it on its next tick.
                    state = _ensure_screen_state(device_id)
                    try:
                        rot = int(body.get("rotation", 0))
                    except (TypeError, ValueError):
                        rot = -1
                    if rot not in (0, 90, 180, 270):
                        self._send_json(
                            {"ok": False, "error": "rotation must be 0, 90, 180 or 270"},
                            status=400,
                        )
                        return
                    state["rotation"] = rot
                    # Turning a screen on its side mid-event swaps which
                    # event splash fits it.
                    ev = _event_holding(device_id)
                    if ev is not None:
                        state["items"] = _resolve_event_items_for_screen(ev, device_id)
                    state["revision"] += 1
                    _save_per_screen_soon()
                    self._send_json({"ok": True, "rotation": state["rotation"]})
                    return
                if action == "content-mode":
                    # v0.2.16: playlist vs web page. Partial update like
                    # `experience`: `url` / `reloadEveryMin` are only
                    # touched when present, so the CMS can flip the mode
                    # (or change the reload interval) without re-sending the
                    # token-bearing URL, which it never holds after save.
                    # The URL is never echoed back, printed or logged.
                    # During an event the change is saved for after it, like
                    # a playlist push; the event keeps the screen.
                    live = _ensure_screen_state(device_id)
                    state, held_ev = _edit_target(device_id, ("contentMode", "web"))
                    mode = (body.get("mode") or "").strip().lower()
                    if mode not in ("playlist", "web"):
                        self._send_json({"ok": False, "error": "mode must be 'playlist' or 'web'"}, status=400)
                        return
                    if mode == "web" and (_screens.get(device_id) or {}).get("appFlavor") == "legacy":
                        self._send_json(
                            {"ok": False, "error": "Web page mode needs the modern player — this screen runs the legacy build"},
                            status=400,
                        )
                        return
                    web = dict(state.get("web") or {})
                    if "url" in body:
                        url = (body.get("url") or "").strip()
                        if url:
                            try:
                                parsed = urllib.parse.urlparse(url)
                            except ValueError:
                                parsed = None
                            # https only (the token would otherwise cross store
                            # wifi in the clear); no user:pass@ — credentials
                            # belong in the display token, not the authority.
                            if (parsed is None or parsed.scheme != "https" or not parsed.hostname
                                    or parsed.username or parsed.password or len(url) > 2048):
                                self._send_json(
                                    {"ok": False, "error": "url must be an absolute https:// URL (no user:password@, max 2048 chars)"},
                                    status=400,
                                )
                                return
                            web["url"] = url
                        else:
                            web.pop("url", None)
                    if "reloadEveryMin" in body:
                        try:
                            reload_min = int(body.get("reloadEveryMin"))
                        except (TypeError, ValueError):
                            reload_min = -1
                        # 0 = never do a scheduled full reload (the watchdog
                        # still reloads on errors / network return).
                        if not 0 <= reload_min <= WEB_RELOAD_MAX_MIN:
                            self._send_json(
                                {"ok": False, "error": f"reloadEveryMin must be 0–{WEB_RELOAD_MAX_MIN}"},
                                status=400,
                            )
                            return
                        web["reloadEveryMin"] = reload_min
                    if "pageWidth" in body:
                        try:
                            page_width = int(body.get("pageWidth"))
                        except (TypeError, ValueError):
                            page_width = -1
                        if page_width != 0 and not WEB_PAGE_WIDTH_MIN <= page_width <= WEB_PAGE_WIDTH_MAX:
                            self._send_json(
                                {"ok": False, "error": f"pageWidth must be 0 or {WEB_PAGE_WIDTH_MIN}–{WEB_PAGE_WIDTH_MAX}"},
                                status=400,
                            )
                            return
                        web["pageWidth"] = page_width
                    if "keepAwake" in body:
                        keep_awake = str(body.get("keepAwake") or "").strip().lower()
                        if keep_awake not in WEB_KEEP_AWAKE_MODES:
                            self._send_json(
                                {"ok": False, "error": "keepAwake must be 'always', 'hours' or 'off'"},
                                status=400,
                            )
                            return
                        web["keepAwake"] = keep_awake
                    for key in ("awakeFrom", "awakeTo"):
                        if key in body:
                            hhmm = str(body.get(key) or "").strip()
                            if not _HHMM_RE.match(hhmm):
                                self._send_json({"ok": False, "error": f"{key} must be HH:MM (24-hour)"}, status=400)
                                return
                            web[key] = hhmm
                    if (web.get("keepAwake") == "hours"
                            and web.get("awakeFrom", WEB_AWAKE_FROM_DEFAULT) == web.get("awakeTo", WEB_AWAKE_TO_DEFAULT)):
                        self._send_json(
                            {"ok": False, "error": "The awake hours need a different start and end time"},
                            status=400,
                        )
                        return
                    if mode == "web" and not web.get("url"):
                        self._send_json({"ok": False, "error": "Paste the page URL to switch this screen to web page mode"}, status=400)
                        return
                    web.setdefault("reloadEveryMin", WEB_RELOAD_DEFAULT_MIN)
                    web.setdefault("pageWidth", WEB_PAGE_WIDTH_DEFAULT)
                    web.setdefault("keepAwake", WEB_KEEP_AWAKE_DEFAULT)
                    web.setdefault("awakeFrom", WEB_AWAKE_FROM_DEFAULT)
                    web.setdefault("awakeTo", WEB_AWAKE_TO_DEFAULT)
                    prev_mode = state.get("contentMode") or "playlist"
                    state["web"] = web if web.get("url") else None
                    state["contentMode"] = mode
                    live["revision"] += 1       # bump so the tablet re-polls promptly
                    _save_per_screen_soon()
                    if held_ev is not None:
                        _save_events()
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    actor = (user or {}).get("display_name")
                    if mode == "web" and prev_mode != "web":
                        text = f"{screen_name} switched to web page ({_web_host(web.get('url'))})"
                    elif mode == "web":
                        text = f"Web page settings updated on {screen_name} ({_web_host(web.get('url'))})"
                    elif prev_mode == "web":
                        text = f"{screen_name} switched back to its playlist"
                    else:
                        text = f"Web page settings saved on {screen_name}"
                    if held_ev is not None:
                        text += f" · applies when '{held_ev.get('name') or 'the event'}' ends"
                    _log_activity(kind="settings", text=text, who=actor, icon="settings", target=device_id)
                    self._send_json({"ok": True, **_web_public(state), "heldByEvent": held_ev is not None})
                    return
                if action == "experience":
                    # v0.1.92: point this screen at a guided brand experience
                    # (e.g. the WHOOP demo). null/"" clears it back to a plain
                    # video screen. Deliberately CMS-only (not in
                    # SELF_EDIT_ACTIONS): this decides what URL a kiosk
                    # WebView loads on a shop-floor device, so it stays behind
                    # the screens.push permission rather than being something a
                    # tablet can set for itself.
                    # v0.1.95: partial update — each field is only touched when
                    # its key is present, so the CMS can move the prompt without
                    # re-sending the URL (and vice versa).
                    state = _ensure_screen_state(device_id)
                    touched = []
                    if "experienceUrl" in body:
                        url = (body.get("experienceUrl") or "").strip()
                        if url:
                            parsed = urllib.parse.urlparse(url)
                            # https only — the player pins navigation to this
                            # origin, and an http page would be trivially
                            # tamperable on store wifi.
                            if parsed.scheme != "https" or not parsed.netloc:
                                self.send_error(400, "experienceUrl must be an absolute https:// URL")
                                return
                        else:
                            url = None
                        state["experienceUrl"] = url
                        touched.append("url")
                    if "promptPosition" in body:
                        pos = (body.get("promptPosition") or "").strip().lower()
                        # Only top/bottom: a corner would collide with the
                        # staff-unlock zones and swallow the customer's tap.
                        if pos not in ("top", "bottom"):
                            self.send_error(400, "promptPosition must be 'top' or 'bottom'")
                            return
                        state["experiencePromptPos"] = pos
                        touched.append("position")
                    if not touched:
                        self.send_error(400, "nothing to update — send experienceUrl and/or promptPosition")
                        return
                    state["revision"] += 1      # bump so the tablet re-polls promptly
                    _save_per_screen()
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    if "url" in touched:
                        text = (f"Guided experience set on {screen_name}" if state["experienceUrl"]
                                else f"Guided experience cleared on {screen_name}")
                    else:
                        text = f"Guided experience prompt moved to {state['experiencePromptPos']} on {screen_name}"
                    _log_activity(kind="settings", text=text, icon="settings", target=device_id)
                    self._send_json({
                        "ok": True,
                        "experienceUrl": state["experienceUrl"],
                        "promptPosition": state.get("experiencePromptPos") or "top",
                    })
                    return
                if action == "tap-next":
                    # v0.1.98: customer-facing "next video" control. Bump the
                    # revision so the tablet re-polls and shows/hides it.
                    state = _ensure_screen_state(device_id)
                    state["tapNext"] = bool(body.get("tapNext", False))
                    state["revision"] += 1
                    _save_per_screen_soon()
                    self._send_json({"ok": True, "tapNext": state["tapNext"]})
                    return
                if action == "progress-bar":
                    # v0.2.0: slim playback progress bar along the bottom of the
                    # video. Bump the revision so the tablet re-polls promptly
                    # and shows/hides it, same as tap-next above.
                    state = _ensure_screen_state(device_id)
                    state["progressBar"] = bool(body.get("progressBar", False))
                    state["revision"] += 1
                    _save_per_screen_soon()
                    self._send_json({"ok": True, "progressBar": state["progressBar"]})
                    return
                if action == "audio":
                    state = _ensure_screen_state(device_id)
                    state["audioOn"] = bool(body.get("audioOn", False))
                    _save_per_screen_soon()
                    # Don't bump revision — audio toggles shouldn't
                    # force a full playlist re-init on the tablet.
                    # The player polls /api/state every ~3s and reads
                    # audioOn there, so the change picks up promptly
                    # without restarting the current video.
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    _log_activity(
                        kind="settings",
                        text=("Unmuted " if state["audioOn"] else "Muted ") + screen_name,
                        icon="settings",
                        target=device_id,
                    )
                    self._send_json({"ok": True, "audioOn": state["audioOn"]})
                    return
                if action == "poll-mode":
                    raw = body.get("pollMode")
                    if raw not in POLL_MODES:
                        self.send_error(400, f"pollMode must be one of {POLL_MODES}"); return
                    state = _ensure_screen_state(device_id)
                    state["pollMode"] = raw
                    # Keep the legacy flag in sync so older tablets reading
                    # lowDataMode still behave correctly until they update.
                    state["lowDataMode"] = (raw == "slow")
                    _save_per_screen_soon()
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    pretty = {"fast": "Fast (10 s)", "normal": "Normal (60 s)", "slow": "Slow (10 min)"}[raw]
                    _log_activity(
                        kind="settings",
                        text=f"Poll mode → {pretty} on {screen_name}",
                        icon="settings",
                        target=device_id,
                    )
                    self._send_json({"ok": True, "pollMode": raw})
                    return
                if action == "low-data-mode":
                    # Legacy alias kept for older clients that still call
                    # this endpoint. Maps to pollMode "slow" / "normal".
                    state = _ensure_screen_state(device_id)
                    legacy = bool(body.get("lowDataMode", False))
                    state["lowDataMode"] = legacy
                    state["pollMode"] = "slow" if legacy else DEFAULT_POLL_MODE
                    _save_per_screen_soon()
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    _log_activity(
                        kind="settings",
                        text=(
                            "Enabled low data mode on " if legacy
                            else "Disabled low data mode on "
                        ) + screen_name,
                        icon="settings",
                        target=device_id,
                    )
                    self._send_json({"ok": True, "lowDataMode": legacy, "pollMode": state["pollMode"]})
                    return
                if action == "sync-group":
                    # Empty string or null clears the group; otherwise the
                    # string is stored verbatim (typically a store ID like
                    # "NYC-1" or a custom group key like "wall-A").
                    raw_group = body.get("syncGroup")
                    new_group = None
                    if isinstance(raw_group, str):
                        cleaned = raw_group.strip()
                        new_group = cleaned if cleaned else None
                    state = _ensure_screen_state(device_id)
                    old_group = state.get("syncGroup")
                    state["syncGroup"] = new_group
                    adopted = None
                    if new_group and new_group != old_group:
                        # v0.2.25: take the group's playlist, or the screen
                        # plays its own videos on the group's clock. The
                        # member pushed to most recently is the reference.
                        donors = [(d, st) for d, st in _per_screen.items()
                                  if d != device_id and st.get("syncGroup") == new_group]
                        if donors:
                            donor_id = max(donors, key=lambda kv: kv[1].get("pushedAt") or 0)[0]
                            _cancel_preview_on(state)
                            dest, ev = _edit_target(device_id, ("items",))
                            dest["items"] = [dict(x) for x in _own_items(donor_id) if isinstance(x, dict)]
                            adopted = len(dest["items"])
                            if ev is not None:
                                _save_events()
                    if new_group != old_group:
                        # Bump so the screen re-checks now rather than at its
                        # next poll.
                        state["revision"] = int(state.get("revision") or 0) + 1
                    _save_per_screen_soon()
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    _log_activity(
                        kind="settings",
                        text=(
                            f"Joined sync group '{new_group}' on " if new_group
                            else "Left sync group on "
                        ) + screen_name,
                        icon="settings",
                        target=device_id,
                    )
                    self._send_json({"ok": True, "syncGroup": new_group,
                                     "adoptedItems": adopted})
                    return
                if action == "sync-trim":
                    # v0.2.25: line this screen up with its group by eye. + =
                    # runs earlier. A delay in the panel itself doesn't show
                    # in anything the player can measure.
                    raw_trim = body.get("trimMs")
                    if isinstance(raw_trim, bool) or not isinstance(raw_trim, (int, float)) or not abs(raw_trim) <= 500:
                        self._send_json({"ok": False, "error": "trimMs must be between -500 and 500"}, status=400)
                        return
                    state = _ensure_screen_state(device_id)
                    state["syncTrimMs"] = int(raw_trim)
                    _save_per_screen_soon()
                    self._send_json({"ok": True, "trimMs": state["syncTrimMs"]})
                    return
                if action == "display-mode":
                    # Pick an HDMI mode for this screen. null = auto
                    # (leave the box alone). Non-null must be an int
                    # matching a Display.Mode.modeId the tablet
                    # previously reported in `supportedModes`. We
                    # don't validate it against that list here — the
                    # tablet does that on the receiving end and falls
                    # back to "no change" if the id has disappeared
                    # (e.g. a different cable / TV is now attached so
                    # the supported list is different).
                    raw_mode = body.get("displayMode")
                    new_mode: int | None
                    if raw_mode is None:
                        new_mode = None
                    elif isinstance(raw_mode, bool):
                        # Bool is a subclass of int in Python — guard
                        # explicitly so True/False can't sneak in as
                        # mode id 1/0.
                        self.send_error(400, "displayMode must be int or null"); return
                    elif isinstance(raw_mode, int):
                        new_mode = raw_mode
                    else:
                        self.send_error(400, "displayMode must be int or null"); return
                    state = _ensure_screen_state(device_id)
                    state["displayMode"] = new_mode
                    _save_per_screen_soon()
                    screen_name = (_screens.get(device_id) or {}).get("name") or device_id
                    # Try to render a human label using the modes the
                    # tablet has reported — purely for the activity log.
                    label = "auto"
                    if new_mode is not None:
                        modes = (_screens.get(device_id) or {}).get("supportedModes") or []
                        for mm in modes:
                            try:
                                if int(mm.get("id")) == new_mode:
                                    label = f"{mm.get('w')}×{mm.get('h')} @ {round(float(mm.get('hz') or 0))}Hz"
                                    break
                            except Exception:
                                pass
                        else:
                            label = f"mode {new_mode}"
                    _log_activity(
                        kind="settings",
                        text=f"Display mode → {label} on {screen_name}",
                        icon="settings",
                        target=device_id,
                    )
                    self._send_json({"ok": True, "displayMode": new_mode})
                    return
                if action == "name":
                    # v0.1.81: rename a screen from the CMS. The name lives on
                    # the _screens registry record (not per-screen playback
                    # state). We tag it nameSetByOperator so neither the
                    # tablet's heartbeat nor a re-registration clobbers it —
                    # see /api/screens/heartbeat + /api/screens/register.
                    # Operator-only (not in the self-edit list above, so this
                    # required screens.push). Works on offline screens too.
                    #
                    # A screen's name IS its screen code: one value, edited in
                    # one place. Renaming sets location.screenCode too (flagged
                    # locationSetByOperator like any CMS location edit, so the
                    # tablet's own report doesn't put the old code back) and
                    # drops the old separate-name override.
                    raw_name = body.get("name")
                    if not isinstance(raw_name, str):
                        self.send_error(400, "name must be a string"); return
                    new_name = raw_name.strip()[:40]
                    if not new_name:
                        self.send_error(400, "name cannot be empty"); return
                    s = _screens.get(device_id)
                    if not s:
                        self.send_error(404, "Unknown screen"); return
                    old_name = s.get("name") or device_id
                    loc = dict(s.get("location") or {})
                    loc["screenCode"] = new_name
                    s["location"] = loc
                    s["locationSetByOperator"] = True
                    s["name"] = new_name
                    s.pop("nameSetByOperator", None)
                    _save_screens()
                    if new_name != old_name:
                        _log_activity(
                            kind="settings",
                            text=f"Renamed '{old_name}' → '{new_name}'",
                            icon="settings",
                            target=device_id,
                        )
                    self._send_json({"ok": True, "name": new_name})
                    return
                if action == "location":
                    # v0.1.81: edit a screen's location (region/city/store/
                    # concept/screenCode/...) from the CMS. Only the keys
                    # present in the body are touched; "" or null clears a
                    # field. We tag locationSetByOperator so the tablet's
                    # heartbeat + re-registration don't clobber it (same
                    # override pattern as the name rename). Concept feeds
                    # resolve_splash_for, so this is how an operator fixes a
                    # screen pulling the wrong splash. Operator-only (not in
                    # the self-edit list → required screens.push). Works on
                    # offline screens too.
                    s = _screens.get(device_id)
                    if not s:
                        self.send_error(404, "Unknown screen"); return
                    loc = dict(s.get("location") or {})
                    allowed = ("region", "city", "storeId", "concept",
                               "screenCode", "floor", "table")
                    touched = False
                    for f in allowed:
                        if f not in body:
                            continue
                        v = body.get(f)
                        if v is None:
                            loc.pop(f, None); touched = True
                        elif isinstance(v, str):
                            vv = v.strip()
                            if vv:
                                loc[f] = vv
                            else:
                                loc.pop(f, None)
                            touched = True
                        else:
                            self.send_error(400, f"{f} must be a string or null"); return
                    if not touched:
                        self.send_error(400, "No location fields supplied"); return
                    s["location"] = loc
                    s["locationSetByOperator"] = True
                    # The name is the screen code (see the rename action above).
                    if "screenCode" in body and loc.get("screenCode"):
                        s["name"] = loc["screenCode"]
                        s.pop("nameSetByOperator", None)
                    _save_screens()
                    screen_name = s.get("name") or device_id
                    _log_activity(
                        kind="settings",
                        text=f"Edited location on {screen_name}",
                        icon="settings",
                        target=device_id,
                    )
                    self._send_json({"ok": True, "location": loc})
                    return

        self.send_error(404, "Unknown API endpoint")

    # ── Users PATCH/DELETE ────────────────────────────────────────
    # Edit (role / displayName / status) and remove. Owner is protected
    # against demotion or deletion at every entry point.

    def _serve_api_patch(self) -> None:
        path = self.path.split("?", 1)[0]
        body = self._read_json()

        if path.startswith("/api/ads/"):
            self._serve_ads_write("PATCH", path, body)
            return

        # v0.2.15: PATCH /api/events/<id> — partial update. Only fields
        # in the body are touched. `state` isn't editable here — use
        # /start and /stop. If the event is currently ACTIVE, we accept
        # most edits (operator may want to swap in new content mid-event)
        # but refuse structural ones that would break the restore guarantee.
        m_ev = re.match(r"^/api/events/([a-z0-9][a-z0-9-]*)$", path)
        if m_ev:
            if self._require_perm("events.edit") is None:
                return
            ev_id = m_ev.group(1)
            patch, err = _validate_event_payload(body, require_name=False)
            if err:
                self._send_json({"error": "invalid", "detail": err}, status=400); return
            if not patch:
                self._send_json({"error": "nothing_to_update"}, status=400); return
            actor = self._current_user() or {}
            with _STATE_LOCK:
                ev = next((e for e in _events if e.get("id") == ev_id), None)
                if ev is None:
                    self._send_json({"error": "not_found"}, status=404); return
                # v0.2.20: a splashes PATCH carrying one orientation merges
                # into the other instead of wiping it. The Events page sets
                # landscape and portrait separately (two uploads can be in
                # flight at once). `splashes: null` still clears both.
                if patch.get("splashes"):
                    patch["splashes"] = {**(ev.get("splashes") or {}), **patch["splashes"]}
                if ev.get("state") == "active":
                    # While live, targetMode (stores vs screens) is fixed.
                    # v0.2.20: the stores / screens themselves can change:
                    # _sync_live_event_targets takes over screens that now
                    # match and gives the dropped ones their playlists back,
                    # so no snapshot is orphaned.
                    if "targetMode" in patch and patch["targetMode"] != ev.get("targetMode"):
                        self._send_json({
                            "error": "forbidden_while_active",
                            "detail": "Can't switch between stores and screens while the event is live. End it first.",
                        }, status=409); return
                    ev.update(patch)
                    ev["updatedAt"] = _now_utc().isoformat()
                    if "stores" in patch or "screens" in patch:
                        _sync_live_event_targets(ev)
                        _save_per_screen_soon()
                    # splashes / splashOn / screenAssignments / overrides
                    # CAN change mid-event — push the new values onto
                    # every currently-overridden screen so the fleet
                    # picks them up on the next poll.
                    if any(k in patch for k in ("splashes", "splashOn", "screenAssignments", "overrides")):
                        for device_id in list((ev.get("snapshots") or {}).keys()):
                            _apply_event_override_to_screen(ev, device_id)
                        _save_per_screen_soon()
                else:
                    ev.update(patch)
                    ev["updatedAt"] = _now_utc().isoformat()
                _save_events()
            _log_activity(
                kind="event",
                text=f"Updated event '{ev['name']}'",
                icon="check",
                who=actor.get("display_name"),
            )
            self._send_json({"event": _public_event(ev)})
            return

        # v0.1.58: PATCH /api/integrations/<name> { value: "<key>" }.
        # Owner-only — checked here, not via PERMISSIONS, because it's
        # a deliberate single-role gate. Empty string clears the secret.
        # The activity log records who changed it, but never the value.
        m_sec = re.match(r"^/api/integrations/([a-zA-Z0-9_-]+)$", path)
        if m_sec:
            user = self._current_user()
            if user is None:
                self._send_json({"error": "unauthenticated"}, status=401); return
            if user.get("role") != "owner":
                self._send_json({"error": "owner_only"}, status=403); return
            name = m_sec.group(1)
            if name not in _INTEGRATION_SECRETS:
                self._send_json({"error": "unknown_secret"}, status=404); return
            if "value" not in body:
                self._send_json({"error": "missing_value"}, status=400); return
            new_value = (body.get("value") or "").strip()
            with _STATE_LOCK:
                if new_value:
                    _secrets[name] = {
                        "value":     new_value,
                        "updatedAt": int(time.time()),
                        "updatedBy": user.get("display_name") or user.get("email"),
                    }
                else:
                    _secrets.pop(name, None)
                _save_secrets()
            _log_activity(
                kind="settings",
                text=(f"Cleared {_INTEGRATION_SECRETS[name]}"
                      if not new_value else
                      f"Updated {_INTEGRATION_SECRETS[name]}"),
                icon="settings",
                who=user.get("display_name"),
            )
            entry = _secrets.get(name) or {}
            self._send_json({
                "name":      name,
                "value":     entry.get("value", ""),
                "updatedAt": entry.get("updatedAt"),
                "updatedBy": entry.get("updatedBy"),
            })
            return

        # ── Update a video's library-side flags ─────────────────
        # PATCH /api/library/videos/<id> { defaultUnmute: bool }
        # Used by the CMS content library to toggle a per-video
        # "default to unmute" flag. The next /api/state response to
        # the tablet includes the new value, and the player applies
        # it on the next onMediaItemTransition.
        m_v = re.match(r"^/api/library/videos/([A-Za-z0-9_\-]+)$", path)
        if m_v:
            actor = self._require_perm("library.edit")
            if actor is None:
                return
            video_id = m_v.group(1)
            patch: dict = {}
            if "defaultUnmute" in body:
                patch["defaultUnmute"] = bool(body.get("defaultUnmute"))
            if not patch:
                self._send_json({"error": "nothing_to_update"}, status=400); return
            updated = _update_video_in_library(video_id, patch)
            if not updated:
                self._send_json({"error": "video_not_found"}, status=404); return
            _log_activity(
                kind="settings",
                text=("Unmuted '" if patch.get("defaultUnmute") else "Muted '")
                     + (updated.get("title") or video_id) + "' by default",
                icon="settings",
                who=actor.get("display_name"),
            )
            self._send_json({"video": updated})
            return

        # v0.2.15: PATCH /api/stores/<id> { kind?, name?, address?, city? }
        # edits a custom store — mainly to flip one between store and
        # office. Built-ins aren't in _custom_stores, so they 404 here.
        m_store = re.match(r"^/api/stores/([A-Za-z0-9_-]+)$", path)
        if m_store:
            if self._require_perm("settings.edit") is None:
                return
            store_id = m_store.group(1)
            patch = {}
            if "kind" in body:
                kind = str(body.get("kind") or "").strip().lower()
                if kind not in _STORE_KINDS:
                    self._send_json({"error": "bad_kind", "detail": "kind must be 'retail' or 'office'"}, status=400); return
                patch["kind"] = kind
            for key in ("name", "address", "city"):
                if key in body:
                    val = str(body.get(key) or "").strip()
                    if key != "address" and not val:
                        self._send_json({"error": f"bad_{key}"}, status=400); return
                    patch[key] = val
            if not patch:
                self._send_json({"error": "empty_patch"}, status=400); return
            with _STATE_LOCK:
                if store_id not in _custom_stores:
                    self._send_json({"error": "not_found"}, status=404); return
                store = {**_custom_stores[store_id], **patch}
                _custom_stores[store_id] = store
                _save_custom_stores()
            what = ", ".join(f"{k} → {v}" for k, v in patch.items())
            _log_activity(
                kind="settings",
                text=f"Updated '{store.get('name') or store_id}': {what}",
                icon="edit",
            )
            self._send_json({"ok": True, "store": store})
            return

        m = re.match(r"^/api/users/([A-Za-z0-9_-]+)$", path)
        if not m:
            self.send_error(404, "Unknown API endpoint"); return
        actor = self._require_perm("users.edit")
        if actor is None:
            return
        target_id = m.group(1)
        target = db.find_user_by_id(target_id)
        if not target:
            self._send_json({"error": "not_found"}, status=404); return

        # Owner row is locked: only Owner can edit Owner, and Owner can't
        # be demoted (would leave the workspace ownerless).
        if target.get("role") == "owner" and actor["id"] != target["id"]:
            self._send_json({"error": "owner_locked"}, status=403); return

        # SECURITY: you can only edit a user you strictly out-rank. Without
        # this, an admin (has users.edit) could disable or demote a
        # super_admin — role_can_be_assigned_by only validates the *new* role,
        # not the target's current rank. Editing yourself is always allowed
        # (the field-level guards below still apply).
        if actor["id"] != target["id"] and not auth.actor_outranks(actor["role"], target.get("role") or ""):
            self._send_json({"error": "cannot_edit_peer"}, status=403); return

        patch: dict = {}
        if "displayName" in body:
            name = (body.get("displayName") or "").strip()
            if not name:
                self._send_json({"error": "missing_displayName"}, status=400); return
            patch["display_name"] = name
        if "role" in body:
            role = (body.get("role") or "").strip()
            if role not in auth.ROLES:
                self._send_json({"error": "bad_role"}, status=400); return
            if target.get("role") == "owner" and role != "owner":
                self._send_json({"error": "cannot_demote_owner"}, status=403); return
            if role == "owner" and target.get("role") != "owner":
                self._send_json({"error": "cannot_promote_to_owner"}, status=403); return
            if not auth.role_can_be_assigned_by(actor["role"], role):
                self._send_json({"error": "role_above_actor"}, status=403); return
            patch["role"] = role
        if "status" in body:
            status_val = (body.get("status") or "").strip()
            if status_val not in ("active", "disabled"):
                self._send_json({"error": "bad_status"}, status=400); return
            if target.get("role") == "owner" and status_val != "active":
                self._send_json({"error": "cannot_disable_owner"}, status=403); return
            patch["status"] = status_val
            # Disabling kills all live sessions for that user.
            if status_val == "disabled":
                db.delete_sessions_for_user(target_id)
        # v0.1.56: on-tablet PIN for the staff overlay's unlock screen.
        # Accepts empty string to clear. The tablet pulls this from
        # /api/users on launch (v0.1.57); for now the hardcoded
        # UserDirectory.kt is the offline fallback.
        if "pin" in body:
            pin_val = (body.get("pin") or "").strip()
            if pin_val and not (pin_val.isdigit() and len(pin_val) == 4):
                self._send_json({"error": "bad_pin", "detail": "PIN must be exactly 4 digits or empty"}, status=400); return
            patch["pin"] = pin_val
        if not patch:
            self._send_json({"error": "nothing_to_update"}, status=400); return
        updated = db.update_user(target_id, patch)
        _log_activity(
            kind="auth",
            text=f"Updated {updated['display_name']} ({updated['role']})",
            icon="check",
            who=actor["display_name"],
        )
        self._send_json({"user": auth.public_user(updated)})

    def _serve_api_delete(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/ads/"):
            self._serve_ads_write("DELETE", path, {})
            return
        # v0.2.15: DELETE /api/screens/<id>/preview ends a content test now
        # instead of waiting for it to time out. 404 no_preview when nothing
        # is running (already expired, or ended by an edit).
        m_prev_end = re.match(r"^/api/screens/([^/]+)/preview$", path)
        if m_prev_end:
            if self._require_perm("screens.push") is None:
                return
            device_id = m_prev_end.group(1)
            actor = self._current_user() or {}
            with _STATE_LOCK:
                s = _per_screen.get(device_id)
                if s is None or not _cancel_preview_on(s):
                    self._send_json({"error": "no_preview",
                                     "detail": "No test is running on this screen."},
                                    status=404); return
                s["revision"] = int(s.get("revision") or 0) + 1
                s["pushedAt"] = time.time()
                _save_per_screen_soon()
                screen_name = (_screens.get(device_id) or {}).get("name") or device_id
            _log_activity(
                kind="preview",
                text=f"Ended test on {screen_name} early — back to its playlist",
                icon="check",
                who=actor.get("display_name"),
                target=device_id,
            )
            self._send_json({"ok": True, "deviceId": device_id})
            return

        # v0.2.15: DELETE /api/events/<id>. Refuses while active — the
        # operator must /stop first (which restores screens) so a
        # delete can never silently leave screens in override state.
        ev_m = re.match(r"^/api/events/([a-z0-9][a-z0-9-]*)$", path)
        if ev_m:
            if self._require_perm("events.edit") is None:
                return
            ev_id = ev_m.group(1)
            actor = self._current_user() or {}
            with _STATE_LOCK:
                ev = next((e for e in _events if e.get("id") == ev_id), None)
                if ev is None:
                    self._send_json({"error": "not_found"}, status=404); return
                if ev.get("state") == "active":
                    self._send_json({
                        "error": "active",
                        "detail": "Stop the event before deleting it so overridden screens are restored.",
                    }, status=409); return
                _events.remove(ev)
                _save_events()
            _log_activity(
                kind="event",
                text=f"Deleted event '{ev.get('name') or ev_id}'",
                icon="offline",
                tone="warn",
                who=actor.get("display_name"),
            )
            self._send_json({"ok": True, "id": ev_id})
            return

        # v0.1.96: DELETE /api/experiences/<id> removes an UPLOADED experience.
        # Vendored interactive/*.html aren't in _experiences, so this 404s for
        # them — they're part of the repo, not something the CMS can delete.
        exp_m = re.match(r"^/api/experiences/([A-Za-z0-9_-]+)$", path)
        if exp_m:
            if self._require_perm("experiences.edit") is None:
                return
            exp_id = exp_m.group(1)
            with _STATE_LOCK:
                entry = next((e for e in _experiences if e.get("id") == exp_id), None)
                if entry is None:
                    self._send_json({"error": "not_found"}, status=404); return
                _experiences.remove(entry)
                _save_experiences()
            fn = entry.get("filename") or ""
            if fn:
                target = (EXPERIENCE_UPLOADS_DIR / fn).resolve()
                try:
                    inside = target.is_relative_to(EXPERIENCE_UPLOADS_DIR.resolve())
                except AttributeError:
                    inside = str(target).startswith(str(EXPERIENCE_UPLOADS_DIR.resolve()))
                if inside and target.is_file():
                    try:
                        target.unlink()
                    except OSError as e:
                        # Index is already updated; a stray file is harmless
                        # (it stops being advertised) but worth a log line.
                        print(f"[experiences] unlink {target} failed: {e}", file=sys.stderr)
            # v0.2.5: clear it off every screen that was showing it.
            #
            # This used to reason: "screens still pointed at it fall back to
            # their video loop — the player treats a failed fetch with NO CACHE
            # as no experience." The "no cache" is what made that wrong. The
            # whole point of an experience is that the tablet caches the file
            # and runs it offline forever, so a screen that already had it
            # **kept showing the deleted experience indefinitely** — deleting
            # from the library did nothing to the screens actually running it.
            #
            # It also stranded the CMS: the screen kept a URL that no longer
            # resolves to anything in the library, which the picker could only
            # show as an unknown "Custom:" value.
            #
            # So deleting now means deleting: any screen pointed at this
            # experience is reset to plain video, and the revision bump makes
            # the tablet pick that up on its next poll and drop the WebView.
            cleared: list[str] = []
            if fn:
                # Match on the PATH, not the full URL. A screen's stored
                # experienceUrl is absolute, and _experience_public_url builds
                # it from auth.PUBLIC_URL — so an exact-URL compare silently
                # matches nothing if a screen was pointed at this file when
                # PUBLIC_URL was a different origin (or unset). Then the delete
                # would look like it worked and leave the screen running the
                # experience forever, which is the exact bug being fixed. The
                # uploads dir is flat, so a "/interactive/<file>" suffix can
                # only ever mean this one file.
                suffix = f"/interactive/{fn}"
                deleted_url = _experience_public_url(fn)
                with _STATE_LOCK:
                    for device_id, state in _per_screen.items():
                        u = state.get("experienceUrl") or ""
                        if u and (u == deleted_url or u.split("?")[0].endswith(suffix)):
                            state["experienceUrl"] = None
                            state["revision"] += 1
                            cleared.append(device_id)
                    if cleared:
                        _save_per_screen()
            _log_activity(
                kind="library",
                text=f"Deleted guided experience “{entry.get('name') or exp_id}”"
                     + (f" — reset {len(cleared)} screen{'' if len(cleared) == 1 else 's'} to plain video"
                        if cleared else ""),
                icon="trash",
            )
            self._send_json({"ok": True, "id": exp_id, "screensReset": len(cleared)})
            return
        # v0.1.38: DELETE /api/stores/<id> removes a custom store.
        # Built-ins (defined in data.jsx + LocationTaxonomy.kt) can't
        # be deleted because they're not in _custom_stores; the
        # handler 404s for any id not in the dict.
        store_m = re.match(r"^/api/stores/([A-Za-z0-9_-]+)$", path)
        if store_m:
            if self._require_perm("settings.edit") is None:
                return
            store_id = store_m.group(1)
            with _STATE_LOCK:
                if store_id not in _custom_stores:
                    self._send_json({"error": "not_found"}, status=404); return
                name = _custom_stores[store_id].get("name") or store_id
                del _custom_stores[store_id]
                _save_custom_stores()
            _log_activity(
                kind="settings",
                text=f"Deleted store '{name}'",
                icon="trash",
                tone="err",
            )
            self._send_json({"ok": True})
            return

        m = re.match(r"^/api/users/([A-Za-z0-9_-]+)$", path)
        if not m:
            self.send_error(404, "Unknown API endpoint"); return
        actor = self._require_perm("users.delete")
        if actor is None:
            return
        target_id = m.group(1)
        target = db.find_user_by_id(target_id)
        if not target:
            self._send_json({"error": "not_found"}, status=404); return
        if target.get("role") == "owner":
            self._send_json({"error": "cannot_delete_owner"}, status=403); return
        if target["id"] == actor["id"]:
            self._send_json({"error": "cannot_delete_self"}, status=403); return
        db.delete_sessions_for_user(target_id)
        db.delete_user(target_id)
        _log_activity(
            kind="auth",
            text=f"Removed {target['display_name']}",
            icon="close",
            tone="err",
            who=actor["display_name"],
        )
        self._send_json({"ok": True})

    # ── Advertising ────────────────────────────────────────────────

    def _ads_bytes(self, data: bytes, ctype: str, name: str | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if name:
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.end_headers()
        self.wfile.write(data)

    def _ads_picture(self, path: Path) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            self._send_json({"error": "not_found"}, status=404); return
        self._ads_bytes(data, "image/jpeg")

    def _ads_photos(self, booking_id: str) -> list[dict]:
        """The photos people have added to a booking, oldest first."""
        with _STATE_LOCK:
            found = [dict(x) for x in _ads["photos"] if x.get("bookingId") == booking_id]
        return [{**x, "src": f"/api/ads/photos/{x['id']}"} for x in sorted(found, key=lambda x: x["at"])]

    def _ads_videos(self, booking_id: str) -> list[dict]:
        """The videos people have added to a booking, oldest first. `link` is
        the brand's: it plays without signing in."""
        base = self._base_url()
        with _STATE_LOCK:
            found = [dict(x) for x in _ads["videos"] if x.get("bookingId") == booking_id]
        out = []
        for v in sorted(found, key=lambda x: x["at"]):
            src = f"/api/ads/videos/{v['id']}"
            out.append({**{k: v.get(k) for k in ("id", "at", "by", "caption", "name", "bytes", "state", "error",
                                                 "seconds", "width", "height", "filmedAt")},
                        "src": src, "original": f"{src}/original",
                        "poster": f"{src}/poster.jpg" if v.get("poster") else None,
                        "link": f"{base}/proof/{v['key']}.mp4"})
        return out

    def _ads_send_video(self, v: dict, what: str) -> None:
        """Part of a proof video, Range and all. `what`: "best" (the copy that
        plays anywhere once it's made, else the upload), "original" (as a
        download) or "poster"."""
        if what == "best":
            what = "video" if v.get("state") == "ready" else "original"
        if what == "poster" and not v.get("poster"):
            self._send_json({"error": "not_found"}, status=404); return
        name = advertising.proof_object(v, what)
        ctype = {"video": "video/mp4", "poster": "image/jpeg"}.get(what) or advertising.VIDEO_TYPES[v["ext"]]
        download = None
        if what == "original":
            stem = re.sub(r"[^A-Za-z0-9_-]+", "-", (v.get("name") or "").rsplit(".", 1)[0]).strip("-")[:60]
            download = f"{stem or 'video'}.{v['ext']}"
        local = _ads_local()
        if local is not None:
            self._ads_send_file(local / name, ctype, download); return
        size = {"video": v.get("mp4Bytes"), "original": v.get("bytes")}.get(what) or 0
        self._serve_media_from_drive(f"proof video {v['id']}", False, copy_rec={"object": name, "bytes": size},
                                     ctype_is=ctype, download_as=download, cache="private, max-age=3600")

    def _ads_send_file(self, path: Path, ctype: str, download: str | None) -> None:
        """A local run's stand-in for the bucket (small files only)."""
        try:
            data = path.read_bytes()
        except OSError:
            self._send_json({"error": "not_found"}, status=404); return
        m = RANGE_RE.match(self.headers.get("Range") or "")
        start, end = 0, len(data) - 1
        if m:
            start = int(m.group(1))
            end = min(int(m.group(2)) if m.group(2) else end, end)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(data)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(206 if m else 200)
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "private, max-age=3600")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        self.wfile.write(data[start:end + 1])

    def _serve_ads_proof_link(self, key: str, kind: str) -> None:
        """/proof/<key>.mp4 and .jpg: a video filmed in store and its still,
        for the brand, without signing in. The key is the video's own and
        random. It stops working when the video is deleted in the CMS."""
        with _STATE_LOCK:
            v = dict(next((x for x in _ads["videos"] if billboard.key_matches(x.get("key") or "", key)), None) or {})
        if not v:
            self.send_error(404); return
        self._ads_send_video(v, "best" if kind == "mp4" else "poster")

    def _serve_ads_get(self, path: str) -> None:
        user = self._require_perm("ads.view")
        if user is None:
            return
        if path == "/api/ads":
            self._send_json(_ads_payload(user)); return

        m = re.match(r"^/api/ads/photos/([a-z0-9-]{1,40})$", path)
        if m:
            with _STATE_LOCK:
                known = _ads_find("photos", m.group(1)) is not None
            if not known:
                self._send_json({"error": "not_found"}, status=404); return
            self._ads_picture(ADS_PROOF_DIR / "photos" / f"{m.group(1)}.jpg"); return

        m = re.match(r"^/api/ads/videos/([a-z0-9-]{1,40})(/original|/poster\.jpg)?$", path)
        if m:
            with _STATE_LOCK:
                v = dict(_ads_find("videos", m.group(1)) or {})
            if not v:
                self._send_json({"error": "not_found"}, status=404); return
            self._ads_send_video(v, {None: "best", "/original": "original", "/poster.jpg": "poster"}[m.group(2)])
            return

        m = re.match(r"^/api/ads/bookings/([a-z0-9-]{1,40})/proof(\.csv|\.html)?$", path)
        if m:
            with _STATE_LOCK:
                b = dict(_ads_find("bookings", m.group(1)) or {})
                p = dict(_ads_find("placements", b.get("placementId") or "") or {})
            if not b or not p:
                self._send_json({"error": "not_found"}, status=404); return
            self._serve_ads_booking_proof(b, p, m.group(2)); return

        # The billboard is the owner's until it goes live, so its proof is too.
        m = re.match(r"^/api/ads/billboard/(?:proof(\.html)?|pictures/(\d{1,12}\.jpg))$", path)
        if m:
            if self._require_perm("billboard.view") is None:
                return
            if m.group(2):
                self._ads_picture(ADS_PROOF_DIR / _ADS_BILLBOARD / "pictures" / m.group(2)); return
            self._serve_ads_billboard_proof(as_page=bool(m.group(1))); return
        self._send_json({"error": "not_found"}, status=404)

    def _serve_ads_booking_proof(self, b: dict, p: dict, kind: str | None) -> None:
        today = _city_today(p["city"])
        until = min(b["endDate"], today)
        days = [(d, _ad_proof.day(p["id"], d)) for d in advertising.days_between(b["startDate"], until)]
        if kind == ".csv":
            name = re.sub(r"[^A-Za-z0-9]+", "-", f"{b['brand']} {p['name']} proof of play").strip("-") + ".csv"
            self._ads_bytes(advertising.booking_csv(b, days).encode("utf-8"), "text/csv; charset=utf-8", name); return
        report = advertising.booking_report(b, days)
        photos = self._ads_photos(b["id"])
        videos = self._ads_videos(b["id"])
        if kind == ".html":
            zone = _CITY_ZONES[p["city"]]
            pics = [{"src": x["src"], "caption": x.get("caption") or _ads_when(x["at"], zone)} for x in photos]
            # The brand's own link, and its still, so the page works saved or printed.
            vids = [{"link": v["link"], "poster": v["link"][:-len(".mp4")] + ".jpg" if v["poster"] else None,
                     "seconds": v["seconds"],
                     "caption": v["caption"] or (f"Filmed {_ads_when(v['filmedAt'], zone)}" if v["filmedAt"]
                                                 else f"Added {_ads_when(v['at'], zone)}")}
                    for v in videos]
            page = advertising.booking_html(b, p["name"], report, pics, until, vids)
            self._ads_bytes(page.encode("utf-8"), "text/html; charset=utf-8"); return
        self._send_json({"booking": {**b, "state": _ads_booking_state(b, today)}, "place": p["name"],
                         "until": until, "zone": _CITY_ZONES[p["city"]], "report": report,
                         "photos": photos, "videos": videos})

    def _serve_ads_billboard_proof(self, as_page: bool) -> None:
        """?from=&to= (days in New York), and &brand= for the page's heading."""
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
        today = _city_today("NYC")
        last = min(q.get("to") or today, today)
        first = q.get("from") or last
        dates = advertising.days_between(first, last)
        if not dates or len(dates) > advertising.MAX_DAYS:
            self._send_json({"error": "bad_dates", "detail": "Choose a first day and a last day, up to a year apart."},
                            status=400); return
        days = [(d, _ad_proof.day(_ADS_BILLBOARD, d)) for d in dates]
        pics = [{"src": f"/api/ads/billboard/pictures/{x['name']}", "caption": _ads_when(x["at"], billboard.TIMEZONE)}
                for _d, r in days for x in r.get("pictures") or []]
        if as_page:
            brand = " ".join((q.get("brand") or "").split())[:60]
            page = advertising.billboard_html("Times Square", brand, first, last, days, pics)
            self._ads_bytes(page.encode("utf-8"), "text/html; charset=utf-8"); return
        self._send_json({"first": first, "last": last, "pictures": pics, "days": [
            {"date": d, "seconds": r.get("seconds") or 0, "pictures": len(r.get("pictures") or [])} for d, r in days]})

    def _serve_ads_write(self, method: str, path: str, body: dict) -> None:
        user = self._require_perm("ads.edit")
        if user is None:
            return
        gone: list[dict] = []
        try:
            with _STATE_LOCK:
                status, text = self._ads_write(method, path, body, user.get("display_name") or "", gone)
        except advertising.AdError as e:
            self._send_json({"error": "invalid", "detail": str(e)}, status=400); return
        if status != 200:
            self._send_json({"error": "not_found" if status == 404 else "refused", "detail": text}, status=status)
            return
        _ads_save()
        _ads_wake.set()
        if gone:                               # a deleted video's files, off the request
            names = [advertising.proof_object(v, part) for v in gone
                     for part in ("original", *advertising.VIDEO_PARTS)]
            threading.Thread(target=_ads_store_delete, args=(names,), daemon=True, name="ads-delete").start()
        if text:
            _log_activity("settings", text, who=user.get("display_name"), icon="schedule")
        self._send_json(_ads_payload(user))

    def _ads_write(self, method: str, path: str, body: dict, who: str,
                   gone: list | None = None) -> tuple[int, str | None]:
        """Make one change: (200, what to put in the activity log), or a 4xx
        status and what to tell the person. A deleted video goes in `gone`,
        for its files to be deleted. Caller must hold _STATE_LOCK."""
        m = re.match(r"^/api/ads/(placements|bookings|loops|photos|videos)(?:/([a-z0-9-]{1,40})(?:/(retake|retry))?)?$",
                     path)
        if not m:
            return 404, None
        kind, one, act = m.groups()
        if kind == "loops":
            if method != "POST" or act != "retry" or (_ads["loops"].get(one) or {}).get("state") != "failed":
                return 404, "That loop isn't waiting to be tried again."
            del _ads["loops"][one]
            return 200, None
        thing = _ads_find(kind, one) if one else None
        if one and thing is None:
            return 404, "It's gone. Someone else may have deleted it."
        if not act and method != {True: "PATCH", False: "POST"}[bool(one)] and not (one and method == "DELETE"):
            return 404, None
        if kind in ("photos", "videos"):
            if not one:
                return 404, None                # added by their own upload routes
            if act:
                if kind != "videos" or act != "retry" or method != "POST":
                    return 404, None
                if thing.get("state") != "failed":
                    return 409, "It isn't waiting to be tried again."
                thing["state"] = "waiting"
                thing.pop("error", None)
                return 200, None
            if method == "PATCH":
                thing["caption"] = advertising.caption(body.get("caption"))
                return 200, None
            _ads[kind].remove(thing)
            if kind == "videos" and gone is not None:
                gone.append(dict(thing))
            return 200, None
        if kind == "placements":
            return self._ads_write_placement(method, thing, act, body)
        if act:
            return 404, None
        return self._ads_write_booking(method, thing, body, who)

    def _ads_write_placement(self, method: str, thing: dict | None, act: str | None, body: dict) -> tuple[int, str | None]:
        if act:
            live = _ads["live"].get(thing["id"])
            if act != "retake" or method != "POST":
                return 404, None
            if not live:
                return 409, "There's no loop on at the moment."
            for d in list(live["before"]):
                if not advertising.is_loop(_own_items(d)):
                    del live["before"][d]
            return 200, f"Put the advertising loop back on every screen in {thing['name']}"
        if method == "DELETE":
            if any(b["placementId"] == thing["id"] for b in _ads["bookings"]):
                return 409, "It has bookings, so it stays for their proof of play."
            _ads["placements"].remove(thing)
            return 200, f"Removed {thing['name']} from Advertising"
        new = {"paused": False, "orientation": "portrait", "house": {"brand": "tm:rw", "videos": []},
               **(thing or {}), **advertising.clean_placement(body, _CITY_ZONES)}
        for k, why in (("name", "Give it a name."), ("group", "Choose the sync group it plays on."),
                       ("city", "Choose the city it's in.")):
            if not new.get(k):
                raise advertising.AdError(why)
        if any(p is not thing and p["group"] == new["group"] for p in _ads["placements"]):
            raise advertising.AdError("Those screens are already in Advertising.")
        if not thing:
            _ads["placements"].append({**new, "id": advertising.new_id("pl")})
            return 200, f"Added {new['name']} to Advertising"
        if new["group"] != thing["group"] and thing["id"] in _ads["live"]:
            raise advertising.AdError("Pause it first, then change which screens it's on.")
        was = thing.get("paused")
        thing.update(new)
        if bool(was) == bool(new["paused"]):
            return 200, f"Changed {new['name']} in Advertising"
        return 200, f"{'Paused' if new['paused'] else 'Restarted'} advertising on {new['name']}"

    def _ads_write_booking(self, method: str, thing: dict | None, body: dict, who: str) -> tuple[int, str | None]:
        if method == "DELETE":
            if thing.get("firstOnAt"):
                return 409, "It has played, so it stays for its proof of play. Take it off the schedule instead."
            _ads["bookings"].remove(thing)
            return 200, f"Deleted the {thing['brand']} booking"
        now = round(time.time())
        new = {"status": "draft", "videos": [], "notes": "", **(thing or {}), **advertising.clean_booking(body)}
        if thing and thing.get("firstOnAt") and new["placementId"] != thing["placementId"]:
            raise advertising.AdError("It has already played, so it can't move. Make a new booking.")
        if not thing:
            new.update(id=advertising.new_id("bk"), createdAt=now, createdBy=who)
        new.update(updatedAt=now, updatedBy=who)
        advertising.check_booking(new, _ads["placements"], _ads["bookings"])
        was = thing["status"] if thing else "draft"
        if thing:
            thing.update(new)
        else:
            _ads["bookings"].append(new)
        dates = f"{advertising.say_date(new['startDate'])} to {advertising.say_date(new['endDate'])}"
        did = ("Confirmed" if new["status"] == "confirmed" else "Took off") if new["status"] != was else \
              ("Changed" if thing else "Added")
        return 200, f"{did} the {new['brand']} booking, {dates}"

    def _serve_ads_plan(self, body: dict) -> None:
        """POST /api/ads/plan: what a booking would do to the loop, before
        it's saved."""
        if self._require_perm("ads.view") is None:
            return
        try:
            with _STATE_LOCK:
                b = {**advertising.clean_booking(body), "id": str(body.get("id") or "new"), "status": "confirmed"}
                others = [x for x in _ads["bookings"] if x["id"] != b["id"]]
                advertising.check_booking(b, _ads["placements"], others)
                p = _ads_find("placements", b["placementId"])
                day = max(b["startDate"], min(b["endDate"], _city_today(p["city"])))
                out = _ads_day(p, others + [b], day)
        except advertising.AdError as e:
            out = {"problem": str(e)}
        self._send_json(out)

    def _serve_ads_photo(self) -> None:
        """POST /api/ads/photos?booking=<id>&caption=<text>: one JPEG, which
        the page has already made smaller."""
        user = self._require_perm("ads.edit")
        if user is None:
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > _ADS_PHOTO_MAX_BYTES:
            self._send_json({"error": "bad_size", "detail": "That photo is too big."}, status=413); return
        data = self.rfile.read(length)
        if not billboard.is_jpeg(data):
            self._send_json({"error": "not_jpeg", "detail": "That isn't a photo this page can use."}, status=400); return
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
        with _STATE_LOCK:
            known = _ads_find("bookings", q.get("booking") or "") is not None
        if not known:
            self._send_json({"error": "not_found"}, status=404); return
        photo = {"id": advertising.new_id("ph"), "bookingId": q["booking"], "at": round(time.time()),
                 "by": user.get("display_name") or "", "caption": " ".join((q.get("caption") or "").split())[:160]}
        path = ADS_PROOF_DIR / "photos" / f"{photo['id']}.jpg"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError as e:
            print(f"[ads] couldn't save a photo: {e}", file=sys.stderr)
            self._send_json({"error": "not_saved", "detail": "Couldn't save the photo. Try again."}, status=500); return
        with _STATE_LOCK:
            _ads["photos"].append(photo)
        _ads_save()
        self._send_json({"ok": True, "photos": self._ads_photos(q["booking"])})

    def _serve_ads_video_start(self, body: dict) -> None:
        """POST /api/ads/videos {booking, name, size, caption}: get ready for a
        video filmed in store. The page then sends it in pieces to
        /api/ads/videos/uploads/<upload>, and each goes straight on to the
        media bucket, so the video is never held here (or on /data) whole."""
        user = self._require_perm("ads.edit")
        if user is None:
            return
        ext = advertising.video_ext(body.get("name"))
        try:
            size = int(body.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if ext is None:
            self._send_json({"error": "not_video", "detail": "That isn't a video this page can take. "
                             "Use the .mov or .mp4 the phone made."}, status=400); return
        if not 0 < size <= advertising.VIDEO_MAX_BYTES:
            self._send_json({"error": "bad_size", "detail": "That video is over 2 GB. Send a shorter one."},
                            status=413); return
        with _STATE_LOCK:
            known = _ads_find("bookings", str(body.get("booking") or "")) is not None
        if not known:
            self._send_json({"error": "not_found"}, status=404); return
        video = {"id": advertising.new_id("vd"), "bookingId": str(body["booking"]), "key": secrets.token_hex(16),
                 "ext": ext, "name": advertising.caption(body.get("name"))[:120], "bytes": size,
                 "caption": advertising.caption(body.get("caption")), "by": user.get("display_name") or ""}
        name = advertising.proof_object(video, "original")
        try:
            session = _ads_upload_start(name, advertising.VIDEO_TYPES[ext], size)
        except Exception as e:
            print(f"[ads] couldn't start uploading a video: {e}", file=sys.stderr)
            detail = ("The server isn't allowed to store videos yet. See \"Videos\" in docs/advertising.md."
                      if getattr(e, "status", None) == 403 else "Couldn't start the upload. Try again.")
            self._send_json({"error": "not_started", "detail": detail}, status=502); return
        upload = secrets.token_hex(8)
        now = time.time()
        with _ads_uploads_lock:
            for old in [k for k, u in _ads_uploads.items() if now - u["touched"] > _ADS_UPLOAD_TTL_SEC]:
                del _ads_uploads[old]
            _ads_uploads[upload] = {"video": video, "session": session, "object": name, "size": size,
                                    "received": 0, "owner": user.get("id"), "touched": now,
                                    "busy": False, "done": False}
        self._send_json({"ok": True, "upload": upload, "piece": _ADS_VIDEO_PIECE})

    def _serve_ads_video_piece(self, upload: str) -> None:
        """POST /api/ads/videos/uploads/<upload>?offset=N: the video's bytes
        from N on. Answers {received}: send the next piece from there, which
        also covers a piece sent twice. The last one adds the video to the
        booking ({done, videos}), and the background thread has it converted."""
        user = self._require_perm("ads.edit")
        if user is None:
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            offset = int((urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("offset") or ["-1"])[0])
        except ValueError:
            length, offset = 0, -1
        if not 0 < length <= _ADS_VIDEO_PIECE:
            self._send_json({"error": "bad_size"}, status=413); return
        data = self.rfile.read(length)
        with _ads_uploads_lock:
            up = _ads_uploads.get(upload)
            if up is None or up["owner"] != user.get("id"):
                self._send_json({"error": "not_found", "detail": "That upload has expired. Add the video again."},
                                status=404); return
            if not up["done"]:
                if up["busy"]:
                    self._send_json({"error": "busy", "received": up["received"]}, status=409); return
                if offset != up["received"]:
                    self._send_json({"error": "wrong_place", "received": up["received"]}, status=409); return
                last = offset + length == up["size"]
                if offset + length > up["size"] or (not last and length % (256 * 1024)):
                    self._send_json({"error": "bad_piece"}, status=400); return
                up["busy"] = True
        if not up["done"]:
            try:
                received = _ads_upload_piece(up, data, offset)
            except Exception as e:
                print(f"[ads] a video piece didn't go through: {e}", file=sys.stderr)
                received = None
            with _ads_uploads_lock:
                up["busy"] = False
                up["touched"] = time.time()
                if received is not None:
                    up["received"] = received
                finished = received is not None and received >= up["size"] and not up["done"]
                if finished:
                    up["done"] = True
            if received is None:
                self._send_json({"error": "not_sent", "received": up["received"]}, status=502); return
            if not finished:
                self._send_json({"ok": True, "received": received}); return
            video = {**up["video"], "at": round(time.time()), "state": "waiting"}
            with _STATE_LOCK:
                still = _ads_find("bookings", video["bookingId"]) is not None
                if still:
                    _ads["videos"].append(video)
            if not still:
                _ads_store_delete([up["object"]])
                self._send_json({"error": "not_found", "detail": "That booking has been deleted."}, status=404); return
            _ads_save()
            _ads_wake.set()                    # have it converted now
        self._send_json({"ok": True, "received": up["size"], "done": True,
                         "videos": self._ads_videos(up["video"]["bookingId"])})

    # ── Times Square billboard ─────────────────────────────────────

    def _billboard_base_url(self) -> str:
        return self._base_url()

    def _billboard_status(self, user: dict) -> dict:
        """What the CMS Billboard page shows. The link itself (it IS the key)
        only goes to people who can make a new one."""
        key = _billboard.get("feedKey") or ""
        can_edit = auth.has_permission(user, "billboard.edit")
        with _BILLBOARD_LOCK:
            reports = list(_billboard_reports)
        recent = reports[-20:]
        wkey = _billboard.get("watcherKey") or ""
        with _BILLBOARD_LOCK:
            watch = list(_billboard_watch)
            shot_at = _billboard_shot.get("at") or None
        base = self._billboard_base_url()
        return {
            "hasLink":       bool(key),
            "link":          billboard.feed_link(self._billboard_base_url(), key) if (key and can_edit) else None,
            "linkCreatedAt": _billboard.get("createdAt"),
            "linkCreatedBy": _billboard.get("createdBy"),
            "canEdit":       can_edit,
            "layout":        billboard.LAYOUT,
            "schedulerUrl":  BILLBOARD_SCHEDULER_URL or None,
            "summary":       billboard.summary(reports),
            "recent":        list(reversed(recent)),
            "watcher": {
                "hasKey":    bool(wkey),
                "install":   billboard.watcher_install_command(base, wkey) if (wkey and can_edit) else None,
                "uninstall": (billboard.watcher_install_command(base, wkey) + " -s uninstall") if (wkey and can_edit) else None,
                "summary":   billboard.watcher_summary(watch, now=time.time()),
                "shotAt":    shot_at if _billboard_shot.get("data") else None,
            },
        }

    def _serve_billboard_page(self, key: str) -> None:
        """The page SEDNA Creator plays at /billboard/<key>.

        app/billboard.html with this request's data dropped in, like the phone
        setup page. Wrong or missing key: a plain 404, no hint either way."""
        key = key.strip("/")
        m_w = re.match(r"^watcher/([A-Za-z0-9_-]{16,64})/install\.sh$", key)
        if m_w:
            self._serve_billboard_watcher_script(m_w.group(1)); return
        if not billboard.key_matches(_billboard.get("feedKey") or "", key):
            self.send_error(404); return
        data = {
            "mode":       "test",
            "layout":     billboard.LAYOUT,
            "timezone":   billboard.TIMEZONE,
            "reportPath": f"/api/billboard/{key}/report",
            "serverNow":  round(time.time() * 1000),
        }
        try:
            template = (APP_DIR / "billboard.html").read_text(encoding="utf-8")
        except OSError:
            self.send_error(500, "Billboard page missing"); return
        # Safe inside <script>: no "</script>" or "<!--" can be formed.
        blob = json.dumps(data, separators=(",", ":")).replace("<", chr(92) + "u003c")   # i.e. the JSON escape for "<"
        body = template.replace("__DATA__", blob).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_billboard_watcher_script(self, key: str) -> None:
        """The Mac watcher's install script, with this server and the
        watcher key filled in. Wrong key: 404."""
        if not billboard.key_matches(_billboard.get("watcherKey") or "", key):
            self.send_error(404); return
        try:
            template = (APP_DIR / "billboard-watcher.sh").read_text(encoding="utf-8")
        except OSError:
            self.send_error(500, "Watcher script missing"); return
        script = billboard.watcher_script(template.replace(chr(13) + chr(10), chr(10)),
                                          self._billboard_base_url(), key)
        if script is None:
            self.send_error(500, "Server address not usable"); return
        body = script.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_billboard_watch_report(self, key: str) -> None:
        """POST /api/billboard/watcher/<key>/report, once a minute from the
        Mac. Memory only, plus a log line when SEDNA starts or stops and every
        30 minutes otherwise."""
        if not billboard.key_matches(_billboard.get("watcherKey") or "", key):
            self._send_json({"error": "not_found"}, status=404); return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > _BILLBOARD_REPORT_MAX_BYTES:
            self._send_json({"error": "bad_size"}, status=413); return
        try:
            raw = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_json({"error": "bad_json"}, status=400); return
        now = time.time()
        report = billboard.clean_watch(raw, now=now)
        if report is None:
            self._send_json({"error": "bad_report"}, status=400); return
        sedna = tuple(report.get("sedna") or [])
        with _BILLBOARD_LOCK:
            _billboard_watch.append(report)
            log_it = (sedna != _billboard_watch_logged["sedna"]
                      or now - _billboard_watch_logged["at"] > _BILLBOARD_WATCH_LOG_EVERY_S)
            if log_it:
                _billboard_watch_logged.update({"at": now, "sedna": sedna})
        if log_it:
            print(billboard.watch_log_line(report), file=sys.stderr)
        self._send_json({"ok": True})

    def _serve_billboard_watch_shot(self, key: str) -> None:
        """POST /api/billboard/watcher/<key>/shot: a JPEG of the Mac's main
        display, every 5 minutes. Only the newest is kept, in memory."""
        if not billboard.key_matches(_billboard.get("watcherKey") or "", key):
            self._send_json({"error": "not_found"}, status=404); return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > _BILLBOARD_SHOT_MAX_BYTES:
            self._send_json({"error": "bad_size"}, status=413); return
        data = self.rfile.read(length)
        if not billboard.is_jpeg(data):
            self._send_json({"error": "not_jpeg"}, status=400); return
        with _BILLBOARD_LOCK:
            _billboard_shot.update({"data": data, "at": time.time()})
        _ads_billboard_seen(time.time(), data)
        self._send_json({"ok": True})

    def _serve_billboard_report(self, key: str) -> None:
        """POST /api/billboard/<key>/report: what the billboard's player said
        about itself. Kept in memory only (last 200) plus a log line, so a
        chatty page never writes to storage."""
        if not billboard.key_matches(_billboard.get("feedKey") or "", key):
            self._send_json({"error": "not_found"}, status=404); return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > _BILLBOARD_REPORT_MAX_BYTES:
            self._send_json({"error": "bad_size"}, status=413); return
        try:
            raw = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_json({"error": "bad_json"}, status=400); return
        now = time.time()
        report = billboard.clean_report(raw, now=now)
        if report is None:
            self._send_json({"error": "bad_report"}, status=400); return
        global _billboard_last_report_at, _billboard_last_logged_beat
        with _BILLBOARD_LOCK:
            # One client (plus Creator's preview): anything faster than this
            # is a loop gone wrong, not information.
            if now - _billboard_last_report_at < _BILLBOARD_MIN_GAP_S and report["kind"] == "beat":
                self._send_json({"ok": True, "kept": False}); return
            _billboard_last_report_at = now
            _billboard_reports.append(report)
            log_it = report["kind"] != "beat" or now - _billboard_last_logged_beat > _BILLBOARD_BEAT_LOG_EVERY_S
            if log_it and report["kind"] == "beat":
                _billboard_last_logged_beat = now
        _ads_billboard_seen(now)
        if log_it:
            print(billboard.log_line(report), file=sys.stderr)
        self._send_json({"ok": True, "kept": True})

    def _serve_setup_page(self, code: str) -> None:
        """Phone setup page: /setup (type a code) and /setup/<code> (the QR).

        Built for a phone on slow store Wi-Fi or a weak signal: one request
        returns everything. The page is app/phone-setup.html (about 5 KB
        gzipped, no CMS app, no web fonts) with this request's data dropped in
        as JSON: who's signed in, which tablet the code belongs to, and the
        store list. Signing in loads Google's script only when it's needed.
        Needs the same permission as editing a screen's location."""
        user = self._current_user()
        can = bool(user) and auth.has_permission(user, "screens.push")
        data: dict = {
            "code":           code,
            "user":           {"name": user.get("display_name")} if user else None,
            "canSetUp":       can,
            "googleClientId": auth.GOOGLE_CLIENT_ID or None,
            "info":           None,
            "taxonomy":       None,
            "error":          None,
            "downloadAddress": _download_short_address(self.headers.get("Host") or ""),
        }
        if can and code:
            info = _setup_info(code)
            if info is None:
                data["error"] = "unknown"
            else:
                data["info"] = info
                if info["status"] == "waiting":
                    data["taxonomy"] = _setup_taxonomy()
        try:
            template = (APP_DIR / "phone-setup.html").read_text(encoding="utf-8")
        except OSError:
            self.send_error(500, "Setup page missing"); return
        # Safe inside <script>: no "</script>" or "<!--" can be formed.
        blob = json.dumps(data, separators=(",", ":")).replace("<", chr(92) + "u003c")   # i.e. the JSON escape for "<"
        body = template.replace("__DATA__", blob).encode("utf-8")
        gzipped = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        if gzipped:
            import gzip as _gzip
            body = _gzip.compress(body, compresslevel=6)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding, Cookie")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_download_page(self) -> None:
        """Public, sign-in-free landing page for installing the player APK.

        Served at /download (and /install). Renders the current version and
        two big download buttons — modern (Android 8+) and legacy (Android
        6/7) — that point back at the /apk proxy routes. Re-tapping a button
        re-streams the file, so this doubles as the "the in-app updater
        stalled, just grab it again" page. Self-contained HTML (inline CSS,
        no app bundle) so it loads instantly on a fresh tablet's browser."""
        info = _release_info() or {}
        version = info.get("versionName") or ""
        release_url = info.get("releaseUrl") or ""
        published = (info.get("publishedAt") or "")[:10]   # YYYY-MM-DD
        ver_label = f"v{html.escape(version)}" if version else "latest build"

        # Recommend a build based on the device actually viewing this page —
        # normally the tablet's own browser, so its User-Agent carries the
        # Android version. Modern targets Android 8+; the legacy build is for
        # the old Android 6/7 retail boxes. Unknown / desktop → default to
        # Modern (fits nearly all current screens) with no hard recommendation.
        ua = self.headers.get("User-Agent", "")
        m_ver = re.search(r"Android\s+(\d+)", ua)
        android_major = int(m_ver.group(1)) if m_ver else None
        detected = android_major is not None
        recommended = "legacy" if (detected and android_major < 8) else "modern"

        def _btn(href: str, primary: bool, title: str, sub: str, badge_text: str = "") -> str:
            bg = "#2563eb" if primary else "#1c1c20"
            border = "#2563eb" if primary else "#33333a"
            fg = "#ffffff" if primary else "#e7e7ea"
            badge = f'<span class="rec">{html.escape(badge_text)}</span>' if badge_text else ""
            return (
                f'<a class="btn" download href="{href}" '
                f'style="background:{bg};border:1px solid {border};color:{fg}">'
                f'<span class="btn-row"><span class="btn-title">{html.escape(title)}</span>{badge}</span>'
                f'<span class="btn-sub">{html.escape(sub)}</span>'
                f'</a>'
            )

        modern_btn = _btn(
            "/apk", recommended == "modern", "Modern Download",
            "Android 8 and newer",
            "✓ Best for this screen" if (recommended == "modern" and detected) else "",
        )
        legacy_btn = _btn(
            "/apk/legacy", recommended == "legacy", "Legacy Download",
            "For older Android 6 & 7 boxes",
            "✓ Best for this screen" if (recommended == "legacy" and detected) else "",
        )

        # `android_major` is our own parsed int, so this hand-built HTML is safe
        # to inject unescaped.
        if detected:
            rec_label = "Modern" if recommended == "modern" else "Legacy"
            detect_line = (
                f'This screen is on <strong>Android {android_major}</strong> — '
                f'get the <strong>{rec_label}</strong> build.'
            )
        else:
            detect_line = (
                '<strong>Modern</strong> works on nearly all screens. Use '
                '<strong>Legacy</strong> only for older Android 6 / 7 boxes.'
            )

        ver_line = (
            f'Latest version <strong>{ver_label}</strong>'
            + (f' · released {html.escape(published)}' if published else "")
        ) if version else (
            "Version lookup is temporarily unavailable — the download buttons "
            "below still fetch the latest build."
        )
        short_addr = html.escape(_download_short_address(self.headers.get("Host") or ""))
        notes_link = (
            f'<a class="notes" href="{html.escape(release_url)}" target="_blank" '
            f'rel="noopener noreferrer">Release notes ↗</a>'
            if release_url else ""
        )

        self._send_install_page("Install the Screens player", f"""\
    <h1>Install the player</h1>
    <p class="ver">{ver_line}</p>
    <p class="short">To open this page on another screen, type <strong>{short_addr}</strong></p>
    <p class="detect">{detect_line}</p>
    {modern_btn}
    {legacy_btn}
    {notes_link}
    <div class="help">
      <b>Download won't start, or stalled?</b> Just tap the button again — each
      tap re-fetches the file from the start.
      <ol>
        <li>Tap a download button above.</li>
        <li>Open the downloaded file and choose <b>Install</b>.</li>
        <li>If prompted, allow installs from this browser (Settings →
            "Install unknown apps"), then re-open the file.</li>
        <li>Launch <b>Screens</b> and follow on-screen setup.</li>
      </ol>
    </div>
    <div class="foot">Modern = Android 8 and newer · Legacy = Android 6 / 7. If a build won't install, try the other one.<br>Installing on a Windows PC? <a href="{WIN_DOWNLOAD_PAGE_PATH}">Get the Windows installer</a>.</div>""")

    def _serve_win_download_page(self) -> None:
        """Public, sign-in-free page for installing tm:rw Screens for Windows
        on an in-store PC. The button is /win, the newest published
        installer."""
        info = _win_release()
        if info:
            published = (info.get("pubDate") or "")[:10]   # YYYY-MM-DD
            size = info.get("installerSize") or 0
            top = (
                f'<p class="ver">Latest version <strong>v{html.escape(info["version"])}</strong>'
                + (f" · released {html.escape(published)}" if published else "")
                + '</p>\n    <a class="btn" download href="/win" style="background:#2563eb;color:#fff">'
                '<span class="btn-title">Download for Windows</span>'
                + (f'<span class="btn-sub">{size / 1_000_000:.1f} MB</span>' if size else "")
                + '</a>'
            )
        else:
            top = ('<p class="detect">The installer isn\'t available right now. '
                   'Try again in a few minutes.</p>')
        self._send_install_page("Install Screens on a Windows PC", f"""\
    <h1>Install on a Windows PC</h1>
    {top}
    <div class="help">
      <ol>
        <li>Sign in to the PC as an administrator.</li>
        <li>Download the installer and open it. If Windows warns you, choose
            <b>More info</b>, check the publisher is Smartech Retail Group
            Limited, then choose <b>Run anyway</b>.</li>
        <li>Choose <b>Yes</b> when it asks to set this PC up as a screen, and
            <b>Yes</b> again when Windows asks.</li>
        <li>Answer its questions and restart. The PC signs in to the screen's
            own Windows account and shows the player.</li>
      </ol>
    </div>
    <div class="foot">Installing on an Android screen? <a href="/download">Get the Android player</a>.</div>""")

    def _send_install_page(self, title: str, inner: str) -> None:
        """Send one of the install pages. `title` and `inner` are HTML."""
        page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<title>{title}</title>
<style>
{_INSTALL_PAGE_CSS}</style>
</head>
<body>
  <div class="card">
    <div class="kicker">Smartech Screens</div>
{inner}
  </div>
</body>
</html>"""
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError, OSError):
            return

    def _serve_interactive(self, raw_path: str) -> None:
        """Serve a guided-experience HTML file from INTERACTIVE_DIR.

        Public + read-only. Only bare `<name>.html` inside the directory is
        reachable: the name is matched against a strict pattern and the
        resolved path is re-checked to be inside INTERACTIVE_DIR, so `..`
        or an absolute path can't climb out and serve the repo (serve.py,
        secrets.json, ...) to an anonymous caller.
        """
        name = urllib.parse.unquote(raw_path[len("/interactive/"):])
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}\.html", name):
            self.send_error(404, "Not found"); return
        # v0.1.96: vendored experiences (shipped in the image) first, then
        # CMS-uploaded ones (persistent uploads bucket). Same public route for
        # both so the tablet caches them identically and doesn't care which is
        # which. Each candidate is re-checked to be inside its own root, so a
        # crafted name still can't climb out to serve.py / secrets.json.
        target = None
        for root in (INTERACTIVE_DIR, EXPERIENCE_UPLOADS_DIR):
            cand = (root / name).resolve()
            try:
                inside = cand.is_relative_to(root.resolve())
            except AttributeError:                   # py<3.9 safety net
                inside = str(cand).startswith(str(root.resolve()))
            if inside and cand.is_file():
                target = cand
                break
        if target is None:
            self.send_error(404, "Not found"); return
        try:
            body = target.read_bytes()
        except OSError as e:
            print(f"[interactive] read failed for {name}: {e}", file=sys.stderr)
            self.send_error(404, "Not found"); return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Always revalidate: the tablet caches its own copy anyway, and this
        # way a redeploy of the experience reaches devices on their next pull.
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_release_download(self, flavor: str) -> None:
        """Stream the latest release's modern or legacy APK to the client.

        Works in two modes:
          • Public repo (no token): hits the asset API anonymously;
            GitHub 302s to its CDN; urllib follows the redirect and we
            stream the resulting bytes. The reason this exists when
            direct GitHub links would also work: some corporate
            networks allow `github.com` but block
            `release-assets.githubusercontent.com`, so a click on the
            release URL falls off a cliff. Proxying through our own
            host sidesteps that.
          • Private repo (with SCREENS_GITHUB_TOKEN): the asset API
            with octet-stream Accept returns the file directly under
            auth.

        Pipes the bytes through in 64 KB chunks so Python's HTTP
        server doesn't have to buffer the whole APK in memory."""
        info = _release_info()
        if not info:
            self.send_error(503, "Release info unavailable"); return
        asset_id = info.get(f"_{flavor}AssetId")
        tag = info.get("tagName") or ""
        # v0.1.78: forward the client's Range so the tablet's resumable APK
        # download actually resumes (206) instead of restarting from 0 on
        # flaky wifi. Both the asset API and the public download URL 302 to a
        # CDN that honours Range; urllib carries the header across the redirect.
        client_range = self.headers.get("Range")
        if not asset_id and not tag:
            self.send_error(404, f"No {flavor} APK in latest release"); return

        def _open_upstream(range_val, public=False):
            """Open the upstream APK byte stream, optionally with a Range.
              • asset_id set → authed/asset API (private repos + exact bytes).
              • else tag → the PUBLIC release-download URL (works with a
                dead/absent token — avoids the rate-limited asset API).
            Both 302 to a CDN that honours Range; urllib carries the header
            across the redirect. _github_urlopen retries anonymously if a
            stale token is rejected (repo is public). `public` forces the
            public URL (rate-limit fallback, see below)."""
            if asset_id and not public:
                api_url = f"https://api.github.com/repos/{GITHUB_RELEASES_REPO}/releases/assets/{asset_id}"
                return _github_urlopen(
                    api_url, accept="application/octet-stream", timeout=30,
                    extra_headers=({"Range": range_val} if range_val else None),
                )
            name = f"screens-player-{flavor}-{tag}.apk"
            pub_url = f"https://github.com/{GITHUB_RELEASES_REPO}/releases/download/{tag}/{name}"
            req_headers = {"User-Agent": "screens-app-v2-server"}
            if range_val:
                req_headers["Range"] = range_val
            return urllib.request.urlopen(
                urllib.request.Request(pub_url, headers=req_headers), timeout=30,
            )

        try:
            try:
                upstream = _open_upstream(client_range)
            except urllib.error.HTTPError as e:
                # v0.1.87: a stale/oversized `.part` on the tablet makes its
                # resumable Updater send `Range: bytes=<n>-` with n >= the
                # current APK size, so GitHub answers 416 Range Not Satisfiable.
                # We used to relay that as a 502 — but the Updater treats 502 as
                # a generic error and retries with the SAME range, so legacy
                # tablets loop on 502 and never update. On a 416, refetch the
                # whole file (no Range) and serve it as a plain 200: the
                # Updater's 200 branch truncates its `.part` and restarts from 0,
                # self-healing. (Twin of the media-proxy past-EOF 416 fix.)
                if e.code == 416 and client_range:
                    print("[release-download] upstream 416 (stale client range); refetching full file", file=sys.stderr)
                    client_range = None
                    upstream = _open_upstream(None)
                # v0.2.19: the asset API is rate-limited (403/429 "rate limit
                # exceeded") when a whole store updates at once — 42 NYC
                # downloads 502'd on 2026-11-03. The public release-download
                # URL isn't API-metered, so fall back to it.
                elif e.code in (403, 429) and asset_id and tag:
                    print(f"[release-download] asset API {e.code} (rate limit); using public download URL", file=sys.stderr)
                    upstream = _open_upstream(client_range, public=True)
                else:
                    raise
        except urllib.error.HTTPError as e:
            print(f"[release-download] upstream HTTP {e.code}: {e.reason}", file=sys.stderr)
            self.send_error(502, f"Upstream fetch failed ({e.code})")
            return
        except Exception as e:
            print(f"[release-download] upstream fetch failed: {e}", file=sys.stderr)
            self.send_error(502, "Upstream fetch failed")
            return
        try:
            filename = f"screens-player-{flavor}-v{info.get('versionName','')}.apk"
            # v0.1.78: relay the upstream's 206 + Content-Range so a resumed
            # download lands correctly; advertise Accept-Ranges so the tablet
            # knows it can resume.
            up_status = getattr(upstream, "status", None) or 200
            self.send_response(206 if up_status == 206 else 200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Accept-Ranges", "bytes")
            content_range = upstream.headers.get("Content-Range")
            if content_range:
                self.send_header("Content-Range", content_range)
            content_length = upstream.headers.get("Content-Length")
            if content_length:
                self.send_header("Content-Length", content_length)
            # Tell the browser to save with our nice filename rather
            # than inheriting the opaque CDN one. Curl + OkHttp honour
            # this too.
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{filename}"',
            )
            self.send_header("Cache-Control", "no-store")
            self._cors_headers()
            self.end_headers()
            try:
                while True:
                    chunk = upstream.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError, OSError):
                # Client cancelled — happens when a user closes the
                # download dialog mid-stream. Drop silently.
                return
        finally:
            upstream.close()

    def _base_url(self) -> str:
        """This server's address for absolute links: SCREENS_PUBLIC_URL, else
        the Host the request came in on."""
        if auth.PUBLIC_URL:
            return auth.PUBLIC_URL.rstrip("/")
        host = (self.headers.get("Host") or "").strip()
        scheme = "http" if host.startswith(("127.0.0.1", "localhost")) else "https"
        return f"{scheme}://{host}" if host else ""

    def _serve_win_manifest(self) -> None:
        """A PC's update check. 204 = nothing published yet (the app takes
        that as up to date); 503 = GitHub unreachable, so it tries again."""
        info = _win_release()
        if info is None:
            self.send_error(503, "Windows release info unavailable"); return
        if not info:
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        who = "/".join((q.get(k) or ["?"])[0][:40] for k in ("store", "code"))
        print(f"[win] update check from {who}: newest is {info['version']}", file=sys.stderr)
        body = json.dumps(_win_manifest(info, self._base_url())).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_win_download(self, version: str | None) -> None:
        """Stream the newest Windows installer from GitHub (Range passed
        through, so a cut download resumes). With a version, only that one:
        the update check and the download must agree."""
        info = _win_release()
        if info is None:
            self.send_error(503, "Windows release info unavailable"); return
        if not info:
            self.send_error(404, "No Windows release published yet"); return
        if version and version != info["version"]:
            self.send_error(404, f"{version} isn't the current Windows release"); return
        url = f"https://api.github.com/repos/{WIN_RELEASES_REPO}/releases/assets/{info['installerId']}"
        client_range = self.headers.get("Range")
        try:
            upstream = _github_urlopen(
                url, accept="application/octet-stream", timeout=30,
                extra_headers=({"Range": client_range} if client_range else None),
            )
        except urllib.error.HTTPError as e:
            print(f"[win-download] upstream HTTP {e.code}: {e.reason}", file=sys.stderr)
            self.send_error(416 if e.code == 416 else 502, f"Upstream fetch failed ({e.code})")
            return
        except Exception as e:
            print(f"[win-download] upstream fetch failed: {e}", file=sys.stderr)
            self.send_error(502, "Upstream fetch failed")
            return
        try:
            status = getattr(upstream, "status", None) or 200
            self.send_response(206 if status == 206 else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            for h in ("Content-Range", "Content-Length"):
                if upstream.headers.get(h):
                    self.send_header(h, upstream.headers.get(h))
            name = re.sub(r'[^A-Za-z0-9._-]', "_", info["installerName"])
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while True:
                    chunk = upstream.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError, OSError):
                return
        finally:
            upstream.close()

    def _serve_media(self, head_only: bool) -> None:
        # Cloud mode: /media/<drive_file_id> means stream from Drive API.
        # Local mode: /media/<brand>/<file.mp4> is a filesystem path.
        # Detection: a Drive file ID has no slashes after /media/ and
        # matches the alphanumeric/underscore/hyphen alphabet — see
        # drive_client.looks_like_drive_id.
        m_loop = re.match(r"^/media/loop/([0-9a-f]{64})\.mp4$", self.path.split("?", 1)[0])
        if m_loop and _COPY_MAP is not None:
            sha = m_loop.group(1)
            with _STATE_LOCK:
                size = next((r["bytes"] for r in _ads["loops"].values() if r.get("sha256") == sha), 0)
            self._serve_media_from_drive("loop", head_only,
                                         copy_rec={"object": media_copies.object_name_for(sha), "bytes": size})
            return
        if self.path.startswith("/media/"):
            seg = self.path[len("/media/"):].split("?", 1)[0].split("#", 1)[0].rstrip("/")
            if (
                drive_client is not None
                and drive_client.is_configured()
                and "/" not in seg
                and drive_client.looks_like_drive_id(seg)
            ):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                self._serve_media_from_drive(seg, head_only,
                                             via_bucket=(query.get("via") or [""])[0] == "bucket")
                return

        path = Path(self.translate_path(self.path))
        if not path.is_file():
            self.send_error(404, "Media file not found")
            return

        size = path.stat().st_size
        ctype = self.guess_type(str(path))

        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if range_header:
            m = RANGE_RE.match(range_header)
            if m:
                start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
                end = min(end, size - 1)
                if start > end:
                    # Past-EOF range: emit a proper 416 WITH Content-Range so
                    # the client learns the real size and re-requests (tablet
                    # self-heal). Can't use send_error() — it flushes
                    # end_headers() before we can add Content-Range, so the
                    # header was silently dropped. Mirrors the Drive path.
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True

        length = end - start + 1
        # Cloud Run buffers responses with an explicit Content-Length
        # up to ~32 MB. Splash files often exceed that (4K Smartech
        # splash is 69 MB), so for full-file GETs above the threshold
        # we drop Content-Length and signal connection-close. Range
        # responses keep their length — the range is bounded by the
        # client's request, never exceeds 32 MB in normal use, and
        # clients rely on the exact byte count for seeking.
        STREAM_THRESHOLD = 32 * 1024 * 1024
        stream_no_length = (not partial) and (length > STREAM_THRESHOLD)

        # v0.2.26: in chunks, so a cut-off body is noticed (see the Drive path).
        chunked = stream_no_length and self._chunks_allowed()
        if partial:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self._begin_status(200, stream_no_length)

        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if stream_no_length:
            self._send_chunked_header()
        else:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()

        if head_only:
            return

        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                chunk = 64 * 1024
                while remaining > 0:
                    buf = f.read(min(chunk, remaining))
                    if not buf:
                        self.close_connection = True
                        return
                    try:
                        if chunked:
                            self.wfile.write(b"%x\r\n" % len(buf) + buf + b"\r\n")
                        else:
                            self.wfile.write(buf)
                    except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError, OSError):
                        # Browser/tablet cancelled the range — normal during
                        # seek, hover-then-leave, and tablet polling. Don't
                        # spam the log with tracebacks.
                        return
                    remaining -= len(buf)
                if chunked:
                    self.wfile.write(b"0\r\n\r\n")
        except FileNotFoundError:
            # Race with file deletion. Already sent headers, nothing else to do.
            pass

    def _serve_media_from_drive(self, file_id: str, head_only: bool, via_bucket: bool = False,
                                copy_rec: dict | None = None, ctype_is: str | None = None,
                                download_as: str | None = None, cache: str = "public, max-age=3600") -> None:
        """Stream a Drive file out via /media/<file_id>.

        Storage plan step 2 (04/12/2026): when the screen-copies job has a copy
        of this file (see _copy_for_drive_id), the COPY is streamed from the
        bucket instead, through the same proxy loop (Range, 32 MB / chunked,
        416 past EOF all unchanged). With ?via=bucket and public links, the
        answer is a 302 to the copy in the bucket instead, so the bytes don't
        pass through this server. If the bucket fails before anything is sent,
        it falls back to Drive.

        `copy_rec` is for an advertising loop, which is only in the bucket,
        and for a proof video, which also says its type (`ctype_is`), may be a
        download (`download_as`), and isn't for any cache but the browser's.

        Forwards the client's Range header to Drive's alt=media endpoint
        and pipes the response back to the HTTP socket. The drive_client
        download is buffered server-side (acceptable for typical brand
        videos under ~100MB; the player APK caches client-side on first
        download anyway, so it's a one-time hit per video per device).

        Metadata (size + mime) comes from library.json when available —
        avoids a per-request Drive `files.get()` round-trip that
        Drive's per-user QPS limit was 404ing under load (we saw
        ~50/24/3 split of 404/200/500 across recent /media/ requests
        after a fresh scan). Falls back to a live API call only when
        the file isn't in the cached library.
        """
        bucket_only = copy_rec is not None
        if drive_client is None and not bucket_only:
            self.send_error(500, "Drive client unavailable")
            return

        copy_rec = copy_rec or _copy_for_drive_id(file_id)
        if copy_rec and via_bucket and media_copies.links_mode() == "public":
            self.send_response(302)
            self.send_header("Location", media_copies.public_url(copy_rec["object"]))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        def _from_drive(rng):
            return drive_client.stream_file(file_id, range_header=rng)

        stream = _from_drive
        size = 0
        ctype = ctype_is or "video/mp4"
        cached = _library_lookup_by_drive_id(file_id)
        if copy_rec:
            obj = copy_rec["object"]
            stream = lambda rng: media_copies.stream_object(obj, range_header=rng)  # noqa: E731
            size = int(copy_rec.get("bytes") or 0)
        elif cached:
            try:
                size = int((cached.get("sizeMb") or 0) * 1024 * 1024)
            except Exception:
                size = 0
            # v0.2.16: the library doesn't store a mimetype, but it does
            # store the filename — derive the Content-Type from its
            # extension so stills serve as image/* instead of video/mp4.
            # Real Range handling still comes from the upstream response.
            ctype = _media_content_type(cached.get("filename"))
        else:
            # Not in library — fall back to Drive for metadata. This
            # still pays the rate-limit tax but only for files we
            # didn't index in the last scan (rare).
            try:
                meta = drive_client.get_metadata(file_id)
                size = int(meta.get("size") or 0)
                ctype = meta.get("mimeType") or _media_content_type(meta.get("name"))
            except Exception as e:
                print(f"[/media] metadata lookup failed for {file_id}: {e}", file=sys.stderr)
                self.send_error(404, f"Drive file not found: {e}")
                return

        range_header = self.headers.get("Range")

        # HEAD doesn't transfer bytes — just respond with metadata.
        if head_only:
            if range_header and size:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-{size - 1}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            if size:
                self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return

        # v0.2.26: a body over the ceiling goes out in chunks, and one whose
        # connection to Drive drops part way carries on from there. It used to
        # be sent with no length and end early without a sign of it: a box on
        # slow Wi-Fi (Holt, 25/11/2026) took 15 MB of an 80 MB video for the
        # whole file, found it broken, and started again from nothing.
        #
        # GET: stream the body. Headers go out on the first chunk so we
        # echo the actual status (206 vs 200) + the EXACT byte range/total
        # that drive_client parsed from Drive's own response headers.
        #
        # v0.1.74: declare an exact Content-Length whenever the body fits
        # Cloud Run's buffered-response ceiling (~32 MB). The exact length
        # is what lets the tablet's download-integrity guard
        # (VideoCache premature-EOF check) catch a truncated download and
        # re-pull the tail instead of caching a broken MP4. We use the
        # *real* size from Drive — NOT the rounded library `sizeMb`, which
        # is what historically forced us to omit the length (a rounded
        # count made OkHttp premature-EOF a perfectly good stream). Bodies
        # above the ceiling still stream with Connection: close + no
        # length (Cloud Run can't buffer a >32 MB declared response); the
        # v0.1.73 self-heal covers a rare truncation there.
        CLOUD_RUN_BUFFER_LIMIT = 32 * 1024 * 1024
        headers_sent = False
        chunked = False
        attempt = 0
        first = last = -1            # byte range being sent, once Drive has said
        sent = 0
        size_known = None
        quiet = 0                    # reconnects in a row that brought nothing
        upstream_range = range_header
        while True:
            attempt += 1
            got = 0
            try:
                for status, start, end, total, chunk in stream(upstream_range):
                    if headers_sent and not got and (
                            status != 206 or start != first + sent
                            or (total and size_known and total != size_known)):
                        # Not the next bytes of the same file (it was replaced
                        # while this was being sent).
                        raise ValueError("the rest of the file isn't what was asked for")
                    if not headers_sent:
                        first, last, size_known = start, end, total
                        if status == 206:
                            body_len = (end - start + 1) if end >= start else None
                            self._begin_status(206, not (body_len and body_len <= CLOUD_RUN_BUFFER_LIMIT))
                            total_s = str(total) if total else "*"
                            self.send_header("Content-Range", f"bytes {start}-{end}/{total_s}")
                            if body_len and body_len <= CLOUD_RUN_BUFFER_LIMIT:
                                self.send_header("Content-Length", str(body_len))
                            else:
                                self._send_chunked_header()
                                chunked = self._chunks_allowed()
                        else:
                            self._begin_status(200, not (total and total <= CLOUD_RUN_BUFFER_LIMIT))
                            if total and total <= CLOUD_RUN_BUFFER_LIMIT:
                                self.send_header("Content-Length", str(total))
                            else:
                                # Length unknown or too big to buffer.
                                self._send_chunked_header()
                                chunked = self._chunks_allowed()
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Cache-Control", cache)
                        if download_as:
                            self.send_header("Content-Disposition", f'attachment; filename="{download_as}"')
                        self.end_headers()
                        headers_sent = True
                    try:
                        if chunked:
                            self.wfile.write(b"%x\r\n" % len(chunk))
                            self.wfile.write(chunk)
                            self.wfile.write(b"\r\n")
                        else:
                            self.wfile.write(chunk)
                    except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError, OSError):
                        # Client cancelled (seek, navigation, polling reset).
                        self.close_connection = True
                        return
                    sent += len(chunk)
                    got += len(chunk)
                # Drive hung up before the end: urllib reports that as a
                # plain end of file.
                if last >= first >= 0 and sent < last - first + 1:
                    raise ConnectionError(f"Drive stopped at {sent} of {last - first + 1} bytes")
                # All of it. Without this last chunk the client knows it isn't.
                if chunked:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                    except OSError:
                        self.close_connection = True
                break
            except Exception as e:
                if headers_sent and last >= first >= 0 and not isinstance(e, ValueError):
                    quiet = 0 if got else quiet + 1
                    if quiet < 5:
                        print(f"[/media] {file_id}: {e}; carrying on from byte {first + sent}", file=sys.stderr)
                        time.sleep(min(8, 2 ** quiet))
                        upstream_range = f"bytes={first + sent}-{last}"
                        continue
                # A Range that starts at/past EOF makes Drive return
                # 416 Range Not Satisfiable (urllib raises HTTPError
                # code=416). Forward it AS 416 — NOT 500. A tablet doing a
                # resumable download holds a `.part` that's now >= the real
                # file size (the video was re-encoded smaller while it had a
                # partial of the larger one); on 416 the player discards the
                # partial and re-pulls from byte 0, whereas a 500 it treats
                # as retryable and loops on the same out-of-range request
                # forever (the bug that wedged H8 on tcl-global-3). Surfaced
                # immediately, before the retry, since retrying is pointless.
                if not headers_sent and getattr(e, "code", None) == 416:
                    print(f"[/media] range past EOF for {file_id}: {e} — returning 416", file=sys.stderr)
                    self.send_response(416)
                    if size:
                        self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Type", ctype)
                    self.end_headers()
                    return
                if not headers_sent and stream is not _from_drive and not bucket_only:
                    # The bucket let us down before anything was sent: Drive
                    # still has the original.
                    print(f"[/media] screen copy failed for {file_id}: {type(e).__name__}; using Drive", file=sys.stderr)
                    stream = _from_drive
                    attempt = 0
                    try:
                        size = int(((cached or {}).get("sizeMb") or 0) * 1024 * 1024)
                    except (TypeError, ValueError):
                        size = 0
                    continue
                if not headers_sent and attempt < 2:
                    print(f"[/media] stream attempt {attempt} failed for {file_id}: {e} — retrying", file=sys.stderr)
                    continue
                if not headers_sent:
                    print(f"[/media] stream failed for {file_id}: {e}", file=sys.stderr)
                    self.send_error(500, f"Drive stream failed: {e}")
                else:
                    print(f"[/media] {file_id}: gave up at byte {first + sent}: {e}", file=sys.stderr)
                    self.close_connection = True
                return

    # A body too big for Cloud Run to buffer, sent so that the far end can tell
    # a finished one from one that was cut off. This server otherwise answers
    # as HTTP/1.0, which can't.
    def _chunks_allowed(self) -> bool:
        return self.request_version == "HTTP/1.1"

    def _begin_status(self, code: int, chunked: bool) -> None:
        if chunked and self._chunks_allowed():
            self.protocol_version = "HTTP/1.1"
            self.send_response(code)
            del self.protocol_version      # back to the class's for the next one
        else:
            self.send_response(code)

    def _send_chunked_header(self) -> None:
        if self._chunks_allowed():
            self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.close_connection = True

    # Quieter than the default stdlib log line.
    def log_message(self, fmt: str, *args) -> None:
        # The request line carries the path, and the billboard's path is its
        # key (so is a proof video's): mask it so it never reaches Cloud Logging.
        line = _PROOF_KEY_IN_PATH.sub(r"\1[key]", billboard.redact(fmt % args))
        sys.stderr.write(f"{self.address_string()} - {line}\n")

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            # Peer dropped mid-response (tablet poll, browser hover, etc.).
            # Don't bubble — would otherwise dump a multi-line traceback into
            # the demo console for every cancelled request.
            self.close_connection = True


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    global SPLASH_DIR

    if not APP_DIR.is_dir():
        sys.exit(f"App folder missing: {APP_DIR}")
    if not MEDIA_DIR.is_dir():
        print(f"Warning: media folder not found at {MEDIA_DIR}", file=sys.stderr)

    # Cloud mode: pull the splash MP4s from Drive into a local cache so
    # /splash/<file> serves from disk with proper Range support. Repoint
    # SPLASH_DIR at the cache so _build_splash_registry walks it.
    if drive_client and drive_client.is_configured():
        cache = _hydrate_splashes_from_drive()
        if cache:
            SPLASH_DIR = cache
            print(f"[splash] hydrated from Drive into {cache}")

    _build_splash_registry()
    # Restore per-screen playlists + tablet registry from the last
    # process's persisted state. Without this every Cloud Run redeploy
    # would wipe every screen's playlist and audio/splash flags.
    _load_state_from_disk()
    # v0.1.58: env-var seed for the Brand Asset Manager API key. Only
    # used when the on-disk JSON has no value — once an Owner saves a
    # key from Settings → Integrations, the JSON wins. This means a
    # rotated key set via the CMS isn't quietly overwritten by a stale
    # env var on the next Cloud Run revision.
    _env_brand_api_key = os.environ.get("SCREENS_BRAND_API_KEY", "").strip()
    if _env_brand_api_key and not (_secrets.get("brandApiKey") or {}).get("value"):
        with _STATE_LOCK:
            _secrets["brandApiKey"] = {
                "value": _env_brand_api_key,
                "updatedAt": int(time.time()),
                "updatedBy": "env:SCREENS_BRAND_API_KEY",
            }
            _save_secrets()
        print("[secrets] seeded brandApiKey from SCREENS_BRAND_API_KEY", file=sys.stderr)
    # v0.2.25: the v0.1.50 start-up step that cleared every "store:<id>"
    # sync group is gone. It was meant to tidy up the old automatic
    # grouping once, but the CMS went on naming new groups "store:<id>",
    # so every deploy or cold start quietly took every wall out of sync.
    # v0.2.12: background state flusher — persists dirty _screens / _per_screen
    # to disk off the request thread and out from under _STATE_LOCK, so a slow
    # gcsfuse write can't stall polls or self-edit/toggle POSTs (which is what
    # made rotation changes fail to stick under load).
    threading.Thread(target=_flush_state_loop, daemon=True).start()
    # PC remote console: load pairings + audit log, then save in the background.
    try:
        if CONSOLE_JSON.exists():
            _console.load(CONSOLE_JSON.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[console] couldn't load {CONSOLE_JSON}: {e}", file=sys.stderr)
    threading.Thread(target=_console_save_loop, daemon=True).start()
    # Storage plan step 2: load the screen-copy records now and every 5 min.
    if _COPY_MAP is not None:
        _COPY_MAP.start()
    # v0.2.26: starts and ends dated promotions on screen.
    threading.Thread(target=_promo_loop, daemon=True).start()
    # Advertising: keeps booked screens on their loops.
    threading.Thread(target=_ads_thread, daemon=True).start()
    # v0.2.27: checks Drive for new files every 10 minutes (was a daily
    # re-scan). Doesn't run on boot — the existing library.json is used.
    threading.Thread(target=library_sync_loop, daemon=True).start()
    # v0.1.85: watch for screens dropping offline and alert (webhook + activity).
    threading.Thread(target=_offline_monitor_loop, daemon=True).start()
    # v0.2.15: event scheduler — auto-starts signed-off events when their
    # startAt arrives, auto-stops active events when their endAt passes.
    # Also drives the preview auto-restore (E2.5). One loop, 5s tick:
    # cheap because the work per tick is only "iterate _events + a few
    # per-screen checks," no I/O unless a transition actually fires.
    threading.Thread(target=_event_scheduler_loop, daemon=True).start()
    # Initial scan if the library is missing or empty. Triggers
    # automatically on fresh deploys so the CMS doesn't show "no
    # content" for up to 24 hours while waiting for the daily timer.
    # Runs in the background so the HTTP server starts immediately.
    _trigger_initial_sync_if_needed()
    httpd = ThreadedServer((BIND, PORT), Handler)
    ip = lan_ip()
    # Stick to ASCII in console output — Windows cp1252 chokes on arrows.
    print(f"Screens CMS demo")
    print(f"  CMS (this laptop):  http://localhost:{PORT}/#/dashboard")
    print(f"  Tablet should use:  http://{ip}:{PORT}")
    print(f"  app      = {APP_DIR}")
    print(f"  media    = {MEDIA_DIR}")
    print(f"  splash   = {SPLASH_DIR}  ({len(_splash_registry)} splashes loaded)")
    print(f"  library  = {LIBRARY_JSON.name}  (re-scans every 24h, on-demand via Drive Sync)")
    print("Ctrl+C to stop.\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        httpd.shutdown()


if __name__ == "__main__":
    main()
