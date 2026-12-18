"""Makes one in-store proof video play anywhere, then stops.

Store staff film the screens on their phones for a booking's proof of play
(docs/advertising.md). An iPhone gives HEVC in a .mov, often in HDR, which
plenty of browsers and PCs can't play. The CMS runs the screen-copies job with
AD_PROOF_VIDEO_SPEC set once a video is uploaded. It's done here, not on the
CMS server: minutes of encoding would pin that server's only CPU.

AD_PROOF_VIDEO_SPEC is JSON: {"id", "run", "src"}, where src is the upload,
ad_proof/<key>/original.<ext>. Next to it, this writes:

  video.mp4    H.264 and AAC, at most 1920 px on the long side and 30 fps,
               web-optimised. HDR is toned down to ordinary colour, and the
               phone's metadata (where it was filmed, among it) is left out.
  poster.jpg   a still from it, for the CMS and the brand's report
  result.json  how it went. `run` comes back in it, so the CMS can tell this
               attempt from an earlier one.

Locally, --local <folder> stands in for the bucket:
  python jobs/screen_copies/proof_video_job.py --local <folder> '<spec>'
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (HERE, HERE.parent.parent):          # image: /app; repo: two levels up
    if (_p / "media_copies.py").is_file():
        sys.path.insert(0, str(_p))
        break

import media_copies as mc   # noqa: E402

SRC_RE = re.compile(r"^ad_proof/[0-9a-f]{32}/original\.[a-z0-9]{1,5}$")
NO_CACHE = "no-store"           # deleted from the CMS means gone, not cached for an hour
LONG_SIDE = 1920
POSTER_WIDE = 720
ENCODE_TIMEOUT_SEC = 3 * 3600
HDR = ("arib-std-b67", "smpte2084")       # HLG (iPhone) and PQ
MATRICES = ("bt2020nc", "bt2020c", "bt709", "smpte170m", "bt470bg")
PRIMARIES = ("bt2020", "bt709", "smpte170m", "bt470bg", "smpte432")


class ConvertError(RuntimeError):
    """Why it couldn't be done, in words for the CMS."""


# --- what to do with it -----------------------------------------------------------

def facts(path: Path, ffprobe: str = "ffprobe") -> dict:
    """What ffprobe says about a video, or ConvertError."""
    p = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise ConvertError("It isn't a video that can be read.")
    data = json.loads(p.stdout or "{}")
    v = next((s for s in data.get("streams") or [] if s.get("codec_type") == "video"), None)
    if not v:
        raise ConvertError("There's no picture in it.")
    fmt = data.get("format") or {}
    try:
        seconds = float(fmt.get("duration") or v.get("duration") or 0)
    except ValueError:
        seconds = 0.0
    return {"width": int(v.get("width") or 0), "height": int(v.get("height") or 0), "seconds": seconds,
            "transfer": v.get("color_transfer") or "", "matrix": v.get("color_space") or "",
            "primaries": v.get("color_primaries") or "", "tags": fmt.get("tags") or {}}


def picture_filter(f: dict, tone_map: bool = True) -> str:
    """The -vf for the copy: HDR down to ordinary colour, then no bigger than
    LONG_SIDE either way, square pixels, standard range. ffmpeg has already
    turned the picture the way the phone was held."""
    steps = []
    if tone_map and f.get("transfer") in HDR:
        matrix = f["matrix"] if f.get("matrix") in MATRICES else "bt2020nc"
        prim = f["primaries"] if f.get("primaries") in PRIMARIES else "bt2020"
        steps += [f"zscale=tin={f['transfer']}:min={matrix}:pin={prim}:rin=tv:t=linear:npl=100",
                  "format=gbrpf32le", "zscale=p=bt709", "tonemap=tonemap=hable:desat=0",
                  "zscale=t=bt709:m=bt709:r=tv", "format=yuv420p"]
    steps += [f"scale='min({LONG_SIDE},iw)':'min({LONG_SIDE},ih)':force_original_aspect_ratio=decrease"
              ":force_divisible_by=2:out_range=tv", "setsar=1"]
    return ",".join(steps)


def encode_args(src: Path, dst: Path, f: dict, tone_map: bool = True) -> list[str]:
    hdr = tone_map and f.get("transfer") in HDR
    return ["-nostdin", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", picture_filter(f, tone_map), "-fpsmax", "30",
            "-c:v", "libx264", "-preset", "medium", "-crf", "23", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p",
            *(["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"] if hdr else []),
            "-c:a", "aac", "-b:a", "128k", "-ac", "2",
            "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart", str(dst)]


