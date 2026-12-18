"""
Scan the brand content for real video data and write library.json, which
serve.py hands to the CMS and the player through /api/library.

Two modes, picked automatically by env:

  • LOCAL  — walks DRIVE_ROOT (a Windows G:\\ Drive-for-Desktop mount).
             The default for dev. Probes MP4 atoms for width/height/
             duration since reads are cheap on a local file.

  • CLOUD  — uses the Drive API. Triggered by SCREENS_DRIVE_BRANDS_ID
             being set. Skips the MP4 probe (Drive bytes are remote +
             rate-limited; not worth pulling first 1MB of every video).
             Sets durationSec/width/height to None — CMS shows '—'.

Output defaults to a path next to this script, so it works the same on a
Windows laptop and inside the Cloud Run container at /app (Cloud Run points
SCREENS_LIBRARY_PATH at the /data bucket instead):
    <project>/app/components/library.json

This used to emit app/components/real-data.jsx too, a boot-time <script>
seed for the CMS. Nothing loads it any more: the CMS reads /api/library.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import urllib.parse
from pathlib import Path

# Drive helper — only imported on demand. Lets local dev run without
# google-api-python-client installed.
try:
    import drive_client
except ImportError:
    drive_client = None  # type: ignore

# ── Config ────────────────────────────────────────────────────────────
PROJECT = Path(__file__).resolve().parent

# Local mode: filesystem path. Overridable to ease testing on non-Windows
# dev machines and to match serve.py's SCREENS_MEDIA_DIR convention.
DRIVE_ROOT = Path(os.environ.get(
    "SCREENS_MEDIA_DIR",
    r"G:\Shared drives\Smartech\Screens\Brand Content",
))

# Cloud mode: Drive folder ID. When set, replaces the filesystem walk.
DRIVE_BRANDS_FOLDER_ID = os.environ.get("SCREENS_DRIVE_BRANDS_ID")

# v0.1.46 Phase 2: where we persist the change-token cursor between
# scans. Sibling of LIBRARY_JSON so a single SCREENS_LIBRARY_PATH env
# var pins everything to /data on Cloud Run.
DRIVE_TOKEN_PATH = Path(os.environ.get(
    "SCREENS_DRIVE_TOKEN_PATH",
    str(Path(os.environ.get(
        "SCREENS_LIBRARY_PATH",
        str(Path(__file__).resolve().parent / "app" / "components" / "library.json"),
    )).parent / "drive_change_token.json"),
))

# v0.1.47 Phase 3: cached broad-query inventory snapshot. After every
# full scan we write the whole folder+video list here. On a subsequent
# scan where changes.list returns only a handful of changes, we patch
# this snapshot in place (via parallel files.get for the changed IDs)
# and reclassify, skipping the broad query entirely.
INVENTORY_SNAPSHOT_PATH = Path(os.environ.get(
    "SCREENS_DRIVE_INVENTORY_PATH",
    str(Path(os.environ.get(
        "SCREENS_LIBRARY_PATH",
        str(Path(__file__).resolve().parent / "app" / "components" / "library.json"),
    )).parent / "drive_inventory_snapshot.json"),
))

# Above this many changes since the last cursor we skip the
# incremental apply and fall through to a full broad-query rebuild —
# at that point the per-file metadata fetches are no cheaper than a
# single broad sweep.
INCREMENTAL_CHANGE_THRESHOLD = 50

# Library JSON path. Defaults to the in-tree CMS components dir (good
# for local dev) but is overridable so Cloud Run can point it at
# /data/library.json — the FUSE-mounted bucket — so a scan survives
# container restarts. Mirror the same env var in serve.py.
LIBRARY_JSON = Path(os.environ.get(
    "SCREENS_LIBRARY_PATH",
    str(PROJECT / "app" / "components" / "library.json"),
))

# Seed brand records — folders whose names + products we know up front. The
# scanner walks every direct subfolder of `Brand Content/` and uses these as
# overrides so we get nice product lists for the brands we've curated. Any
# folder not listed here is auto-discovered with an empty product list.
SEED_BRANDS: list[dict] = [
    {"folder": "SONOS",          "name": "SONOS",          "id": "sonos",          "products": ["Ace", "Arc", "Era 300", "Move", "Ray", "Sub Mini"]},
    {"folder": "Motorola",       "name": "Motorola",       "id": "motorola",       "products": ["Razr 50", "Edge 70", "G Stylus"]},
    {"folder": "Foreo",          "name": "Foreo",          "id": "foreo",          "products": ["Faq 200", "Luna 4", "Bear", "UFO 3"]},
    {"folder": "DVX",            "name": "DVX",            "id": "dvx",            "products": ["Aurora", "NightStorm X1", "Core", "Lumen"]},
    {"folder": "Ember",          "name": "Ember",          "id": "ember",          "products": ["Travel Mug", "Cup²", "Tumbler"]},
    {"folder": "Bang & Olufsen", "name": "Bang & Olufsen", "id": "bang-olufsen",   "products": ["Beosound", "Beoplay", "Beolab"]},
    {"folder": "Anker",          "name": "Anker",          "id": "anker",          "products": ["PowerCore", "Soundcore", "Eufy"]},
]


def _slugify(name: str) -> str:
    """Stable url-safe id from a folder name."""
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or name.lower()


def discover_brands() -> list[dict]:
    """Walk DRIVE_ROOT for top-level subfolders and treat each as a brand.

    Folders matching SEED_BRANDS by name keep their curated metadata.
    Anything else gets a generated id + empty products list. Hidden
    folders, shortcut files, and the SONOS-duplicate `Sonos` folder
    (case variant of `SONOS`) are filtered out.
    """
    if not DRIVE_ROOT.is_dir():
        return []
    seed_by_folder = {b["folder"]: b for b in SEED_BRANDS}
    seed_by_lower  = {b["folder"].lower(): b for b in SEED_BRANDS}
    used_ids: set[str] = set()
    out: list[dict] = []
    for entry in sorted(DRIVE_ROOT.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        name = entry.name
        if name.startswith(".") or name.startswith("_") or name.lower() == "old":
            continue
        # Drive sometimes leaves shortcut "files" with .lnk extensions which
        # iterdir treats as files anyway, but belt + braces.
        if name.endswith(".lnk"):
            continue
        # Folder name matches a seed exactly — use the curated record.
        seed = seed_by_folder.get(name)
        if seed and seed["id"] not in used_ids:
            out.append(seed)
            used_ids.add(seed["id"])
            continue
        # Folder is a different-case variant of a seed (e.g. "Sonos" vs
        # "SONOS") — skip the duplicate.
        if name.lower() in seed_by_lower and seed_by_lower[name.lower()]["id"] in used_ids:
            continue
        # Auto-discover.
        brand_id = _slugify(name)
        if brand_id in used_ids:
            continue
        used_ids.add(brand_id)
        out.append({
            "folder":   name,
            "name":     name,
            "id":       brand_id,
            "products": [],
        })
    return out


# Live computed list — read once per scan invocation.
BRANDS: list[dict] = []

# Tokens we always want stripped from titles, regardless of position.
# Store names are kept — they help differentiate variants (DVX-Selfridges vs DVX-KaDeWe).
NOISE_TOKENS = {
    "compressed", "h264", "muted", "subtitles",
    "16x9", "9x16", "1x1",
    "us", "uk", "eu", "en",  # language / region tags
}
NOISE_PATTERNS = [
    re.compile(r"^\d{3,4}x\d{3,4}$"),                # 1920x1080, 1536x1006
    re.compile(r"^v\d+$", re.IGNORECASE),             # V2, V3
    re.compile(r"^\d{8}$"),                           # 20251215
    re.compile(r"^\(\d+\)$"),                         # (1), (2)
    re.compile(r"^\(?muted\)?$", re.IGNORECASE),      # (muted), muted
    re.compile(r"^\d+s$", re.IGNORECASE),             # 33S, 53S — duration tags
]


def is_noise(token: str) -> bool:
    if not token:
        return True
    if token.lower() in NOISE_TOKENS:
        return True
    for pat in NOISE_PATTERNS:
        if pat.match(token):
            return True
    return False


# ─────────────────────────────────────────────────────────────────────
# MP4 / MOV atom parser — pure stdlib, no ffprobe.
#
# Walks the atom tree (ISO BMFF) until it finds a `tkhd` (track header)
# atom with non-zero dimensions. tkhd contains width/height as 16.16
# fixed-point. Audio tracks have width/height = 0, so we skip those.
# A 90° / 270° rotation matrix swaps the displayed dimensions, so we
# detect that and swap.
# ─────────────────────────────────────────────────────────────────────

# Container atoms whose body is a list of child atoms (we recurse into
# these). Anything not in this set is treated as opaque and skipped.
_CONTAINER_ATOMS = {
    "moov", "trak", "mdia", "minf", "stbl",
    "edts", "mvex", "udta", "moof", "traf",
}


_PROBE_ATOMS = {"tkhd", "mvhd"}


def _iter_atoms(f, end: int, wanted: set[str]):
    """Yield (type, body) for atoms whose type is in `wanted`, anywhere under the current scope."""
    while f.tell() < end:
        header = f.read(8)
        if len(header) < 8:
            return
        size, atom_type = struct.unpack(">I4s", header)
        body_offset = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                return
            size = struct.unpack(">Q", ext)[0]
            body_offset = 16
        elif size == 0:
            size = end - (f.tell() - 8)

        atom_end = f.tell() - body_offset + size
        atom_type_str = atom_type.decode("ascii", errors="replace")

        if atom_type_str in _CONTAINER_ATOMS:
            yield from _iter_atoms(f, atom_end, wanted)
            f.seek(atom_end)
        elif atom_type_str in wanted:
            body = f.read(size - body_offset)
            yield (atom_type_str, body)
        else:
            f.seek(atom_end)


def _parse_tkhd(body: bytes) -> tuple[int, int] | None:
    """Read width/height from a tkhd body. Returns None on malformed input."""
    if len(body) < 4:
        return None
    version = body[0]
    # version(1) + flags(3) + (ctime + mtime + track_id + reserved + duration)
    if version == 0:
        offset = 4 + 4 + 4 + 4 + 4 + 4
    elif version == 1:
        offset = 4 + 8 + 8 + 4 + 4 + 8
    else:
        return None
    # reserved(8) + layer(2) + alt_group(2) + volume(2) + reserved(2) = 16
    offset += 16
    # Matrix (9 × 4 bytes = 36) — first 4 cells used for rotation detection.
    if len(body) < offset + 36 + 8:
        return None
    a, b, _u, c, d = struct.unpack(">5i", body[offset : offset + 20])
    offset += 36
    w_fixed, h_fixed = struct.unpack(">II", body[offset : offset + 8])
    width = w_fixed >> 16
    height = h_fixed >> 16
    # 90° / 270° rotation → swap the displayed dimensions.
    # Identity has a≈0x10000, d≈0x10000. Rotated has a==0 and (b or c) non-zero.
    if a == 0 and (b != 0 or c != 0):
        width, height = height, width
    return (width, height)


def _parse_mvhd(body: bytes) -> float | None:
    """Read overall movie duration in seconds from the mvhd body."""
    if len(body) < 4:
        return None
    version = body[0]
    # version(1) + flags(3) + ctime + mtime + timescale + duration
    if version == 0:
        if len(body) < 4 + 4 + 4 + 4 + 4:
            return None
        timescale = struct.unpack(">I", body[12:16])[0]
        duration = struct.unpack(">I", body[16:20])[0]
    elif version == 1:
        if len(body) < 4 + 8 + 8 + 4 + 8:
            return None
        timescale = struct.unpack(">I", body[20:24])[0]
        duration = struct.unpack(">Q", body[24:32])[0]
    else:
        return None
    if timescale == 0:
        return None
    return duration / timescale


def probe_mp4(path: Path) -> dict:
    """Return {width, height, durationSec} where extractable. Single file pass."""
    out: dict = {"width": None, "height": None, "durationSec": None}
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            for atom_type, body in _iter_atoms(f, size, _PROBE_ATOMS):
                if atom_type == "tkhd" and out["width"] is None:
                    dims = _parse_tkhd(body)
                    if dims and dims[0] > 0 and dims[1] > 0:
                        out["width"], out["height"] = dims
                elif atom_type == "mvhd" and out["durationSec"] is None:
                    secs = _parse_mvhd(body)
                    if secs and secs > 0:
                        out["durationSec"] = round(secs, 1)
                if all(v is not None for v in out.values()):
                    break
    except Exception:
        pass
    return out


def humanise(stem: str) -> str:
    """Turn a filename stem into a presentable title."""
    # Normalise separators (incl. attached parens like "Compressed(1)") then split.
    s = re.sub(r"\(\d+\)", "", stem)               # drop "(1)" etc.
    s = re.sub(r"[\-_]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    tokens = [t for t in s.split(" ") if not is_noise(t)]
    if not tokens:
        return stem

    # Title-case, keeping all-caps proper nouns (SONOS, DVX, FAQ) intact.
    titled = []
    for t in tokens:
        if t.isupper() and len(t) >= 3:
            titled.append(t)
        elif re.fullmatch(r"\d+", t):
            titled.append(t)
        else:
            titled.append(t[0].upper() + t[1:].lower() if len(t) > 1 else t.upper())
    return " ".join(titled)


def detect_product(filename: str, brand_products: list[str]) -> str | None:
    lower = filename.lower()
    for product in brand_products:
        token = product.lower().split()[0]
        if token in lower:
            return product
    return None


# ── v0.2.x: flag videos that can choke a screen ─────────────────────
# Two independent problems, both of which mean a clip needs re-encoding
# before it's safe to put on the fleet:
#   • resolution above 1080p — the legacy retail boxes can't hardware-
#     decode it, so it freezes / throws "format unknown".
#   • file too large — it won't download intact over a flaky store link
#     (a truncated cache then fails to play). loona-1 was 366 MB / 4K and
#     hit BOTH; loona-3, the same ad at 1080p / 49 MB, plays fine.
# Returns a list of reason tags ([] when the clip is screen-safe).
# Tolerant of missing metadata — Drive fills videoMediaMetadata only
# after it finishes processing an upload, so unknown dims are NOT flagged
# (better to under-warn than cry wolf on every just-uploaded clip).
MAX_SAFE_LONG_EDGE = 1920   # 1080p's long edge; above = undecodable on legacy
MAX_SAFE_SIZE_MB = 200      # above this rarely caches intact on flaky wifi


def video_heavy_reasons(width, height, size_mb) -> list[str]:
    reasons: list[str] = []
    try:
        if width and height:
            long_edge = max(int(width), int(height))
            if long_edge >= 3840:
                reasons.append("4k")
            elif long_edge > MAX_SAFE_LONG_EDGE:
                reasons.append("hires")
    except (TypeError, ValueError):
        pass
    try:
        if size_mb and float(size_mb) > MAX_SAFE_SIZE_MB:
            reasons.append("large")
    except (TypeError, ValueError):
        pass
    return reasons


# ── v0.2.14: still-image content ────────────────────────────────────
# Brand folders can hold stills (posters / packshots) alongside the MP4s.
# We sync them into the same library so an operator can push an image to a
# screen and have it show for a fixed dwell, exactly like a video. The
# player turns each still into a timed ExoPlayer item (setImageDurationMs),
# so the loop / group-sync / progress-bar machinery is reused unchanged.
#
# GIF is deliberately excluded — Media3's BitmapFactory image decoder
# doesn't support animated GIF, so one would never render on the fleet.
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXTS = (".mp4", ".mov")

# How long a still shows on screen, in seconds. Fed to the player's
# setImageDurationMs and to the server-side group-sync loop math, so it must
# be a real positive number. Overridable per-deploy; default 10 s.
try:
    IMAGE_DWELL_SEC = max(1, int(os.environ.get("SCREENS_IMAGE_DWELL_SEC", "10") or 10))
except ValueError:
    IMAGE_DWELL_SEC = 10

# Decoded-bitmap OOM guard for the legacy 1 GB boxes: a still whose long
# edge is above this (when the dimension is known) decodes to a very large
# Bitmap and is flagged "hires" so the CMS warns before it's pushed. A
# still doesn't stress the H.264 decoder the way a 4K clip does, so this is
# a memory guard, not the video ceiling.
MAX_SAFE_IMAGE_LONG_EDGE = 4096


def _media_kind(name: str) -> "str | None":
    """'video' | 'image' | None for a filename, decided by extension."""
    low = name.lower()
    if low.endswith(VIDEO_EXTS):
        return "video"
    if low.endswith(IMAGE_EXTS):
        return "image"
    return None


def image_heavy_reasons(width, height, size_mb) -> list[str]:
    """Still-image analogue of [video_heavy_reasons]. Flags stills that are
    risky to decode on a low-RAM box (by pixel dimensions when known) or
    unlikely to download intact (by file size)."""
    reasons: list[str] = []
    try:
        if width and height and max(int(width), int(height)) > MAX_SAFE_IMAGE_LONG_EDGE:
            reasons.append("hires")
    except (TypeError, ValueError):
        pass
    try:
        if size_mb and float(size_mb) > MAX_SAFE_SIZE_MB:
            reasons.append("large")
    except (TypeError, ValueError):
        pass
    return reasons


def _image_library_entry(brand: dict, idx: int, filename: str, media_url: str,
                         size_mb: float, width=None, height=None) -> dict:
    """Build a library.json entry for a still image. Mirrors the video
    entry shape so every downstream consumer (CMS, /api/state, player) can
    treat the two uniformly, with `type` as the discriminator and
    durationSec carrying the on-screen dwell."""
    return {
        "id":          f"{brand['id']}-{idx + 1}",
        "type":        "image",
        "title":       humanise(Path(filename).stem),
        "brand":       brand["name"],
        "product":     detect_product(Path(filename).stem, brand["products"]),
        "duration":    f"{IMAGE_DWELL_SEC // 60}:{IMAGE_DWELL_SEC % 60:02d}",
        "durationSec": IMAGE_DWELL_SEC,
        "screens":     (idx * 7 + 3) % 22,
        "sizeMb":      size_mb,
        "filename":    filename,
        "mediaUrl":    media_url,
        "width":       width,
        "height":      height,
        "heavy":       image_heavy_reasons(width, height, size_mb) or None,
    }


def collect_videos() -> list[dict]:
    out: list[dict] = []
    skipped_dirs = ("/old/", "/archive/", "/_old/", "/raw/")
    total = len(BRANDS)
    for idx, brand in enumerate(BRANDS, 1):
        # Machine-readable progress line. serve.py parses these to populate
        # the Drive Sync card's live progress display. Format:
        #   PROGRESS: <i>/<n> <brand-name>
        # Anything after PROGRESS is opaque label text.
        print(f"PROGRESS: {idx}/{total} {brand['name']}", flush=True)
        folder = DRIVE_ROOT / brand["folder"]
        if not folder.exists():
            print(f"[skip] {brand['folder']} — folder not on drive")
            continue
        files: list[Path] = []
        for ext in ("*.mp4", "*.mov", "*.jpg", "*.jpeg", "*.png", "*.webp"):
            files += list(folder.rglob(ext))
        files = [f for f in files if not any(s in str(f).lower().replace("\\", "/") for s in skipped_dirs)]
        files.sort(key=lambda p: (p.parent.name, p.name))

        for idx, f in enumerate(files):
            kind = _media_kind(f.name)
            if kind is None:
                continue
            size_mb = round(f.stat().st_size / (1024 * 1024), 1)
            # URL the dev server's /media route uses to stream this file.
            # Brand folder + filename are quoted so spaces/ampersands survive.
            media_url = (
                "/media/"
                + urllib.parse.quote(brand["folder"])
                + "/"
                + urllib.parse.quote(f.name)
            )
            if kind == "image":
                out.append(_image_library_entry(brand, idx, f.name, media_url, size_mb))
                continue
            stem = f.stem
            title = humanise(stem)
            product = detect_product(stem, brand["products"])
            video_id = f"{brand['id']}-{idx + 1}"
            # Synthetic but realistic counts for the "on N screens" badge.
            screens = (idx * 7 + 3) % 22
            probe = probe_mp4(f)
            duration_sec = probe["durationSec"]
            duration_label = (
                f"{int(duration_sec // 60)}:{int(duration_sec % 60):02d}"
                if duration_sec else None
            )
            out.append(
                {
                    "id": video_id,
                    "type": "video",
                    "title": title,
                    "brand": brand["name"],
                    "product": product,
                    "duration": duration_label or "—",
                    "durationSec": duration_sec,
                    "screens": screens,
                    "sizeMb": size_mb,
                    "filename": f.name,
                    "mediaUrl": media_url,
                    "width": probe["width"],
                    "height": probe["height"],
                    "heavy": video_heavy_reasons(
                        probe["width"], probe["height"], size_mb
                    ) or None,
                }
            )
    return out


def discover_brands_drive(root_id: str) -> list[dict]:
    """Drive-API equivalent of discover_brands().

    Lists direct subfolders of root_id and treats each as a brand. The
    `_drive_id` extra field is preserved so collect_videos_drive() can
    list files inside without a second lookup.
    """
    if drive_client is None:
        return []
    seed_by_folder = {b["folder"]: b for b in SEED_BRANDS}
    seed_by_lower  = {b["folder"].lower(): b for b in SEED_BRANDS}
    used_ids: set[str] = set()
    out: list[dict] = []
    folders = drive_client.list_subfolders(root_id)
    # Match the local mode's case-insensitive sort by name.
    folders.sort(key=lambda f: f["name"].lower())
    for folder in folders:
        name = folder["name"]
        if name.startswith(".") or name.startswith("_") or name.lower() == "old":
            continue
        seed = seed_by_folder.get(name)
        if seed and seed["id"] not in used_ids:
            out.append({**seed, "_drive_id": folder["id"]})
            used_ids.add(seed["id"])
            continue
        if name.lower() in seed_by_lower and seed_by_lower[name.lower()]["id"] in used_ids:
            continue
        brand_id = _slugify(name)
        if brand_id in used_ids:
            continue
        used_ids.add(brand_id)
        out.append({
            "folder":   name,
            "name":     name,
            "id":       brand_id,
            "products": [],
            "_drive_id": folder["id"],
        })
    return out


def _previous_positions() -> dict[tuple[str, str], int]:
    """{(brand id, Drive file id): N} for every "<brand id>-<N>" entry in
    the library.json on disk. collect_videos_drive sorts files with the
    same name by it, so a scan never swaps two same-named files' ids."""
    try:
        lib = json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[tuple[str, str], int] = {}
    for v in lib.get("videos") or []:
        url = v.get("mediaUrl") or ""
        brand_id, _, n = str(v.get("id") or "").rpartition("-")
        if not (brand_id and n.isdigit() and url.startswith("/media/")):
            continue
        drive_id = urllib.parse.unquote(url[len("/media/"):])
        if "/" not in drive_id:
            out[(brand_id, drive_id)] = int(n)
    return out


