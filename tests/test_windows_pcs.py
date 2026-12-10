"""In-store PCs running tm:rw Screens for Windows: the /win update routes
and the PC report in the heartbeat (08/12/2026)."""

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-state-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import serve  # noqa: E402

# Other test files stub these on serve.Handler and then delete them, which
# removes the real methods for any test that runs later. Keep the real ones.
_REAL_AUTH = {n: serve.Handler.__dict__[n] for n in ("_current_user", "_require_perm")}

INSTALLER = "tmrw.Screens.for.Windows_0.1.1_x64-setup.exe"
RELEASE = {
    "tag_name": "v0.1.1",
    "body": "Windows installer for the in-store PCs.",
    "published_at": "2026-12-08T10:00:00Z",
    "assets": [
        {"id": 11, "name": INSTALLER, "size": 5_000_000},
        {"id": 12, "name": INSTALLER + ".sig", "size": 400},
        {"id": 13, "name": "latest.json", "size": 900},
    ],
}


class WindowsRelease(unittest.TestCase):
    def test_reads_the_installer_and_its_signature(self):
        asked = []
        info = serve._win_release_from(RELEASE, lambda repo, aid: asked.append(aid) or "c2lnbmF0dXJl")
        self.assertEqual(asked, [12])
        self.assertEqual(info["version"], "0.1.1")
        self.assertEqual(info["installerId"], 11)
        self.assertEqual(info["installerName"], INSTALLER)
        self.assertEqual(info["signature"], "c2lnbmF0dXJl")

    def test_not_a_usable_release(self):
        sig = lambda repo, aid: "sig"
        no_installer = {**RELEASE, "assets": [RELEASE["assets"][2]]}
        no_sig = {**RELEASE, "assets": [RELEASE["assets"][0]]}
        self.assertEqual(serve._win_release_from(no_installer, sig), {})
        self.assertEqual(serve._win_release_from(no_sig, sig), {})
        self.assertEqual(serve._win_release_from({**RELEASE, "tag_name": "nightly"}, sig), {})
        # A signature that can't be read now is "try again", not "nothing new".
        self.assertIsNone(serve._win_release_from(RELEASE, lambda repo, aid: None))

    def test_manifest_is_tauri_updater_format(self):
        info = serve._win_release_from(RELEASE, lambda repo, aid: "sig")
        m = serve._win_manifest(info, "https://screens.example")
        self.assertEqual(m["version"], "0.1.1")
        self.assertEqual(m["pub_date"], "2026-12-08T10:00:00Z")
        self.assertEqual(m["platforms"]["windows-x86_64"], {
            "signature": "sig",
            "url": "https://screens.example/win/download/0.1.1",
        })


class WindowsReport(unittest.TestCase):
    def test_keeps_short_fields_only(self):
        r = serve._clean_windows_report({
            "app": "0.1.0", "edition": "Windows 11 Pro\n24H2", "gpu": "x" * 500,
            "uptimeSec": 3600.4, "extra": "dropped",
        })
        self.assertEqual(r, {"app": "0.1.0", "edition": "Windows 11 Pro 24H2",
                             "gpu": "x" * 200, "uptimeSec": 3600})

    def test_keeps_why_a_button_was_refused(self):
        def refused(no):
            return serve._clean_windows_report({"app": "0.1.3", "refused": no}).get("refused")
        self.assertEqual(
            refused({"command": "reboot", "why": " it only started\n45 seconds ago. ",
                     "agoSec": 3.7, "extra": 1}),
            {"command": "reboot", "why": "it only started 45 seconds ago.", "agoSec": 3})
        self.assertEqual(
            refused({"command": "update", "why": "no answer from https://x.example/a?key=1", "agoSec": 0})["why"],
            "no answer from <url>")
        for junk in (None, "no", {}, {"command": "format", "why": "x", "agoSec": 1},
                     {"command": "reboot", "why": "", "agoSec": 1},
                     {"command": "reboot", "why": {"a": 1}, "agoSec": 1},
                     {"command": "reboot", "why": "x", "agoSec": -1}, {"command": "reboot", "why": "x"}):
            self.assertIsNone(refused(junk), junk)

    def test_rejects_junk(self):
        self.assertIsNone(serve._clean_windows_report("pc"))
        self.assertIsNone(serve._clean_windows_report({"edition": "Windows"}))
        r = serve._clean_windows_report({"app": "0.1.0", "uptimeSec": True, "gpu": {"a": 1}})
        self.assertEqual(r, {"app": "0.1.0", "edition": None, "gpu": None, "uptimeSec": None})


class WindowsRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved = (serve._win_release, serve.auth.PUBLIC_URL)
        serve.auth.PUBLIC_URL = ""
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        serve._win_release, serve.auth.PUBLIC_URL = cls._saved

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def release(self, info):
        serve._win_release = lambda: info

    def test_update_check(self):
        self.release(serve._win_release_from(RELEASE, lambda repo, aid: "sig"))
        status, body = self.get("/win/latest.json?store=smartech-selfridges&code=PH.PC1")
        self.assertEqual(status, 200)
        m = json.loads(body)
        self.assertEqual(m["platforms"]["windows-x86_64"]["url"],
                         f"http://127.0.0.1:{self.port}/win/download/0.1.1")

    def test_nothing_published_reads_as_up_to_date(self):
        self.release({})
        self.assertEqual(self.get("/win/latest.json")[0], 204)
        self.assertEqual(self.get("/win")[0], 404)

    def test_github_unreachable_means_try_again(self):
        self.release(None)
        self.assertEqual(self.get("/win/latest.json")[0], 503)
        self.assertEqual(self.get("/win")[0], 503)

    def test_install_page(self):
        self.release(serve._win_release_from(RELEASE, lambda repo, aid: "sig"))
        for path in ("/download/windows", "/Download/Windows/"):
            status, body = self.get(path)
            self.assertEqual(status, 200)
            self.assertIn(b"v0.1.1", body)
            self.assertIn(b'href="/win"', body)

    def test_install_page_with_nothing_to_download(self):
        for info in ({}, None):
            self.release(info)
            status, body = self.get("/download/windows")
            self.assertEqual(status, 200)
            self.assertNotIn(b'href="/win"', body)

    def test_download_must_match_the_check(self):
        self.release(serve._win_release_from(RELEASE, lambda repo, aid: "sig"))
        self.assertEqual(self.get("/win/download/0.1.0")[0], 404)


