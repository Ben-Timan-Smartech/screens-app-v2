"""Screen copies: a screen-ready copy of every brand video, kept in a Cloud
Storage bucket (storage plan step 1, approved 04/12/2026).

Google Drive keeps the originals, untouched. The `screen-copies` Cloud Run job
(jobs/screen_copies/) makes a copy of each Drive video with the shared screen
video recipe (video_recipe.py + video-recipe.json) and writes:

  v/<sha256>.mp4          the copy, named by its own contents, so it never
                          changes and can be cached forever
  copies/<driveId>.json   the record: which Drive file (and which version of
                          it, by Drive's md5Checksum) the copy was made from,
                          with which recipe version, and the copy's facts.
                          The same facts ride in the object's metadata, so
                          one bucket listing loads every record.
  errors/<driveId>.json   why a file couldn't be copied (same idea)

One small object per file: never one shared JSON file, because Cloud Storage
allows about one write a second per object.

The Screens server (serve.py) loads the records with CopyMap and serves the
copy behind the same /media/<driveId> link the screens already use.

Links: today the bucket's v/ objects are publicly readable (unguessable names,
no public listing) -- Ben's call, 04/12, "public for now until all screens are
updated". SCREENS_MEDIA_LINKS picks how a screen is pointed at a copy, so
moving to protected links later is a setting:
  public  (default) /media can answer with a 302 to the public object URL
  private           never hand out bucket links: always stream through /media
                    (signed links can slot in here later)
The server's own reads always send a token, so a private bucket keeps working.

Stdlib only (urllib), so serve.py and the job share it with no new deps.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Iterator, Optional

BUCKET_ENV = "SCREENS_MEDIA_BUCKET"
LINKS_ENV = "SCREENS_MEDIA_LINKS"

OBJECT_PREFIX = "v/"
COPIES_PREFIX = "copies/"
ERRORS_PREFIX = "errors/"

GCS = "https://storage.googleapis.com"
_METADATA_TOKEN_URL = ("http://metadata.google.internal/computeMetadata/v1/"
                       "instance/service-accounts/default/token")

# The record fields kept in each copies/<driveId>.json object's metadata
# (all strings there; typed back by record_from_metadata).
RECORD_INT_FIELDS = ("bytes", "sourceBytes", "width", "height", "recipeVersion")
RECORD_FLOAT_FIELDS = ("durationSec",)
RECORD_STR_FIELDS = ("object", "sha256", "sourceMd5", "method", "at", "brandFolder")


def bucket() -> Optional[str]:
    b = (os.environ.get(BUCKET_ENV) or "").strip()
    return b or None


def links_mode() -> str:
    m = (os.environ.get(LINKS_ENV) or "public").strip().lower()
    return m if m in ("public", "private") else "public"


def is_configured() -> bool:
    return bucket() is not None


def public_url(object_name: str, bucket_name: Optional[str] = None) -> str:
    b = bucket_name or bucket()
    return f"{GCS}/{b}/{urllib.parse.quote(object_name)}"


def record_name(drive_id: str) -> str:
    return f"{COPIES_PREFIX}{drive_id}.json"


def error_name(drive_id: str) -> str:
    return f"{ERRORS_PREFIX}{drive_id}.json"


def object_name_for(sha256_hex: str, ext: str = "mp4") -> str:
    return f"{OBJECT_PREFIX}{sha256_hex}.{ext.lstrip('.') or 'mp4'}"


# --- auth ---------------------------------------------------------------------

# Tests (and local runs) can replace this with any callable returning a token.
token_provider: Optional[Callable[[], str]] = None

_token_lock = threading.Lock()
_token_cache: dict = {"token": None, "expires": 0.0}


def _metadata_token() -> tuple[str, float]:
    """A token for the service account the job/service runs as, from the
    metadata server (Cloud Run). Deliberately NOT google.auth.default():
    GOOGLE_APPLICATION_CREDENTIALS points at the Drive key on this service."""
    req = urllib.request.Request(_METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data["access_token"], time.time() + float(data.get("expires_in") or 300)


def token() -> str:
    if token_provider is not None:
        return token_provider()
    with _token_lock:
        if _token_cache["token"] and _token_cache["expires"] - 60 > time.time():
            return _token_cache["token"]
        tok, exp = _metadata_token()
        _token_cache.update(token=tok, expires=exp)
        return tok


# --- Cloud Storage JSON API -------------------------------------------------------

class GcsError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def _request(method: str, url: str, body: bytes | None = None, headers: dict | None = None,
             timeout: float = 60) -> tuple[int, dict, bytes]:
    h = {"Authorization": f"Bearer {token()}"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return int(r.status), dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            detail = ""
        return int(e.code), dict(e.headers or {}), detail.encode()


def _obj_url(bucket_name: str, name: str) -> str:
    return f"{GCS}/storage/v1/b/{bucket_name}/o/{urllib.parse.quote(name, safe='')}"


def list_objects(prefix: str, bucket_name: Optional[str] = None,
                 fields: str = "nextPageToken,items(name,size,metadata,updated)") -> Iterator[dict]:
    b = bucket_name or bucket()
    page: Optional[str] = None
    while True:
        q = {"prefix": prefix, "maxResults": "1000", "fields": fields}
        if page:
            q["pageToken"] = page
        status, _, body = _request("GET", f"{GCS}/storage/v1/b/{b}/o?{urllib.parse.urlencode(q)}")
        if status != 200:
            raise GcsError(status, body.decode("utf-8", "replace"))
        data = json.loads(body or b"{}")
        for item in data.get("items") or []:
            yield item
        page = data.get("nextPageToken")
        if not page:
            return


def exists(name: str, bucket_name: Optional[str] = None) -> bool:
    status, _, body = _request("GET", _obj_url(bucket_name or bucket(), name) + "?fields=name")
    if status == 404:
        return False
    if status != 200:
        raise GcsError(status, body.decode("utf-8", "replace"))
    return True


def get_metadata(name: str, bucket_name: Optional[str] = None) -> Optional[dict]:
    status, _, body = _request("GET", _obj_url(bucket_name or bucket(), name) + "?fields=name,metadata,size")
    if status == 404:
        return None
    if status != 200:
        raise GcsError(status, body.decode("utf-8", "replace"))
    return json.loads(body or b"{}")


def delete(name: str, bucket_name: Optional[str] = None) -> None:
    status, _, body = _request("DELETE", _obj_url(bucket_name or bucket(), name))
    if status not in (200, 204, 404):
        raise GcsError(status, body.decode("utf-8", "replace"))


def put_json(name: str, obj: dict, metadata: dict | None = None,
             bucket_name: Optional[str] = None) -> None:
    """Small JSON object with custom metadata, in one multipart upload."""
    b = bucket_name or bucket()
    boundary = "screencopies" + hashlib.sha1(name.encode()).hexdigest()[:12]
    meta = {"name": name, "contentType": "application/json",
            "cacheControl": "no-store",
            "metadata": {k: str(v) for k, v in (metadata or {}).items() if v is not None}}
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(meta)}\r\n--{boundary}\r\nContent-Type: application/json\r\n\r\n"
            ).encode() + json.dumps(obj, ensure_ascii=False).encode("utf-8") + f"\r\n--{boundary}--\r\n".encode()
    status, _, resp = _request(
        "POST", f"{GCS}/upload/storage/v1/b/{b}/o?uploadType=multipart", body=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"})
    if status != 200:
        raise GcsError(status, resp.decode("utf-8", "replace"))


def start_upload(name: str, content_type: str, size: int, cache_control: str,
                 bucket_name: Optional[str] = None) -> str:
    """Begin a resumable upload of `size` bytes. Returns the session address
    the pieces go to (it stands for the upload: keep it on the server)."""
    b = bucket_name or bucket()
    meta = json.dumps({"name": name, "contentType": content_type, "cacheControl": cache_control}).encode()
    status, headers, resp = _request(
        "POST", f"{GCS}/upload/storage/v1/b/{b}/o?uploadType=resumable", body=meta,
        headers={"Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": content_type, "X-Upload-Content-Length": str(size)})
    session = headers.get("Location") or headers.get("location")
    if status != 200 or not session:
        raise GcsError(status, resp.decode("utf-8", "replace"))
    return session


def send_piece(session: str, data: bytes, offset: int, size: int) -> int:
    """Send bytes `offset`.. of a resumable upload. Every piece but the last
    must be a multiple of 256 KiB. Returns how many bytes Cloud Storage now
    holds, which can be fewer than were sent: carry on from there. Equal to
    `size` once the object is made."""
    end = offset + len(data) - 1
    status, headers, resp = _request("PUT", session, body=data, timeout=300,
                                     headers={"Content-Range": f"bytes {offset}-{end}/{size}"})
    if status in (200, 201):
        return size
    if status != 308:
        raise GcsError(status, resp.decode("utf-8", "replace"))
    got = headers.get("Range") or headers.get("range") or ""     # "bytes=0-N", or none yet
    try:
        return int(got.rsplit("-", 1)[1]) + 1 if got else 0
    except (IndexError, ValueError):
        raise GcsError(status, f"unexpected Range {got!r}") from None


def upload_file(path: str, name: str, content_type: str, cache_control: str,
                bucket_name: Optional[str] = None, chunk: int = 16 * 1024 * 1024) -> None:
    """Resumable upload in chunks, so a big copy never sits in memory twice
    and a dropped connection costs one chunk."""
    size = os.path.getsize(path)
    session = start_upload(name, content_type, size, cache_control, bucket_name)
    with open(path, "rb") as f:
        offset = 0
        while offset < size or size == 0:
            data = f.read(chunk)
            end = offset + len(data) - 1
            rng = f"bytes {offset}-{end}/{size}" if data else f"bytes */{size}"
            for attempt in range(5):
                status, headers, resp = _request("PUT", session, body=data,
                                                 headers={"Content-Range": rng}, timeout=300)
                if status in (200, 201, 308):
                    break
                if status < 500 and status != 429:
                    raise GcsError(status, resp.decode("utf-8", "replace"))
                time.sleep(2 ** attempt)
            else:
                raise GcsError(status, "upload kept failing")
            if status in (200, 201):
                return
            offset = end + 1
            if size == 0:
                return
    raise GcsError(0, f"upload of {name} did not finish")


def stream_object(name: str, range_header: Optional[str] = None, chunk_size: int = 1 << 20,
                  bucket_name: Optional[str] = None
                  ) -> Iterator[tuple[int, int, int, Optional[int], bytes]]:
    """Yield (status, start, end, total, chunk), the same contract as
    drive_client.stream_file, so serve.py's /media proxy loop can use either.
    A Range starting past the end raises urllib's HTTPError with code 416,
    which the proxy forwards as 416 (tablets drop their partial and restart)."""
    b = bucket_name or bucket()
    url = f"{GCS}/download/storage/v1/b/{b}/o/{urllib.parse.quote(name, safe='')}?alt=media"
    headers = {"Authorization": f"Bearer {token()}", "User-Agent": "screens-app-v2-media-copies"}
    if range_header:
        headers["Range"] = range_header
    resp = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)
    try:
        status = int(resp.status)
        total: Optional[int] = None
        cr = resp.headers.get("Content-Range")
        if cr and "bytes " in cr:
            try:
                rng, _, tot = cr.split(" ", 1)[1].partition("/")
                s, _, e = rng.partition("-")
                start, end = int(s), int(e)
                if tot and tot != "*":
                    total = int(tot)
            except Exception:  # noqa: BLE001
                start, end = 0, -1
        else:
            start = 0
            cl = resp.headers.get("Content-Length")
            if cl:
                total = int(cl)
                end = total - 1
            else:
                end = -1
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            yield status, start, end, total, chunk
    finally:
        resp.close()


# --- records ---------------------------------------------------------------------

def record_metadata(rec: dict) -> dict:
    """The record fields that ride in the object's metadata."""
    keys = RECORD_INT_FIELDS + RECORD_FLOAT_FIELDS + RECORD_STR_FIELDS
    return {k: rec[k] for k in keys if rec.get(k) is not None}


