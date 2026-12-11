"""Makes one advertising loop (advertising.py), then stops.

The CMS runs the screen-copies job with AD_LOOP_SPEC set when a booked day
needs a loop that doesn't exist yet. It's done here, not on the CMS server:
stitching minutes of video would pin that server's only CPU.

AD_LOOP_SPEC is JSON:
  {"key", "run", "orientation", "brands": [{"share", "videos": [{"src"}]}]}
where src is a screen copy in the bucket (v/<sha256>.mp4) or an https address.

Writes v/<sha256>.mp4, then loops/<key>.json to say how it went. `run` comes
back in that record, so the CMS can tell this attempt from an earlier one.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

import media_copies as mc
import stitched_loop

CACHE_FOREVER = "public, max-age=31536000, immutable"


def record_name(key: str) -> str:
    return f"loops/{key}.json"


def fetch(src: str, to: Path) -> None:
    with open(to, "wb") as f:
        if src.startswith(mc.OBJECT_PREFIX):
            for _status, _start, _end, _total, chunk in mc.stream_object(src):
                f.write(chunk)
        elif src.startswith("https://"):
            with urllib.request.urlopen(src, timeout=120) as r:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
        else:
            raise ValueError("a video's address isn't one this job can read")


def make(spec: dict, work: Path) -> dict:
    """Stitch and upload. Returns the record to write."""
    local: dict[str, Path] = {}
    for b in spec["brands"]:
        for v in b["videos"]:
            if v["src"] not in local:
                local[v["src"]] = work / f"video-{len(local) + 1}.mp4"
                fetch(v["src"], local[v["src"]])
    out = work / "loop.mp4"
    plan = stitched_loop.build(
        [{"brand": str(i), "share": b["share"], "videos": [local[v["src"]] for v in b["videos"]]}
         for i, b in enumerate(spec["brands"])],
        out, spec["orientation"], cache=work / "pieces")
    sha = hashlib.sha256(out.read_bytes()).hexdigest()
    mc.upload_file(str(out), mc.object_name_for(sha), "video/mp4", CACHE_FOREVER)
    return {"state": "ready", "sha256": sha, "bytes": out.stat().st_size,
            "plan": {"seconds": plan["seconds"], "brands": plan["brands"],
                     "slots": [{k: s[k] for k in ("start", "seconds", "brand")} for s in plan["slots"]]}}


def main(raw: str) -> int:
    spec = json.loads(raw)
    print(f"[loop] making {spec['key']} ({len(spec['brands'])} brands)", flush=True)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            record = make(spec, Path(tmp))
    except stitched_loop.LoopError as e:
        record = {"state": "failed", "error": str(e)}
    except Exception as e:  # noqa: BLE001 - whatever it was, the CMS has to hear about it
        record = {"state": "failed", "error": f"{type(e).__name__}: {e}"[:400]}
    record.update(key=spec["key"], run=spec.get("run"),
                  at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
    mc.put_json(record_name(spec["key"]), record)
    print(f"[loop] {spec['key']}: {record['state']} {record.get('error') or record.get('sha256')}", flush=True)
    return 0       # a failed loop is reported, not retried: trying again is the CMS's call


if __name__ == "__main__":
    sys.exit(main(os.environ["AD_LOOP_SPEC"]))
