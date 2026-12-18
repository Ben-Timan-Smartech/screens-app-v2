"""screen-copies: make a screen-ready copy of every brand video (storage plan
step 1, approved by Ben 04/12/2026). Runs as a Cloud Run Job.

For each video under Smartech/Screens/Brand Content on Google Drive:
  1. Skip it if copies/<driveId>.json says a copy already exists for this
     version of the file (Drive's md5Checksum) and this recipe version.
  2. Decide, with the shared screen video recipe (video_recipe.py):
       as-is   an .mp4 that already passes the recipe: copied byte for byte
       repack  right picture and sound, wrong packing (not web-optimised, or
               not .mp4): lossless remux with the index first
       encode  anything else: re-encoded with the recipe
  3. Check the result against the recipe. A result that fails isn't stored.
  4. Upload it as v/<sha256>.mp4 (immutable) and write copies/<driveId>.json.
     Failures go to errors/<driveId>.json; one bad file never stops the task.
     A file that failed isn't tried again for a day, unless the file or the
     recipe changes, so the hourly run doesn't re-encode a bad file every hour.

Originals are never touched. Big originals are NOT downloaded into /tmp
(Cloud Run's /tmp is memory): ffprobe/ffmpeg read Drive's alt=media URL
directly over HTTPS with Range requests; only the output goes to /tmp. An
"as-is" copy is downloaded, but it already meets the recipe (<= 12 Mbps).

Work is split across the job's tasks by a hash of the Drive file ID
(CLOUD_RUN_TASK_INDEX / CLOUD_RUN_TASK_COUNT), so tasks never overlap, and the
whole job is safe to re-run: finished files are skipped.

Environment:
  SCREENS_MEDIA_BUCKET        the bucket (required unless --local-out)
  SCREENS_DRIVE_BRANDS_ID     the Brand Content folder ID (as on the server)
  GOOGLE_APPLICATION_CREDENTIALS  the Drive service-account key (as on the
                              server); Cloud Storage uses the job's own
                              service account via the metadata server
  SCREEN_COPIES_RECIPE        recipe JSON (default: video-recipe.json beside
                              video_recipe.py)
  SCREEN_COPIES_BRANDS        optional: only these top-level brand folders
                              (comma-separated, any case)
  SCREEN_COPIES_DRIVE_IDS     optional: only these Drive file IDs (comma-
                              separated), e.g. when the server asks for one
  SCREEN_COPIES_DRY_RUN       1 = decide and encode, but upload nothing
  SCREEN_COPIES_SKIP_NAMES    name parts to skip (default "LED": LED-panel
                              masters aren't for the tablets)
  SCREEN_COPIES_FILE_TIMEOUT  seconds per file (default 10800)
  SCREEN_COPIES_THREADS       ffmpeg threads (default: ffmpeg decides)

Local trial (no cloud):  python main.py --local-in DIR --local-out DIR
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (HERE, HERE.parent.parent):          # image: /app; repo: two levels up
    if (_p / "video_recipe.py").is_file():
        sys.path.insert(0, str(_p))
        break

import media_copies as mc   # noqa: E402
import video_recipe as vr   # noqa: E402

VIDEO_EXTS = (".mp4", ".mov", ".m4v")
SKIP_FOLDERS = {"old", "_old", "archive", "raw"}      # as scan-videos.py
CACHE_FOREVER = "public, max-age=31536000, immutable"
RETRY_FAILED_AFTER = 24 * 3600      # seconds before a failed file is tried again


def log(msg: str) -> None:
    print(msg, flush=True)


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- which files, which task ------------------------------------------------------

def shard_of(drive_id: str, count: int) -> int:
    """Stable task for a file: the same Drive ID always lands on the same task."""
    return int(hashlib.sha1(drive_id.encode("utf-8")).hexdigest()[:8], 16) % max(1, count)


def mine(files: list[dict], index: int, count: int) -> list[dict]:
    return [f for f in files if shard_of(f["id"], count) == index]


def wanted(files: list[dict], brands: set[str], ids: set[str], skip_parts: tuple[str, ...]) -> list[dict]:
    out = []
    for f in files:
        if ids and f["id"] not in ids:
            continue
        if brands and (f.get("brandFolder") or "").lower() not in brands:
            continue
        if any(p and p.upper() in (f.get("name") or "").upper() for p in skip_parts):
            continue
        out.append(f)
    return out


def is_current(existing: dict | None, f: dict, recipe_version) -> bool:
    """A copy exists for this version of the file and this recipe version."""
    if not existing:
        return False
    if str(existing.get("recipeVersion")) != str(recipe_version):
        return False
    md5 = f.get("md5Checksum")
    if md5:
        return existing.get("sourceMd5") == md5
    # Drive gives no md5 (rare, e.g. a file still processing): fall back to size.
    return bool(f.get("size")) and str(existing.get("sourceBytes")) == str(f.get("size"))


def recipe_fingerprint(recipe: dict) -> str:
    """Short hash of what the recipe does (frames, ffmpeg arguments, check).
    A failure recorded under another fingerprint is tried again at once."""
    body = json.dumps({k: recipe.get(k) for k in ("frames", "ffmpegArgs", "check")}, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]


def _age_seconds(iso: str | None, now: float) -> float | None:
    try:
        t = datetime.datetime.strptime(iso or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    return now - t.timestamp()


def should_retry(failed: dict | None, f: dict, fingerprint: str, now: float | None = None) -> bool:
    """False only for a recent failure of this same file under this same recipe."""
    if not failed:
        return True
    if failed.get("recipeFingerprint") != fingerprint:
        return True
    md5 = f.get("md5Checksum")
    if not md5 or failed.get("sourceMd5") != md5:
        return True
    age = _age_seconds(failed.get("at"), time.time() if now is None else now)
    return age is None or age >= RETRY_FAILED_AFTER


def decide(problems: list[str], ext: str) -> str:
    if not problems:
        return "as-is" if ext == ".mp4" else "repack"
    if problems == ["not web-optimised"]:
        return "repack"
    return "encode"


def moov_first(atoms: list[str]) -> bool:
    return "moov" in atoms and not ("mdat" in atoms and atoms.index("moov") > atoms.index("mdat"))


# --- where the original comes from --------------------------------------------------

class LocalSource:
    """A file on disk (local trial and tests)."""

    def __init__(self, path: str):
        self.ref = str(path)

    def input_opts(self) -> list[str]:
        return []

    def top_atoms(self) -> list[str]:
        return vr.top_atoms(self.ref)

    def download(self, dest: str) -> None:
        shutil.copyfile(self.ref, dest)


class DriveSource:
    """A Drive file, read over HTTPS with the Drive service account's token.
    The token goes in a request header only, never in a URL or a log line."""

    def __init__(self, f: dict, token: str):
        self.size = int(f.get("size") or 0)
        self.ref = (f"https://www.googleapis.com/drive/v3/files/{f['id']}"
                    f"?alt=media&supportsAllDrives=true")
        self._token = token

    def input_opts(self) -> list[str]:
        return ["-headers", f"Authorization: Bearer {self._token}\r\n",
                "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "10"]

    def _range(self, start: int, end: int) -> bytes:
        req = urllib.request.Request(self.ref, headers={
            "Authorization": f"Bearer {self._token}", "Range": f"bytes={start}-{end}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()

    def top_atoms(self, limit: int = 12) -> list[str]:
        """The order of the top-level boxes, from a few 16-byte Range reads."""
        order: list[str] = []
        offset = 0
        try:
            while len(order) < limit and (not self.size or offset < self.size):
                head = self._range(offset, offset + 15)
                if len(head) < 8:
                    break
                size, kind = struct.unpack(">I4s", head[:8])
                if size == 1 and len(head) >= 16:
                    size = struct.unpack(">Q", head[8:16])[0]
                order.append(kind.decode("latin-1"))
                if size == 0 or size < 8:
                    break
                offset += size
        except (urllib.error.URLError, OSError, struct.error):
            pass
        return order

    def download(self, dest: str) -> None:
        req = urllib.request.Request(self.ref, headers={"Authorization": f"Bearer {self._token}"})
        with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as out:
            shutil.copyfileobj(r, out, 4 * 1024 * 1024)


# --- where copies go --------------------------------------------------------------------

class GcsStore:
    def __init__(self, bucket: str):
        self.bucket = bucket

    def existing(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for item in mc.list_objects(mc.COPIES_PREFIX, bucket_name=self.bucket):
            name = item.get("name") or ""
            if name.endswith(".json"):
                out[name[len(mc.COPIES_PREFIX):-5]] = item.get("metadata") or {}
        return out

    def errors(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for item in mc.list_objects(mc.ERRORS_PREFIX, bucket_name=self.bucket):
            name = item.get("name") or ""
            if name.endswith(".json"):
                out[name[len(mc.ERRORS_PREFIX):-5]] = item.get("metadata") or {}
        return out

    def has_object(self, name: str) -> bool:
        return mc.exists(name, bucket_name=self.bucket)

    def upload(self, path: str, name: str) -> None:
        mc.upload_file(path, name, "video/mp4", CACHE_FOREVER, bucket_name=self.bucket)

    def put_record(self, drive_id: str, rec: dict) -> None:
        mc.put_json(mc.record_name(drive_id), rec, mc.record_metadata(rec), bucket_name=self.bucket)

    def put_error(self, drive_id: str, err: dict) -> None:
        meta = {"error": (err.get("error") or "")[:500], "sourceName": (err.get("sourceName") or "")[:500],
                "at": err.get("at"), "sourceMd5": err.get("sourceMd5") or "",
                "recipeFingerprint": err.get("recipeFingerprint") or ""}
        mc.put_json(mc.error_name(drive_id), err, meta, bucket_name=self.bucket)

    def clear_error(self, drive_id: str) -> None:
        mc.delete(mc.error_name(drive_id), bucket_name=self.bucket)


class LocalStore:
    """Same layout as the bucket, in a folder (local trial and tests)."""

    def __init__(self, root: str):
        self.root = Path(root)

    def _p(self, name: str) -> Path:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def existing(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        d = self.root / mc.COPIES_PREFIX
        if d.is_dir():
            for p in d.glob("*.json"):
                rec = json.loads(p.read_text(encoding="utf-8"))
                out[p.stem] = {k: str(v) for k, v in mc.record_metadata(rec).items()}
        return out

    def errors(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        d = self.root / mc.ERRORS_PREFIX
        if d.is_dir():
            for p in d.glob("*.json"):
                out[p.stem] = json.loads(p.read_text(encoding="utf-8"))
        return out

    def has_object(self, name: str) -> bool:
        return (self.root / name).is_file()

    def upload(self, path: str, name: str) -> None:
        shutil.copyfile(path, self._p(name))

    def put_record(self, drive_id: str, rec: dict) -> None:
        self._p(mc.record_name(drive_id)).write_text(json.dumps(rec, indent=2), encoding="utf-8")

    def put_error(self, drive_id: str, err: dict) -> None:
        self._p(mc.error_name(drive_id)).write_text(json.dumps(err, indent=2), encoding="utf-8")

    def clear_error(self, drive_id: str) -> None:
        p = self.root / mc.error_name(drive_id)
        if p.exists():
            p.unlink()


# --- one file -----------------------------------------------------------------------------

def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _thread_opts(threads: int) -> list[str]:
    return ["-threads", str(threads)] if threads else []


def make_copy(f: dict, recipe: dict, source, work: str, *, ffmpeg: str = "ffmpeg",
              ffprobe: str = "ffprobe", threads: int = 0, timeout: float = 10800) -> dict:
    """Produce a recipe-passing copy in `work`. Returns {path, method,
    problemsBefore, facts}. Raises RuntimeError with a plain reason if it can't."""
    ext = os.path.splitext(f.get("name") or "")[1].lower()
    facts = vr.probe(source.ref, ffprobe, input_opts=source.input_opts(), timeout=300)
    if facts is None:
        raise RuntimeError("couldn't read the video")
    # The web-optimised check needs the file's box order: read it from the
    # source (a few Range reads for Drive) and leave it out of problems_for.
    problems = vr.problems_for(facts, "", recipe)
    if ext in VIDEO_EXTS and not moov_first(source.top_atoms()):
        problems.append("not web-optimised")
    method = decide(problems, ext)
    out = os.path.join(work, "out.mp4")
    duration = facts.get("duration") or 0

    if method == "as-is":
        source.download(out)
        if vr.check(out, recipe, ffprobe):
            method = "encode"        # it didn't pass after all: make it properly

    if method == "repack":
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *source.input_opts(),
               "-i", source.ref, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-sn", "-dn",
               "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", out]
        ok, _why = vr._run_ffmpeg(cmd, timeout, duration, None)
        if not ok or not os.path.isfile(out) or vr.check(out, recipe, ffprobe):
            method = "encode"        # e.g. an audio codec .mp4 can't hold: re-encode

    if method == "encode":
        frame = vr.frame_for(facts, recipe)
        cmd = [ffmpeg] + vr.build_args(
            source.ref, out, recipe, frame,
            input_opts=[*source.input_opts(), *_thread_opts(threads)],
            output_opts=[*_thread_opts(threads), "-progress", "pipe:1", "-nostats"])
        ok, why = vr._run_ffmpeg(cmd, timeout, duration, None)
        if not ok:
            raise RuntimeError("encode timed out" if why == "timeout" else (why or "encode failed"))
        bad = vr.check(out, recipe, ffprobe)
        if bad:
            raise RuntimeError("the encoded copy failed the recipe: " + ", ".join(bad))
    return {"path": out, "method": method, "problemsBefore": problems, "facts": facts}


