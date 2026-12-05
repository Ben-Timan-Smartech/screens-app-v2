"""
Tiny persistence layer.

Both users AND sessions are persisted to a single JSON file at
$SCREENS_USERS_PATH (defaults to /data/users.json on Cloud Run,
./users.json locally).

Every write read-modify-writes under a process-level lock and atomically
replaces the file via write-temp-then-rename, starting from a fresh read.

Reads come from the file's text kept in memory, re-checked against the
file at most every _RECHECK_SECS (05/12/2026). Re-reading on every call
looked cheap, but in prod the file is a gcsfuse-mounted GCS object and every
CMS request read it three times (session, user, touch): most of the 630 ms
the screens list took. A long-lived cache populated at startup is still
wrong (during a deploy two container instances can serve, and one can miss
the other's writes), so:
  - our own writes update the copy at once;
  - a write made by a sibling shows within _RECHECK_SECS;
  - a session token we don't know triggers a fresh read before we say no,
    so a sign-in on the sibling never bounces back to the login screen;
  - every write starts from a fresh read, so it can't undo a sibling's.
Each read still parses the text, so callers get their own dicts to change.

Why not SQLite: tried. Cloud Storage FUSE doesn't honour SQLite's
locking + journal lifecycle reliably. JSON write-temp-then-rename is
the FUSE-safe pattern.

Concurrency: the HTTP server is multi-threaded. All access is
serialised under a module-level RLock so the read-modify-write of the
JSON file can't tear.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


def _default_users_path() -> str:
    explicit = os.environ.get("SCREENS_USERS_PATH")
    if explicit:
        return explicit
    legacy = os.environ.get("SCREENS_DB_PATH")
    if legacy:
        return str(Path(legacy).parent / "users.json")
    return str(Path(__file__).resolve().parent / "users.json")


USERS_PATH = Path(_default_users_path())

_lock = threading.RLock()


# ── Disk I/O ────────────────────────────────────────────────────────

def _empty() -> dict:
    return {"users": [], "sessions": {}}


# How often a read looks at the file for a change made by another instance.
_RECHECK_SECS = 2.0
_cache: dict = {"path": None, "sig": None, "text": None, "checkedAt": 0.0}


def _file_text(fresh: bool = False) -> str | None:
    """The file's text, from memory unless it may have changed. `fresh`
    looks at the file now. None when the file is missing or unreadable.
    Caller must hold _lock."""
    now = time.monotonic()
    if (not fresh and _cache["path"] == USERS_PATH and _cache["sig"] is not None
            and now - _cache["checkedAt"] < _RECHECK_SECS):
        return _cache["text"]
    try:
        st = USERS_PATH.stat()
    except OSError:
        _cache.update({"path": USERS_PATH, "sig": None, "text": None, "checkedAt": now})
        return None
    sig = (st.st_mtime_ns, st.st_size)
    if _cache["path"] != USERS_PATH or _cache["sig"] != sig or _cache["text"] is None:
        try:
            text = USERS_PATH.read_text(encoding="utf-8")
        except OSError:
            return None
        _cache.update({"path": USERS_PATH, "sig": sig, "text": text})
    _cache["checkedAt"] = now
    return _cache["text"]


def _load_data(fresh: bool = False) -> dict:
    """The users file as a dict with "users" (list) and "sessions" (dict)
    keys, both always present. A new dict on every call. `fresh` looks at
    the file now instead of trusting the copy in memory; every
    read-modify-write passes it. Corrupt / missing files are treated as
    empty. Caller must hold _lock."""
    text = _file_text(fresh)
    if text is None:
        return _empty()
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        return _empty()
    if not isinstance(raw, dict):
        return _empty()
    users = raw.get("users")
    sessions = raw.get("sessions")
    return {
        "users":    list(users) if isinstance(users, list) else [],
        "sessions": dict(sessions) if isinstance(sessions, dict) else {},
    }


def _save_data(data: dict) -> None:
    """Atomically replace the file. Caller must hold _lock."""
    USERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)
    tmp = USERS_PATH.with_suffix(USERS_PATH.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(USERS_PATH)
    try:
        st = USERS_PATH.stat()
        _cache.update({"path": USERS_PATH, "sig": (st.st_mtime_ns, st.st_size),
                       "text": payload, "checkedAt": time.monotonic()})
    except OSError:
        _cache.update({"sig": None, "text": None})


def init() -> None:
    """No-op. Kept for backwards compatibility with the old SQLite-era
    callers (auth.py imports db, db.init() used to apply migrations).
    The file is created on first write; first read of a missing file
    returns the empty shape."""
    pass


# ── Users ───────────────────────────────────────────────────────────

def list_users() -> list[dict]:
    with _lock:
        return [dict(u) for u in _load_data()["users"]]


def find_user_by_email(email: str) -> dict | None:
    target = (email or "").lower()
    with _lock:
        for u in _load_data()["users"]:
            if (u.get("email") or "").lower() == target:
                return dict(u)
        return None


def find_user_by_id(user_id: str) -> dict | None:
    with _lock:
        for u in _load_data()["users"]:
            if u.get("id") == user_id:
                return dict(u)
        return None


def has_role(role: str) -> bool:
    with _lock:
        return any(u.get("role") == role for u in _load_data()["users"])


def insert_user(user: dict) -> None:
    with _lock:
        data = _load_data(fresh=True)
        data["users"].append(dict(user))
        _save_data(data)


def update_user(user_id: str, patch: dict) -> dict | None:
    """Apply patch to the user with id=user_id. None values in patch
    are skipped (treated as "don't touch"). Returns updated user, or
    None if not found."""
    with _lock:
        data = _load_data(fresh=True)
        for u in data["users"]:
            if u.get("id") == user_id:
                for k, v in patch.items():
                    if v is None:
                        continue
                    u[k] = v
                _save_data(data)
                return dict(u)
        return None


def delete_user(user_id: str) -> bool:
    with _lock:
        data = _load_data(fresh=True)
        before = len(data["users"])
        data["users"] = [u for u in data["users"] if u.get("id") != user_id]
        if len(data["users"]) == before:
            return False
        _save_data(data)
        return True


# ── Sessions ────────────────────────────────────────────────────────
# Same disk + lock as users — every read sees what every other
# container just wrote.

def insert_session(token: str, user_id: str, ttl_seconds: int, user_agent: str | None = None) -> None:
    now = int(time.time())
    with _lock:
        data = _load_data(fresh=True)
        data["sessions"][token] = {
            "user_id":      user_id,
            "created_at":   now,
            "expires_at":   now + ttl_seconds,
            "last_seen_at": now,
            "user_agent":   (user_agent or "")[:500],
        }
        _save_data(data)


def get_session(token: str) -> dict | None:
    """Return the session record (or None if missing/expired). Expired
    rows are pruned on access."""
    if not token:
        return None
    with _lock:
        data = _load_data()
        s = data["sessions"].get(token)
        if not s:
            # Maybe signed in just now on another instance (see the top).
            data = _load_data(fresh=True)
            s = data["sessions"].get(token)
            if not s:
                return None
        if int(s.get("expires_at", 0)) < int(time.time()):
            data = _load_data(fresh=True)
            data["sessions"].pop(token, None)
            _save_data(data)
            return None
        return dict(s)


# v0.2.2: how stale last_seen_at is allowed to get before a write is worth it.
# Nothing enforces session expiry off this field — that's `expires_at`, fixed at
# login — so the only cost of coarse granularity is a slightly rounded timestamp.
_TOUCH_MIN_INTERVAL_SEC = 60


def touch_session(token: str) -> None:
    """Update last_seen_at, at most once per [_TOUCH_MIN_INTERVAL_SEC].

    This used to write on EVERY authenticated request. The old docstring
    reasoned "write throughput on a tiny JSON file is fine at our scale" — true
    on a local disk, false in prod, where USERS_PATH is a **gcsfuse-mounted GCS
    object** and GCS caps mutations at ~1/sec PER OBJECT. Every CMS page load
    fires several authed requests, so simply using the CMS produced a burst of
    full-file rewrites; GCS answered 429 rateLimitExceeded (16 of them in one
    20-minute sample), gcsfuse retried, the write blocked, and — on a service
    pinned to minScale=maxScale=1 — the whole CMS went unavailable behind it.

    The skip-if-fresh check makes this self-coalescing: a session is written at
    most once a minute no matter how many requests it makes. That's generous
    given that, as of writing, `last_seen_at` is **written but never read** by
    anything in this codebase — it's kept for session auditing, so it stays,
    just not at the cost of an object mutation per request."""
    now = int(time.time())
    with _lock:
        s = _load_data()["sessions"].get(token)
        if not s:
            return
        if now - int(s.get("last_seen_at") or 0) < _TOUCH_MIN_INTERVAL_SEC:
            return          # already fresh enough — skip the write entirely
        data = _load_data(fresh=True)
        s = data["sessions"].get(token)
        if not s:
            return
        s["last_seen_at"] = now
        _save_data(data)


def delete_session(token: str) -> None:
    with _lock:
        data = _load_data(fresh=True)
        if data["sessions"].pop(token, None) is not None:
            _save_data(data)


def delete_sessions_for_user(user_id: str) -> None:
    with _lock:
        data = _load_data(fresh=True)
        before = len(data["sessions"])
        data["sessions"] = {
            t: s for t, s in data["sessions"].items()
            if s.get("user_id") != user_id
        }
        if len(data["sessions"]) != before:
            _save_data(data)
