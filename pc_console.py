"""Remote console for in-store Windows PCs (tm:rw Screens for Windows).

The PC's app pulls commands from the server and posts back results and, while
someone has the Console panel open, a screenshot every few seconds. The CMS
(Owner or Super Admin, or the operator key) queues commands and reads results.
Nothing here talks to the network: serve.py's handlers call into ConsoleHub.

Trust: the device secret can't be relied on here (/api/screens/register hands
it to anyone who registers with a known device id), so the app makes its own
console key. The server keeps only its SHA-256. An unknown key is a pending
request until a person allows it in the CMS, comparing the code (fingerprint)
with the one in the PC's staff menu.

Storage: pairings and the audit log live in memory and are written to one JSON
file by a background thread (never on a request: /data is a gcsfuse mount and
a write per request has taken the CMS down before). Commands, full outputs and
screenshots stay in memory only. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time

POLL_HOLD_SEC = 25          # a held poll waits this long for a command
IDLE_NEXT_SEC = 30          # with the panel closed, the PC polls this often
MAX_HELD_POLLS = 8          # beyond this, answer at once (keeps request slots free)
VIEWER_TTL_SEC = 20         # the panel counts as open this long after its last look
ONLINE_SEC = 90             # a PC that polled this recently is online
COMMAND_MAX_CHARS = 8000
QUEUE_MAX = 10
TIMEOUT_SEC = 60
OUTPUT_MAX_BYTES = 64 * 1024     # the app caps output at this
AUDIT_OUTPUT_KEEP = 4 * 1024     # what the audit log keeps of each output
FULL_OUTPUTS_KEEP = 20           # full outputs kept in memory per PC
AUDIT_KEEP = 200                 # audit entries kept per PC
AUDIT_SHOWN = 50                 # entries the CMS gets
PENDING_KEEP = 3                 # distinct pending keys kept per PC
PENDING_SHOW_SEC = 600           # a pending key not seen for this long is dropped
SHOT_MAX_BYTES = 600 * 1024
RESULT_WAIT_MAX_SEC = 70
SAVE_EVERY_SEC = 10

CHECKS = ("system", "logs", "events", "updates")
ACTIONS = ("restartApp", "reboot")
CHECK_LABELS = {
    "system": "System info",
    "logs": "App log",
    "events": "Windows errors (24 h)",
    "updates": "Windows Update",
}
ACTION_LABELS = {"restartApp": "Restart app", "reboot": "Restart PC"}

_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_FINAL = ("done", "failed", "timeout", "lost")


def valid_key(key) -> bool:
    return isinstance(key, str) and bool(_KEY_RE.match(key))


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def fingerprint(hash_hex: str) -> str:
    """'3F9A-C210': the first 8 hex chars of the key's SHA-256, as the app's
    staff menu shows it."""
    h = (hash_hex or "").upper()
    return f"{h[:4]}-{h[4:8]}" if len(h) >= 8 else ""


def is_jpeg(data: bytes) -> bool:
    return len(data) > 4 and data[:3] == b"\xff\xd8\xff"


def cap_text(text: str, limit: int) -> tuple[str, bool]:
    """Text cut to at most `limit` UTF-8 bytes on a character boundary."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    return raw[:limit].decode("utf-8", "ignore"), True


def clean_spec(body: dict) -> tuple[dict | None, str | None]:
    """What to run, from a CMS request: {command} or {check} or {action}."""
    if not isinstance(body, dict):
        return None, "bad_body"
    given = [k for k in ("command", "check", "action") if body.get(k) not in (None, "")]
    if len(given) != 1:
        return None, "give one of command, check or action"
    kind = given[0]
    val = body[kind]
    if not isinstance(val, str):
        return None, f"{kind} must be a string"
    if kind == "command":
        val = val.strip()
        if not val:
            return None, "command is empty"
        if len(val) > COMMAND_MAX_CHARS:
            return None, "command is too long"
        return {"kind": "run", "command": val}, None
    if kind == "check":
        if val not in CHECKS:
            return None, f"unknown check '{val}'"
        return {"kind": "check", "check": val}, None
    if val not in ACTIONS:
        return None, f"unknown action '{val}'"
    return {"kind": "action", "action": val}, None


