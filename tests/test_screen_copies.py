"""Storage plan steps 1-2 (04/12/2026): the screen-copies job and the server
serving copies behind /media. Cloud Storage and Drive are faked; real ffmpeg
runs when the machine has it (CI does: ubuntu runners ship ffmpeg)."""

import gzip
import http.client
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# serve.py writes its state next to SCREENS_LIBRARY_PATH: point that (and the
# users file) at a throwaway folder BEFORE importing it.
_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import media_copies as mc   # noqa: E402
import video_recipe as vr   # noqa: E402

_spec = importlib.util.spec_from_file_location("screen_copies_job", ROOT / "jobs" / "screen_copies" / "main.py")
job = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(job)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
RECIPE = vr.load_vendored()


def _clip(path, size="320x180", rate=30, seconds=1, extra=()):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}",
                    "-t", str(seconds), *extra, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
                   check=True)


# --- the job: which files, which task -------------------------------------------------

class Sharding(unittest.TestCase):
    def test_every_file_lands_on_exactly_one_task(self):
        files = [{"id": f"drive{i:04d}abcdefghijklmnop"} for i in range(500)]
        count = 7
        seen = []
        for i in range(count):
            seen.extend(f["id"] for f in job.mine(files, i, count))
        self.assertEqual(sorted(seen), sorted(f["id"] for f in files))

    def test_stable_and_roughly_even(self):
        ids = [f"x{i}" for i in range(2000)]
        a = [job.shard_of(i, 10) for i in ids]
        self.assertEqual(a, [job.shard_of(i, 10) for i in ids])
        counts = [a.count(k) for k in range(10)]
        self.assertTrue(min(counts) > 120 and max(counts) < 280, counts)

    def test_filters(self):
        files = [{"id": "a", "name": "Promo LED wall.mp4", "brandFolder": "tmrw"},
                 {"id": "b", "name": "clip.mp4", "brandFolder": "Moza"},
                 {"id": "c", "name": "clip.mp4", "brandFolder": "Anker"}]
        self.assertEqual([f["id"] for f in job.wanted(files, set(), set(), ("LED",))], ["b", "c"])
        self.assertEqual([f["id"] for f in job.wanted(files, {"moza"}, set(), ("LED",))], ["b"])
        self.assertEqual([f["id"] for f in job.wanted(files, set(), {"c"}, ("LED",))], ["c"])


class SkipLogic(unittest.TestCase):
    f = {"id": "d1", "md5Checksum": "aaa", "size": "100"}

    def test_same_version_and_recipe_is_skipped(self):
        self.assertTrue(job.is_current({"sourceMd5": "aaa", "recipeVersion": "3"}, self.f, 3))

    def test_changed_file_is_redone(self):
        self.assertFalse(job.is_current({"sourceMd5": "bbb", "recipeVersion": "3"}, self.f, 3))

    def test_new_recipe_is_redone(self):
        self.assertFalse(job.is_current({"sourceMd5": "aaa", "recipeVersion": "2"}, self.f, 3))

    def test_no_record(self):
        self.assertFalse(job.is_current(None, self.f, 3))

    def test_no_md5_falls_back_to_size(self):
        f = {"id": "d1", "size": "100"}
        self.assertTrue(job.is_current({"sourceBytes": "100", "recipeVersion": "3"}, f, 3))
        self.assertFalse(job.is_current({"sourceBytes": "99", "recipeVersion": "3"}, f, 3))