def collect_videos_drive() -> list[dict]:
    """Drive-API equivalent of collect_videos().

    Each brand record carries `_drive_id` from discover_brands_drive().
    For every MP4/MOV under that subtree we emit a library entry whose
    mediaUrl points at the Drive file ID — serve.py routes
    /media/<drive_file_id> through Drive's alt=media endpoint.

    No MP4 atom probe in cloud mode: width/height/duration are left null
    so we don't pay Drive egress for metadata. The CMS gracefully shows
    '—' for those fields when null.
    """
    if drive_client is None:
        return []
    out: list[dict] = []
    total = len(BRANDS)
    by_brand_id = {b["id"]: b for b in BRANDS}
    roots = {b["_drive_id"]: b["id"] for b in BRANDS if b.get("_drive_id")}

    # 18/12/2026: one Drive call per batch of folders, not per folder
    # (drive_client.walk_media_trees). A brand counts as done once its
    # whole tree is listed; the trees finish in no particular order.
    done = 0

    def _brand_done(brand_id: str) -> None:
        nonlocal done
        done += 1
        # PROGRESS: tag is parsed by serve.py to drive the Drive Sync card.
        print(f"PROGRESS: {done}/{total} {by_brand_id[brand_id]['name']}", flush=True)

    files_by_brand, failed = drive_client.walk_media_trees(roots, on_root_done=_brand_done)
    prev_pos = _previous_positions()

    for brand in BRANDS:
        if not brand.get("_drive_id"):
            continue
        if brand["id"] in failed:
            print(f"[skip] {brand['folder']} — Drive API error")
            continue
        files = files_by_brand.get(brand["id"], [])
        # Stable order so re-runs produce the same library.json. Ids are
        # positions in this order, so files with the same name keep the
        # order they had last scan, then the order the walk reached them.
        files.sort(key=lambda f: (
            f.get("name", "").lower(),
            prev_pos.get((brand["id"], f.get("id")), float("inf")),
            f.get("_walkRank", ()),
        ))

        for file_idx, f in enumerate(files):
            name = f.get("name", "")
            stem = Path(name).stem
            # Old / _old / archive / raw FOLDERS are already left out by
            # list_videos_recursive. Don't test the file name as well: a
            # substring check dropped every "Foldable", "Gold", "Cardholder",
            # "Bold" and "Archive"-frame video (Rio Beauty foot spa, Dec 2026).

            kind = _media_kind(name)
            if kind is None:
                continue
            try:
                size_mb = round(int(f.get("size", "0") or 0) / (1024 * 1024), 1)
            except ValueError:
                size_mb = 0.0
            # mediaUrl points at the Drive file ID. serve.py's
            # _serve_media detects that shape (no slash after /media/)
            # and routes to the Drive streaming path.
            media_url = "/media/" + urllib.parse.quote(f["id"])

            if kind == "image":
                # imageMediaMetadata rides along in the list response like
                # videoMediaMetadata — no extra egress. Absent until Drive
                # finishes processing an upload, so stay null-safe.
                imm = f.get("imageMediaMetadata") or {}
                out.append(_image_library_entry(
                    brand, file_idx, name, media_url, size_mb,
                    width=imm.get("width"), height=imm.get("height"),
                ))
                continue

            title = humanise(stem)
            product = detect_product(stem, brand["products"])
            video_id = f"{brand['id']}-{file_idx + 1}"
            screens = (file_idx * 7 + 3) % 22
            # v0.2.x: real dimensions + duration now ride along in the Drive
            # list response (videoMediaMetadata) — no extra egress. Absent
            # until Drive finishes processing an upload, so stay null-safe.
            vmm = f.get("videoMediaMetadata") or {}
            width = vmm.get("width")
            height = vmm.get("height")
            try:
                duration_sec = round(int(vmm["durationMillis"]) / 1000)
            except (KeyError, TypeError, ValueError):
                duration_sec = None
            duration_label = (
                f"{duration_sec // 60}:{duration_sec % 60:02d}"
                if duration_sec is not None else "—"
            )
            heavy = video_heavy_reasons(width, height, size_mb)
            out.append({
                "id":          video_id,
                "type":        "video",
                "title":       title,
                "brand":       brand["name"],
                "product":     product,
                "duration":    duration_label,
                "durationSec": duration_sec,
                "screens":     screens,
                "sizeMb":      size_mb,
                "filename":    name,
                "mediaUrl":    media_url,
                "width":       width,
                "height":      height,
                "heavy":       heavy or None,
                # Drive's checksum of this version of the file: serve.py only
                # serves a screen copy made from the same version.
                "md5":         f.get("md5Checksum"),
            })
    return out


