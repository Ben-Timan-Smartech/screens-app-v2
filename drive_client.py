"""
Drive API client used by serve.py and scan-videos.py when running in cloud
mode.

Cloud mode is detected per-call: callers check `is_configured()`. If true,
the module is wired up to a service-account-authenticated Drive client and
both scan + media streaming go through Drive. If false, callers fall back
to the local filesystem (Brand Content/ on G:\\).

What "configured" means:
  • GOOGLE_APPLICATION_CREDENTIALS env var points at a service-account
    JSON key file. (Cloud Run mounts a Secret here; locally you'd point
    at a file you downloaded from GCP Console.)
  • At least one of SCREENS_DRIVE_BRANDS_ID / SCREENS_DRIVE_SPLASHES_ID
    is set — the Drive folder ID(s) the service account has been granted
    Viewer access to.

Imports of `googleapiclient` and `google.auth` are deferred until the
first real call so a laptop without those packages installed can still
run serve.py in local mode without errors.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Iterator, Optional

# Drive API URL/regex for sniffing whether a `/media/<...>` URL path is a
# Drive file ID vs. a filesystem path. Drive file IDs are typically a long
# string of letters/digits/hyphens/underscores with no slashes. We use
# this to route requests in serve.py without keeping mode state per-route.
DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,}$")

# v0.2.14: media file extensions synced from the brand folders — videos AND
# stills. Kept in step by hand with scan-videos.py's VIDEO_EXTS / IMAGE_EXTS
# (drive_client must NOT import scan-videos, which imports drive_client). GIF
# is excluded: Media3's image decoder can't render it.
_VIDEO_EXTS = (".mp4", ".mov")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_MEDIA_EXTS = _VIDEO_EXTS + _IMAGE_EXTS


def is_configured() -> bool:
    """True if the env says we should talk to Drive at all."""
    return bool(
        os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        and (
            os.environ.get("SCREENS_DRIVE_BRANDS_ID")
            or os.environ.get("SCREENS_DRIVE_SPLASHES_ID")
        )
    )


def looks_like_drive_id(path_segment: str) -> bool:
    """Heuristic: does this URL segment look like a Drive file ID?

    Used by serve.py to decide whether `/media/<x>` should hit Drive
    (cloud mode) or the filesystem (local mode). Drive IDs are long
    random tokens with no slashes; filesystem paths inside /media/ have
    a brand-folder/file.mp4 shape. Tested by checking for absence of
    path-separator characters and presence of typical ID alphabet.
    """
    return bool(DRIVE_ID_RE.match(path_segment))


# Module-level service singleton — Drive's google-api-python-client is
# thread-safe per-instance for read-only ops, so we share one. Lazy-init
# under a lock to avoid double-build on first concurrent request.
_service = None
_service_lock = threading.Lock()


def _get_service():
    """Lazily build and cache the Drive v3 service client.

    Errors fast if called when env isn't configured — callers should
    gate with is_configured() first.
    """
    global _service
    if _service is not None:
        return _service
    with _service_lock:
        if _service is not None:
            return _service
        # Imports deferred so local dev without google libs installed
        # doesn't crash importing this module.
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        creds_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if not creds_path or not os.path.isfile(creds_path):
            raise RuntimeError(
                f"GOOGLE_APPLICATION_CREDENTIALS not set or file missing: {creds_path!r}"
            )
        creds = service_account.Credentials.from_service_account_file(
            creds_path,
            scopes=["https://www.googleapis.com/auth/drive.readonly"],
        )
        # cache_discovery=False suppresses a noisy warning about the
        # built-in disk cache being unwritable in container environments.
        _service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return _service


# ── Listing ──────────────────────────────────────────────────────────

def list_subfolders(parent_id: str) -> list[dict]:
    """Direct subfolders of `parent_id`. Returns list of {id, name}.

    Used by scan-videos.py to enumerate brand folders. Doesn't recurse
    — recursion happens in list_videos_recursive().
    """
    svc = _get_service()
    out: list[dict] = []
    page_token: Optional[str] = None
    while True:
        # `mimeType='application/vnd.google-apps.folder'` filters to
        # folders only. trashed=false skips items in the bin.
        # supportsAllDrives + includeItemsFromAllDrives are required when
        # the parent folder lives in a shared drive (which "Smartech /
        # Screens" does).
        resp = svc.files().list(
            q=(
                f"'{parent_id}' in parents and "
                f"mimeType='application/vnd.google-apps.folder' and "
                f"trashed=false"
            ),
            fields="nextPageToken, files(id,name)",
            pageSize=200,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        out.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


def list_videos_recursive(folder_id: str) -> list[dict]:
    """All playable media (MP4/MOV video + JPG/PNG/WEBP stills) under
    `folder_id`, recursive.

    Returns list of {id, name, size, parents, ...media metadata}. Walks the
    folder tree breadth-first so we don't blow the stack on huge libraries.
    (Name kept for back-compat; it now returns stills too — see _MEDIA_EXTS.)
    """
    svc = _get_service()
    out: list[dict] = []
    queue: list[str] = [folder_id]
    while queue:
        current = queue.pop(0)
        # Pull video + image files and any nested folders in one pass.
        page_token: Optional[str] = None
        while True:
            resp = svc.files().list(
                q=(
                    f"'{current}' in parents and "
                    f"trashed=false and "
                    f"(mimeType='application/vnd.google-apps.folder' or "
                    f"mimeType contains 'video/' or "
                    f"mimeType contains 'image/')"
                ),
                fields=(
                    "nextPageToken, files(id,name,size,mimeType,parents,md5Checksum,"
                    # videoMediaMetadata / imageMediaMetadata ride along in the
                    # SAME list response — no extra Drive round-trips / egress.
                    # Drive populates them only after it finishes processing an
                    # upload, so callers must treat dimensions as possibly-absent.
                    "videoMediaMetadata(width,height,durationMillis),"
                    "imageMediaMetadata(width,height))"
                ),
                pageSize=500,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()
            for f in resp.get("files", []):
                if f.get("mimeType") == "application/vnd.google-apps.folder":
                    # Skip "old" / "_old" / "archive" / "raw" folders to
                    # match scan-videos.py's filesystem-side filter.
                    name = f.get("name", "").lower()
                    if name in {"old", "_old", "archive", "raw"}:
                        continue
                    queue.append(f["id"])
                else:
                    # Keep only known media extensions (Drive sometimes
                    # tags weird mimetypes for .mov / .webp files).
                    n = f.get("name", "").lower()
                    if n.endswith(_MEDIA_EXTS):
                        out.append(f)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
    return out


# ── Batched tree walk (18/12/2026) ───────────────────────────────────
#
# list_videos_recursive above costs one files.list call per folder. The
# service account isn't a member of the Smartech shared drive, so the
# whole-drive query below is refused (403 teamDriveMembershipRequired) and
# every scan fell back to it: 623 brand folders plus their subfolders, one
# by one, about 13 minutes a scan. walk_media_trees asks about up to
# WALK_BATCH folders per call ("'a' in parents or 'b' in parents ..."),
# which needs only the folder-level access we already have.

WALK_BATCH = max(1, int(os.environ.get("SCREENS_DRIVE_WALK_BATCH") or 40))
SKIPPED_FOLDER_NAMES = frozenset({"old", "_old", "archive", "raw"})
_FOLDER_MIME = "application/vnd.google-apps.folder"
_MEDIA_LIST_FIELDS = (
    "nextPageToken, files(id,name,size,mimeType,parents,md5Checksum,"
    "videoMediaMetadata(width,height,durationMillis),"
    "imageMediaMetadata(width,height))"
)


def _list_children_of(svc, parent_ids: list[str]) -> list[dict]:
    """Every folder, video and still directly inside any of `parent_ids`,
    across all pages. Same filter and fields as list_videos_recursive."""
    parents = " or ".join(f"'{p}' in parents" for p in parent_ids)
    q = (
        f"({parents}) and trashed=false and "
        f"(mimeType='{_FOLDER_MIME}' or "
        f"mimeType contains 'video/' or "
        f"mimeType contains 'image/')"
    )
    out: list[dict] = []
    page_token: Optional[str] = None
    while True:
        resp = svc.files().list(
            q=q,
            fields=_MEDIA_LIST_FIELDS,
            pageSize=1000,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute(num_retries=3)
        out.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            return out


def _list_children_safe(svc, parent_ids: list[str]) -> tuple[list[dict], list[str]]:
    """_list_children_of, but a failing batch is split in half and retried,
    so one bad folder (or a query Drive finds too long) only costs that
    folder. Returns (items, folder ids that still failed on their own)."""
    try:
        return _list_children_of(svc, parent_ids), []
    except Exception as e:
        if len(parent_ids) == 1:
            print(f"[walk] folder {parent_ids[0]}: Drive API error: {e}", flush=True)
            return [], list(parent_ids)
        mid = len(parent_ids) // 2
        left, left_failed = _list_children_safe(svc, parent_ids[:mid])
        right, right_failed = _list_children_safe(svc, parent_ids[mid:])
        return left + right, left_failed + right_failed


def walk_media_trees(
    roots: dict[str, str],
    on_root_done=None,
    batch_size: Optional[int] = None,
) -> tuple[dict[str, list[dict]], set[str]]:
    """Playable media under several folder trees at once.

    `roots` maps a root folder id to a key (scan-videos passes each brand
    folder's id and the brand id). Walks breadth-first, level by level,
    asking about up to `batch_size` folders per call. Skips folders named
    old / _old / archive / raw, and keeps only files with a known media
    extension, exactly like list_videos_recursive.

    Each returned file carries "_walkRank": the order the old one-folder-
    at-a-time walk would have reached it in (shallower folders first, then
    the order Drive listed them). scan-videos uses it to break ties between
    files with the same name, so their library ids don't swap.

    `on_root_done(key)` is called once a key's whole tree has been listed.
    Returns ({key: [file, ...]}, keys whose tree hit a Drive error). Like
    the old walker, a key with an error should be skipped as a whole.
    """
    from collections import deque

    svc = _get_service()
    size = batch_size or WALK_BATCH
    owner: dict[str, str] = {}
    folder_rank: dict[str, tuple] = {}
    pending: dict[str, int] = {}
    files: dict[str, list[dict]] = {}
    failed: set[str] = set()
    queue: deque[str] = deque()
    for folder_id, key in roots.items():
        owner[folder_id] = key
        folder_rank[folder_id] = ()
        pending[key] = pending.get(key, 0) + 1
        files.setdefault(key, [])
        queue.append(folder_id)

    while queue:
        batch = [queue.popleft() for _ in range(min(size, len(queue)))]
        in_batch = set(batch)
        items, bad = _list_children_safe(svc, batch)
        for folder_id in bad:
            failed.add(owner[folder_id])
        child_count: dict[str, int] = {}
        for item in items:
            parent = next((p for p in item.get("parents") or [] if p in in_batch), None)
            if parent is None:
                continue
            key = owner[parent]
            n = child_count.get(parent, 0)
            child_count[parent] = n + 1
            rank = folder_rank[parent] + (n,)
            if item.get("mimeType") == _FOLDER_MIME:
                if item.get("name", "").lower() in SKIPPED_FOLDER_NAMES:
                    continue
                owner[item["id"]] = key
                folder_rank[item["id"]] = rank
                pending[key] += 1
                queue.append(item["id"])
            elif item.get("name", "").lower().endswith(_MEDIA_EXTS):
                files[key].append({**item, "_walkRank": (len(rank),) + rank})
        for folder_id in batch:
            key = owner[folder_id]
            pending[key] -= 1
            if pending[key] == 0 and on_root_done is not None:
                on_root_done(key)
    return files, failed


def list_files_in(folder_id: str) -> list[dict]:
    """Direct video files in folder_id (no recursion). Used for splashes."""
    svc = _get_service()
    out: list[dict] = []
    page_token: Optional[str] = None
    while True:
        resp = svc.files().list(
            q=(
                f"'{folder_id}' in parents and "
                f"trashed=false and "
                f"(mimeType contains 'video/' or "
                f"mimeType='application/vnd.google-apps.folder')"
            ),
            fields="nextPageToken, files(id,name,size,mimeType)",
            pageSize=200,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        out.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


# ── Whole-drive broad query (v0.1.46 Phase 1) ──────────────────────
#
# The recursive `list_subfolders` + `list_videos_recursive` pair above is
# correct but slow: every folder costs its own paginated `files.list`
# call (~200-400 ms latency from Cloud Run to Drive), and we walked them
# sequentially across all seven+ brand subtrees. A typical sync was 70+
# round-trips.
#
# When the brand content lives on a shared drive (Smartech's case), we
# can fetch the entire inventory in O(filecount / 1000) calls using
# `corpora='drive'` + `driveId=<shared-drive-id>`. Two queries:
# `is_shared_drive_root` resolves the drive ID from the brand-content
# folder ID; `list_drive_inventory` then sweeps the whole drive.
#
# Callers reconstruct ancestry client-side via the `parents` field on
# each item. Folders that fall outside the brand-content subtree are
# filtered out by scan-videos.py.

def get_parent_drive_id(file_id: str) -> Optional[str]:
    """Return the shared-drive ID that `file_id` lives in, or None if
    it's in My Drive / no drive. Used to find the parent shared-drive
    of the brand-content folder so we can scope a broad query."""
    svc = _get_service()
    meta = svc.files().get(
        fileId=file_id,
        fields="driveId",
        supportsAllDrives=True,
    ).execute()
    return meta.get("driveId")


def list_drive_inventory(drive_id: str) -> list[dict]:
    """Every folder + video file in a shared drive, in one paginated
    sweep. Returns a list of `{id, name, mimeType, parents, size,
    modifiedTime}` records.

    Page size is 1000 — Drive's max for `files.list`. A drive with 5k
    items is ~5 calls / ~1 s, vs ~70+ calls for the per-folder walk.
    """
    svc = _get_service()
    out: list[dict] = []
    page_token: Optional[str] = None
    while True:
        resp = svc.files().list(
            corpora="drive",
            driveId=drive_id,
            q=(
                "trashed=false and "
                "(mimeType='application/vnd.google-apps.folder' or "
                "mimeType contains 'video/' or "
                "mimeType contains 'image/')"
            ),
            fields="nextPageToken, files(id,name,mimeType,parents,size,modifiedTime,md5Checksum)",
            pageSize=1000,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        out.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


# ── Change-token short-circuit (v0.1.46 Phase 2) ───────────────────
#
# Drive's `changes.list` API returns a delta stream since a cursor. We
# don't try to apply deltas precisely (would need to re-classify each
# changed file into a brand, handle moves/renames/deletes correctly —
# all error-prone). We use the cursor for one thing only: detecting "is
# anything new since last sync?" If yes, run the full broad-query scan.
# If no, exit early without touching library.json.
#
# Most days nothing has changed in the brand content folder, so most
# Sync now / auto-sync ticks become a single API round-trip and an
# early-out. The wall-clock drops from minutes to ~1 second.

def get_start_page_token(drive_id: str) -> str:
    """Return a fresh cursor pointing at "now". Subsequent
    `changes_since(...)` calls will return everything that happened
    after this point. Used right after a full scan to seed the
    incremental cursor."""
    svc = _get_service()
    resp = svc.changes().getStartPageToken(
        driveId=drive_id,
        supportsAllDrives=True,
    ).execute()
    return resp.get("startPageToken", "")


def changes_since(drive_id: str, page_token: str) -> tuple[list[dict], str]:
    """Walk all change pages since `page_token` and return
    `(changes, next_token)`.

    Each change is `{fileId, removed, mimeType, name}`. `removed=True`
    means the file is gone (deleted, trashed, or lost ACL visibility —
    the loss cases are gated by `includeCorpusRemovals=True`).
    `mimeType` / `name` come from the change's file resource when Drive
    sends one (None for a removal), so the caller can ignore changes to
    documents and spreadsheets elsewhere in the shared drive.
    `next_token` is the cursor to persist for the next call.
    """
    svc = _get_service()
    changes: list[dict] = []
    token = page_token
    while True:
        resp = svc.changes().list(
            pageToken=token,
            driveId=drive_id,
            includeRemoved=True,
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
            spaces="drive",
            includeCorpusRemovals=True,
            fields="nextPageToken, newStartPageToken, changes(fileId,removed,file(mimeType,name))",
            pageSize=1000,
        ).execute()
        for c in resp.get("changes", []) or []:
            fid = c.get("fileId")
            if not fid:
                continue
            f = c.get("file") or {}
            changes.append({
                "fileId": fid,
                "removed": bool(c.get("removed")),
                "mimeType": f.get("mimeType"),
                "name": f.get("name"),
            })
        if resp.get("nextPageToken"):
            token = resp["nextPageToken"]
            continue
        return (changes, resp.get("newStartPageToken", token))


def fetch_files_metadata(file_ids: list[str], max_workers: int = 8) -> dict[str, dict | None]:
    """Concurrent `files.get` for a list of file IDs.

    Returns `{file_id: metadata-or-None}`. `None` means the file is
    inaccessible (deleted, ACL change, transient API error). Used by
    the v0.1.47 incremental-apply path to fetch metadata for just the
    handful of files that `changes.list` flagged, instead of re-running
    the whole broad-query inventory.

    The fields match what `list_drive_inventory` returns so callers
    can drop these straight into the cached inventory snapshot.
    """
    svc = _get_service()
    from concurrent.futures import ThreadPoolExecutor

    def _one(fid: str) -> tuple[str, dict | None]:
        try:
            meta = svc.files().get(
                fileId=fid,
                fields="id,name,mimeType,parents,size,modifiedTime,trashed,md5Checksum",
                supportsAllDrives=True,
            ).execute()
            if meta.get("trashed"):
                # Treat trashed-but-not-removed identically to removed
                # from our caller's perspective — drop from cache.
                return (fid, None)
            return (fid, meta)
        except Exception:
            # 404, 403 (permission), 5xx — caller treats as None.
            return (fid, None)

    out: dict[str, dict | None] = {}
    if not file_ids:
        return out
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for fid, meta in pool.map(_one, file_ids):
            out[fid] = meta
    return out


# ── Streaming ────────────────────────────────────────────────────────

def get_metadata(file_id: str) -> dict:
    """Fetch {name, size, mimeType} for a file. Used to set Content-Type
    + Content-Length on /media/ responses."""
    svc = _get_service()
    return svc.files().get(
        fileId=file_id,
        fields="id,name,size,mimeType",
        supportsAllDrives=True,
    ).execute()


# Cached service-account credentials for the streaming path. The
# google-api-python-client Service object holds its own credentials,
# but we need raw access to the Bearer token for urllib calls — see
# stream_file's docstring. Refreshed on demand.
_streaming_creds = None
_streaming_creds_lock = threading.Lock()


def _streaming_token() -> str:
    """Return a valid Bearer token for Drive read access. Refreshes
    silently when the cached token is near expiry."""
    global _streaming_creds
    from google.oauth2 import service_account
    from google.auth.transport import requests as ga_requests

    with _streaming_creds_lock:
        if _streaming_creds is None:
            creds_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            if not creds_path or not os.path.isfile(creds_path):
                raise RuntimeError(
                    f"GOOGLE_APPLICATION_CREDENTIALS not set or file missing: {creds_path!r}"
                )
            _streaming_creds = service_account.Credentials.from_service_account_file(
                creds_path,
                scopes=["https://www.googleapis.com/auth/drive.readonly"],
            )
        if not _streaming_creds.valid:
            _streaming_creds.refresh(ga_requests.Request())
        return _streaming_creds.token


def stream_file(
    file_id: str,
    range_header: Optional[str] = None,
    chunk_size: int = 1 << 20,
) -> Iterator[tuple[int, int, int, Optional[int], bytes]]:
    """Yield (status, start, end, total, chunk) for a file download.

    `start`/`end` are the FULL inclusive byte range being returned (parsed
    once from Drive's Content-Range / Content-Length and constant for the
    whole stream — NOT per-chunk), and `total` is the exact resource size
    in bytes when Drive reports it (else None). The caller uses these from
    the first chunk to emit a correct Content-Range / Content-Length.

    The original implementation called the google-api-python-client
    HTTP wrapper (`svc._http.request()`), which under the hood uses
    httplib2 — and httplib2 *buffers the entire response body into
    memory before returning*. For a 50 MB video that's 5–30 seconds of
    silence on the wire, well past the tablet's 10-second OkHttp read
    timeout. Result: tablet drops the connection, we send a 200 header
    with no body, player thinks the download truncated, retries, loop.

    This version bypasses google-api-python-client for the media
    download and talks to Drive's REST endpoint directly via urllib.
    urllib streams from the socket as you call `.read(n)`, so the
    first chunk reaches the wire within milliseconds of the connection
    opening. Auth comes from a cached service-account token — same
    credentials as the rest of the module.

    Range headers are forwarded verbatim, so HTML5 `<video>` seeking
    keeps working.
    """
    import urllib.request

    token = _streaming_token()
    url = (
        f"https://www.googleapis.com/drive/v3/files/{file_id}"
        f"?alt=media&supportsAllDrives=true"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "screens-app-v2-drive-client",
    }
    if range_header:
        headers["Range"] = range_header

    req = urllib.request.Request(url, headers=headers)
    # Long timeout: connection-establish only. Once we're streaming,
    # Python's HTTPResponse handles long reads cleanly.
    resp = urllib.request.urlopen(req, timeout=30)
    try:
        status = int(resp.status)
        # Resolve the FULL range + exact total once from the response
        # headers; these stay constant for the whole stream.
        total: Optional[int] = None
        cr = resp.headers.get("Content-Range")
        if cr and "bytes " in cr:
            # Format: "bytes <start>-<end>/<total|*>"
            try:
                spec = cr.split(" ", 1)[1]
                rng, _, tot = spec.partition("/")
                start_s, _, end_s = rng.partition("-")
                start, end = int(start_s), int(end_s)
                if tot and tot != "*":
                    total = int(tot)
            except Exception:
                start, end = 0, -1
        else:
            start = 0
            cl = resp.headers.get("Content-Length")
            if cl:
                total = int(cl)
                end = total - 1
            else:
                end = -1  # unknown (chunked / no length from Drive)

        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            yield status, start, end, total, chunk
    finally:
        resp.close()
