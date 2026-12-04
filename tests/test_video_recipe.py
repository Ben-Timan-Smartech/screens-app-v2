"""Checks for the shared screen video recipe (video_recipe.py).

Run from the repo root:  python -m unittest discover -s tests -v
The ffmpeg-backed checks are skipped when ffmpeg/ffprobe aren't installed.
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import video_recipe as vr  # noqa: E402

RECIPE = vr.load_vendored()
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def facts(**over):
    """A 1920x1080 H.264 clip that passes, with fields overridden."""
    f = {"codec": "h264", "profile": "Main", "level": 40, "pixFmt": "yuv420p",
         "width": 1920, "height": 1080, "displayWidth": 1920, "displayHeight": 1080,
         "sar": "1:1", "fps": 25.0, "rotation": 0, "duration": 10.0, "kbps": 4000}
    f.update(over)
    if "width" in over or "height" in over or "rotation" in over:
        turned = abs(f["rotation"]) % 180 == 90
        f["displayWidth"], f["displayHeight"] = (f["height"], f["width"]) if turned else (f["width"], f["height"])
    return f


def mp4_boxes(path, kinds):
    """A file made of empty top-level boxes, for the moov-order check."""
    with open(path, "wb") as fh:
        for k in kinds:
            fh.write(struct.pack(">I4s", 8, k.encode("latin-1")))


class RecipeFile(unittest.TestCase):
    def test_vendored_recipe_is_usable(self):
        self.assertTrue(vr.valid_recipe(RECIPE))
        self.assertGreaterEqual(RECIPE["version"], 3)
        self.assertEqual(RECIPE["check"]["maxKbps"], 12000)
        args = RECIPE["ffmpegArgs"]
        # v3: an 8M buffer, so a short busy clip can't burst past the cap.
        self.assertEqual(args[args.index("-bufsize") + 1], "8M")
        vf = RECIPE["ffmpegArgs"][RECIPE["ffmpegArgs"].index("-vf") + 1]
        # v2: square the pixels before fitting, so anamorphic isn't squashed.
        self.assertLess(vf.index("setsar=1"), vf.index("force_original_aspect_ratio"))
        self.assertEqual(RECIPE["frames"]["landscape"], [1920, 1080])
        self.assertEqual(RECIPE["frames"]["portrait"], [1080, 1920])

    def test_rejects_broken_recipes(self):
        self.assertFalse(vr.valid_recipe({}))
        bad = json.loads(json.dumps(RECIPE))
        bad["frames"]["portrait"] = [1080]
        self.assertFalse(vr.valid_recipe(bad))
        bad = json.loads(json.dumps(RECIPE))
        bad["ffmpegArgs"] = []
        self.assertFalse(vr.valid_recipe(bad))


class BuildArgs(unittest.TestCase):
    def test_fills_in_the_frame_and_keeps_order(self):
        args = vr.build_args("in.mov", "out.mp4", RECIPE, (1080, 1920))
        self.assertEqual(args[:6], ["-hide_banner", "-loglevel", "error", "-y", "-i", "in.mov"])
        self.assertEqual(args[-1], "out.mp4")
        middle = args[6:-1]
        self.assertEqual(len(middle), len(RECIPE["ffmpegArgs"]))
        vf = middle[middle.index("-vf") + 1]
        self.assertIn("scale=1080:1920:", vf)
        self.assertIn("pad=1080:1920:", vf)
        self.assertNotIn("{W}", " ".join(args))
        self.assertNotIn("{H}", " ".join(args))

    def test_run_options_go_round_the_recipe(self):
        args = vr.build_args("a", "b", RECIPE, (1920, 1080),
                             input_opts=["-threads", "2"], output_opts=["-progress", "pipe:1"])
        self.assertEqual(args[args.index("-i") - 2:args.index("-i")], ["-threads", "2"])
        self.assertEqual(args[-3:], ["-progress", "pipe:1", "b"])


class FrameFor(unittest.TestCase):
    def test_landscape_and_portrait(self):
        self.assertEqual(vr.frame_for(facts(), RECIPE), (1920, 1080))
        self.assertEqual(vr.frame_for(facts(width=1080, height=1350), RECIPE), (1080, 1920))

    def test_orientation_can_be_forced(self):
        # A splash slot decides: a landscape clip for the portrait slot.
        self.assertEqual(vr.frame_for(facts(), RECIPE, "portrait"), (1080, 1920))
        self.assertEqual(vr.frame_for(facts(width=1080, height=1920), RECIPE, "landscape"), (1920, 1080))
        # Anything else means "let the picture decide".
        self.assertEqual(vr.frame_for(facts(width=1080, height=1920), RECIPE, "sideways"), (1080, 1920))
        self.assertEqual(vr.frame_for(facts(width=1080, height=1920), RECIPE, None), (1080, 1920))

    def test_square_goes_landscape(self):
        self.assertEqual(vr.frame_for(facts(width=1080, height=1080), RECIPE), (1920, 1080))

    def test_rotation_flag_turns_it(self):
        # A phone video stored 1920x1080 with a 90 degree flag is shown upright.
        self.assertEqual(vr.frame_for(facts(width=1920, height=1080, rotation=-90), RECIPE), (1080, 1920))

    def test_non_square_pixels_count(self):
        # 1440x1080 stored with 4:3 pixels is a 16:9 picture.
        self.assertEqual(vr.frame_for(facts(width=1440, height=1080, sar="4:3"), RECIPE), (1920, 1080))
        # 1080x1200 with 2:1 pixels shows as 2160x1200: wider than tall.
        self.assertEqual(vr.frame_for(facts(width=1080, height=1200, sar="2:1"), RECIPE), (1920, 1080))
        # Rotated as well: the pixel shape applies to the stored width.
        self.assertEqual(vr.frame_for(facts(width=1200, height=1080, sar="2:1", rotation=90), RECIPE),
                         (1080, 1920))


class Check(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.good = self.dir / "good.mp4"
        mp4_boxes(self.good, ["ftyp", "moov", "mdat"])

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_good_file_passes(self):
        self.assertEqual(vr.problems_for(facts(), self.good, RECIPE), [])
        self.assertEqual(vr.problems_for(facts(width=1080, height=1920), self.good, RECIPE), [])

    def test_each_problem_is_named(self):
        cases = {
            "size 1920x1078": facts(height=1078),
            "size 1080x1080": facts(width=1080, height=1080),
            "codec hevc": facts(codec="hevc"),
            "pixel format yuv422p": facts(pixFmt="yuv422p"),
            "profile High 4:2:2": facts(profile="High 4:2:2"),
            "level 5.1": facts(level=51),
            "60 fps": facts(fps=60.0),
            "non-square pixels 4:3": facts(sar="4:3"),
            "rotation flag 90": facts(width=1080, height=1920, rotation=90),
            "bitrate 15.0 Mbps": facts(kbps=15000),
        }
        for expected, f in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, vr.problems_for(f, self.good, RECIPE))

    def test_bitrate_cap(self):
        cap = RECIPE["check"]["maxKbps"]
        self.assertEqual(vr.problems_for(facts(kbps=cap), self.good, RECIPE), [])
        self.assertEqual(vr.problems_for(facts(kbps=cap + 1), self.good, RECIPE),
                         [f"bitrate {(cap + 1) / 1000:.1f} Mbps"])
        self.assertEqual(vr.problems_for(facts(kbps=0), self.good, RECIPE), [])  # unknown: not held against it

    def test_forced_orientation_must_match(self):
        self.assertEqual(vr.problems_for(facts(), self.good, RECIPE, "portrait"),
                         ["size 1920x1080, not the portrait frame"])
        self.assertEqual(vr.problems_for(facts(), self.good, RECIPE, "landscape"), [])
        self.assertEqual(vr.problems_for(facts(width=1080, height=1920), self.good, RECIPE, "portrait"), [])

    def test_moov_after_mdat_is_not_web_optimised(self):
        late = self.dir / "late.mp4"
        mp4_boxes(late, ["ftyp", "mdat", "moov"])
        self.assertEqual(vr.problems_for(facts(), late, RECIPE), ["not web-optimised"])

    def test_unreadable(self):
        self.assertEqual(vr.problems_for(None, self.good, RECIPE), ["unreadable"])


class FakeCloud:
    def __init__(self, recipe=None, recipe_error=None, encode_result=None, encode_error=None):
        self._recipe, self._recipe_error = recipe, recipe_error
        self._result, self._encode_error = encode_result, encode_error
        self.recipe_calls = 0
        self.encode_calls = 0
        self.orientations = []
        self.host = "compressor.test"

    def recipe(self):
        self.recipe_calls += 1
        if self._recipe_error:
            raise self._recipe_error
        return self._recipe

    def encode_bytes(self, data, ext, on_stage=None, orientation=None):
        self.encode_calls += 1
        self.orientations.append(orientation)
        if self._encode_error:
            raise self._encode_error
        return self._result


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class RecipeSourceOrder(unittest.TestCase):
    def test_cloud_recipe_is_used_and_cached(self):
        cloud_recipe = json.loads(json.dumps(RECIPE))
        cloud_recipe["version"] = 99
        cloud, clock = FakeCloud(recipe=cloud_recipe), Clock()
        src = vr.RecipeSource(cloud=cloud, ttl=3600, clock=clock)
        self.assertEqual(src.get(), (cloud_recipe, "cloud"))
        clock.t += 60
        self.assertEqual(src.get()[1], "cloud")
        self.assertEqual(cloud.recipe_calls, 1)
        clock.t += 3600
        src.get()
        self.assertEqual(cloud.recipe_calls, 2)

    def test_falls_back_to_the_vendored_copy(self):
        cloud, clock = FakeCloud(recipe_error=OSError("down")), Clock()
        src = vr.RecipeSource(cloud=cloud, retry_after=300, clock=clock)
        with mock.patch("sys.stderr"):
            self.assertEqual(src.get(), (RECIPE, "vendored"))
            clock.t += 10
            src.get()
            self.assertEqual(cloud.recipe_calls, 1)  # not asked again straight away
            clock.t += 300
            src.get()
            self.assertEqual(cloud.recipe_calls, 2)

    def test_a_broken_cloud_recipe_is_not_used(self):
        cloud = FakeCloud(recipe={"version": 2})
        with mock.patch("sys.stderr"):
            self.assertEqual(vr.RecipeSource(cloud=cloud).get(), (RECIPE, "vendored"))

    def test_no_cloud_means_vendored(self):
        self.assertEqual(vr.RecipeSource().get(), (RECIPE, "vendored"))


class CompressOrder(unittest.TestCase):
    """Which path compress_for_fleet takes, with probe/check/ffmpeg faked."""

    def run_it(self, *, source_problems, cloud=None, local_ok=True, local_result_problems=(),
               cloud_result_problems=(), ffmpeg="ffmpeg", ffprobe="ffprobe", orientation=None):
        calls = {"ffmpeg": 0, "cmds": []}
        checks = []

        def fake_problems_for(f, path, recipe, orient=None):
            return list(source_problems)

        def fake_check(path, recipe, ffprobe_bin="ffprobe", orient=None):
            checks.append(Path(path).name)
            if Path(path).name == "cloud.mp4":
                return list(cloud_result_problems)
            return list(local_result_problems)

        def fake_run(cmd, timeout, duration, progress):
            calls["ffmpeg"] += 1
            calls["cmds"].append(cmd)
            Path(cmd[-1]).write_bytes(b"LOCAL")
            return (True, "") if local_ok else (False, "ffmpeg failed (1): boom")

        logs = []
        with mock.patch.object(vr, "probe", return_value=facts(width=1080, height=1080)), \
             mock.patch.object(vr, "problems_for", side_effect=fake_problems_for), \
             mock.patch.object(vr, "check", side_effect=fake_check), \
             mock.patch.object(vr, "_run_ffmpeg", side_effect=fake_run):
            out = vr.compress_for_fleet(b"ORIGINAL", "mov", recipes=vr.RecipeSource(), cloud=cloud,
                                        ffmpeg=ffmpeg, ffprobe=ffprobe, log=logs.append,
                                        orientation=orientation)
        return out, calls, logs

    def test_a_file_that_passes_is_kept_untouched(self):
        cloud = FakeCloud(encode_result=(b"CLOUD", {}))
        (data, ext, info), calls, _ = self.run_it(source_problems=[], cloud=cloud)
        self.assertEqual((data, ext), (b"ORIGINAL", "mov"))
        self.assertFalse(info["compressed"])
        self.assertEqual(info["compressNote"], "already fits the screens")
        self.assertEqual((cloud.encode_calls, calls["ffmpeg"]), (0, 0))

    def test_only_not_web_optimised_is_repacked(self):
        (data, ext, info), calls, _ = self.run_it(source_problems=["not web-optimised"])
        self.assertEqual((data, ext, info["compressedBy"]), (b"LOCAL", "mp4", "repack"))
        self.assertEqual(calls["ffmpeg"], 1)

    def test_cloud_first(self):
        cloud = FakeCloud(encode_result=(b"CLOUD", {"width": 1920, "height": 1080, "recipeVersion": 1}))
        (data, ext, info), calls, logs = self.run_it(source_problems=["size 1080x1080"], cloud=cloud)
        self.assertEqual((data, ext), (b"CLOUD", "mp4"))
        self.assertEqual(info["compressedBy"], "cloud")
        self.assertEqual(calls["ffmpeg"], 0)
        self.assertFalse(any("://" in m for m in logs))

    def test_cloud_failure_falls_back_to_local(self):
        err = vr.CloudError("signed link https://storage.example/obj?X-Goog-Signature=abc expired")
        cloud = FakeCloud(encode_error=err)
        (data, ext, info), calls, logs = self.run_it(source_problems=["size 1080x1080"], cloud=cloud)
        self.assertEqual((data, info["compressedBy"]), (b"LOCAL", "server"))
        self.assertEqual(calls["ffmpeg"], 1)
        self.assertTrue(any("compressor.test" in m for m in logs))
        self.assertFalse(any("://" in m or "Signature" in m for m in logs), logs)

    def test_cloud_result_that_fails_our_check_falls_back_to_local(self):
        cloud = FakeCloud(encode_result=(b"CLOUD", {}))
        (data, _, info), calls, _ = self.run_it(source_problems=["size 1080x1080"], cloud=cloud,
                                                cloud_result_problems=["size 1080x1080"])
        self.assertEqual((data, info["compressedBy"]), (b"LOCAL", "server"))

    def test_local_result_that_fails_the_check_keeps_the_original(self):
        (data, ext, info), _, _ = self.run_it(source_problems=["size 1080x1080"],
                                              local_result_problems=["size 1080x1078"])
        self.assertEqual((data, ext), (b"ORIGINAL", "mov"))
        self.assertFalse(info["compressed"])
        self.assertIn("didn't meet the screen recipe", info["compressNote"])

    def test_local_ffmpeg_failure_keeps_the_original(self):
        (data, _, info), _, _ = self.run_it(source_problems=["codec hevc"], local_ok=False)
        self.assertEqual(data, b"ORIGINAL")
        self.assertEqual(info["compressNote"], "compression failed, kept the original")

    def test_splash_orientation_reaches_cloud_and_local(self):
        cloud = FakeCloud(encode_result=(b"CLOUD", {}))
        self.run_it(source_problems=["size 1920x1080, not the portrait frame"], cloud=cloud,
                    orientation="portrait")
        self.assertEqual(cloud.orientations, ["portrait"])
        _, calls, _ = self.run_it(source_problems=["size 1920x1080, not the portrait frame"],
                                  orientation="portrait")
        vf = calls["cmds"][0][calls["cmds"][0].index("-vf") + 1]
        self.assertIn("pad=1080:1920:", vf)

    def test_library_uploads_leave_orientation_to_the_picture(self):
        cloud = FakeCloud(encode_result=(b"CLOUD", {}))
        self.run_it(source_problems=["size 1080x1080"], cloud=cloud)
        self.assertEqual(cloud.orientations, [None])
        _, calls, _ = self.run_it(source_problems=["size 1080x1080"])
        vf = calls["cmds"][0][calls["cmds"][0].index("-vf") + 1]
        self.assertIn("pad=1920:1080:", vf)  # the faked probe says 1080x1080: landscape

    def test_no_cloud_and_no_ffmpeg(self):
        data, ext, info = vr.compress_for_fleet(b"X", "mp4", recipes=vr.RecipeSource())
        self.assertEqual((data, info["compressNote"]), (b"X", "ffmpeg isn't installed on the server"))

    def test_cloud_failure_with_no_local_ffmpeg_keeps_the_original(self):
        cloud = FakeCloud(encode_error=OSError("down"))
        data, _, info = vr.compress_for_fleet(b"X", "mp4", recipes=vr.RecipeSource(), cloud=cloud,
                                              log=lambda m: None)
        self.assertEqual((data, info["compressNote"]), (b"X", "the cloud compressor failed, kept the original"))


class CloudClient(unittest.TestCase):
    """CloudCompressor against a fake urlopen: the key goes to the API calls
    only, never to the signed links."""

    def test_round_trip(self):
        seen = []
        bodies = []

        class Resp:
            def __init__(self, body):
                self._b = body

            def read(self):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout=0):
            seen.append((req.get_method(), req.full_url, req.get_header("X-api-key")))
            if req.full_url.endswith("/upload-url"):
                return Resp(json.dumps({"uploadUrl": "https://up.example/signed", "objectName": "o/1"}).encode())
            if req.full_url == "https://up.example/signed":
                return Resp(b"")
            if req.full_url.endswith("/encode"):
                bodies.append(json.loads(req.data))
                return Resp(json.dumps({"downloadUrl": "https://down.example/signed", "bytes": 3,
                                        "width": 1920, "height": 1080, "recipeVersion": 1,
                                        "problems": []}).encode())
            if req.full_url == "https://down.example/signed":
                return Resp(b"OUT")
            raise AssertionError(req.full_url)

        c = vr.CloudCompressor("https://compressor.example/", "KEY", urlopen=urlopen)
        out, meta = c.encode_bytes(b"IN", "mov")
        self.assertEqual(out, b"OUT")
        self.assertEqual(meta["width"], 1920)
        self.assertEqual([s[0] for s in seen], ["POST", "PUT", "POST", "GET"])
        self.assertEqual(seen[0][2], "KEY")
        self.assertIsNone(seen[1][2])
        self.assertEqual(seen[2][2], "KEY")
        self.assertIsNone(seen[3][2])
        self.assertEqual(c.host, "compressor.example")
        self.assertEqual(bodies[-1], {"objectName": "o/1"})
        c.encode_bytes(b"IN", "mov", orientation="portrait")
        self.assertEqual(bodies[-1], {"objectName": "o/1", "orientation": "portrait"})

    def test_cut_off_download_is_an_error(self):
        class Resp:
            def __init__(self, b):
                self.b = b

            def read(self):
                return self.b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(req, timeout=0):
            if req.full_url.endswith("/upload-url"):
                return Resp(json.dumps({"uploadUrl": "https://u/s", "objectName": "o"}).encode())
            if req.full_url.endswith("/encode"):
                return Resp(json.dumps({"downloadUrl": "https://d/s", "bytes": 10}).encode())
            return Resp(b"abc")

        with self.assertRaises(vr.CloudError):
            vr.CloudCompressor("https://c", "K", urlopen=urlopen).encode_bytes(b"x", "mp4")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not installed")
class RealFfmpeg(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, name, size, extra=()):
        p = self.dir / name
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30",
                        "-t", "2", *extra, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(p)], check=True)
        return p.read_bytes()

    def compress(self, data, ext="mp4", orientation=None):
        return vr.compress_for_fleet(data, ext, recipes=vr.RecipeSource(), ffmpeg=FFMPEG,
                                     ffprobe=FFPROBE, log=lambda m: None, orientation=orientation)

    def picture_box(self, data):
        """Where the picture sits inside the frame, from ffmpeg's cropdetect:
        (w, h, x, y). A full frame is (1920, 1080, 0, 0)."""
        p = self.dir / "box.mp4"
        p.write_bytes(data)
        res = subprocess.run([FFMPEG, "-hide_banner", "-i", str(p), "-frames:v", "5",
                              "-vf", "cropdetect=limit=24:round=2:reset=0", "-f", "null", "-"],
                             capture_output=True)
        lines = [ln for ln in res.stderr.decode("utf-8", "replace").splitlines() if "crop=" in ln]
        w, h, x, y = lines[-1].rsplit("crop=", 1)[1].split()[0].split(":")
        return int(w), int(h), int(x), int(y)

    def test_anamorphic_fills_the_frame(self):
        # 1440x1080 with 4:3 pixels is a 16:9 picture: it must fill 1920x1080,
        # not come out squashed to 1440 wide with bars (the v1 recipe did that).
        data = self.make("ana.mp4", "1440x1080", extra=("-vf", "setsar=4/3"))
        out, _, info = self.compress(data)
        self.assertEqual((info["width"], info["height"]), (1920, 1080))
        self.assertEqual(self.picture_box(out), (1920, 1080, 0, 0))
        # The plain encode() helper gives the same.
        dst = self.dir / "ana_enc.mp4"
        self.assertEqual(vr.encode(self.dir / "ana.mp4", dst, RECIPE, FFMPEG, FFPROBE), (1920, 1080))
        self.assertEqual(self.picture_box(dst.read_bytes()), (1920, 1080, 0, 0))

    def test_a_heavy_file_is_re_encoded(self):
        # Fits the screens in every way except its 20 Mbps average (constant
        # bitrate, padded), so only the bitrate cap sends it to the encoder.
        data = self.make("heavy.mp4", "1920x1080", extra=(
            "-b:v", "20M", "-minrate", "20M", "-maxrate", "20M", "-bufsize", "20M",
            "-x264-params", "nal-hrd=cbr", "-profile:v", "high", "-level:v", "4.1",
            "-preset", "ultrafast", "-movflags", "+faststart"))
        src = self.dir / "heavy.mp4"
        before = vr.check(src, RECIPE, FFPROBE)
        self.assertEqual(len(before), 1, before)
        self.assertTrue(before[0].startswith("bitrate "), before)
        out, _, info = self.compress(data)
        self.assertEqual(info.get("compressedBy"), "server")
        got = self.dir / "light.mp4"
        got.write_bytes(out)
        self.assertLessEqual(vr.probe(got, FFPROBE)["kbps"], RECIPE["check"]["maxKbps"])
        self.assertEqual(vr.check(got, RECIPE, FFPROBE), [])

    def test_short_busy_clips_pass_their_own_check(self):
        # A few seconds of pure noise is the worst case for the bitrate cap:
        # with v2's 16M buffer the recipe's own output averaged over 10 Mbps
        # on a 2 s clip and was thrown away. Its output must pass its check.
        for secs in (2, 5):
            with self.subTest(seconds=secs):
                p = self.dir / f"busy{secs}.mp4"
                subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi",
                                "-i", "testsrc2=size=1920x1080:rate=30", "-t", str(secs),
                                "-vf", "noise=alls=80:allf=t+u", "-c:v", "libx264", "-preset", "ultrafast",
                                "-crf", "18", "-pix_fmt", "yuv420p", str(p)], check=True)
                out, _, info = self.compress(p.read_bytes())
                self.assertEqual(info.get("compressedBy"), "server", info)
                got = self.dir / f"busy{secs}_out.mp4"
                got.write_bytes(out)
                self.assertEqual(vr.check(got, RECIPE, FFPROBE), [])
                self.assertLessEqual(vr.probe(got, FFPROBE)["kbps"], RECIPE["check"]["maxKbps"])

    def test_forced_portrait_pads_a_landscape_clip(self):
        # Passes as landscape, but it's for the portrait splash slot.
        data = self.make("land.mp4", "1920x1080", extra=("-movflags", "+faststart"))
        out, _, info = self.compress(data, orientation="portrait")
        self.assertEqual((info["width"], info["height"]), (1080, 1920))
        got = self.dir / "port.mp4"
        got.write_bytes(out)
        self.assertEqual(vr.check(got, RECIPE, FFPROBE, "portrait"), [])
        w, h, x, y = self.picture_box(out)
        self.assertEqual((w, x), (1080, 0))
        self.assertLess(h, 700)  # a 16:9 band across the middle of the tall frame

    def test_square_comes_out_padded_to_1920x1080(self):
        out, ext, info = self.compress(self.make("sq.mp4", "1080x1080"))
        self.assertEqual((ext, info["compressedBy"], info["width"], info["height"]),
                         ("mp4", "server", 1920, 1080))
        got = self.dir / "got.mp4"
        got.write_bytes(out)
        self.assertEqual(vr.check(got, RECIPE, FFPROBE), [])

    def test_portrait_comes_out_1080x1920(self):
        out, _, info = self.compress(self.make("p.mp4", "1080x1350"))
        self.assertEqual((info["width"], info["height"]), (1080, 1920))

    def test_late_moov_is_only_repacked(self):
        data = self.make("late.mp4", "1920x1080")  # ffmpeg's default puts moov last
        out, ext, info = self.compress(data)
        self.assertEqual(info.get("compressedBy"), "repack")
        got = self.dir / "got.mp4"
        got.write_bytes(out)
        self.assertEqual(vr.check(got, RECIPE, FFPROBE), [])

    def test_a_passing_file_is_returned_unchanged(self):
        data = self.make("ok.mp4", "1920x1080", extra=("-movflags", "+faststart"))
        out, ext, info = self.compress(data)
        self.assertIs(out, data)
        self.assertEqual(info["compressNote"], "already fits the screens")


if __name__ == "__main__":
    unittest.main()