# ── v0.1.46 Phase 1: broad-query whole-drive sweep ──────────────────
#
# The pre-v0.1.46 cloud path made ~one Drive API call per brand folder
# (discover_brands_drive) plus one per nested subfolder of each brand
# (list_videos_recursive). Sequential and slow — 70+ round-trips on a
# typical seven-brand fleet, each ~200-400 ms from Cloud Run.
#
# This rewrite uses Drive's `corpora=drive` query mode to pull every
# folder + video file in the entire shared drive in a single paginated
# sweep, then attaches each video to its brand via the `parents` chain
# client-side. Same library.json output shape; ~5-10× faster wall-clock.
#
# Falls back to the old per-folder walker when the brand-content folder
# isn't inside a shared drive (My Drive content has no driveId).


def _has_skipped_ancestor(
    file_obj: dict,
    folder_by_id: dict,
    stop_at: str,
    skipped_names: set[str],
) -> bool:
    """Walk `file_obj` upward via parents until we hit `stop_at`; if any
    folder name along the way matches `skipped_names` (case-insensitive),
    return True. Mirrors the per-folder skip logic the old recursive
    walker applied via `name in {"old", "_old", ...}`."""
    cur = (file_obj.get("parents") or [None])[0]
    depth = 0
    while cur and cur != stop_at and depth < 30:
        f = folder_by_id.get(cur)
        if not f:
            return False
        if f.get("name", "").lower() in skipped_names:
            return True
        cur = (f.get("parents") or [None])[0]
        depth += 1
    return False


