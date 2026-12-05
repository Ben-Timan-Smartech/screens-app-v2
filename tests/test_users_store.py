"""db.py keeps the users file in memory (05/12/2026). In prod the file is a
gcsfuse-mounted GCS object and every CMS request read it three times. These
check that reads come from memory, and that a second container instance's
sign-ins and edits are never lost or undone."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import db  # noqa: E402

DAY = 24 * 3600


class UsersStore(unittest.TestCase):
    def setUp(self):
        self._saved_path = db.USERS_PATH
        self.dir = tempfile.mkdtemp(prefix="users-store-")
        self.reads = []
        reads = self.reads

        class CountingPath(type(db.USERS_PATH)):
            def read_text(self, *a, **k):
                reads.append("read")
                return super().read_text(*a, **k)

        db.USERS_PATH = CountingPath(self.dir) / "users.json"
        db.insert_user({"id": "u1", "email": "a@example.com", "display_name": "A",
                        "role": "admin", "status": "active"})
        db.insert_session("tok-a", "u1", DAY)

    def tearDown(self):
        db.USERS_PATH = self._saved_path

    def _write_as_other_instance(self, change):
        """Change the file the way a sibling container would: straight on disk."""
        data = json.loads(db.USERS_PATH.read_text(encoding="utf-8"))
        change(data)
        before = db.USERS_PATH.stat().st_mtime
        db.USERS_PATH.write_text(json.dumps(data), encoding="utf-8")
        os.utime(db.USERS_PATH, (before + 5, before + 5))   # a newer mtime on a coarse clock
        self.reads.clear()

    def test_a_cms_request_does_not_read_the_file(self):
        self.reads.clear()
        for _ in range(50):
            sess = db.get_session("tok-a")
            self.assertEqual(db.find_user_by_id(sess["user_id"])["email"], "a@example.com")
            db.touch_session("tok-a")
        self.assertEqual(self.reads, [])

    def test_a_sign_in_on_another_instance_is_seen_at_once(self):
        db.get_session("tok-a")                       # the copy in memory is warm
        self._write_as_other_instance(lambda d: d["sessions"].update(
            {"tok-b": {"token": "tok-b", "user_id": "u1", "expires_at": int(time.time()) + DAY}}))
        self.assertIsNotNone(db.get_session("tok-b"))
        self.assertIsNone(db.get_session("no-such-token"))

    def test_an_edit_on_another_instance_shows_within_the_recheck(self):
        db.find_user_by_id("u1")
        self._write_as_other_instance(lambda d: d["users"][0].update({"role": "viewer"}))
        db._cache["checkedAt"] -= db._RECHECK_SECS
        self.assertEqual(db.find_user_by_id("u1")["role"], "viewer")

    def test_a_write_never_undoes_another_instances_write(self):
        db.get_session("tok-a")
        self._write_as_other_instance(lambda d: d["sessions"].update(
            {"tok-b": {"token": "tok-b", "user_id": "u1", "expires_at": int(time.time()) + DAY}}))
        db.insert_session("tok-c", "u1", DAY)         # well inside the recheck window
        on_disk = json.loads(db.USERS_PATH.read_text(encoding="utf-8"))["sessions"]
        self.assertEqual(sorted(on_disk), ["tok-a", "tok-b", "tok-c"])

    def test_our_own_writes_show_at_once(self):
        db.find_user_by_id("u1")
        db.update_user("u1", {"role": "viewer"})
        self.assertEqual(db.find_user_by_id("u1")["role"], "viewer")
        db.delete_session("tok-a")
        self.assertIsNone(db.get_session("tok-a"))

    def test_callers_get_their_own_copies(self):
        db.find_user_by_id("u1")["role"] = "changed by a caller"
        with db._lock:
            db._load_data()["users"][0]["role"] = "changed by a caller"
        self.assertEqual(db.find_user_by_id("u1")["role"], "admin")

    def test_an_expired_session_is_pruned(self):
        db.insert_session("tok-old", "u1", -10)
        self.assertIsNone(db.get_session("tok-old"))
        on_disk = json.loads(db.USERS_PATH.read_text(encoding="utf-8"))["sessions"]
        self.assertNotIn("tok-old", on_disk)
        self.assertIn("tok-a", on_disk)


if __name__ == "__main__":
    unittest.main()
