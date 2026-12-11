"""Checks for the stitched loops (stitched_loop.py).

Run from the repo root:  python -m unittest discover -s tests -v
The ffmpeg-backed checks are skipped when ffmpeg/ffprobe aren't installed.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import stitched_loop as sl  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def brand(name, *seconds, share=None):
    b = {"brand": name, "videos": [{"id": f"{name}{i}", "seconds": s} for i, s in enumerate(seconds)]}
    if share is not None:
        b["share"] = share
    return b


def shares(made):
    return {b["brand"]: b["share"] for b in made["brands"]}


class Plan(unittest.TestCase):
    def test_equal_shares_when_none_are_given(self):
        made = sl.plan([brand("T", 60), brand("P", 30), brand("A", 15)])
        self.assertEqual(shares(made), {"T": 33.3, "P": 33.3, "A": 33.3})
        self.assertEqual(made["seconds"], 180)

    def test_given_shares(self):
        made = sl.plan([brand("T", 30, share=50), brand("P", 15, share=25), brand("A", 15, share=25)])
        self.assertEqual(shares(made), {"T": 50.0, "P": 25.0, "A": 25.0})
        self.assertEqual(made["seconds"], 60)      # the shortest loop that does it

    def test_shares_need_not_add_up_to_100(self):
        self.assertEqual(shares(sl.plan([brand("T", 20, share=2), brand("P", 20, share=1)])), {"T": 66.7, "P": 33.3})

    def test_says_what_each_brand_really_gets(self):
        made = sl.plan([brand("T", 60, share=10), brand("P", 60, share=90)], max_seconds=150)
        self.assertEqual(shares(made), {"T": 50.0, "P": 50.0})
        self.assertEqual([b["wanted"] for b in made["brands"]], [10.0, 90.0])

    def test_every_video_plays(self):
        made = sl.plan([brand("T", 10, 10, 10, share=10), brand("P", 10, share=90)])
        self.assertEqual({s["video"] for s in made["slots"]}, {"T0", "T1", "T2", "P0"})

    def test_a_brand_never_follows_itself_when_it_can_be_helped(self):
        for brands in ([brand("T", 30, share=50), brand("P", 15, share=25), brand("A", 15, share=25)],
                       [brand("T", 20, 10), brand("P", 15), brand("A", 12)],
                       [brand("T", 10, share=40), brand("P", 10, share=40), brand("A", 10, share=20)]):
            order = [s["brand"] for s in sl.plan(brands)["slots"]]
            for a, b in zip(order, order[1:] + order[:1]):
                self.assertNotEqual(a, b, order)

    def test_slots_follow_on(self):
        made = sl.plan([brand("T", 20, 10), brand("P", 15), brand("A", 12)])
        at = 0
        for s in made["slots"]:
            self.assertEqual(s["start"], at)
            at += s["seconds"]
        self.assertEqual(at, made["seconds"])

    def test_too_long(self):
        with self.assertRaisesRegex(sl.LoopError, "260 s"):
            sl.plan([brand("T", 130), brand("P", 130)])

    def test_bad_requests(self):
        for brands in ([], [brand("T")], [brand("T", 10, share=0), brand("P", 10, share=5)],
                       [brand("T", 10, share=5), brand("P", 10)]):
            with self.assertRaises(sl.LoopError):
                sl.plan(brands)

    def test_whole_seconds(self):
        self.assertEqual([sl.whole_seconds(d) for d in (60.0, 15.04, 15.24, 15.25, 29.97, 0.1)],
                         [60, 15, 15, 16, 30, 1])

    def test_the_longest_loop_fits_the_tvs(self):
        for seconds in (30, 180, 200, sl.MAX_SECONDS):
            self.assertLess(seconds * sl.max_kbps(seconds) * 1000 / 8, sl.MAX_BYTES)
        self.assertEqual(sl.max_kbps(60), sl.MAX_KBPS)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class Build(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        # Nothing alike: size, frame rate, length, colour tags.
        for name, src in (("red", "color=red:s=1080x1920:r=30:d=2"), ("green", "color=lime:s=720x1280:r=24:d=1.1"),
                          ("blue", "color=blue:s=1920x1080:r=25:d=1.9")):
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", src, "-pix_fmt", "yuv420p",
                            str(cls.dir / f"{name}.mp4")], check=True)
        cls.brands = [{"brand": "R", "share": 50, "videos": [cls.dir / "red.mp4"]},
                      {"brand": "G", "share": 25, "videos": [cls.dir / "green.mp4"]},
                      {"brand": "B", "share": 25, "videos": [cls.dir / "blue.mp4"]}]
        cls.out = cls.dir / "loop.mp4"
        cls.made = sl.build(cls.brands, cls.out, cache=cls.dir / "cache")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def colour_at(self, t):
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(self.out), "-frames:v", "1",
                              "-vf", "scale=3:3", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                             capture_output=True, check=True).stdout
        mid = raw[12:15]                           # the middle of the picture
        return "RGB"[mid.index(max(mid))]

    def test_each_slot_shows_its_own_video(self):
        for s in self.made["slots"]:
            for t in (s["start"] + 0.02, s["start"] + s["seconds"] - 0.05):
                self.assertEqual(self.colour_at(t), s["brand"], t)

    def test_the_file_is_fit_for_the_screens(self):
        self.assertEqual(sl.problems(self.out, self.made["seconds"], sl.vr.load_vendored(), "portrait"), [])

    def test_pieces_join_into_one_unbroken_stream(self):
        heads = set()
        for clip in (self.dir / "cache").glob("*.mp4"):
            data = clip.read_bytes()
            at = data.index(b"avcC")
            heads.add(data[at:at + int.from_bytes(data[at - 4:at], "big") - 4])
        self.assertEqual(len(heads), 1)

    def test_warns_about_black_bars(self):
        self.assertEqual(len(self.made["warnings"]), 1)
        self.assertIn("blue.mp4", self.made["warnings"][0])

    def test_never_overwrites(self):
        with self.assertRaisesRegex(sl.LoopError, "already exists"):
            sl.build(self.brands, self.out, cache=self.dir / "cache")

    def test_missing_file(self):
        with self.assertRaisesRegex(sl.LoopError, "No such file"):
            sl.make_plan([{"brand": "X", "videos": [self.dir / "nope.mp4"]}])


if __name__ == "__main__":
    unittest.main()
