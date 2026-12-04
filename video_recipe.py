"""The shared Smartech Screens video recipe, and the upload compressor that uses it.

One set of encode settings for every compressor (the Brand Asset Manager's
cloud compressor and desktop app, and this server's uploads), so a video comes
out the same wherever it is made.

Why it exists: the older Allwinner boxes stall on the clip that follows a
change of video size (Selfridges H8, 3 Dec 2026: a square clip next to a 16:9
one froze for minutes every loop). So every video must come out exactly
1920x1080, or 1080x1920 when the picture is taller than wide: scaled to fit and
padded with black, never cropped. Cropping black bars (what the old HandBrake
preset did) is what made the odd sizes in the first place.

Where the recipe comes from, in order:
  1. the cloud compressor's GET /recipe (cached for an hour), when
     SCREENS_VIDEO_COMPRESSOR_URL and SCREENS_VIDEO_COMPRESSOR_KEY are set;
  2. video-recipe.json next to this file, a vendored copy of the one in the
     Brand Asset Manager repo (server/video-service/video-recipe.json).

How an upload is compressed (compress_for_fleet):
  - the frame follows the picture (taller than wide = portrait), unless the
    caller forces an orientation: a splash upload passes its slot's;
  - it already passes the recipe's check (size, format, frame rate, the
    average-bitrate cap): kept exactly as uploaded;
  - only "not web-optimised": repacked losslessly (moov to the front);
  - otherwise the cloud compressor encodes it; if that's not configured or
    fails, this server's ffmpeg runs the same recipe;
  - every result is checked against the recipe, and one that fails is not
    used: the original upload is kept. Any failure keeps the original.

Stdlib only. serve.py wraps compress_for_fleet() with its one-at-a-time lock.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

VENDORED_RECIPE_PATH = Path(__file__).resolve().parent / "video-recipe.json"


# --- the recipe ---------------------------------------------------------------

def valid_recipe(r) -> bool:
    """Enough shape to build a command and run the check."""
    try:
        frames = r["frames"]
        for key in ("landscape", "portrait"):
            w, h = frames[key]
            if not (isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0):
                return False
        args = r["ffmpegArgs"]
        if not (isinstance(args, list) and args and all(isinstance(a, str) for a in args)):
            return False
        c = r["check"]
        return isinstance(c, dict) and isinstance(c.get("sizes"), list) and bool(c.get("codec"))
    except (KeyError, TypeError, ValueError):
        return False


def load_vendored(path: Path = VENDORED_RECIPE_PATH) -> dict:
    r = json.loads(Path(path).read_text(encoding="utf-8"))
    if not valid_recipe(r):
        raise ValueError(f"{path.name} is not a usable video recipe")
    return r


class RecipeSource:
    """The cloud compressor's recipe when it can be had, else the vendored copy.
    A good cloud recipe is cached for `ttl` seconds; after a failed fetch the
    vendored copy is used for `retry_after` seconds before asking again."""

    def __init__(self, cloud=None, ttl: float = 3600, retry_after: float = 300,
                 vendored_path: Path = VENDORED_RECIPE_PATH, clock=time.time):
        self._cloud = cloud
        self._ttl = ttl
        self._retry_after = retry_after
        self._vendored_path = vendored_path
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: dict | None = None
        self._cached_at = 0.0
        self._failed_at: float | None = None
        self._vendored: dict | None = None

    def get(self) -> tuple[dict, str]:
        """(recipe, where it came from: "cloud" or "vendored")."""
        with self._lock:
            now = self._clock()
            if self._cloud is not None:
                if self._cached is not None and now - self._cached_at < self._ttl:
                    return self._cached, "cloud"
                if self._failed_at is None or now - self._failed_at >= self._retry_after:
                    try:
                        r = self._cloud.recipe()
                        if not valid_recipe(r):
                            raise ValueError("the cloud recipe is missing fields")
                        self._cached, self._cached_at, self._failed_at = r, now, None
                        return r, "cloud"
                    except Exception as exc:  # noqa: BLE001 - any failure means use the copy
                        self._failed_at = now
                        print(f"[compress] couldn't fetch the cloud recipe ({type(exc).__name__}: "
                              f"{_short(exc)}); using the vendored copy", file=sys.stderr)
                elif self._cached is not None:
                    # A recent fetch failed but an older good copy is still better
                    # than the vendored one: it's what the cloud last said.
                    return self._cached, "cloud"
            if self._vendored is None:
                self._vendored = load_vendored(self._vendored_path)
            return self._vendored, "vendored"


# --- facts about a video ------------------------------------------------------

def _fps(s: dict) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = str(s.get(key) or "0/1").partition("/")
        try:
            n, d = float(num), float(den or 1)
            if n and d:
                return n / d
        except ValueError:
            pass
    return 0.0


def _rotation(s: dict) -> int:
    for sd in s.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(float(sd["rotation"]))
            except (TypeError, ValueError):
                pass
    try:
        return int((s.get("tags") or {}).get("rotate") or 0)
    except ValueError:
        return 0


def top_atoms(path, limit: int = 12) -> list[str]:
    """Order of the top-level MP4/MOV boxes, to see whether moov comes first."""
    order: list[str] = []
    try:
        with open(path, "rb") as f:
            while len(order) < limit:
                h = f.read(8)
                if len(h) < 8:
                    break
                size, kind = struct.unpack(">I4s", h)
                if size == 1:
                    size = struct.unpack(">Q", f.read(8))[0]
                    f.seek(size - 16, 1)
                elif size == 0:
                    order.append(kind.decode("latin-1"))
                    break
                else:
                    f.seek(size - 8, 1)
                order.append(kind.decode("latin-1"))
    except (OSError, struct.error):
        pass
    return order


def probe(path, ffprobe: str = "ffprobe", input_opts=(), timeout: float = 60) -> dict | None:
    """Facts about the first video stream, or None if it can't be read.
    `input_opts` go before the input (e.g. `-headers` for a URL source)."""
    try:
        res = subprocess.run(
            [ffprobe, "-v", "error", *input_opts, "-select_streams", "v:0", "-show_streams",
             "-show_format", "-of", "json", str(path)], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    try:
        info = json.loads(res.stdout or b"{}")
    except ValueError:
        return None
    streams = info.get("streams") or []
    if not streams:
        return None
    s = streams[0]
    w, h = int(s.get("width") or 0), int(s.get("height") or 0)
    if not (w and h):
        return None
    rot = _rotation(s)
    dw, dh = (h, w) if abs(rot) % 180 == 90 else (w, h)
    fmt = info.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except ValueError:
        duration = 0.0
    # Average bitrate of the whole file (format), else of the video stream.
    kbps = 0
    for raw in (fmt.get("bit_rate"), s.get("bit_rate")):
        try:
            kbps = round(int(raw) / 1000)
        except (TypeError, ValueError):
            continue
        if kbps:
            break
    return {
        "codec": s.get("codec_name"), "profile": s.get("profile"), "level": s.get("level") or 0,
        "pixFmt": s.get("pix_fmt"), "width": w, "height": h, "displayWidth": dw, "displayHeight": dh,
        "sar": s.get("sample_aspect_ratio") or "1:1", "fps": _fps(s), "rotation": rot,
        "duration": duration, "kbps": kbps,
    }


ORIENTATIONS = ("landscape", "portrait")


def frame_for(facts: dict, recipe: dict, orientation: str | None = None) -> tuple[int, int]:
    """The portrait frame when the displayed picture is taller than wide (with
    non-square pixels taken into account), else the landscape frame.
    `orientation` ("landscape"/"portrait") forces it, e.g. for a splash slot."""
    if orientation in ORIENTATIONS:
        w, h = recipe["frames"][orientation]
        return int(w), int(h)
    num, _, den = str(facts.get("sar") or "1:1").partition(":")
    try:
        par = float(num) / float(den) if float(num) and float(den) else 1.0
    except ValueError:
        par = 1.0
    turned = abs(facts.get("rotation") or 0) % 180 == 90
    shown_w = facts["displayWidth"] * (par if not turned else 1.0)
    shown_h = facts["displayHeight"] * (par if turned else 1.0)
    key = "portrait" if shown_h > shown_w else "landscape"
    w, h = recipe["frames"][key]
    return int(w), int(h)


def build_args(src, dst, recipe: dict, frame: tuple[int, int],
               input_opts=(), output_opts=()) -> list[str]:
    """ffmpeg arguments (without the binary). `input_opts` go before -i and
    `output_opts` after the recipe's own: both are for running it (threads,
    progress), never for changing what comes out."""
    w, h = frame
    args = [a.replace("{W}", str(w)).replace("{H}", str(h)) for a in recipe["ffmpegArgs"]]
    return (["-hide_banner", "-loglevel", "error", "-y", *input_opts, "-i", str(src)]
            + args + [*output_opts, str(dst)])


def encode(src, dst, recipe: dict, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
           orientation: str | None = None) -> tuple[int, int]:
    """Plain encode with the recipe (no checks, no fallbacks): the same
    semantics as the reference recipe.py. Returns the frame used."""
    facts = probe(src, ffprobe)
    if facts is None:
        raise RuntimeError("couldn't read the video")
    frame = frame_for(facts, recipe, orientation)
    res = subprocess.run([ffmpeg] + build_args(src, dst, recipe, frame), capture_output=True)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or b"").decode("utf-8", "replace").strip()[-300:])
    return frame


def problems_for(facts: dict | None, path, recipe: dict, orientation: str | None = None) -> list[str]:
    """What stops this file meeting the recipe. Empty list = it passes. With
    `orientation` forced, the file must also be that frame (a landscape clip
    in a portrait splash slot gets re-made as a portrait frame)."""
    if facts is None:
        return ["unreadable"]
    c = recipe["check"]
    problems: list[str] = []
    if facts["codec"] != c["codec"]:
        problems.append(f"codec {facts['codec']}")
    if facts["pixFmt"] not in c.get("pixFmts", ["yuv420p"]):
        problems.append(f"pixel format {facts['pixFmt']}")
    if facts["codec"] == "h264" and c.get("profiles") and facts["profile"] not in c["profiles"]:
        problems.append(f"profile {facts['profile']}")
    if facts["codec"] == "h264" and c.get("maxLevel") and facts["level"] > c["maxLevel"]:
        problems.append(f"level {facts['level'] / 10:.1f}")
    if c.get("maxKbps") and (facts.get("kbps") or 0) > c["maxKbps"]:
        problems.append(f"bitrate {facts['kbps'] / 1000:.1f} Mbps")
    if c.get("maxFps") and facts["fps"] > c["maxFps"]:
        problems.append(f"{facts['fps']:.3g} fps")
    size = [facts["displayWidth"], facts["displayHeight"]]
    if size not in [list(s) for s in c["sizes"]]:
        problems.append(f"size {size[0]}x{size[1]}")
    elif orientation in ORIENTATIONS and size != list(recipe["frames"][orientation]):
        problems.append(f"size {size[0]}x{size[1]}, not the {orientation} frame")
    if c.get("squarePixels") and facts["sar"] not in ("1:1", "0:1", "N/A"):
        problems.append(f"non-square pixels {facts['sar']}")
    if c.get("noRotation") and facts["rotation"]:
        problems.append(f"rotation flag {facts['rotation']}")
    if c.get("webOptimised") and str(path).lower().endswith((".mp4", ".m4v", ".mov")):
        a = top_atoms(path)
        if "moov" not in a or ("mdat" in a and a.index("moov") > a.index("mdat")):
            problems.append("not web-optimised")
    return problems


def check(path, recipe: dict, ffprobe: str = "ffprobe", orientation: str | None = None) -> list[str]:
    return problems_for(probe(path, ffprobe), path, recipe, orientation)


# --- the shared cloud compressor (Brand Asset Manager, tmrw-video) -------------

class CloudError(RuntimeError):
    """The cloud compressor couldn't produce a usable file. Messages never
    carry URLs (signed upload/download links are secrets)."""


def _short(exc: BaseException) -> str:
    """An exception message safe to log: first line, no URLs, capped."""
    msg = str(exc).splitlines()[0] if str(exc) else ""
    words = ["<url>" if "://" in w else w for w in msg.split()]
    return " ".join(words)[:160]


class CloudCompressor:
    """Client for the shared cloud compressor:
        POST /upload-url {fileName} -> {uploadUrl, objectName}; PUT the bytes there
        POST /encode {objectName}   -> {downloadUrl, width, height, durationSec,
                                        bytes, recipeVersion, problems}
        GET  /recipe                -> the recipe JSON
    All three carry X-API-Key. The signed upload/download links don't (and are
    never logged)."""

    def __init__(self, base_url: str, api_key: str, *, transfer_timeout: float = 300,
                 encode_timeout: float = 600, urlopen=urllib.request.urlopen):
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self._transfer_timeout = transfer_timeout
        self._encode_timeout = encode_timeout
        self._urlopen = urlopen

    @property
    def host(self) -> str:
        return urllib.parse.urlparse(self.base_url).netloc or "cloud compressor"

    def _call(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("X-API-Key", self._key)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with self._urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read() or b"{}")
        if not isinstance(out, dict):
            raise CloudError(f"{path} answered with something other than an object")
        return out

    def recipe(self) -> dict:
        return self._call("GET", "/recipe", timeout=15)

    def encode_bytes(self, data: bytes, ext: str, on_stage=None,
                     orientation: str | None = None) -> tuple[bytes, dict]:
        """`orientation` ("landscape"/"portrait") forces the frame (a splash
        slot); left out, the compressor picks it from the picture."""
        stage = on_stage or (lambda _f: None)
        up = self._call("POST", "/upload-url", {"fileName": f"upload.{ext or 'mp4'}"})
        upload_url, object_name = up.get("uploadUrl"), up.get("objectName")
        if not (upload_url and object_name):
            raise CloudError("/upload-url didn't return an upload link")
        put = urllib.request.Request(upload_url, data=data, method="PUT")
        put.add_header("Content-Type", "application/octet-stream")
        with self._urlopen(put, timeout=self._transfer_timeout) as resp:
            resp.read()
        stage(0.3)
        body = {"objectName": object_name}
        if orientation in ORIENTATIONS:
            body["orientation"] = orientation
        meta = self._call("POST", "/encode", body, timeout=self._encode_timeout)
        if meta.get("problems"):
            raise CloudError("its result failed the recipe check: " + ", ".join(map(str, meta["problems"]))[:160])
        download_url = meta.get("downloadUrl")
        if not download_url:
            raise CloudError("/encode didn't return a download link")
        stage(0.85)
        with self._urlopen(urllib.request.Request(download_url), timeout=self._transfer_timeout) as resp:
            out = resp.read()
        if not out:
            raise CloudError("the encoded file came back empty")
        if meta.get("bytes") and len(out) != int(meta["bytes"]):
            raise CloudError(f"the encoded file came back cut off ({len(out)} of {meta['bytes']} bytes)")
        stage(0.95)
        return out, meta


# --- compressing an upload ----------------------------------------------------

def _run_ffmpeg(cmd: list[str], timeout_sec: float, duration: float, on_progress) -> tuple[bool, str]:
    """Run ffmpeg with -progress on stdout. (ok, reason-if-not)."""
    nice = shutil.which("nice") if os.name == "posix" else None
    if nice:
        # Lower priority than the request threads so heartbeats stay responsive.
        cmd = [nice, "-n", "10"] + cmd
    dur_us = max(1.0, float(duration or 0) * 1_000_000)
    killed = threading.Event()
    with tempfile.TemporaryFile() as err_fh:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_fh)
        except OSError as exc:
            return False, f"couldn't start ffmpeg ({exc})"

        def _kill() -> None:
            killed.set()
            proc.kill()

        timer = threading.Timer(timeout_sec, _kill)
        timer.daemon = True
        timer.start()
        try:
            for line in proc.stdout:
                key, _, val = line.decode("ascii", "replace").strip().partition("=")
                if key == "out_time_us" and on_progress and val.isdigit():
                    on_progress(int(val) / dur_us)
            proc.wait()
        finally:
            timer.cancel()
            proc.stdout.close()
        if killed.is_set():
            return False, "timeout"
        if proc.returncode != 0:
            err_fh.seek(0)
            last = err_fh.read().decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            return False, f"ffmpeg failed ({proc.returncode}): {last[0][:200]}"
    return True, ""


def compress_for_fleet(data: bytes, ext: str, *, recipes: RecipeSource, cloud: CloudCompressor | None = None,
                       ffmpeg: str | None = None, ffprobe: str | None = None, on_progress=None,
                       timeout_sec: float = 240, max_input_bytes: int = 500 * 1024 * 1024,
                       log=None, orientation: str | None = None) -> tuple[bytes, str, dict]:
    """Returns (bytes, ext, info). `info` always carries `compressed` (bool) and
    `originalMb`, plus width/height/durationSec when known, `finalMb` when a new
    file is used, `recipeVersion`, `compressedBy` ("cloud", "server" or
    "repack") and, when the original is kept, a plain-words `compressNote`.
    `orientation` ("landscape"/"portrait") forces the frame, for a splash slot;
    left out, the picture decides. Any failure keeps the original upload."""
    orientation = orientation if orientation in ORIENTATIONS else None
    say = log or (lambda m: print(m, file=sys.stderr))
    progress = on_progress or (lambda _f: None)
    info: dict = {"compressed": False, "originalMb": round(len(data) / 1_000_000.0, 1)}
    local = bool(ffmpeg and ffprobe)
    if not local and cloud is None:
        info["compressNote"] = "ffmpeg isn't installed on the server"
        return data, ext, info
    if len(data) > max_input_bytes:
        info["compressNote"] = "file too large to compress on upload"
        return data, ext, info
    try:
        recipe, origin = recipes.get()
    except Exception as exc:  # noqa: BLE001 - no recipe at all: keep the upload
        say(f"[compress] no video recipe available ({_short(exc)}); keeping original")
        info["compressNote"] = "no video recipe available, kept the original"
        return data, ext, info
    info["recipeVersion"] = recipe.get("version")

    work = Path(tempfile.mkdtemp(prefix="compress-"))
    try:
        src = work / f"in.{ext or 'mp4'}"
        src.write_bytes(data)
        facts = None
        if ffprobe:
            facts = probe(src, ffprobe)
            if facts is None:
                info["compressNote"] = "couldn't read the video"
                return data, ext, info
            info.update({"width": facts["displayWidth"], "height": facts["displayHeight"],
                         "durationSec": round(facts["duration"], 1)})
            problems = problems_for(facts, src, recipe, orientation)
            if not problems:
                info["compressNote"] = "already fits the screens"
                return data, ext, info
            if problems == ["not web-optimised"] and ffmpeg:
                # Picture and sound already right: just move the index to the
                # front so streaming players can start straight away. Lossless.
                out = work / "repack.mp4"
                ok, why = _run_ffmpeg(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                     "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-sn", "-dn",
                     "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(out)],
                    timeout_sec, facts["duration"], progress)
                if ok and out.is_file() and not check(out, recipe, ffprobe, orientation):
                    new = out.read_bytes()
                    info.update({"compressed": True, "compressedBy": "repack",
                                 "finalMb": round(len(new) / 1_000_000.0, 1)})
                    say(f"[compress] repacked for streaming (recipe v{info['recipeVersion']}, {origin})")
                    return new, "mp4", info
                say(f"[compress] repack didn't work ({why or 'still fails the check'}); encoding instead")

        if cloud is not None:
            try:
                progress(0.05)
                new, meta = cloud.encode_bytes(data, ext, on_stage=progress, orientation=orientation)
                if ffprobe:
                    got = work / "cloud.mp4"
                    got.write_bytes(new)
                    bad = check(got, recipe, ffprobe, orientation)
                    if bad:
                        raise CloudError("its result failed this server's check: " + ", ".join(bad))
                info.update({
                    "compressed": True, "compressedBy": "cloud",
                    "width": meta.get("width") or info.get("width"),
                    "height": meta.get("height") or info.get("height"),
                    "finalMb": round(len(new) / 1_000_000.0, 1),
                    "recipeVersion": meta.get("recipeVersion", info["recipeVersion"]),
                })
                if meta.get("durationSec") and not info.get("durationSec"):
                    info["durationSec"] = round(float(meta["durationSec"]), 1)
                say(f"[compress] {cloud.host}: {info['originalMb']} MB -> {info['width']}x{info['height']} "
                    f"{info['finalMb']} MB (recipe v{info['recipeVersion']})")
                return new, "mp4", info
            except Exception as exc:  # noqa: BLE001 - fall back to this server's ffmpeg
                say(f"[compress] cloud compressor ({cloud.host}) failed: {type(exc).__name__}: "
                    f"{_short(exc)}; using this server's ffmpeg")

        if not local:
            info["compressNote"] = "the cloud compressor failed, kept the original"
            return data, ext, info

        frame = frame_for(facts, recipe, orientation)
        out = work / "out.mp4"
        cmd = [ffmpeg] + build_args(
            src, out, recipe, frame,
            # Thread caps (decode, filters, encode) so a 4K source can't take
            # every core and the memory that goes with them on the one instance.
            input_opts=["-threads", "2"],
            output_opts=["-filter_threads", "1", "-threads", "2", "-progress", "pipe:1", "-nostats"])
        t0 = time.time()
        progress(0.0)
        ok, why = _run_ffmpeg(cmd, timeout_sec, facts["duration"], progress)
        if not ok:
            if why == "timeout":
                say(f"[compress] ffmpeg timed out after {timeout_sec:.0f}s; keeping original")
                info["compressNote"] = "compression took too long, kept the original"
            else:
                say(f"[compress] {why}; keeping original")
                info["compressNote"] = "compression failed, kept the original"
            return data, ext, info
        if not out.is_file() or out.stat().st_size == 0:
            info["compressNote"] = "compression failed, kept the original"
            return data, ext, info
        bad = check(out, recipe, ffprobe, orientation)
        if bad:
            say(f"[compress] result failed the recipe check ({', '.join(bad)}); keeping original")
            info["compressNote"] = "the compressed file didn't meet the screen recipe, kept the original"
            return data, ext, info
        new = out.read_bytes()
        after = probe(out, ffprobe) or {}
        info.update({
            "compressed": True, "compressedBy": "server",
            "width": after.get("displayWidth") or frame[0],
            "height": after.get("displayHeight") or frame[1],
            "finalMb": round(len(new) / 1_000_000.0, 1),
        })
        say(f"[compress] {facts['displayWidth']}x{facts['displayHeight']} {info['originalMb']} MB -> "
            f"{info['width']}x{info['height']} {info['finalMb']} MB in {time.time() - t0:.0f}s "
            f"(recipe v{info['recipeVersion']}, {origin})")
        return new, "mp4", info
    finally:
        shutil.rmtree(work, ignore_errors=True)