def process_file(f: dict, recipe: dict, source, store, *, existing: dict | None = None,
                 failed: dict | None = None, dry_run: bool = False, ffmpeg: str = "ffmpeg",
                 ffprobe: str = "ffprobe", threads: int = 0, timeout: float = 10800) -> dict:
    """Copy one file. Never raises: failures are recorded and returned."""
    did = f["id"]
    version = recipe.get("version")
    fingerprint = recipe_fingerprint(recipe)
    if is_current(existing, f, version):
        return {"driveId": did, "result": "skipped"}
    if not should_retry(failed, f, fingerprint):
        return {"driveId": did, "result": "failed-recently"}
    work = tempfile.mkdtemp(prefix="screen-copy-")
    t0 = time.time()
    try:
        made = make_copy(f, recipe, source, work, ffmpeg=ffmpeg, ffprobe=ffprobe,
                         threads=threads, timeout=timeout)
        after = vr.probe(made["path"], ffprobe) or {}
        sha = _sha256(made["path"])
        obj = mc.object_name_for(sha, "mp4")
        rec = {
            "driveId": did,
            "sourceMd5": f.get("md5Checksum"),
            "sourceBytes": int(f.get("size") or 0) or None,
            "sourceName": f.get("name"),
            "brandFolder": f.get("brandFolder"),
            "recipeVersion": version,
            "object": obj,
            "sha256": sha,
            "bytes": os.path.getsize(made["path"]),
            "width": after.get("displayWidth"),
            "height": after.get("displayHeight"),
            "durationSec": round(float(after.get("duration") or 0), 2) or None,
            "method": made["method"],
            "problemsBefore": made["problemsBefore"],
            "at": now_iso(),
        }
        if dry_run:
            return {**rec, "result": "dry-run", "sec": round(time.time() - t0, 1)}
        if not store.has_object(obj):
            store.upload(made["path"], obj)
        store.put_record(did, rec)
        store.clear_error(did)
        return {**rec, "result": "copied", "sec": round(time.time() - t0, 1)}
    except Exception as exc:  # noqa: BLE001 - record it, carry on with the next file
        err = {"driveId": did, "sourceName": f.get("name"), "brandFolder": f.get("brandFolder"),
               "sourceMd5": f.get("md5Checksum"), "recipeVersion": version,
               "recipeFingerprint": fingerprint,
               "error": f"{type(exc).__name__}: {str(exc)[:400]}", "at": now_iso()}
        if not dry_run:
            try:
                store.put_error(did, err)
            except Exception as exc2:  # noqa: BLE001
                log(f"[screen-copies] couldn't record the error for {did}: {exc2}")
        return {**err, "result": "error", "sec": round(time.time() - t0, 1)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --- listing Drive --------------------------------------------------------------------------

def list_brand_content(root_id: str) -> list[dict]:
    """Every video under Brand Content, with md5Checksum and its top-level
    brand folder's name. Breadth-first, skipping old/archive/raw folders."""
    import drive_client
    svc = drive_client._get_service()
    out: list[dict] = []
    queue: list[tuple[str, str | None]] = [(root_id, None)]
    while queue:
        folder, brand = queue.pop(0)
        page = None
        while True:
            resp = svc.files().list(
                q=(f"'{folder}' in parents and trashed=false and "
                   "(mimeType='application/vnd.google-apps.folder' or "
                   "mimeType contains 'video/' or mimeType contains 'image/')"),
                fields="nextPageToken, files(id,name,size,mimeType,md5Checksum)",
                pageSize=1000, pageToken=page,
                supportsAllDrives=True, includeItemsFromAllDrives=True,
            ).execute()
            for item in resp.get("files", []):
                name = item.get("name") or ""
                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    if name.lower() not in SKIP_FOLDERS:
                        queue.append((item["id"], brand if brand is not None else name))
                elif name.lower().endswith(VIDEO_EXTS) and brand is not None:
                    out.append({**item, "brandFolder": brand})
            page = resp.get("nextPageToken")
            if not page:
                break
    return out


def fresh_drive_token(min_left_sec: int = 2700) -> str:
    """A Drive token with at least ~45 minutes left, so a long encode reading
    Drive over HTTPS doesn't outlive it."""
    import drive_client
    tok = drive_client._streaming_token()
    creds = getattr(drive_client, "_streaming_creds", None)
    try:
        expiry = creds.expiry.replace(tzinfo=datetime.timezone.utc)
        left = (expiry - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        if left < min_left_sec:
            from google.auth.transport import requests as ga_requests
            creds.refresh(ga_requests.Request())
            tok = creds.token
    except Exception:  # noqa: BLE001 - keep the token we have
        pass
    return tok


# --- main -----------------------------------------------------------------------------------

def _env_list(name: str) -> list[str]:
    return [s.strip() for s in (os.environ.get(name) or "").split(",") if s.strip()]


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("AD_LOOP_SPEC"):      # the CMS wants an advertising loop instead
        import loop_job
        return loop_job.main(os.environ["AD_LOOP_SPEC"])
    if os.environ.get("AD_PROOF_VIDEO_SPEC"):   # ... or a proof-of-play video converted
        import proof_video_job
        return proof_video_job.main(os.environ["AD_PROOF_VIDEO_SPEC"])

    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--local-in", help="local folder of videos (one level of brand folders, or flat)")
    ap.add_argument("--local-out", help="write copies to this folder instead of the bucket")
    args = ap.parse_args(argv)

    recipe_path = os.environ.get("SCREEN_COPIES_RECIPE") or str(vr.VENDORED_RECIPE_PATH)
    recipe = vr.load_vendored(Path(recipe_path))
    dry_run = os.environ.get("SCREEN_COPIES_DRY_RUN") == "1"
    skip_parts = tuple(_env_list("SCREEN_COPIES_SKIP_NAMES") or ["LED"])
    brands = {b.lower() for b in _env_list("SCREEN_COPIES_BRANDS")}
    ids = set(_env_list("SCREEN_COPIES_DRIVE_IDS"))
    timeout = float(os.environ.get("SCREEN_COPIES_FILE_TIMEOUT") or 10800)
    threads = int(os.environ.get("SCREEN_COPIES_THREADS") or 0)
    index = int(os.environ.get("CLOUD_RUN_TASK_INDEX") or 0)
    count = int(os.environ.get("CLOUD_RUN_TASK_COUNT") or 1)

    if args.local_in:
        root = Path(args.local_in)
        files = []
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
                rel = p.relative_to(root)
                files.append({"id": hashlib.sha1(str(rel).encode()).hexdigest()[:24], "name": p.name,
                              "size": str(p.stat().st_size), "md5Checksum": hashlib.md5(p.read_bytes()).hexdigest(),
                              "brandFolder": rel.parts[0] if len(rel.parts) > 1 else "", "_path": str(p)})
        make_source = lambda f: LocalSource(f["_path"])          # noqa: E731
    else:
        root_id = os.environ.get("SCREENS_DRIVE_BRANDS_ID")
        if not root_id:
            log("SCREENS_DRIVE_BRANDS_ID isn't set")
            return 2
        files = list_brand_content(root_id)
        make_source = lambda f: DriveSource(f, fresh_drive_token())   # noqa: E731

    if args.local_out:
        store = LocalStore(args.local_out)
    else:
        if not mc.bucket():
            log(f"{mc.BUCKET_ENV} isn't set")
            return 2
        store = GcsStore(mc.bucket())

    files = mine(wanted(files, brands, ids, skip_parts), index, count)
    existing = store.existing()
    failed = store.errors()
    log(f"[screen-copies] task {index + 1}/{count}: {len(files)} files, recipe v{recipe.get('version')}"
        f"{' (dry run)' if dry_run else ''}")
    counts: dict[str, int] = {}
    for n, f in enumerate(files, 1):
        res = process_file(f, recipe, make_source(f), store, existing=existing.get(f["id"]),
                           # a file asked for by ID is always tried, even if it failed recently
                           failed=None if ids else failed.get(f["id"]),
                           dry_run=dry_run, threads=threads, timeout=timeout)
        counts[res["result"]] = counts.get(res["result"], 0) + 1
        if res["result"] not in ("skipped", "failed-recently"):
            extra = (f"{res.get('method')} {res.get('bytes', 0) / 1e6:.1f} MB {res.get('sec')}s"
                     if res["result"] in ("copied", "dry-run") else res.get("error", ""))
            log(f"[screen-copies] {n}/{len(files)} {res['result']}: {f.get('brandFolder')}/{f.get('name')} {extra}")
    log("[screen-copies] done " + json.dumps(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