def _classify_inventory(brands_id: str, inventory: list[dict]) -> list[dict]:
    """Pure-function classifier — turns a list of `{id, name, mimeType,
    parents, size, ...}` Drive records into a list of library.json
    video entries, and populates the module-global BRANDS along the
    way. Used by both the broad-query path and the v0.1.47 incremental-
    apply path (which feeds in a patched cached inventory).
    """
    folders = [f for f in inventory if f.get("mimeType") == "application/vnd.google-apps.folder"]
    files = [f for f in inventory if f.get("mimeType") != "application/vnd.google-apps.folder"]
    folder_by_id: dict[str, dict] = {f["id"]: f for f in folders}
    print(f"[classify] {len(folders)} folders + {len(files)} videos in inventory", flush=True)

    # Direct children of BRANDS_ID = brand folders.
    brand_folders = [
        f for f in folders
        if brands_id in (f.get("parents") or [])
        and not f["name"].startswith(("_", "."))
        and f["name"].lower() != "old"
    ]
    brand_folders.sort(key=lambda f: f["name"].lower())

    seed_by_folder = {b["folder"]: b for b in SEED_BRANDS}
    seed_by_lower = {b["folder"].lower(): b for b in SEED_BRANDS}
    used_ids: set[str] = set()
    folder_to_brand: dict[str, dict] = {}
    for folder in brand_folders:
        name = folder["name"]
        seed = seed_by_folder.get(name)
        if seed and seed["id"] not in used_ids:
            rec = {**seed, "_drive_id": folder["id"]}
        elif name.lower() in seed_by_lower and seed_by_lower[name.lower()]["id"] in used_ids:
            continue
        else:
            brand_id = _slugify(name)
            if brand_id in used_ids:
                continue
            rec = {"folder": name, "name": name, "id": brand_id, "products": [], "_drive_id": folder["id"]}
        used_ids.add(rec["id"])
        BRANDS.append(rec)
        folder_to_brand[folder["id"]] = rec

    # For each video, walk up via parents until we hit a known brand
    # folder (i.e. a direct child of BRANDS_ID). The first such match
    # is the brand. Videos outside the brand subtree get dropped.
    def brand_for(video: dict) -> dict | None:
        cur = (video.get("parents") or [None])[0]
        depth = 0
        while cur and depth < 30:
            if cur in folder_to_brand:
                return folder_to_brand[cur]
            f = folder_by_id.get(cur)
            if not f:
                return None
            cur = (f.get("parents") or [None])[0]
            depth += 1
        return None

    skipped_names = {"old", "_old", "archive", "raw"}
    # Stable order — same key as v1 path so the rolling sticky-flag
    # diff stays meaningful: brand folder, then filename.
    files.sort(key=lambda v: (v.get("name", "").lower()))

    per_brand_count: dict[str, int] = {}
    out: list[dict] = []
    total = len(BRANDS)
    # Emit a single PROGRESS line per brand so serve.py's UI updates.
    # We don't have per-folder progress here — the whole inventory is
    # already in memory.
    for idx, brand in enumerate(BRANDS, 1):
        print(f"PROGRESS: {idx}/{total} {brand['name']}", flush=True)
    for vf in files:
        name = vf.get("name", "")
        kind = _media_kind(name)
        if kind is None:
            continue
        brand_rec = brand_for(vf)
        if not brand_rec:
            continue
        if _has_skipped_ancestor(vf, folder_by_id, brand_rec["_drive_id"], skipped_names):
            continue
        try:
            size_mb = round(int(vf.get("size", "0") or 0) / (1024 * 1024), 1)
        except ValueError:
            size_mb = 0.0
        file_idx = per_brand_count.get(brand_rec["id"], 0)
        per_brand_count[brand_rec["id"]] = file_idx + 1
        media_url = "/media/" + urllib.parse.quote(vf["id"])
        if kind == "image":
            # Broad-query inventory stays lean (no imageMediaMetadata), so
            # dimensions are unknown here — same as videos on this path.
            out.append(_image_library_entry(brand_rec, file_idx, name, media_url, size_mb))
            continue
        screens = (file_idx * 7 + 3) % 22
        title = humanise(Path(name).stem)
        product = detect_product(Path(name).stem, brand_rec["products"])
        out.append({
            "id":          f"{brand_rec['id']}-{file_idx + 1}",
            "type":        "video",
            "title":       title,
            "brand":       brand_rec["name"],
            "product":     product,
            "duration":    "—",
            "durationSec": None,
            "screens":     screens,
            "sizeMb":      size_mb,
            "filename":    name,
            "mediaUrl":    media_url,
            "width":       None,
            "height":      None,
            "md5":         vf.get("md5Checksum"),
        })
    return out


