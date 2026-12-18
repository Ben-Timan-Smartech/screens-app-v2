"""Drive library scan (18/12/2026): the batched folder walk that replaced
one Drive call per folder, and one-brand refreshes queued behind a running
scan instead of being dropped."""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import drive_client  # noqa: E402

FOLDER = "application/vnd.google-apps.folder"


# ── A fake Drive ─────────────────────────────────────────────────────

class FakeDrive:
    """Just enough of the Drive v3 files().list API for the walkers.

    Children come back in the order they were added, whichever query asks
    (one parent or many), so the old and new walkers see the same order.
    `fail_ids` always error; `max_parents` makes any query naming more
    parents than that fail, like a query Drive finds too long."""

    def __init__(self, page_size=None, fail_ids=(), max_parents=None):
        self.items: list[dict] = []
        self.calls: list[list[str]] = []
        self.page_size = page_size
        self.fail_ids = set(fail_ids)
        self.max_parents = max_parents

    def add(self, parent, name, mime="video/mp4", fid=None):
        fid = fid or f"id{len(self.items):04d}{name.replace(' ', '')}"
        self.items.append({"id": fid, "name": name, "mimeType": mime, "parents": [parent],
                           "size": "1048576", "md5Checksum": "m" + fid})
        return fid

    def folder(self, parent, name):
        return self.add(parent, name, FOLDER)

    # files().list(...).execute(...)
    def files(self):
        return self

    def list(self, q, pageToken=None, pageSize=100, **_):
        import re
        parents = re.findall(r"'([^']+)' in parents", q)
        drive = self

        class _Req:
            def execute(self, num_retries=0):
                drive.calls.append(parents)
                if drive.max_parents and len(parents) > drive.max_parents:
                    raise RuntimeError("query too complex")
                if drive.fail_ids & set(parents):
                    raise RuntimeError("HttpError 500")
                hits = [i for i in drive.items
                        if i["parents"][0] in parents
                        and (i["mimeType"] == FOLDER or i["mimeType"].startswith(("video/", "image/")))]
                # Drive promises no order across parents: hand them back
                # last-named parent first (each parent's own children stay
                # in order), so nothing can lean on the query's order.
                hits.sort(key=lambda i: -parents.index(i["parents"][0]))
                size = drive.page_size or pageSize
                start = int(pageToken or 0)
                page = hits[start:start + size]
                resp = {"files": [dict(i) for i in page]}
                if start + size < len(hits):
                    resp["nextPageToken"] = str(start + size)
                return resp
        return _Req()


def _brand_tree(drive: FakeDrive, root: str, brand: str, n_sub: int = 2) -> str:
    """A brand folder with files at two depths, a skipped Old folder, a
    non-media file and a duplicate name in a subfolder."""
    b = drive.folder(root, brand)
    drive.add(b, f"{brand} hero.mp4")
    drive.add(b, f"{brand} still.JPG", "image/jpeg")
    drive.add(b, "notes.txt", "text/plain")
    drive.add(b, "readme.pdf", "application/pdf")
    old = drive.folder(b, "Old")
    drive.add(old, f"{brand} retired.mp4")
    for s in range(n_sub):
        sub = drive.folder(b, f"Videos {s}")
        drive.add(sub, f"{brand} loop {s}.mov", "video/quicktime")
        drive.add(sub, f"{brand} hero.mp4")          # same name as the top-level one
        deep = drive.folder(sub, "Compressed")
        drive.add(deep, f"{brand} loop {s} small.mp4")
        drive.add(deep, "weird.webm", "video/webm")  # not a kept extension
    return b


