"""Stitch several brands' videos into one loop, with each brand's share of voice.

    python stitched_loop.py loop.json out.mp4     build it
    python stitched_loop.py loop.json --plan      only show what would play

loop.json:
    {"frame": "portrait",
     "brands": [{"brand": "tm:rw",       "share": 50, "videos": ["a.mp4"]},
                {"brand": "PlayStation", "share": 25, "videos": ["b.mp4", "c.mp4"]},
                {"brand": "Anker",       "share": 25, "videos": ["d.mp4"]}]}

Leave every "share" out for equal shares. Paths are relative to loop.json.

Why one file: the Holt Renfrew TVs hold a group in exact step when they play a
single stored video (docs/samsung-web-player.md). Several videos in a playlist
change with a blank there, and nothing corrects the timing.

Share of voice is share of screen time. Videos are never cut to fit, so the
planner picks how many times each brand plays: the shortest loop that lands
within TOLERANCE of every share, else the closest it can get. The plan says
what each brand really gets.

Each video is encoded once and the pieces are joined without re-encoding, so
changing the shares or the order takes seconds (past three minutes, a new length
means a lower rate, so the videos are encoded again).

plan() is plain arithmetic with no files involved, so the CMS can show the
result before anything is built. Stdlib only, plus ffmpeg and ffprobe.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import video_recipe as vr

FPS = 30
MAX_SECONDS = 240            # longest loop
TOLERANCE = 0.01             # close enough to a share: 1 percentage point
# The TVs read the whole file into memory and refuse anything bigger
# (MS_MAX_BYTES in app/tv/player.js). max_kbps() keeps every loop under it.
MAX_BYTES = 80 * 1024 * 1024
MAX_KBPS = 3500
TIMESCALE = 15360
HDR = ("smpte2084", "arib-std-b67")


def max_kbps(loop_seconds: int) -> int:
    """The highest rate a loop this long can use: past three minutes it has to come down."""
    return min(MAX_KBPS, int(MAX_BYTES * 8 / 1000 / loop_seconds * 0.95))


def encode_args(kbps: int) -> list[str]:
    """The same for every video in a loop, so the pieces join into one unbroken stream."""
    return ["-c:v", "libx264", "-preset", "slow", "-crf", "20", "-profile:v", "high", "-level:v", "4.1",
            "-pix_fmt", "yuv420p", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k",
            "-g", str(FPS * 2), "-bf", "2", "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-color_range", "tv", "-video_track_timescale", str(TIMESCALE),
            "-an", "-sn", "-dn", "-map_metadata", "-1", "-movflags", "+faststart"]


class LoopError(ValueError):
    """Something about the request, in words for whoever made it."""


# --- the plan -----------------------------------------------------------------

def whole_seconds(duration: float) -> int:
    """A video's slot. The CMS counts in whole seconds: lose up to a quarter of
    a second off the end, or hold the last picture until the next one."""
    down = int(duration)
    return down if down and duration - down < 0.25 else down + 1


def targets(brands: list[dict]) -> list[float]:
    """Each brand's share as a fraction of the loop."""
    given = [b.get("share") for b in brands]
    if all(s is None for s in given):
        return [1 / len(brands)] * len(brands)
    if any(isinstance(s, bool) or not isinstance(s, (int, float)) or s <= 0 for s in given):
        raise LoopError("Give every brand a share above 0, or leave them all out")
    return [s / sum(given) for s in given]


def _airtime(seconds: list[int], plays: int) -> int:
    """Screen time of a brand whose videos take turns for `plays` plays."""
    return sum(seconds[i % len(seconds)] for i in range(plays))


def _choose_plays(seconds: list[list[int]], want: list[float], max_seconds: int) -> list[int]:
    """How many times each brand plays. Every video plays at least once."""
    once = sum(sum(s) for s in seconds)
    if once > max_seconds:
        raise LoopError(f"Playing every video once takes {once} s, and a loop can be {max_seconds} s at most. "
                        "Use fewer or shorter videos")
    best = None
    tried = set()
    for length in range(once, max_seconds + 1):
        near = []
        for s, w in zip(seconds, want):
            n = int(w * length / (sum(s) / len(s)))
            near.append({max(len(s), n), max(len(s), n + 1)})
        for plays in itertools.product(*near):
            if plays in tried:
                continue
            tried.add(plays)
            air = [_airtime(s, n) for s, n in zip(seconds, plays)]
            total = sum(air)
            if total > max_seconds:
                continue
            off = max(abs(a / total - w) for a, w in zip(air, want))
            rank = (max(0.0, off - TOLERANCE), total, off)
            if best is None or rank < best[0]:
                best = (rank, list(plays))
    return best[1]