def collect_videos_drive_v2(brands_id: str) -> tuple[list[dict] | None, list[dict] | None]:
    """v0.1.46 broad-query entry point. Resolves the shared-drive id,
    pulls the full inventory in one paginated sweep, classifies. Returns
    `(videos, inventory)` so the caller can persist the raw inventory
    for the v0.1.47 incremental-apply path. Returns `(None, None)` when
    the content isn't in a shared drive OR when the broad-query API
    refuses our access — caller falls back to the v1 recursive walker.
    """
    if drive_client is None:
        return (None, None)
    drive_id = drive_client.get_parent_drive_id(brands_id)
    if not drive_id:
        print("[broad-query] brand folder isn't in a shared drive — falling back to recursive walk", flush=True)
        return (None, None)
    print(f"[broad-query] fetching whole-drive inventory for drive {drive_id}", flush=True)
    # v0.1.55: the broad query uses corpora='drive', which Drive only
    # honours when the service account is a *member* of the shared
    # drive — not just granted Viewer on the brand-content folder.
    # When the SA only has folder-level access, this 403s with
    # `teamDriveMembershipRequired`. Catch it cleanly and fall back to
    # the v1 recursive walker, which works with folder permissions.
    try:
        inventory = drive_client.list_drive_inventory(drive_id)
    except Exception as e:
        msg = str(e).lower()
        if "teamdrivemembershiprequired" in msg or "403" in msg:
            print(
                "[broad-query] Drive returned 403 'teamDriveMembershipRequired' — the "
                "service account isn't a member of the shared drive. "
                "Using the batched folder walk instead, which works with "
                "folder-level Viewer access.",
                flush=True,
            )
        else:
            print(f"[broad-query] list_drive_inventory failed ({e}); falling back to recursive walker", flush=True)
        return (None, None)
    videos = _classify_inventory(brands_id, inventory)
    return (videos, inventory)


# ── v0.1.47 Phase 3: incremental change apply ───────────────────────
#
# After every successful full scan we persist the inventory list to
# `drive_inventory_snapshot.json`. On a subsequent scan where
# `changes.list` returns a manageable number of file IDs, we can skip
# the broad query entirely:
#
#   1. Concurrently `files.get` metadata for every changed ID.
#   2. Drop removed/trashed/inaccessible IDs from the snapshot.
#   3. Upsert metadata for the rest.
#   4. Re-classify against the patched snapshot.
#
# Cost scales with `num_changes`, not `inventory_size`. A typical
# "uploaded one new video" day becomes 1 changes.list + 1 files.get
# round-trip instead of a 1-3 s broad sweep.
#
# Anything that fails along the way (snapshot missing, drive id
# mismatch, too many changes, parallel fetch error) falls through to
# the broad-query rebuild. Belt-and-braces — the fast path is purely
# an optimization on top of the v0.1.46 baseline.