class WalkTest(unittest.TestCase):
    def _drive(self, brands=30, **kw):
        drive = FakeDrive(**kw)
        roots = {}
        for i in range(brands):
            name = f"Brand {i:02d}"
            roots[_brand_tree(drive, "ROOT", name, n_sub=1 + i % 3)] = name
        return drive, roots

    def _old(self, drive, roots):
        with mock.patch.object(drive_client, "_get_service", return_value=drive):
            return {key: drive_client.list_videos_recursive(fid) for fid, key in roots.items()}

    def _new(self, drive, roots, **kw):
        with mock.patch.object(drive_client, "_get_service", return_value=drive):
            return drive_client.walk_media_trees(roots, **kw)

    def test_same_files_as_the_one_folder_at_a_time_walk(self):
        drive, roots = self._drive()
        old = self._old(drive, roots)
        new, failed = self._new(drive, roots, batch_size=7)
        self.assertEqual(failed, set())
        self.assertEqual(set(new), set(old))
        for key in old:
            self.assertEqual(sorted(f["id"] for f in new[key]), sorted(f["id"] for f in old[key]), key)
            names = {f["name"] for f in new[key]}
            self.assertNotIn(f"{key} retired.mp4", names)   # Old folder skipped
            self.assertNotIn("notes.txt", names)
            self.assertNotIn("weird.webm", names)

    def test_walk_rank_reproduces_the_old_order(self):
        drive, roots = self._drive()
        old = self._old(drive, roots)
        new, _ = self._new(drive, roots, batch_size=5)
        for key in old:
            by_rank = [f["id"] for f in sorted(new[key], key=lambda f: f["_walkRank"])]
            self.assertEqual(by_rank, [f["id"] for f in old[key]], key)

    def test_far_fewer_drive_calls(self):
        drive, roots = self._drive(brands=60)
        self._old(drive, roots)
        old_calls = len(drive.calls)
        drive.calls.clear()
        self._new(drive, roots, batch_size=40)
        self.assertLess(len(drive.calls) * 10, old_calls)
        self.assertTrue(all(len(c) <= 40 for c in drive.calls))

    def test_pages_are_followed(self):
        drive, roots = self._drive(page_size=3)
        old = self._old(drive, roots)
        new, _ = self._new(drive, roots, batch_size=8)
        self.assertEqual(sum(len(v) for v in new.values()), sum(len(v) for v in old.values()))

    def test_every_brand_reported_done_once(self):
        drive, roots = self._drive()
        done = []
        self._new(drive, roots, batch_size=6, on_root_done=done.append)
        self.assertEqual(sorted(done), sorted(roots.values()))

    def test_a_failing_folder_only_costs_its_own_brand(self):
        drive, roots = self._drive()
        bad_brand = "Brand 07"
        bad_root = next(fid for fid, k in roots.items() if k == bad_brand)
        bad_sub = next(i["id"] for i in drive.items if i["parents"] == [bad_root] and i["name"] == "Videos 0")
        drive.fail_ids = {bad_sub}
        with mock.patch("builtins.print"):
            new, failed = self._new(drive, roots, batch_size=10)
        self.assertEqual(failed, {bad_brand})
        drive.fail_ids = set()
        clean = self._old(drive, roots)
        for key in roots.values():
            if key != bad_brand:
                self.assertEqual(sorted(f["id"] for f in new[key]), sorted(f["id"] for f in clean[key]))

    def test_a_query_drive_finds_too_long_is_split(self):
        drive, roots = self._drive(max_parents=4)
        old = self._old(drive, roots)
        with mock.patch("builtins.print"):
            new, failed = self._new(drive, roots, batch_size=40)
        self.assertEqual(failed, set())
        for key in old:
            self.assertEqual(sorted(f["id"] for f in new[key]), sorted(f["id"] for f in old[key]))


# ── scan-videos.py on top of the walk ────────────────────────────────

def _load_scanner():
    spec = importlib.util.spec_from_file_location("scan_videos_under_test", ROOT / "scan-videos.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ScannerTest(unittest.TestCase):
    def setUp(self):
        self.scan = _load_scanner()
        self.tmp = tempfile.mkdtemp(prefix="scan-test-")
        self.scan.LIBRARY_JSON = Path(self.tmp) / "library.json"
        self.drive, roots = WalkTest()._drive(brands=4)
        self.scan.BRANDS.clear()
        for fid, name in roots.items():
            self.scan.BRANDS.append({"folder": name, "name": name, "id": self.scan._slugify(name),
                                     "products": [], "_drive_id": fid})

    def _collect(self):
        with mock.patch.object(drive_client, "_get_service", return_value=self.drive), \
                mock.patch("builtins.print"):
            return self.scan.collect_videos_drive()

    def _collect_old_way(self):
        """What collect_videos_drive produced before 18/12: one walk per
        brand, files sorted by name (stable over the walk's order)."""
        out = {}
        with mock.patch.object(drive_client, "_get_service", return_value=self.drive):
            for b in self.scan.BRANDS:
                files = drive_client.list_videos_recursive(b["_drive_id"])
                files.sort(key=lambda f: f.get("name", "").lower())
                for i, f in enumerate(files):
                    if self.scan._media_kind(f["name"]) == "video":
                        out[f"{b['id']}-{i + 1}"] = f["id"]
        return out

    def test_ids_match_the_old_scan(self):
        new = {v["id"]: v["mediaUrl"].rsplit("/", 1)[1] for v in self._collect() if v["type"] == "video"}
        self.assertEqual(new, self._collect_old_way())

    def test_progress_counts_every_brand(self):
        lines = []
        with mock.patch.object(drive_client, "_get_service", return_value=self.drive), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: lines.append(" ".join(map(str, a)))):
            self.scan.collect_videos_drive()
        progress = [l for l in lines if l.startswith("PROGRESS: ")]
        self.assertEqual(len(progress), 4)
        self.assertTrue(progress[-1].startswith("PROGRESS: 4/4 "))

    def test_same_named_files_keep_last_scans_ids(self):
        first = self._collect()
        brand_id = self.scan.BRANDS[0]["id"]
        dupes = [v for v in first if v["id"].startswith(brand_id + "-") and v["filename"].endswith(" hero.mp4")]
        self.assertGreaterEqual(len(dupes), 2)
        # Pretend last scan numbered the two the other way round.
        a, b = dupes[0], dupes[1]
        swapped = [dict(v) for v in first]
        for v in swapped:
            if v["mediaUrl"] == a["mediaUrl"]:
                v["id"] = b["id"]
            elif v["mediaUrl"] == b["mediaUrl"]:
                v["id"] = a["id"]
        self.scan.LIBRARY_JSON.write_text(json.dumps({"videos": swapped}), encoding="utf-8")
        again = {v["mediaUrl"]: v["id"] for v in self._collect()}
        self.assertEqual(again[a["mediaUrl"]], b["id"])
        self.assertEqual(again[b["mediaUrl"]], a["id"])

    def test_a_brand_with_a_drive_error_is_skipped(self):
        bad = self.scan.BRANDS[1]
        self.drive.fail_ids = {bad["_drive_id"]}
        videos = self._collect()
        self.assertFalse(any(v["brand"] == bad["name"] for v in videos))
        self.assertTrue(any(v["brand"] == self.scan.BRANDS[0]["name"] for v in videos))