def _spread(seconds: list[list[int]], plays: list[int], want: list[float], first: int) -> list[int]:
    """The order brands play in: whoever is furthest behind their share goes
    next, and nobody twice in a row if it can be helped."""
    left = list(plays)
    played = [0] * len(plays)
    order: list[int] = []
    while any(left):
        choices = [i for i, n in enumerate(left) if n]
        if not order and left[first]:
            choices = [first]
        elif len(choices) > 1 and order and order[-1] in choices:
            choices.remove(order[-1])

        def behind(i):
            nxt = seconds[i][(plays[i] - left[i]) % len(seconds[i])]
            return want[i] * (sum(played) + nxt) - played[i]
        pick = max(choices, key=lambda i: (left[i] > sum(left) / 2, behind(i), -i))
        played[pick] += seconds[pick][(plays[pick] - left[pick]) % len(seconds[pick])]
        left[pick] -= 1
        order.append(pick)
    return order


def plan(brands: list[dict], max_seconds: int = MAX_SECONDS) -> dict:
    """What plays when. `brands`: [{brand, share?, videos: [{id, seconds}]}]."""
    if not brands or any(not b.get("videos") for b in brands):
        raise LoopError("Every brand needs at least one video")
    want = targets(brands)
    seconds = [[v["seconds"] for v in b["videos"]] for b in brands]
    plays = _choose_plays(seconds, want, max_seconds)

    def repeats(order):      # the loop runs round, so the last meets the first
        return sum(a == b for a, b in zip(order, order[1:] + order[:1]))
    order = min((_spread(seconds, plays, want, i) for i in range(len(brands))), key=repeats)

    turn = [0] * len(brands)
    slots, at = [], 0
    for i in order:
        v = brands[i]["videos"][turn[i] % len(seconds[i])]
        turn[i] += 1
        slots.append({"start": at, "seconds": v["seconds"], "brand": brands[i]["brand"], "video": v["id"]})
        at += v["seconds"]
    return {
        "seconds": at,
        "brands": [{"brand": b["brand"], "plays": n, "seconds": _airtime(s, n),
                    "share": round(100 * _airtime(s, n) / at, 1), "wanted": round(100 * w, 1)}
                   for b, s, n, w in zip(brands, seconds, plays, want)],
        "slots": slots,
    }


# --- the video ----------------------------------------------------------------

def _run(cmd: list) -> str:
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        raise LoopError(f"{Path(str(cmd[0])).name} failed: {r.stderr.strip()[-400:]}")
    return r.stdout


def _transfer(path) -> str:
    return _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=color_transfer", "-of", "csv=p=0", path]).strip().strip(",")


def look_at(path: Path, orientation: str) -> dict:
    """{id, seconds, warning} for one video, or LoopError if it can't be used."""
    if not path.is_file():
        raise LoopError(f"No such file: {path}")
    facts = vr.probe(path)
    if not facts or not facts.get("duration"):
        raise LoopError(f"{path.name} isn't a video that can be read")
    if _transfer(path) in HDR:
        raise LoopError(f"{path.name} is HDR: ask for a standard (SDR) version")
    turned = (facts["displayWidth"] > facts["displayHeight"]) != (orientation == "landscape")
    return {"id": str(path), "seconds": whole_seconds(facts["duration"]),
            "warning": f"{path.name} isn't {orientation}, so it will have black bars" if turned else ""}


def _clip(src: Path, seconds: int, frame: tuple[int, int], recipe: dict, encode: list[str], cache: Path) -> Path:
    """`src` as a piece of a loop: the right frame, exactly `seconds` long."""
    st = src.stat()
    key = json.dumps([str(src.resolve()), st.st_size, st.st_mtime_ns, seconds, frame, encode, recipe["ffmpegArgs"]])
    out = cache / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".mp4")
    if out.exists():
        return out
    args = recipe["ffmpegArgs"]
    vf = args[args.index("-vf") + 1].replace("{W}", str(frame[0])).replace("{H}", str(frame[1]))
    part = out.with_suffix(".part.mp4")
    _run(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:v:0",
          "-vf", f"{vf},fps={FPS},tpad=stop_mode=clone:stop_duration=2", "-frames:v", seconds * FPS, *encode, part])
    part.replace(out)
    return out