class WindowsHeartbeat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for name, fn in _REAL_AUTH.items():
            setattr(serve.Handler, name, fn)
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_pc_report_is_stored_cleaned(self):
        device = "web-test-store-ph-pc-test"
        body = json.dumps({
            "deviceId": device, "appVersion": "web-1.3.2", "appFlavor": "web",
            "windows": {"app": "0.1.0", "edition": "Windows 11 Pro", "gpu": "GTX 1650",
                        "uptimeSec": 120, "secret": "no"},
        })
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/screens/heartbeat", body, {"Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertEqual(serve._screens[device]["windows"], {
            "app": "0.1.0", "edition": "Windows 11 Pro", "gpu": "GTX 1650", "uptimeSec": 120,
        })

    # ── A PC's staff menu choosing what plays ──

    def playlist(self, device, secret=None, items=None):
        headers = {"Content-Type": "application/json"}
        if secret is not None:
            headers["X-Device-Secret"] = secret
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        path = f"/api/screens/{device}/playlist"
        if items is None:
            c.request("GET", path, headers=headers)
        else:
            c.request("POST", path, json.dumps({"items": items, "mode": "replace"}), headers)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, json.loads(body) if r.status == 200 else None

    def screen(self, device, group=None, items=()):
        with serve._STATE_LOCK:
            serve._screens[device] = {"deviceId": device, "name": device, "deviceSecret": "s-" + device}
            st = serve._ensure_screen_state(device)
            st["items"], st["syncGroup"] = list(items), group
            st["pendingCommands"] = [{"command": "reboot", "at": 1}]
            self.addCleanup(serve._per_screen.pop, device, None)
            self.addCleanup(serve._screens.pop, device, None)
        return st

    def test_the_content_page_is_served(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/pc/content.html?screen=web-t-a")
        r = c.getresponse()
        body = r.read().decode("utf-8")
        c.close()
        self.assertEqual((r.status, r.getheader("Cache-Control")), (200, "no-cache"))
        # The app waits for this title, and catches these two addresses.
        for needed in ("'Content ready'", "'/pc/menu'", "'/pc/close'"):
            self.assertIn(needed, body)

    def test_playlist_needs_the_screens_own_secret(self):
        self.screen("web-t-a")
        self.screen("web-t-b")
        for secret in (None, "", "wrong", "s-web-t-b"):
            self.assertEqual(self.playlist("web-t-a", secret)[0], 403, secret)
        self.assertEqual(self.playlist("web-t-nobody", "")[0], 403)
        self.assertEqual(self.playlist("web-t-a", "s-web-t-a")[0], 200)

    def test_playlist_reads_the_stored_items_and_leaves_commands_waiting(self):
        item = {"id": "v-1", "title": "One", "url": "/media/one"}
        st = self.screen("web-t-a", items=[item])
        self.assertEqual(self.playlist("web-t-a", "s-web-t-a")[1], {
            "screenId": "web-t-a", "items": [item], "groupScreens": 1, "event": None})
        self.assertEqual([c["command"] for c in st["pendingCommands"]], ["reboot"])

    def test_playlist_says_how_many_screens_share_it(self):
        self.screen("web-t-a", group="g1")
        self.screen("web-t-b", group="g1")
        self.screen("web-t-c", group="g2")
        self.assertEqual(self.playlist("web-t-a", "s-web-t-a")[1]["groupScreens"], 2)

    def test_playlist_during_an_event_or_a_content_test(self):
        own = [{"id": "own", "url": "/media/own"}]
        st = self.screen("web-t-a", items=[{"id": "test", "url": "/media/test"}])
        st["_previewSnapshot"] = {"items": own}
        got = self.playlist("web-t-a", "s-web-t-a")[1]
        self.assertEqual((got["items"], got["event"]), (own, None))
        del st["_previewSnapshot"]
        ev = {"id": "e1", "name": "Launch", "state": "active", "snapshots": {"web-t-a": {"items": own}}}
        with serve._STATE_LOCK:
            serve._events.append(ev)
        self.addCleanup(serve._events.remove, ev)
        got = self.playlist("web-t-a", "s-web-t-a")[1]
        self.assertEqual((got["items"], got["event"]), (own, "Launch"))

    def test_a_pc_saves_its_own_playlist(self):
        st = self.screen("web-t-a")
        was = st["revision"]
        items = [{"id": "v-2", "title": "Two", "url": "/media/two"}]
        self.assertEqual(self.playlist("web-t-a", "wrong", items)[0], 403)
        status, body = self.playlist("web-t-a", "s-web-t-a", items)
        self.assertEqual((status, body["ok"]), (200, True))
        self.assertEqual(st["items"], items)
        self.assertGreater(st["revision"], was)


if __name__ == "__main__":
    unittest.main()