def _load_inventory_snapshot() -> tuple[str | None, list[dict] | None]:
    """Read the persisted inventory snapshot. Returns (driveId,
    inventory) or (None, None) if absent / unreadable."""
    if not INVENTORY_SNAPSHOT_PATH.is_file():
        return (None, None)
    try:
        data = json.loads(INVENTORY_SNAPSHOT_PATH.read_text(encoding="utf-8"))
        items = data.get("items")
        if not isinstance(items, list):
            return (None, None)
        return (data.get("driveId"), items)
    except Exception as e:
        print(f"[snapshot] couldn't read snapshot: {e}", flush=True)
        return (None, None)


def _save_inventory_snapshot(drive_id: str, inventory: list[dict]) -> None:
    """Atomic write of the inventory snapshot. Trims to just the
    fields the incremental-apply path needs so the file stays small
    (~100-300 KB for a few-thousand-file drive)."""
    try:
        trimmed = [
            {
                "id":           f.get("id"),
                "name":         f.get("name"),
                "mimeType":     f.get("mimeType"),
                "parents":      f.get("parents"),
                "size":         f.get("size"),
                "modifiedTime": f.get("modifiedTime"),
            }
            for f in inventory
            if f.get("id")
        ]
        INVENTORY_SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = INVENTORY_SNAPSHOT_PATH.with_suffix(INVENTORY_SNAPSHOT_PATH.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"driveId": drive_id, "items": trimmed}, indent=2),
            encoding="utf-8",
        )
        tmp.replace(INVENTORY_SNAPSHOT_PATH)
    except Exception as e:
        print(f"[snapshot] couldn't write snapshot: {e}", flush=True)


def try_incremental_apply(
    brands_id: str,
    drive_id: str,
    changes: list[dict],
) -> tuple[list[dict] | None, list[dict] | None]:
    """Attempt the v0.1.47 fast path: patch the cached snapshot with
    the changed file IDs and reclassify. Returns `(videos, patched_inventory)`
    on success, `(None, None)` if we should fall through to broad query.
    """
    if drive_client is None or not changes:
        return (None, None)
    if len(changes) > INCREMENTAL_CHANGE_THRESHOLD:
        print(f"[incremental] {len(changes)} changes > threshold {INCREMENTAL_CHANGE_THRESHOLD} — falling through to broad query", flush=True)
        return (None, None)
    cached_drive, cached_inventory = _load_inventory_snapshot()
    if cached_drive != drive_id or not cached_inventory:
        print("[incremental] snapshot missing or drive mismatch — falling through to broad query", flush=True)
        return (None, None)

    # Fetch metadata for everything that changed, in parallel. We
    # need this regardless of `removed=True` because Drive sometimes
    # flips removed→reachable when an ACL changes back.
    changed_ids = [c["fileId"] for c in changes]
    print(f"[incremental] fetching metadata for {len(changed_ids)} changed file(s) in parallel", flush=True)
    try:
        metadata = drive_client.fetch_files_metadata(changed_ids)
    except Exception as e:
        print(f"[incremental] parallel metadata fetch failed ({e}); falling through to broad query", flush=True)
        return (None, None)

    # Patch the snapshot. Build an id-keyed index of the current
    # inventory, then apply additions/removals/updates in place.
    by_id: dict[str, dict] = {f["id"]: f for f in cached_inventory if f.get("id")}
    removed_count = 0
    added_count = 0
    updated_count = 0
    for fid in changed_ids:
        meta = metadata.get(fid)
        if meta is None:
            # Inaccessible (deleted, trashed, ACL lost). Drop if present.
            if fid in by_id:
                del by_id[fid]
                removed_count += 1
            continue
        # We only track folders + playable media files (video OR still
        # image) in the snapshot. If a changed file is something else (a
        # .txt, a PDF, etc.), skip the upsert — the broad-query inventory
        # wouldn't have included it either.
        mt = meta.get("mimeType", "")
        name = (meta.get("name") or "").lower()
        is_folder = mt == "application/vnd.google-apps.folder"
        is_video = ("video/" in mt) or name.endswith(VIDEO_EXTS)
        is_image = ("image/" in mt) or name.endswith(IMAGE_EXTS)
        if not (is_folder or is_video or is_image):
            if fid in by_id:
                del by_id[fid]
                removed_count += 1
            continue
        if fid in by_id:
            updated_count += 1
        else:
            added_count += 1
        by_id[fid] = meta

    patched = list(by_id.values())
    print(
        f"[incremental] snapshot patched — +{added_count} added, "
        f"~{updated_count} updated, -{removed_count} removed; "
        f"new size {len(patched)} items",
        flush=True,
    )
    videos = _classify_inventory(brands_id, patched)
    return (videos, patched)


def _load_token() -> tuple[str | None, str | None]:
    """Read the persisted change-token. Returns (driveId, token) or
    (None, None) if absent / unreadable."""
    if not DRIVE_TOKEN_PATH.is_file():
        return (None, None)
    try:
        data = json.loads(DRIVE_TOKEN_PATH.read_text(encoding="utf-8"))
        return (data.get("driveId"), data.get("token"))
    except Exception as e:
        print(f"[token] couldn't read token file: {e}", flush=True)
        return (None, None)


def _save_token(drive_id: str, token: str) -> None:
    """Atomic write of {driveId, token} to the cursor file."""
    try:
        DRIVE_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = DRIVE_TOKEN_PATH.with_suffix(DRIVE_TOKEN_PATH.suffix + ".tmp")
        tmp.write_text(json.dumps({"driveId": drive_id, "token": token}, indent=2), encoding="utf-8")
        tmp.replace(DRIVE_TOKEN_PATH)
    except Exception as e:
        print(f"[token] couldn't write token file: {e}", flush=True)


_FOLDER_MIME = "application/vnd.google-apps.folder"


def _library_media_ids() -> set[str]:
    """Drive file ids the current library.json lists (mediaUrl
    "/media/<id>"). Empty when there's no library yet."""
    try:
        lib = json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
    except Exception:
        return set()
    out: set[str] = set()
    for v in lib.get("videos") or []:
        url = v.get("mediaUrl") or ""
        if url.startswith("/media/") and "/" not in url[len("/media/"):]:
            out.add(urllib.parse.unquote(url[len("/media/"):]))
    return out


def _change_matters(change: dict, listed_ids: set[str]) -> bool:
    """Whether one Drive change could alter the library: a video, still or
    folder was added, edited, moved, renamed or trashed, or a file the
    library lists is gone. A removal carries no file details, so it only
    counts when the library lists that file (a deleted brand folder is
    caught by the daily full scan)."""
    mt = change.get("mimeType") or ""
    name = (change.get("name") or "").lower()
    if change.get("removed") or not (mt or name):
        return change.get("fileId") in listed_ids
    return (mt == _FOLDER_MIME or mt.startswith("video/") or mt.startswith("image/")
            or name.endswith(VIDEO_EXTS) or name.endswith(IMAGE_EXTS))