def problems(path: Path, seconds: int, recipe: dict, orientation: str) -> list[str]:
    """Why this file shouldn't go on a screen. Empty = it's good."""
    bad = list(vr.check(path, recipe, orientation=orientation))
    if path.stat().st_size > MAX_BYTES:
        bad.append(f"{path.stat().st_size / 1048576:.0f} MB is too big for the TVs (80 MB at most)")
    rows = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts,flags",
                 "-of", "csv=p=0", path]).split()
    times = sorted(int(r.split(",")[0]) for r in rows)
    if len(times) != seconds * FPS:
        bad.append(f"{len(times)} frames, expected {seconds * FPS}")
    step = TIMESCALE // FPS
    if any(b - a != step for a, b in zip(times, times[1:])):
        bad.append("the frames aren't evenly spaced")
    if not rows or "K" not in rows[0]:
        bad.append("it doesn't start on a keyframe")
    return bad


def build(brands: list[dict], out: Path, orientation: str = "portrait", cache: Path | None = None,
          max_seconds: int = MAX_SECONDS) -> dict:
    """Make the loop at `out`. `brands` as in loop.json, with Path videos."""
    made = make_plan(brands, orientation, max_seconds)
    if out.exists():
        # A screen keeps a video by its address: new content needs a new name.
        raise LoopError(f"{out.name} already exists. Use a new name")
    recipe = vr.load_vendored()
    frame = tuple(recipe["frames"][orientation])
    cache = cache or Path(tempfile.gettempdir()) / "stitched-loop"
    cache.mkdir(parents=True, exist_ok=True)
    encode = encode_args(max_kbps(made["seconds"]))
    pieces = [_clip(Path(s["video"]), s["seconds"], frame, recipe, encode, cache) for s in made["slots"]]
    part = out.with_suffix(".part.mp4")
    with tempfile.TemporaryDirectory() as tmp:
        listing = Path(tmp) / "pieces.txt"
        listing.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in pieces), encoding="utf-8")
        _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing, "-map", "0:v:0", "-c", "copy",
              "-video_track_timescale", TIMESCALE, "-map_metadata", "-1", "-movflags", "+faststart", part])
    bad = problems(part, made["seconds"], recipe, orientation)
    if bad:
        raise LoopError("The stitched video isn't right: " + "; ".join(bad))
    part.replace(out)
    return made


def make_plan(brands: list[dict], orientation: str = "portrait", max_seconds: int = MAX_SECONDS) -> dict:
    looked = [{**b, "videos": [look_at(Path(v), orientation) for v in b["videos"]]} for b in brands]
    made = plan(looked, max_seconds)
    made["warnings"] = [v["warning"] for b in looked for v in b["videos"] if v["warning"]]
    return made


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Stitch brand videos into one loop by share of voice.")
    ap.add_argument("loop", type=Path)
    ap.add_argument("out", type=Path, nargs="?")
    ap.add_argument("--plan", action="store_true", help="show what would play, build nothing")
    a = ap.parse_args(argv)
    if not a.plan and not a.out:
        ap.error("say where to put the video, or use --plan")
    try:
        spec = json.loads(a.loop.read_text(encoding="utf-8"))
        brands = [{**b, "videos": [a.loop.parent / v for v in b.get("videos") or []]} for b in spec["brands"]]
        orientation = spec.get("frame", "portrait")
        made = make_plan(brands, orientation) if a.plan else build(brands, a.out, orientation)
    except (LoopError, KeyError, OSError, ValueError) as e:
        print(f"Not built: {e}", file=sys.stderr)
        return 1
    for w in made["warnings"]:
        print("Note: " + w)
    for s in made["slots"]:
        print(f"{s['start'] // 60}:{s['start'] % 60:02d}  {s['seconds']:>3} s  {s['brand']}  ({Path(s['video']).name})")
    for b in made["brands"]:
        print(f"{b['brand']}: {b['share']}% of the loop (asked for {b['wanted']}%), {b['plays']} x")
    print(f"Loop: {made['seconds']} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