# ── One-brand refreshes queue behind a running scan ─────────────────

_FAKE_SCAN = r'''
import os, sys, time
from pathlib import Path
log = Path(os.environ["FAKE_SCAN_LOG"])
with log.open("a", encoding="utf-8") as f:
    f.write((os.environ.get("SCREENS_SCAN_ONLY_BRAND") or "<full>") + "\n")
print("PROGRESS: 1/1 Somebrand", flush=True)
release = Path(os.environ["FAKE_SCAN_RELEASE"])
for _ in range(600):
    if release.exists():
        break
    time.sleep(0.05)
'''


class QueueTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import serve
        cls.serve = serve

    def setUp(self):
        s = self.serve
        self.dir = Path(tempfile.mkdtemp(prefix="fake-scan-"))
        (self.dir / "scan-videos.py").write_text(_FAKE_SCAN, encoding="utf-8")
        self.log = self.dir / "scans.log"
        self.release = self.dir / "release"
        env = {"FAKE_SCAN_LOG": str(self.log), "FAKE_SCAN_RELEASE": str(self.release)}
        patches = [mock.patch.object(s, "PROJECT", self.dir), mock.patch.dict(os.environ, env)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with s._SYNC_LOCK:
            s._sync_state["running"] = False
            s._sync_state["queuedBrands"] = []

    def _wait(self, cond, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def _scans(self):
        return self.log.read_text(encoding="utf-8").split() if self.log.exists() else []

    def test_refresh_during_a_scan_runs_after_it(self):
        s = self.serve
        first = threading.Thread(target=s.run_library_scan, kwargs={"force_full": True}, daemon=True)
        first.start()
        self.assertTrue(self._wait(lambda: self._scans() == ["<full>"]))

        self.assertEqual(s.run_library_scan(force_full=True, only_brand="CLEANR"), {"ok": True, "queued": True})
        self.assertEqual(s.run_library_scan(force_full=True, only_brand="cleanr")["queued"], True)
        self.assertEqual(s.run_library_scan(force_full=True, only_brand="Oval")["queued"], True)
        self.assertEqual(s.run_library_scan(force_full=True), {"ok": False, "error": "already running"})
        with s._SYNC_LOCK:
            self.assertEqual(s._sync_state["queuedBrands"], ["CLEANR", "Oval"])

        # Nothing may see the scanner idle until the queue is empty.
        idle_seen = []
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                with s._SYNC_LOCK:
                    if not s._sync_state["running"] and s._sync_state["queuedBrands"] != []:
                        idle_seen.append(list(s._sync_state["queuedBrands"]))
                    if not s._sync_state["running"] and len(self._scans()) < 3:
                        idle_seen.append("idle before the queued refreshes ran")
                time.sleep(0.002)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        with mock.patch("sys.stderr"):
            self.release.write_text("go", encoding="utf-8")
            first.join(timeout=30)
        stop.set()
        watcher.join(timeout=5)
        self.assertFalse(first.is_alive())
        self.assertEqual(self._scans(), ["<full>", "CLEANR", "Oval"])
        self.assertEqual(idle_seen, [])
        with s._SYNC_LOCK:
            self.assertFalse(s._sync_state["running"])
            self.assertEqual(s._sync_state["queuedBrands"], [])

    def test_refresh_when_idle_runs_straight_away(self):
        s = self.serve
        self.release.write_text("go", encoding="utf-8")
        with mock.patch("sys.stderr"):
            res = s.run_library_scan(force_full=True, only_brand="CLEANR")
        self.assertNotIn("queued", res)
        self.assertEqual(self._scans(), ["CLEANR"])
        self.assertFalse(s._sync_state["running"])


if __name__ == "__main__":
    unittest.main()