class RetryLogic(unittest.TestCase):
    """A failed file isn't re-encoded every hour (04/12/2026)."""
    f = {"id": "d1", "md5Checksum": "aaa", "size": "100"}
    fp = job.recipe_fingerprint(RECIPE)
    now = 1_800_000_000.0

    def _failed(self, hours_ago, md5="aaa", fp=None):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now - hours_ago * 3600))
        return {"sourceMd5": md5, "recipeFingerprint": fp or self.fp, "at": at}

    def test_never_failed(self):
        self.assertTrue(job.should_retry(None, self.f, self.fp, self.now))

    def test_recent_failure_waits(self):
        self.assertFalse(job.should_retry(self._failed(2), self.f, self.fp, self.now))

    def test_tried_again_after_a_day(self):
        self.assertTrue(job.should_retry(self._failed(25), self.f, self.fp, self.now))

    def test_changed_file_is_tried_at_once(self):
        self.assertTrue(job.should_retry(self._failed(2, md5="bbb"), self.f, self.fp, self.now))

    def test_changed_recipe_is_tried_at_once(self):
        self.assertTrue(job.should_retry(self._failed(2, fp="other"), self.f, self.fp, self.now))

    def test_old_error_records_without_a_fingerprint_are_tried(self):
        self.assertTrue(job.should_retry({"sourceMd5": "aaa", "at": "2026-12-04T13:55:35Z"},
                                         self.f, self.fp, self.now))

    def test_fingerprint_follows_the_recipe(self):
        changed = json.loads(json.dumps(RECIPE))
        changed["ffmpegArgs"] = changed["ffmpegArgs"] + ["-x"]
        self.assertNotEqual(job.recipe_fingerprint(changed), self.fp)
        notes_only = json.loads(json.dumps(RECIPE))
        notes_only["notes"] = ["different words"]
        self.assertEqual(job.recipe_fingerprint(notes_only), self.fp)


class Decision(unittest.TestCase):
    def test_choices(self):
        self.assertEqual(job.decide([], ".mp4"), "as-is")
        self.assertEqual(job.decide([], ".mov"), "repack")
        self.assertEqual(job.decide(["not web-optimised"], ".mp4"), "repack")
        self.assertEqual(job.decide(["size 1080x1080"], ".mp4"), "encode")
        self.assertEqual(job.decide(["size 1080x1080", "not web-optimised"], ".mp4"), "encode")

    def test_moov_first(self):
        self.assertTrue(job.moov_first(["ftyp", "moov", "mdat"]))
        self.assertFalse(job.moov_first(["ftyp", "free", "mdat", "moov"]))
        self.assertFalse(job.moov_first([]))


@unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg + ffprobe")
class ProcessFiles(unittest.TestCase):
    """The per-file function on real clips, writing to a folder instead of the bucket."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="screen-copies-"))
        src = cls.tmp / "src"
        src.mkdir()
        _clip(src / "square.mp4", size="480x480")
        good = src / "good.mp4"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30",
                        "-t", "1"] + [a.replace("{W}", "1920").replace("{H}", "1080") for a in RECIPE["ffmpegArgs"]]
                       + [str(good)], check=True)
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(good), "-c", "copy", str(src / "late.mp4")], check=True)
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(good), "-c", "copy", "-movflags", "+faststart",
                        str(src / "good.mov")], check=True)
        (src / "broken.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 200)
        # Full-range ("yuvj420p") phone video: failed its own check before 04/12/2026.
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=720x1198:rate=30",
                        "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuvj420p", str(src / "fullrange.mp4")],
                       check=True)
        cls.src = src

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _file(self, name):
        p = self.src / name
        return {"id": f"id-{name.replace('.', '-')}-0123456789", "name": name, "size": str(p.stat().st_size),
                "md5Checksum": "md5-" + name, "brandFolder": "Test"}

    def _run(self, name, store, existing=None):
        f = self._file(name)
        return job.process_file(f, RECIPE, job.LocalSource(str(self.src / name)), store, existing=existing)

    def test_each_kind_passes_the_recipe(self):
        out = self.tmp / "out1"
        store = job.LocalStore(str(out))
        want = {"square.mp4": "encode", "good.mp4": "as-is", "late.mp4": "repack", "good.mov": "repack"}
        for name, method in want.items():
            res = self._run(name, store)
            self.assertEqual(res["result"], "copied", res)
            self.assertEqual(res["method"], method, name)
            obj = out / res["object"]
            self.assertTrue(obj.is_file())
            self.assertEqual(vr.check(obj, RECIPE), [], name)
            rec = json.loads((out / mc.record_name(res["driveId"])).read_text())
            self.assertEqual(rec["sourceMd5"], "md5-" + name)
            self.assertEqual(rec["recipeVersion"], RECIPE["version"])
            self.assertEqual((rec["width"], rec["height"]), (1920, 1080))
            self.assertTrue(rec["object"].startswith("v/") and rec["object"].endswith(".mp4"))

    def test_rerun_skips_and_a_failure_is_recorded(self):
        out = self.tmp / "out2"
        store = job.LocalStore(str(out))
        first = self._run("square.mp4", store)
        existing = store.existing()[first["driveId"]]
        self.assertEqual(self._run("square.mp4", store, existing)["result"], "skipped")
        bad = self._run("broken.mp4", store)
        self.assertEqual(bad["result"], "error")
        self.assertTrue((out / mc.error_name(bad["driveId"])).is_file())

    def test_full_range_video_comes_out_standard(self):
        out = self.tmp / "out4"
        res = self._run("fullrange.mp4", job.LocalStore(str(out)))
        self.assertEqual(res["result"], "copied", res)
        self.assertEqual(res["method"], "encode")
        self.assertEqual((res["width"], res["height"]), (1080, 1920))
        self.assertEqual(vr.check(out / res["object"], RECIPE), [])

    def test_a_failure_waits_a_day_before_the_next_try(self):
        out = self.tmp / "out5"
        store = job.LocalStore(str(out))
        bad = self._run("broken.mp4", store)
        self.assertEqual(bad["result"], "error")
        failed = store.errors()[bad["driveId"]]
        self.assertEqual(failed["recipeFingerprint"], job.recipe_fingerprint(RECIPE))
        f = self._file("broken.mp4")
        again = job.process_file(f, RECIPE, job.LocalSource(str(self.src / "broken.mp4")), store,
                                 failed=failed)
        self.assertEqual(again["result"], "failed-recently")

    def test_dry_run_stores_nothing(self):
        out = self.tmp / "out3"
        f = self._file("square.mp4")
        res = job.process_file(f, RECIPE, job.LocalSource(str(self.src / "square.mp4")),
                               job.LocalStore(str(out)), dry_run=True)
        self.assertEqual(res["result"], "dry-run")
        self.assertFalse((out / "v").exists())


@unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg + ffprobe")
class DriveSourceOverHttp(unittest.TestCase):
    """The cloud path: ffprobe/ffmpeg read the original over HTTPS with the
    token in a header and Range requests (never into /tmp). Here a local
    server stands in for Drive and refuses requests without the token."""

    @classmethod
    def setUpClass(cls):
        import http.server
        cls.tmp = Path(tempfile.mkdtemp(prefix="drive-src-"))
        late = cls.tmp / "late.mp4"           # moov at the end: needs a Range read to probe
        _clip(late, size="640x640")
        cls.data = late.read_bytes()
        data = cls.data
        cls.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                cls.hits.append(self.headers.get("Range"))
                if self.headers.get("Authorization") != "Bearer t0k3n":
                    self.send_response(401); self.end_headers(); return
                rng = self.headers.get("Range")
                start, end = 0, len(data) - 1
                if rng:
                    a, _, b = rng.split("=", 1)[1].partition("-")
                    start = int(a); end = min(int(b), end) if b else end
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                else:
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                self.wfile.write(data[start:end + 1])

        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/file"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _src(self, token="t0k3n"):
        src = job.DriveSource({"id": "x", "size": str(len(self.data))}, token)
        src.ref = self.url
        return src

    def test_reads_box_order_with_ranges(self):
        self.assertEqual(self._src().top_atoms()[-1], "moov")
        self.assertTrue(any(h for h in self.hits if h))

    def test_encodes_from_the_url(self):
        out = self.tmp / "store"
        f = {"id": "remote-file-0123456789", "name": "late.mp4", "size": str(len(self.data)),
             "md5Checksum": "r1", "brandFolder": "Test"}
        res = job.process_file(f, RECIPE, self._src(), job.LocalStore(str(out)))
        self.assertEqual(res["result"], "copied", res)
        self.assertEqual(res["method"], "encode")
        self.assertEqual(vr.check(out / res["object"], RECIPE), [])

    def test_without_the_token_it_is_an_error_not_a_crash(self):
        f = {"id": "remote-file-0123456789", "name": "late.mp4", "size": str(len(self.data)),
             "md5Checksum": "r1", "brandFolder": "Test"}
        res = job.process_file(f, RECIPE, self._src("wrong"), job.LocalStore(str(self.tmp / "store2")))
        self.assertEqual(res["result"], "error")


# --- the copy map --------------------------------------------------------------------------

def _listing(records=(), errors=()):
    def lister(prefix):
        if prefix == mc.COPIES_PREFIX:
            return [{"name": mc.record_name(r["driveId"]),
                     "metadata": {k: str(v) for k, v in mc.record_metadata(r).items()}} for r in records]
        return [{"name": mc.error_name(e["driveId"]), "metadata": {"error": e["error"], "sourceName": "x.mp4"}}
                for e in errors]
    return lister


class CopyMapLoading(unittest.TestCase):
    def test_loads_records_and_errors(self):
        recs = [{"driveId": "AAAAAAAAAAAAAAAAAAAAAA1", "object": "v/abc.mp4", "bytes": 1234, "width": 1920,
                 "height": 1080, "sourceMd5": "m1", "recipeVersion": 3, "method": "encode"}]
        cm = mc.CopyMap(lister=_listing(recs, [{"driveId": "BBBBBBBBBBBBBBBBBBBBBB2", "error": "boom"}]),
                        log=lambda m: None)
        self.assertTrue(cm.refresh())
        got = cm.get("AAAAAAAAAAAAAAAAAAAAAA1")
        self.assertEqual((got["object"], got["bytes"], got["width"], got["recipeVersion"]),
                         ("v/abc.mp4", 1234, 1920, 3))
        st = cm.stats()
        self.assertEqual((st["copies"], st["errors"], st["byMethod"]), (1, 1, {"encode": 1}))

    def test_version_moves_only_on_change_and_a_failed_listing_keeps_the_map(self):
        recs = [{"driveId": "CCCCCCCCCCCCCCCCCCCCCC3", "object": "v/x.mp4", "bytes": 1}]
        state = {"fail": False}

        def lister(prefix):
            if state["fail"]:
                raise mc.GcsError(503, "down")
            return _listing(recs)(prefix)

        cm = mc.CopyMap(lister=lister, log=lambda m: None)
        cm.refresh()
        v = cm.version
        cm.refresh()
        self.assertEqual(cm.version, v)
        state["fail"] = True
        self.assertFalse(cm.refresh())
        self.assertIsNotNone(cm.get("CCCCCCCCCCCCCCCCCCCCCC3"))
        self.assertIn("503", cm.stats()["lastError"])


# --- the server ------------------------------------------------------------------------------

import serve  # noqa: E402

COPY_ID = "COPYCOPYCOPYCOPYCOPY01"
DRIVE_ONLY = "DRIVEDRIVEDRIVEDRIVE02"
STALE_ID = "STALESTALESTALESTALE03"
BROKEN_ID = "BROKENBROKENBROKENBRK4"
COPY_BYTES = bytes(range(256)) * 40          # 10,240 bytes
DRIVE_BYTES = b"D" * 5000


def _ranged(data, range_header, status_full=200):
    start, end = 0, len(data) - 1
    status = status_full
    if range_header:
        a, _, b = range_header.split("=", 1)[1].partition("-")
        start = int(a)
        end = min(int(b), len(data) - 1) if b else len(data) - 1
        if start >= len(data):
            raise urllib.error.HTTPError("x", 416, "Range Not Satisfiable", {}, None)
        status = 206
    body = data[start:end + 1]
    for i in range(0, len(body), 4096):
        yield status, start, end, len(data), body[i:i + 4096]


class FakeDrive(types.SimpleNamespace):
    pass


def _fake_drive():
    import drive_client as real
    return FakeDrive(
        is_configured=lambda: True,
        looks_like_drive_id=real.looks_like_drive_id,
        stream_file=lambda fid, range_header=None: _ranged(DRIVE_BYTES, range_header),
        get_metadata=lambda fid: {"size": len(DRIVE_BYTES), "mimeType": "video/mp4", "name": "x.mp4"},
    )


class ServerCopies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SCREENS_MEDIA_BUCKET"] = "test-media"
        os.environ["SCREENS_MEDIA_LINKS"] = "public"
        cls._saved = {k: getattr(serve, k) for k in
                      ("drive_client", "_COPY_MAP", "_brand_logo_map", "_tmrw_videos_map")}
        cls._saved_stream = mc.stream_object
        serve.drive_client = _fake_drive()
        serve._brand_logo_map = lambda: {}
        serve._tmrw_videos_map = lambda: {}
        recs = [
            {"driveId": COPY_ID, "object": "v/aaa.mp4", "bytes": len(COPY_BYTES), "width": 1920, "height": 1080,
             "sourceMd5": "same", "recipeVersion": 3, "method": "encode"},
            {"driveId": STALE_ID, "object": "v/bbb.mp4", "bytes": len(COPY_BYTES), "width": 1920, "height": 1080,
             "sourceMd5": "old", "recipeVersion": 3, "method": "repack"},
            {"driveId": BROKEN_ID, "object": "v/broken.mp4", "bytes": 99, "width": 1920, "height": 1080,
             "sourceMd5": "same", "recipeVersion": 3, "method": "as-is"},
        ]
        cm = mc.CopyMap(lister=_listing(recs), log=lambda m: None)
        cm.refresh()
        serve._COPY_MAP = cm

        def fake_stream(name, range_header=None, **kw):
            if name == "v/broken.mp4":
                raise urllib.error.HTTPError("x", 403, "Forbidden", {}, None)
            return _ranged(COPY_BYTES, range_header)
        serve.media_copies.stream_object = fake_stream

        lib = {"brands": [{"id": "t", "name": "Test", "products": []}], "videos": [
            {"id": "t-1", "type": "video", "brand": "Test", "filename": "a.mp4", "mediaUrl": f"/media/{COPY_ID}",
             "sizeMb": 40.0, "width": 1080, "height": 1080, "md5": "same", "heavy": ["big"]},
            {"id": "t-2", "type": "video", "brand": "Test", "filename": "b.mp4", "mediaUrl": f"/media/{DRIVE_ONLY}",
             "sizeMb": 0.1, "md5": "x"},
            {"id": "t-3", "type": "video", "brand": "Test", "filename": "c.mp4", "mediaUrl": f"/media/{STALE_ID}",
             "sizeMb": 0.1, "md5": "new"},
            {"id": "t-4", "type": "video", "brand": "Test", "filename": "d.mp4", "mediaUrl": f"/media/{BROKEN_ID}",
             "sizeMb": 0.0047, "md5": "same"},
        ]}
        # Never touch a real library file: point serve at throwaway paths.
        cls._saved_paths = (serve.LIBRARY_JSON, serve.MEDIA_DELIVERY_JSON)
        serve.LIBRARY_JSON = Path(_STATE) / "library-copies-test.json"
        serve.MEDIA_DELIVERY_JSON = Path(_STATE) / "media_delivery-test.json"
        serve.LIBRARY_JSON.write_text(json.dumps(lib), encoding="utf-8")
        serve._LIBRARY_CACHE.update({"mtime": 0.0, "data": None, "by_drive_id": None})

        cls._saved_methods = {n: serve.Handler.__dict__[n] for n in ("_current_user", "_require_perm")}
        serve.Handler._current_user = lambda self: {"id": "u1", "display_name": "Tester", "role": "owner"}
        serve.Handler._require_perm = lambda self, perm: {"id": "u1", "display_name": "Tester", "role": "owner"}
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for k, v in cls._saved.items():
            setattr(serve, k, v)
        serve.LIBRARY_JSON, serve.MEDIA_DELIVERY_JSON = cls._saved_paths
        serve._LIBRARY_CACHE.update({"mtime": 0.0, "data": None, "by_drive_id": None})
        mc.stream_object = cls._saved_stream
        for name, fn in cls._saved_methods.items():
            setattr(serve.Handler, name, fn)

    def _get(self, path, headers=None, method="GET", body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def test_media_serves_the_copy(self):
        r, data = self._get(f"/media/{COPY_ID}")
        self.assertEqual((r.status, data), (200, COPY_BYTES))
        self.assertEqual(r.getheader("Content-Length"), str(len(COPY_BYTES)))

    def test_media_copy_honours_range(self):
        r, data = self._get(f"/media/{COPY_ID}", {"Range": "bytes=100-199"})
        self.assertEqual(r.status, 206)
        self.assertEqual(data, COPY_BYTES[100:200])
        self.assertEqual(r.getheader("Content-Range"), f"bytes 100-199/{len(COPY_BYTES)}")

    def test_range_past_the_end_of_the_copy_is_416(self):
        r, _ = self._get(f"/media/{COPY_ID}", {"Range": f"bytes={len(COPY_BYTES) + 10}-"})
        self.assertEqual(r.status, 416)
        self.assertEqual(r.getheader("Content-Range"), f"bytes */{len(COPY_BYTES)}")

    def test_no_copy_means_drive(self):
        r, data = self._get(f"/media/{DRIVE_ONLY}")
        self.assertEqual((r.status, data), (200, DRIVE_BYTES))

    def test_a_copy_of_an_older_drive_version_is_not_used(self):
        r, data = self._get(f"/media/{STALE_ID}")
        self.assertEqual(data, DRIVE_BYTES)

    def test_bucket_failure_falls_back_to_drive(self):
        r, data = self._get(f"/media/{BROKEN_ID}")
        self.assertEqual((r.status, data), (200, DRIVE_BYTES))

    def test_via_bucket_redirects_when_links_are_public(self):
        r, _ = self._get(f"/media/{COPY_ID}?via=bucket")
        self.assertEqual(r.status, 302)
        self.assertEqual(r.getheader("Location"), "https://storage.googleapis.com/test-media/v/aaa.mp4")

    def test_via_bucket_streams_when_links_are_private(self):
        os.environ["SCREENS_MEDIA_LINKS"] = "private"
        try:
            r, data = self._get(f"/media/{COPY_ID}?via=bucket")
        finally:
            os.environ["SCREENS_MEDIA_LINKS"] = "public"
        self.assertEqual((r.status, data), (200, COPY_BYTES))

    def test_via_bucket_without_a_copy_streams_drive(self):
        r, data = self._get(f"/media/{DRIVE_ONLY}?via=bucket")
        self.assertEqual((r.status, data), (200, DRIVE_BYTES))

    def test_playlist_items_get_copy_facts_and_redirect_links(self):
        item = {"id": "t-1", "url": f"https://screens.example/media/{COPY_ID}", "sizeMb": 40.0}
        proxy = serve._with_screen_copy(item, "proxy")
        self.assertEqual(proxy["url"], item["url"])
        self.assertEqual((proxy["width"], proxy["height"]), (1920, 1080))
        self.assertEqual(proxy["sizeMb"], round(len(COPY_BYTES) / (1024 * 1024), 1))
        red = serve._with_screen_copy(item, "redirect")
        self.assertEqual(red["url"], item["url"] + "?via=bucket")
        self.assertEqual(serve._with_screen_copy({"url": f"/media/{DRIVE_ONLY}"}, "redirect")["url"],
                         f"/media/{DRIVE_ONLY}")

    def test_delivery_mode_precedence(self):
        with serve._STATE_LOCK:
            serve._media_delivery.update({"stores": {"s1": "redirect"}, "screens": {"d2": "proxy"}})
        try:
            self.assertEqual(serve._delivery_mode_for("d1", "s1"), "redirect")
            self.assertEqual(serve._delivery_mode_for("d2", "s1"), "proxy")
            self.assertEqual(serve._delivery_mode_for("d3", "s9"), "proxy")
            os.environ["SCREENS_MEDIA_LINKS"] = "private"
            self.assertEqual(serve._delivery_mode_for("d1", "s1"), "proxy")
        finally:
            os.environ["SCREENS_MEDIA_LINKS"] = "public"
            with serve._STATE_LOCK:
                serve._media_delivery.update({"stores": {}, "screens": {}})

    def test_the_library_file_is_not_looked_at_per_video(self):
        # 04/12/2026: every copy lookup looked at library.json, which on Cloud
        # Run is a gcsfuse file (about 0.1 ms a look). With 1,573 copies that
        # was 3,148 looks per /api/library and the CMS's CPU sat at 100%.
        looks = []
        real = serve.LIBRARY_JSON

        class CountingPath(type(real)):
            def stat(self, *a, **k):
                looks.append("stat")
                return super().stat(*a, **k)

            def is_file(self, *a, **k):
                looks.append("is_file")
                return super().is_file(*a, **k)

        serve.LIBRARY_JSON = CountingPath(real)
        try:
            serve._load_library()
            looks.clear()
            data, _ = serve._library_with_logos()
            for _ in range(20):
                serve._with_screen_copy({"id": "t-1", "url": f"/media/{COPY_ID}"}, "proxy")
                serve._library_lookup_by_id("t-1")
        finally:
            serve.LIBRARY_JSON = real
        self.assertEqual(looks, [])
        # ...and the overlay still did its job.
        by_id = {v["id"]: v for v in data["videos"]}
        self.assertEqual((by_id["t-1"]["width"], by_id["t-1"]["height"]), (1920, 1080))
        self.assertNotIn("screenCopy", by_id["t-3"])

    def test_library_changes_still_show(self):
        path = serve.LIBRARY_JSON
        original = path.read_text(encoding="utf-8")

        def write_title(title):
            lib = json.loads(original)
            lib["videos"][1]["title"] = title
            before = path.stat().st_mtime
            path.write_text(json.dumps(lib), encoding="utf-8")
            os.utime(path, (before + 10, before + 10))   # a newer mtime even on a coarse clock

        try:
            serve._load_library()
            # Written by something else: seen on the next look, at most
            # _LIBRARY_RECHECK_SECS later, not on every call.
            write_title("Outside")
            self.assertNotEqual(serve._library_lookup_by_id("t-2").get("title"), "Outside")
            serve._LIBRARY_CACHE["checkedAt"] -= serve._LIBRARY_RECHECK_SECS
            self.assertEqual(serve._library_lookup_by_id("t-2").get("title"), "Outside")
            # Our own writes reset "mtime" to 0, which forces a look at once.
            write_title("Ours")
            serve._LIBRARY_CACHE["mtime"] = 0.0
            self.assertEqual(serve._library_lookup_by_id("t-2").get("title"), "Ours")
        finally:
            path.write_text(original, encoding="utf-8")
            serve._LIBRARY_CACHE.update({"mtime": 0.0, "data": None, "by_drive_id": None})

    def test_delivery_settings_round_trip(self):
        r, data = self._get("/api/media-delivery", method="POST", body=json.dumps({"storeId": "s7", "mode": "redirect"}),
                            headers={"Content-Type": "application/json"})
        self.assertEqual(r.status, 200, data)
        r, data = self._get("/api/media-delivery")
        got = json.loads(data)
        self.assertEqual(got["stores"].get("s7"), "redirect")
        self.assertTrue(got["available"])
        self.assertEqual(json.loads(Path(serve.MEDIA_DELIVERY_JSON).read_text())["stores"]["s7"], "redirect")
        r, _ = self._get("/api/media-delivery", method="POST", body=json.dumps({"storeId": "s7", "mode": "bogus"}),
                         headers={"Content-Type": "application/json"})
        self.assertEqual(r.status, 400)
        self._get("/api/media-delivery", method="POST", body=json.dumps({"storeId": "s7", "mode": None}),
                  headers={"Content-Type": "application/json"})
        self.assertNotIn("s7", json.loads(self._get("/api/media-delivery")[1])["stores"])

    def test_status_endpoint(self):
        r, data = self._get("/api/screen-copies/status")
        self.assertEqual(r.status, 200)
        st = json.loads(data)
        self.assertTrue(st["configured"])
        self.assertEqual(st["copies"], 3)
        self.assertEqual(st["library"], {"videos": 4, "withCopy": 2, "stale": 1})

    def test_library_shows_the_copy(self):
        data, etag = serve._library_with_logos()
        v = {x["id"]: x for x in data["videos"]}
        self.assertEqual((v["t-1"]["width"], v["t-1"]["height"]), (1920, 1080))
        self.assertIsNone(v["t-1"]["heavy"])
        self.assertEqual(v["t-1"]["screenCopy"]["method"], "encode")
        self.assertNotIn("screenCopy", v["t-2"])
        self.assertNotIn("screenCopy", v["t-3"])          # stale copy isn't advertised
        self.assertRegex(etag, r'^"lib-[0-9a-f]{20}"$')

    def test_library_is_built_once_until_something_changes(self):
        # 05/12/2026: every screen's 5-minute library pull (about 0.9 a second
        # across the fleet), and every product-card /api/state, rebuilt the
        # whole payload: about a tenth of the CMS's CPU.
        builds = []
        real_build = serve._build_library_payload

        def counting_build():
            builds.append(1)
            return real_build()

        path = serve.LIBRARY_JSON
        original = path.read_text(encoding="utf-8")
        serve._build_library_payload = counting_build
        try:
            serve._LIBRARY_CACHE["mtime"] = 0.0
            data, etag = serve._library_with_logos()
            builds.clear()
            for _ in range(20):
                self.assertEqual(serve._library_with_logos()[1], etag)
                serve._product_card_for({"id": "t-1", "url": f"/media/{COPY_ID}"})
                serve._library_video_by_path(f"/media/{COPY_ID}")
            r, body = self._get("/api/library")
            self.assertEqual((r.status, r.getheader("ETag")), (200, etag))
            self.assertEqual(json.loads(body), data)
            r, _ = self._get("/api/library", headers={"If-None-Match": etag})
            self.assertEqual(r.status, 304)
            self.assertEqual(builds, [])

            # A change to the file is a new payload with a new ETag...
            lib = json.loads(original)
            lib["videos"][1]["title"] = "Changed " + "x" * 5000   # big enough to be gzipped
            path.write_text(json.dumps(lib), encoding="utf-8")
            serve._LIBRARY_CACHE["mtime"] = 0.0           # what our own writes do
            data2, etag2 = serve._library_with_logos()
            self.assertEqual(len(builds), 1)
            self.assertNotEqual(etag2, etag)
            self.assertTrue({v["id"]: v for v in data2["videos"]}["t-2"]["title"].startswith("Changed"))
            r, gz = self._get("/api/library", headers={"Accept-Encoding": "gzip"})
            self.assertEqual((r.getheader("Content-Encoding"), r.getheader("ETag")), ("gzip", etag2))
            self.assertEqual(json.loads(gzip.decompress(gz)), data2)
            self.assertEqual(len(builds), 1)
            # ...but the same content written again keeps its ETag, so screens
            # that already have it get a 304.
            path.write_text(json.dumps(lib), encoding="utf-8")
            serve._LIBRARY_CACHE["mtime"] = 0.0
            self.assertEqual(serve._library_with_logos()[1], etag2)
        finally:
            serve._build_library_payload = real_build
            path.write_text(original, encoding="utf-8")
            serve._LIBRARY_CACHE.update({"mtime": 0.0, "data": None, "by_drive_id": None})

    def test_a_copies_change_is_a_new_library_etag(self):
        cm = serve._COPY_MAP
        _, etag = serve._library_with_logos()
        saved = (cm._records, cm.version)
        try:
            records = dict(cm._records)
            records[COPY_ID] = {**records[COPY_ID], "width": 1280, "height": 720}
            cm._records, cm.version = records, cm.version + 1
            data, etag2 = serve._library_with_logos()
            self.assertNotEqual(etag2, etag)
            self.assertEqual({v["id"]: v for v in data["videos"]}["t-1"]["width"], 1280)
        finally:
            cm._records, cm.version = saved


if __name__ == "__main__":
    unittest.main()