def _file_key(media_url: str) -> str:
    """A short, permanent key for a library file: its Drive file id when the
    mediaUrl is /media/<drive id>, else a hash of the local path."""
    m = re.match(r"^/media/([^/?#]+)$", media_url or "")
    if m:
        return urllib.parse.unquote(m.group(1))
    return hashlib.sha1((media_url or "").encode("utf-8")).hexdigest()[:12]


def _stable_ids(videos: list[dict], prev_videos: list[dict],
                reserved: set[str] | None = None) -> list[dict]:
    """Keep each file's library id from one scan to the next.

    Ids used to be <brand>-<n> by position in the folder, so adding or
    renaming one file renumbered the rest of the brand. Screens save the id
    with each playlist item and players cache videos by id, so a renumber
    made an add silently do nothing, or play the wrong video (Flexispot
    Portago on PH.GD2, Dec 2026).

    A file seen before keeps the id it had, matched by mediaUrl (which holds
    its Drive file id). A new file gets <brand>-<Drive file id>, which no
    other file can ever have, so an id is never handed to a different file.
    `reserved` holds ids already used elsewhere in the library (other brands
    on a single-folder refresh)."""
    taken: set[str] = set(reserved or ())
    taken.update(v["id"] for v in prev_videos
                 if v.get("id") and (v.get("mediaUrl") or "").startswith("/uploaded/"))
    prev_by_url: dict[str, str] = {}
    for v in prev_videos:
        url, vid = v.get("mediaUrl"), v.get("id")
        if url and vid and not url.startswith("/uploaded/"):
            prev_by_url.setdefault(url, vid)
    # Known files first, so a new file can't take an id a known one keeps.
    fresh: list[dict] = []
    for v in videos:
        kept = prev_by_url.get(v.get("mediaUrl") or "")
        if kept and kept not in taken:
            v["id"] = kept
            taken.add(kept)
        else:
            fresh.append(v)
    for v in fresh:
        brand_part = (v.get("id") or "").rsplit("-", 1)[0] or "video"
        base = f"{brand_part}-{_file_key(v.get('mediaUrl') or '')}"
        cand, n = base, 2
        while cand in taken:
            cand, n = f"{base}-{n}", n + 1
        v["id"] = cand
        taken.add(cand)
    return videos


def _keep_uploads(library: dict) -> dict:
    """Carry the CMS's own uploads (mediaUrl "/uploaded/...") over from the
    library.json on disk into a freshly scanned library, with their brand
    records. A Drive scan only knows Drive files, so writing its result as
    it stood used to drop every video uploaded through the CMS (Holt B6).
    Re-reads the file just before the write so an upload saved while the
    scan ran isn't lost either."""
    try:
        on_disk = json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
    except Exception:
        return library
    videos = [v for v in library.get("videos") or []
              if not (v.get("mediaUrl") or "").startswith("/uploaded/")]
    brands = list(library.get("brands") or [])
    uploads = [v for v in on_disk.get("videos") or []
               if (v.get("mediaUrl") or "").startswith("/uploaded/")]
    if not uploads:
        return {**library, "videos": videos}
    known = {(b.get(k) or "").lower() for b in brands for k in ("id", "name")}
    old_brands = {(b.get("id") or "").lower(): b for b in on_disk.get("brands") or []}
    for v in uploads:
        b = (v.get("brand") or "").strip()
        if b and b.lower() not in known:
            brands.append(old_brands.get(b.lower())
                          or {"id": b, "name": b.replace("-", " ").title(), "videos": 0, "products": []})
            known.add(b.lower())
    brands.sort(key=lambda r: (r.get("name") or "").lower())
    print(f"Kept {len(uploads)} CMS upload(s) from the previous library.json", flush=True)
    return {**library, "brands": brands, "videos": videos + uploads}


def _scan_single_brand(only_brand: str, cloud_mode: bool, sticky_flags: dict) -> None:
    """v0.1.68: re-scan ONE brand folder and merge it into the existing
    library.json, leaving every other brand untouched. Backs the CMS
    'Refresh this folder' action so an operator who dropped a file into a
    single brand doesn't pay for (or wait on) a full-tree scan.

    The global BRANDS is scoped to the one brand here, so the brand list
    is rebuilt by merging with the previous library.json rather than
    taken from BRANDS."""
    prev_videos: list[dict] = []
    prev_brands: list[dict] = []
    if LIBRARY_JSON.is_file():
        try:
            prev = json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
            prev_videos = prev.get("videos") or []
            prev_brands = prev.get("brands") or []
        except Exception as e:
            print(f"[folder] couldn't read existing library.json: {e}", flush=True)

    all_brands = discover_brands_drive(DRIVE_BRANDS_FOLDER_ID) if cloud_mode else discover_brands()
    key = only_brand.strip().lower()
    target = next(
        (b for b in all_brands if b["name"].lower() == key or b["id"].lower() == key),
        None,
    )
    if target is None:
        print(f"[folder] brand '{only_brand}' not found among {len(all_brands)} folder(s) — nothing to do", flush=True)
        return

    BRANDS.clear()
    BRANDS.append(target)
    new_videos = collect_videos_drive() if cloud_mode else collect_videos()
    print(f"[folder] re-scanned '{target['name']}': {len(new_videos)} video(s)", flush=True)
    other_videos = [v for v in prev_videos if v.get("brand") != target["name"]]
    _stable_ids(new_videos, prev_videos, reserved={v["id"] for v in other_videos if v.get("id")})

    # Re-apply per-video sticky flags (defaultUnmute, etc.).
    if sticky_flags:
        for v in new_videos:
            kept = sticky_flags.get(v.get("id"))
            if kept:
                for k, val in kept.items():
                    v[k] = val

    # Merge: drop this brand's old videos, keep everyone else's.
    merged_videos = other_videos + new_videos

    # Brand records: keep others, refresh this one's count (drop if empty).
    other_brands = [
        b for b in prev_brands
        if (b.get("name") or "").lower() != target["name"].lower()
    ]
    if new_videos:
        other_brands.append({
            "id": target["id"],
            "name": target["name"],
            "videos": len(new_videos),
            "products": target.get("products", []),
        })
    merged_brands = sorted(other_brands, key=lambda b: (b.get("name") or "").lower())

    library = _keep_uploads({"brands": merged_brands, "videos": merged_videos})
    LIBRARY_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIBRARY_JSON.with_suffix(LIBRARY_JSON.suffix + ".tmp")
    tmp.write_text(json.dumps(library, indent=2), encoding="utf-8")
    tmp.replace(LIBRARY_JSON)
    print(f"[folder] merged '{target['name']}' — library now {len(library['videos'])} video(s) across {len(library['brands'])} brand(s)", flush=True)