def record_from_metadata(drive_id: str, meta: dict | None) -> Optional[dict]:
    meta = meta or {}
    if not meta.get("object"):
        return None
    rec: dict = {"driveId": drive_id}
    for k in RECORD_STR_FIELDS:
        if meta.get(k) not in (None, ""):
            rec[k] = str(meta[k])
    for k in RECORD_INT_FIELDS:
        try:
            rec[k] = int(meta[k])
        except (KeyError, TypeError, ValueError):
            pass
    for k in RECORD_FLOAT_FIELDS:
        try:
            rec[k] = float(meta[k])
        except (KeyError, TypeError, ValueError):
            pass
    return rec


def _drive_id_from(name: str, prefix: str) -> Optional[str]:
    if not (name.startswith(prefix) and name.endswith(".json")):
        return None
    did = name[len(prefix):-len(".json")]
    return did or None


class CopyMap:
    """In-memory driveId -> copy record, reloaded from the bucket listing.

    Its own lock, never _STATE_LOCK: the listing is network I/O."""

    def __init__(self, interval: float = 300, lister: Optional[Callable[[str], Iterator[dict]]] = None,
                 log: Optional[Callable[[str], None]] = None):
        self.interval = interval
        self._lister = lister or (lambda prefix: list_objects(prefix))
        self._log = log or (lambda m: print(m, file=sys.stderr))
        self._lock = threading.Lock()
        self._records: dict[str, dict] = {}
        self._errors: dict[str, dict] = {}
        self.loaded_at: float = 0.0
        self.last_error: Optional[str] = None
        self.version = 0
        self._thread: Optional[threading.Thread] = None

    def refresh(self) -> bool:
        try:
            records: dict[str, dict] = {}
            for item in self._lister(COPIES_PREFIX):
                did = _drive_id_from(item.get("name") or "", COPIES_PREFIX)
                rec = record_from_metadata(did, item.get("metadata")) if did else None
                if rec:
                    records[did] = rec
            errors: dict[str, dict] = {}
            for item in self._lister(ERRORS_PREFIX):
                did = _drive_id_from(item.get("name") or "", ERRORS_PREFIX)
                if did:
                    m = item.get("metadata") or {}
                    errors[did] = {"driveId": did, "error": m.get("error"), "name": m.get("sourceName"),
                                   "at": m.get("at")}
        except Exception as exc:  # noqa: BLE001 - keep the last good map
            self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            self._log(f"[screen-copies] couldn't load the copy records: {self.last_error}")
            return False
        with self._lock:
            changed = records != self._records or errors != self._errors
            self._records, self._errors = records, errors
            self.loaded_at = time.time()
            self.last_error = None
            if changed:
                self.version += 1
        return True

    def get(self, drive_id: str) -> Optional[dict]:
        with self._lock:
            return self._records.get(drive_id)

    def snapshot(self) -> tuple[dict, dict]:
        with self._lock:
            return dict(self._records), dict(self._errors)

    def stats(self) -> dict:
        records, errors = self.snapshot()
        by_method: dict[str, int] = {}
        by_recipe: dict[str, int] = {}
        for r in records.values():
            by_method[r.get("method") or "?"] = by_method.get(r.get("method") or "?", 0) + 1
            v = str(r.get("recipeVersion") or "?")
            by_recipe[v] = by_recipe.get(v, 0) + 1
        return {
            "copies": len(records),
            "byMethod": by_method,
            "byRecipeVersion": by_recipe,
            "errors": len(errors),
            "errorSamples": sorted(errors.values(), key=lambda e: e.get("at") or "", reverse=True)[:10],
            "loadedAt": self.loaded_at or None,
            "lastError": self.last_error,
        }

    def _loop(self) -> None:
        while True:
            self.refresh()
            time.sleep(self.interval)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="screen-copies")
            self._thread.start()