def filmed_at(tags: dict) -> int | None:
    """When an iPhone says it was filmed, as a Unix time. Only Apple's own tag:
    the general creation_time is often when an app re-saved the file."""
    raw = str((tags or {}).get("com.apple.quicktime.creationdate") or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return round(datetime.datetime.strptime(raw, fmt).timestamp())
        except ValueError:
            continue
    return None


def _run(cmd: list[str], timeout: float = ENCODE_TIMEOUT_SEC) -> str:
    """ffmpeg's complaint if it fails, else ''."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "it took too long"
    return "" if p.returncode == 0 else (p.stderr.strip().splitlines() or ["ffmpeg failed"])[-1][:300]


def convert(src: Path, work: Path, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> dict:
    """Make video.mp4 and poster.jpg in `work`. Returns the facts for the
    record (and "poster": whether there is one)."""
    f = facts(src, ffprobe)
    out = work / "video.mp4"
    why = _run([ffmpeg, *encode_args(src, out, f)])
    if why and f["transfer"] in HDR:
        # An ffmpeg without zscale can still make a copy, only flatter.
        print(f"[proof-video] tone mapping failed ({why}); converting without it", flush=True)
        why = _run([ffmpeg, *encode_args(src, out, f, tone_map=False)])
    if why:
        raise ConvertError(f"It couldn't be converted: {why}")
    made = facts(out, ffprobe)
    poster = work / "poster.jpg"
    at = f"{min(1.0, made['seconds'] / 2):.2f}"
    _run([ffmpeg, "-nostdin", "-y", "-v", "error", "-ss", at, "-i", str(out), "-frames:v", "1",
          "-vf", f"scale='min({POSTER_WIDE},iw)':-2", "-q:v", "3", str(poster)], timeout=120)
    record = {"bytes": out.stat().st_size, "seconds": round(made["seconds"], 2),
              "width": made["width"], "height": made["height"], "poster": poster.is_file()}
    when = filmed_at(f["tags"])
    if when:
        record["filmedAt"] = when
    return record


# --- where it comes from and goes -----------------------------------------------------

class Bucket:
    def get(self, name: str, to: Path) -> None:
        with open(to, "wb") as fh:
            for *_rest, chunk in mc.stream_object(name):
                fh.write(chunk)

    def put(self, path: Path, name: str, ctype: str) -> None:
        mc.upload_file(str(path), name, ctype, NO_CACHE)

    def put_json(self, name: str, obj: dict) -> None:
        mc.put_json(name, obj)


class Folder:
    """A folder laid out like the bucket, for a local run."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def get(self, name: str, to: Path) -> None:
        shutil.copyfile(self.root / name, to)

    def put(self, path: Path, name: str, ctype: str) -> None:
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, self.root / name)

    def put_json(self, name: str, obj: dict) -> None:
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(json.dumps(obj), encoding="utf-8")


def main(raw: str, store=None) -> int:
    spec = json.loads(raw)
    store = store or Bucket()
    src = str(spec.get("src") or "")
    if not SRC_RE.match(src):
        print(f"[proof-video] {spec.get('id')}: not a proof video: {src!r}", flush=True)
        return 0                # nowhere safe to say so
    folder = src.rsplit("/", 1)[0] + "/"
    print(f"[proof-video] converting {spec.get('id')}", flush=True)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            original = work / ("original." + src.rsplit(".", 1)[1])
            store.get(src, original)
            record = {"state": "ready", **convert(original, work)}
            store.put(work / "video.mp4", folder + "video.mp4", "video/mp4")
            if record["poster"]:
                store.put(work / "poster.jpg", folder + "poster.jpg", "image/jpeg")
    except ConvertError as e:
        record = {"state": "failed", "error": str(e)}
    except Exception as e:  # noqa: BLE001 - whatever it was, the CMS has to hear about it
        record = {"state": "failed", "error": f"{type(e).__name__}: {e}"[:400]}
    record.update(id=spec.get("id"), run=spec.get("run"),
                  at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
    store.put_json(folder + "result.json", record)
    print(f"[proof-video] {spec.get('id')}: {record['state']} {record.get('error') or ''}".rstrip(), flush=True)
    return 0       # a failure is reported, not retried: trying again is the CMS's call


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--local":
        sys.exit(main(sys.argv[3], Folder(Path(sys.argv[2]))))
    sys.exit(main(os.environ["AD_PROOF_VIDEO_SPEC"]))