def spec_text(spec: dict) -> str:
    """How a command reads in the audit log."""
    if spec["kind"] == "run":
        return spec["command"]
    if spec["kind"] == "check":
        return CHECK_LABELS.get(spec["check"], spec["check"])
    return ACTION_LABELS.get(spec["action"], spec["action"])


class _Device:
    __slots__ = ("queue", "pending", "last_poll", "app_version", "viewer_until",
                 "shot", "shot_at", "full")

    def __init__(self) -> None:
        self.queue: list[dict] = []          # wire commands not yet handed out
        self.pending: dict[str, dict] = {}   # keyHash -> {requestedAt, appVersion}
        self.last_poll = 0.0
        self.app_version = ""
        self.viewer_until = 0.0
        self.shot: bytes | None = None
        self.shot_at = 0.0
        self.full: dict[str, str] = {}       # id -> full output (newest FULL_OUTPUTS_KEEP)


class ConsoleHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._devices: dict[str, _Device] = {}
        self._pairs: dict[str, dict] = {}    # deviceId -> {keyHash, pairedAt, pairedBy}
        self._audit: dict[str, list[dict]] = {}
        self._held = 0
        self._dirty = False

    # ── storage ────────────────────────────────────────────────────────
    def load(self, text: str) -> None:
        data = json.loads(text) if text else {}
        with self._lock:
            self._pairs = {k: v for k, v in (data.get("pairs") or {}).items()
                           if isinstance(v, dict) and v.get("keyHash")}
            self._audit = {k: list(v)[-AUDIT_KEEP:] for k, v in (data.get("audit") or {}).items()
                           if isinstance(v, list)}
            # Anything still open when the server stopped never reports back.
            for entries in self._audit.values():
                for e in entries:
                    if e.get("status") in ("queued", "sent"):
                        e["status"] = "lost"
                        e["error"] = "The server restarted before the PC answered"

    def dump_if_dirty(self) -> str | None:
        """The file's new contents if anything changed, else None. Cheap: call
        it from the flusher thread, then write with the lock released."""
        with self._lock:
            if not self._dirty:
                return None
            self._dirty = False
            return json.dumps({"pairs": self._pairs, "audit": self._audit})

    # ── helpers (caller holds the lock) ────────────────────────────────
    def _dev(self, device_id: str) -> _Device:
        d = self._devices.get(device_id)
        if d is None:
            d = self._devices[device_id] = _Device()
        return d

    @staticmethod
    def _drop_stale_pending(d: _Device, now: float) -> None:
        for h in [h for h, r in d.pending.items() if now - r["lastSeen"] > PENDING_SHOW_SEC]:
            del d.pending[h]

    def _paired(self, device_id: str, key: str) -> bool:
        pair = self._pairs.get(device_id)
        return bool(pair) and secrets.compare_digest(pair["keyHash"], key_hash(key))

    def _add_audit(self, device_id: str, entry: dict) -> dict:
        entries = self._audit.setdefault(device_id, [])
        entries.append(entry)
        del entries[:-AUDIT_KEEP]
        self._dirty = True
        return entry

    def _find(self, device_id: str, entry_id: str) -> dict | None:
        for e in reversed(self._audit.get(device_id) or []):
            if e.get("id") == entry_id:
                return e
        return None

    # ── the PC's side ──────────────────────────────────────────────────
    def poll(self, device_id: str, key: str, app_version: str, wait: float,
             now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._cond:
            d = self._dev(device_id)
            version = (app_version or "")[:32]
            h = key_hash(key)
            pair = self._pairs.get(device_id)
            if not pair or not secrets.compare_digest(pair["keyHash"], h):
                # Only the allowed key counts as the PC being online.
                self._drop_stale_pending(d, now)
                req = d.pending.get(h) or {"requestedAt": now}
                req["appVersion"] = version
                req["lastSeen"] = now
                d.pending[h] = req
                if len(d.pending) > PENDING_KEEP:
                    oldest = sorted(d.pending, key=lambda k: d.pending[k]["lastSeen"])
                    for k in oldest[:len(d.pending) - PENDING_KEEP]:
                        d.pending.pop(k, None)
                return {"status": "pending", "fingerprint": fingerprint(h), "next": IDLE_NEXT_SEC}
            d.last_poll = now
            d.app_version = version
            is_open = lambda: d.viewer_until > time.time()  # noqa: E731
            if (not d.queue and wait > 0 and d.viewer_until > now
                    and self._held < MAX_HELD_POLLS):
                self._held += 1
                try:
                    self._cond.wait_for(lambda: bool(d.queue) or not is_open(),
                                        timeout=min(wait, POLL_HOLD_SEC))
                finally:
                    self._held -= 1
            commands, d.queue = d.queue, []
            sent_at = time.time()
            for c in commands:
                e = self._find(device_id, c["id"])
                if e and e.get("status") == "queued":
                    e["status"] = "sent"
                    e["sentAt"] = sent_at
                    self._dirty = True
            return {"status": "ready", "open": is_open(), "next": IDLE_NEXT_SEC,
                    "commands": commands}

    def result(self, device_id: str, key: str, body: dict,
               now: float | None = None) -> tuple[bool, str | None]:
        now = time.time() if now is None else now
        entry_id = body.get("id")
        if not isinstance(entry_id, str) or not _ID_RE.match(entry_id):
            return False, "bad_id"
        with self._cond:
            if not self._paired(device_id, key):
                return False, "not_paired"
            e = self._find(device_id, entry_id)
            if e is None:
                return False, "unknown_id"
            if e.get("status") in _FINAL:
                return True, None          # a retried post: already have it
            output = body.get("output") if isinstance(body.get("output"), str) else ""
            output, cut = cap_text(output, OUTPUT_MAX_BYTES)
            truncated = bool(body.get("truncated")) or cut
            error = body.get("error") if isinstance(body.get("error"), str) else None
            exit_code = body.get("exitCode")
            if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                exit_code = None
            duration = body.get("durationMs")
            kept, kept_cut = cap_text(output, AUDIT_OUTPUT_KEEP)
            e.update({
                "status": ("timeout" if error and error.lower().startswith("timed out")
                           else "failed" if error or (exit_code not in (None, 0))
                           else "done"),
                "exitCode": exit_code,
                "durationMs": duration if isinstance(duration, int) and not isinstance(duration, bool) else None,
                "error": (error or "")[:300] or None,
                "output": kept,
                "truncated": truncated,
                "shortened": kept_cut,
                "finishedAt": now,
            })
            d = self._dev(device_id)
            if kept_cut:
                d.full[entry_id] = output
                while len(d.full) > FULL_OUTPUTS_KEEP:
                    d.full.pop(next(iter(d.full)))
            self._dirty = True
            self._cond.notify_all()
            return True, None

    def screenshot(self, device_id: str, key: str, data: bytes,
                   now: float | None = None) -> str | None:
        """None when kept, else the reason it wasn't ('not_paired', 'closed')."""
        now = time.time() if now is None else now
        with self._lock:
            if not self._paired(device_id, key):
                return "not_paired"
            d = self._dev(device_id)
            if d.viewer_until <= now:
                return "closed"
            d.shot, d.shot_at = data, now
            return None

    # ── the CMS's side ─────────────────────────────────────────────────
    def view(self, device_id: str, watch: bool, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._cond:
            d = self._dev(device_id)
            if watch:
                d.viewer_until = now + VIEWER_TTL_SEC
            pair = self._pairs.get(device_id)
            self._drop_stale_pending(d, now)
            entries = list(reversed((self._audit.get(device_id) or [])[-AUDIT_SHOWN:]))
            return {
                "deviceId": device_id,
                "paired": bool(pair),
                "fingerprint": fingerprint(pair["keyHash"]) if pair else None,
                "pairedAt": pair.get("pairedAt") if pair else None,
                "pairedBy": pair.get("pairedBy") if pair else None,
                "pending": [
                    {"fingerprint": fingerprint(h), "requestedAt": r["requestedAt"],
                     "lastSeen": r["lastSeen"], "appVersion": r.get("appVersion")}
                    for h, r in sorted(d.pending.items(), key=lambda kv: -kv[1]["lastSeen"])
                ],
                "lastPollAt": d.last_poll or None,
                "online": bool(d.last_poll) and now - d.last_poll < ONLINE_SEC,
                "appVersion": d.app_version or None,
                "open": d.viewer_until > now,
                "screenshotAt": d.shot_at or None,
                "queued": len(d.queue),
                "entries": [dict(e, hasFull=e.get("id") in d.full) for e in entries],
            }

    def latest_shot(self, device_id: str) -> tuple[bytes | None, float]:
        with self._lock:
            d = self._devices.get(device_id)
            return (d.shot, d.shot_at) if d else (None, 0.0)

    def full_output(self, device_id: str, entry_id: str) -> str | None:
        with self._lock:
            d = self._devices.get(device_id)
            if d and entry_id in d.full:
                return d.full[entry_id]
            e = self._find(device_id, entry_id)
            return e.get("output") if e else None

    def enqueue(self, device_id: str, spec: dict, by: str,
                now: float | None = None) -> tuple[dict | None, str | None]:
        now = time.time() if now is None else now
        with self._cond:
            if device_id not in self._pairs:
                return None, "not_paired"
            d = self._dev(device_id)
            if len(d.queue) >= QUEUE_MAX:
                return None, "queue_full"
            entry_id = secrets.token_hex(6)
            wire = {"id": entry_id, **spec}
            if spec["kind"] != "action":
                wire["timeoutSec"] = TIMEOUT_SEC
            d.queue.append(wire)
            entry = self._add_audit(device_id, {
                "id": entry_id, "at": now, "by": (by or "?")[:80],
                "kind": spec["kind"], "text": spec_text(spec), "status": "queued",
            })
            self._cond.notify_all()
            return dict(entry), None

    def wait_result(self, device_id: str, entry_id: str, timeout: float) -> dict | None:
        """The entry once it has an outcome, or as it stands after `timeout`."""
        timeout = max(0.0, min(timeout, RESULT_WAIT_MAX_SEC))
        with self._cond:
            self._cond.wait_for(
                lambda: (self._find(device_id, entry_id) or {}).get("status") in _FINAL,
                timeout=timeout)
            e = self._find(device_id, entry_id)
            if not e:
                return None
            out = dict(e)
            d = self._devices.get(device_id)
            if d and entry_id in d.full:
                out["output"] = d.full[entry_id]
                out["shortened"] = False
            return out

    def allow(self, device_id: str, fp: str, by: str,
              now: float | None = None) -> tuple[dict | None, str | None]:
        """Pair the pending key whose fingerprint is `fp`."""
        now = time.time() if now is None else now
        with self._cond:
            d = self._dev(device_id)
            match = [h for h in d.pending if fingerprint(h) == (fp or "").upper()]
            if len(match) != 1:
                return None, "no_such_request"
            h = match[0]
            self._pairs[device_id] = {"keyHash": h, "pairedAt": now, "pairedBy": (by or "?")[:80]}
            d.pending.pop(h, None)
            self._add_audit(device_id, {
                "id": secrets.token_hex(6), "at": now, "by": (by or "?")[:80],
                "kind": "pairing", "text": f"Console allowed (code {fingerprint(h)})",
                "status": "done",
            })
            self._cond.notify_all()
            return {"fingerprint": fingerprint(h)}, None

    def forget(self, device_id: str, by: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._cond:
            pair = self._pairs.pop(device_id, None)
            if not pair:
                return False
            d = self._dev(device_id)
            for c in d.queue:
                e = self._find(device_id, c["id"])
                if e:
                    e["status"] = "lost"
                    e["error"] = "The console was switched off before the PC ran it"
            d.queue = []
            d.shot, d.shot_at = None, 0.0
            self._add_audit(device_id, {
                "id": secrets.token_hex(6), "at": now, "by": (by or "?")[:80],
                "kind": "pairing", "text": f"Console forgotten (code {fingerprint(pair['keyHash'])})",
                "status": "done",
            })
            self._cond.notify_all()
            return True

    def is_paired(self, device_id: str) -> bool:
        with self._lock:
            return device_id in self._pairs
