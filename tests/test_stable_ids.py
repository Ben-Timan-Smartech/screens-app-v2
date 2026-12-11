"""Library ids stay put across scans, and a playlist save never gives a screen
two files under one id (Flexispot Portago on PH.GD2, 07/12/2026)."""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import serve  # noqa: E402

_spec = importlib.util.spec_from_file_location("scan_videos", ROOT / "scan-videos.py")
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)


def vid(id_, url, **kw):
    return {"id": id_, "mediaUrl": url, "brand": kw.pop("brand", "Flexispot"), **kw}


def item(id_, url):
    return {"id": id_, "url": url, "type": "video"}


class StableIdsTest(unittest.TestCase):
    def test_new_file_does_not_renumber_the_brand(self):
        prev = [vid("flexispot-1", "/media/TRIM")]
        # Portago sorts first, so the scanner numbers it 1 and Trim 2.
        scanned = [vid("flexispot-1", "/media/PORTAGO"), vid("flexispot-2", "/media/TRIM")]
        out = {v["mediaUrl"]: v["id"] for v in scan._stable_ids(scanned, prev)}
        self.assertEqual(out["/media/TRIM"], "flexispot-1")
        self.assertEqual(out["/media/PORTAGO"], "flexispot-PORTAGO")

    def test_removed_files_id_is_not_handed_on(self):
        prev = [vid("punkt-1", "/media/A"), vid("punkt-2", "/media/B")]
        scanned = [vid("punkt-1", "/media/B")]           # A was deleted
        self.assertEqual(scan._stable_ids(scanned, prev)[0]["id"], "punkt-2")
        later = [vid("punkt-1", "/media/C"), vid("punkt-2", "/media/B")]
        out = {v["mediaUrl"]: v["id"] for v in scan._stable_ids(later, scanned)}
        self.assertEqual(out["/media/B"], "punkt-2")
        self.assertEqual(out["/media/C"], "punkt-C")    # never punkt-1

    def test_brand_ids_with_hyphens_and_reserved_ids(self):
        scanned = [vid("bang-olufsen-1", "/media/X", brand="Bang & Olufsen")]
        out = scan._stable_ids(scanned, [], reserved={"bang-olufsen-X"})
        self.assertEqual(out[0]["id"], "bang-olufsen-X-2")

    def test_same_file_twice_gets_two_ids(self):
        scanned = [vid("oval-1", "/media/Q"), vid("oval-2", "/media/Q")]
        ids = [v["id"] for v in scan._stable_ids(scanned, [])]
        self.assertEqual(len(set(ids)), 2)

    def test_uploads_ids_are_reserved(self):
        prev = [vid("anker-ZZZ", "/uploaded/anker/clip.mp4", brand="Anker")]
        scanned = [vid("anker-1", "/media/ZZZ", brand="Anker")]
        self.assertEqual(scan._stable_ids(scanned, prev)[0]["id"], "anker-ZZZ-2")

    def test_local_paths_get_a_hash_not_the_path(self):
        scanned = [vid("dvx-1", "/media/DVX/Aurora launch.mp4", brand="DVX")]
        new_id = scan._stable_ids(scanned, [])[0]["id"]
        self.assertRegex(new_id, r"^dvx-[0-9a-f]{12}$")


class PlaylistMergeTest(unittest.TestCase):
    def test_append_with_a_clashing_id_adds_the_video(self):
        # PH.GD2: the screen saved Trim as flexispot-1, the library had moved
        # flexispot-1 to the Portago. The add used to do nothing.
        current = [item("flexispot-1", "/media/TRIM")]
        out = serve._merge_playlist(current, [item("flexispot-1", "/media/PORTAGO")], "append")
        self.assertEqual([x["id"] for x in out], ["flexispot-1", "flexispot-1-PORTAGO"])
        again = serve._merge_playlist(out, [item("flexispot-1", "/media/PORTAGO")], "append")
        self.assertEqual(len(again), 2)

    def test_append_skips_a_file_the_screen_already_has(self):
        current = [item("flexispot-1", "/media/TRIM")]
        out = serve._merge_playlist(current, [item("flexispot-TRIM", "/media/TRIM")], "append")
        self.assertEqual(out, current)

    def test_append_still_skips_the_same_item(self):
        current = [item("a-1", "/media/A")]
        self.assertEqual(serve._merge_playlist(current, [item("a-1", "/media/A")], "append"), current)

    def test_replace_renames_only_a_clash(self):
        current = [item("x-1", "/media/A"), item("y-1", "/media/Y")]
        out = serve._merge_playlist(current, [item("y-1", "/media/Y"), item("x-1", "/media/B")], "replace")
        self.assertEqual([x["id"] for x in out], ["y-1", "x-1-B"])

    def test_replace_with_the_same_items_changes_nothing(self):
        current = [item("x-1", "/media/A"), item("x-1-B", "/media/B")]
        self.assertEqual(serve._merge_playlist(current, list(current), "replace"), current)

    def test_two_files_under_one_id_in_one_save(self):
        out = serve._merge_playlist([], [item("x-1", "/media/A"), item("x-1", "/media/B")], "replace")
        self.assertEqual([x["id"] for x in out], ["x-1", "x-1-B"])

    def test_host_and_query_do_not_count_as_a_different_file(self):
        current = [item("x-1", "https://screens.example.com/media/A?via=bucket")]
        out = serve._merge_playlist(current, [item("x-1", "/media/A")], "append")
        self.assertEqual(out, current)

    def test_items_without_a_url_are_left_alone(self):
        current = [{"id": "x-1"}]
        out = serve._merge_playlist(current, [item("x-1", "/media/A")], "replace")
        self.assertEqual(out[0]["id"], "x-1")

    def test_sync_group_members_get_the_same_ids(self):
        member_a = [item("x-1", "/media/OLD")]
        member_b = [item("z-1", "/media/Z")]
        fixed = serve._unclash_ids([item("x-1", "/media/NEW")], [member_a, member_b])
        out_a = serve._merge_playlist(member_a, fixed, "append")
        out_b = serve._merge_playlist(member_b, fixed, "append")
        self.assertEqual(out_a[-1]["id"], "x-1-NEW")
        self.assertEqual(out_b[-1]["id"], "x-1-NEW")

    def test_input_items_are_not_mutated(self):
        incoming = [item("x-1", "/media/B")]
        serve._merge_playlist([item("x-1", "/media/A")], incoming, "append")
        self.assertEqual(incoming[0]["id"], "x-1")


if __name__ == "__main__":
    unittest.main()