def main():
    # Replace the placeholder list with real folder discovery on every run.
    BRANDS.clear()

    # Preserve per-video flags the CMS may have set on a prior scan
    # (e.g. defaultUnmute, set via PATCH /api/library/videos/<id>).
    # Without this, the next scan-videos.py run wipes user choices.
    sticky_flags: dict[str, dict] = {}
    prev_videos: list[dict] = []   # for _stable_ids: each file keeps its id
    if LIBRARY_JSON.is_file():
        try:
            prev = json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
            prev_videos = prev.get("videos") or []
            for v in prev_videos:
                vid = v.get("id")
                if not vid:
                    continue
                kept: dict = {}
                if v.get("defaultUnmute"):
                    kept["defaultUnmute"] = True
                if kept:
                    sticky_flags[vid] = kept
        except Exception as e:
            print(f"Couldn't read previous library.json for sticky flags: {e}", flush=True)

    cloud_mode = bool(DRIVE_BRANDS_FOLDER_ID and drive_client and drive_client.is_configured())

    # v0.1.68: single-folder refresh. When SCREENS_SCAN_ONLY_BRAND is set
    # (CMS "Refresh this folder"), re-scan just that brand and merge —
    # skip the full-tree walk + change-token logic entirely.
    only_brand = (os.environ.get("SCREENS_SCAN_ONLY_BRAND") or "").strip()
    if only_brand:
        print(f"Single-folder refresh: '{only_brand}' (cloud={cloud_mode})", flush=True)
        _scan_single_brand(only_brand, cloud_mode, sticky_flags)
        return

    if cloud_mode:
        print(f"Cloud mode: scanning Drive folder {DRIVE_BRANDS_FOLDER_ID}", flush=True)
        # v0.1.46 Phase 2: change-token short-circuit. If we already
        # have a cursor AND the resolved drive id matches what's
        # persisted AND Drive reports zero changes since the cursor,
        # skip the scan entirely. `library.json` stays as-is — the
        # last successful scan's output is still authoritative.
        force_full = os.environ.get("SCREENS_FORCE_FULL_SCAN") == "1"
        try:
            drive_id_for_token = drive_client.get_parent_drive_id(DRIVE_BRANDS_FOLDER_ID)
        except Exception as e:
            drive_id_for_token = None
            print(f"[token] couldn't resolve drive id: {e}", flush=True)
        cached_drive, cached_token = _load_token()
        # v0.1.47: hold onto the changes list (not just count) so the
        # incremental-apply path below can use it. None means "we
        # didn't run changes.list" (forced full, or no cursor yet).
        changes_to_apply: list[dict] | None = None
        if (
            not force_full
            and drive_id_for_token
            and cached_drive == drive_id_for_token
            and cached_token
        ):
            try:
                changes, next_token = drive_client.changes_since(
                    drive_id_for_token, cached_token,
                )
                if not changes:
                    print("[token] no Drive changes since last cursor — skipping full scan", flush=True)
                    # Persist the same token explicitly so the next call
                    # starts from the same anchor; cheap and avoids any
                    # weird "token expired" edge cases later.
                    _save_token(drive_id_for_token, next_token)
                    return
                # The cursor covers the whole shared drive, so most changes
                # are documents and spreadsheets nowhere near Brand Content.
                # The CMS checks every few minutes, so only re-scan when a
                # video, still or folder changed (or a listed file went).
                listed = _library_media_ids()
                if not any(_change_matters(c, listed) for c in changes):
                    print(f"[token] {len(changes)} change(s) since last cursor, none to a video, still "
                          "or folder — skipping full scan", flush=True)
                    _save_token(drive_id_for_token, next_token)
                    return
                print(f"[token] {len(changes)} change(s) since last scan", flush=True)
                changes_to_apply = changes
            except Exception as e:
                print(f"[token] changes.list failed ({e}); falling through to full scan", flush=True)

        # v0.1.47 Phase 3: incremental apply when we have a usable
        # change list. Patches the cached inventory in place via
        # parallel files.get for the changed IDs only. Falls through
        # to the broad query on any failure or when too many changes
        # have piled up to make this worthwhile.
        videos: list[dict] | None = None
        used_inventory: list[dict] | None = None
        if changes_to_apply and drive_id_for_token:
            videos, used_inventory = try_incremental_apply(
                DRIVE_BRANDS_FOLDER_ID, drive_id_for_token, changes_to_apply,
            )
            if videos is not None:
                print(f"[incremental] fast path succeeded — {len(videos)} videos via patched snapshot", flush=True)

        # Broad-query rebuild path. Used when there's no cached
        # snapshot, the changes list is too big, or the incremental
        # apply opted out.
        if videos is None:
            videos, used_inventory = collect_videos_drive_v2(DRIVE_BRANDS_FOLDER_ID)
            if videos is None:
                print("[broad-query] falling back to the batched folder walk", flush=True)
                BRANDS.extend(discover_brands_drive(DRIVE_BRANDS_FOLDER_ID))
                print(f"Discovered {len(BRANDS)} brand folders via Drive API")
                videos = collect_videos_drive()
                # Legacy walker doesn't build an inventory — leave
                # used_inventory as None so we skip snapshot save.
            else:
                print(f"Discovered {len(BRANDS)} brand folders via broad-query inventory")

        # v0.1.47: persist the inventory snapshot so the next scan's
        # incremental-apply path can reuse it. Only when we have one
        # (the legacy recursive walker doesn't build one).
        if drive_id_for_token and used_inventory is not None:
            _save_inventory_snapshot(drive_id_for_token, used_inventory)

        # After a successful scan, capture a fresh cursor pointing at
        # "now" so the next tick can short-circuit if nothing changes
        # in the meantime.
        if drive_id_for_token:
            try:
                fresh_token = drive_client.get_start_page_token(drive_id_for_token)
                _save_token(drive_id_for_token, fresh_token)
                print(f"[token] persisted new start-page-token for drive {drive_id_for_token}", flush=True)
            except Exception as e:
                print(f"[token] couldn't fetch start-page-token: {e}", flush=True)
    else:
        BRANDS.extend(discover_brands())
        print(f"Discovered {len(BRANDS)} brand folders under {DRIVE_ROOT}")
        videos = collect_videos()
    print(f"Collected {len(videos)} videos across {len({v['brand'] for v in videos})} brands")
    _stable_ids(videos, prev_videos)

    # Re-apply the sticky flags from the previous scan.
    if sticky_flags:
        preserved = 0
        for v in videos:
            kept = sticky_flags.get(v.get("id"))
            if kept:
                for key, val in kept.items():
                    v[key] = val
                preserved += 1
        print(f"Preserved {preserved} per-video flag(s) from previous library.json")

    # Library JSON for serve.py /api/library — read by the CMS (useLibrary)
    # and by the player's staff overlay. Brands are listed alphabetically by
    # display name (case-insensitive); both clients show them in this order.
    brand_records = []
    for b in sorted(BRANDS, key=lambda x: x["name"].lower()):
        count = sum(1 for v in videos if v["brand"] == b["name"])
        if count == 0:
            continue
        brand_records.append({
            "id": b["id"],
            "name": b["name"],
            "videos": count,
            "products": b["products"],
        })
    library = _keep_uploads({"brands": brand_records, "videos": videos})
    # Atomic write: stage to a temp file in the same dir, then rename.
    # On gcsfuse this is a copy + delete (not POSIX-atomic) but
    # crucially a partial-write reader sees the *old* library.json,
    # not a half-written one. Important for the CMS poller that hits
    # /api/library every 10s.
    LIBRARY_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIBRARY_JSON.with_suffix(LIBRARY_JSON.suffix + ".tmp")
    tmp.write_text(json.dumps(library, indent=2), encoding="utf-8")
    tmp.replace(LIBRARY_JSON)
    print(f"Wrote {LIBRARY_JSON}")


if __name__ == "__main__":
    main()
