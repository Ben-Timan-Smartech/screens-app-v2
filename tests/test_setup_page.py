"""Phone setup page and the short download address.

Run: python -m unittest discover -s tests -v
Real HTTP against serve.py on throwaway state; no Drive, no GitHub.
"""
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# serve.py writes its state next to SCREENS_LIBRARY_PATH: point that (and the
# users file) at a throwaway folder BEFORE importing it.
_STATE = tempfile.mkdtemp(prefix="screens-test-setup-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import auth   # noqa: E402
import serve  # noqa: E402

OWNER = {"id": "u1", "display_name": "Tester", "role": "owner", "status": "active"}
SHORT = "s.smartechworld.com"


class ShortHostEnv:
    """Set (or clear) SCREENS_SHORT_HOST for one test, then put it back."""
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        self.saved = os.environ.get("SCREENS_SHORT_HOST")
        if self.value is None:
            os.environ.pop("SCREENS_SHORT_HOST", None)
        else:
            os.environ["SCREENS_SHORT_HOST"] = self.value

    def __exit__(self, *exc):
        if self.saved is None:
            os.environ.pop("SCREENS_SHORT_HOST", None)
        else:
            os.environ["SCREENS_SHORT_HOST"] = self.saved


class ShortDownloadAddress(unittest.TestCase):
    def setUp(self):
        self._saved = auth.PUBLIC_URL
        self._env = ShortHostEnv(None)
        self._env.__enter__()

    def tearDown(self):
        auth.PUBLIC_URL = self._saved
        self._env.__exit__()

    def test_short_host_wins_when_set(self):
        auth.PUBLIC_URL = "https://screens.smartechworld.com"
        with ShortHostEnv(SHORT):
            self.assertEqual(serve._download_short_address("anything"), "s.smartechworld.com/d")

    def test_short_host_is_normalised(self):
        with ShortHostEnv("https://S.SmartechWorld.com:443/"):
            self.assertEqual(serve._download_short_address(), "s.smartechworld.com/d")

    def test_held_back_message_uses_the_short_host(self):
        with ShortHostEnv(SHORT):
            held = serve._held_back_release({"versionName": "0.2.99", "versionCode": 299},
                                            "test", identified=False, client_ip="203.0.113.9")
        self.assertIn("s.smartechworld.com/d ", held["versionName"])

    def test_uses_the_public_url_host(self):
        auth.PUBLIC_URL = "https://screens.smartechworld.com"
        self.assertEqual(serve._download_short_address(), "screens.smartechworld.com/d")

    def test_ignores_a_path_on_the_public_url(self):
        auth.PUBLIC_URL = "https://screens.smartechworld.com/"
        self.assertEqual(serve._download_short_address("other:8080"), "screens.smartechworld.com/d")

    def test_falls_back_to_the_host_header(self):
        auth.PUBLIC_URL = ""
        self.assertEqual(serve._download_short_address("127.0.0.1:8811"), "127.0.0.1:8811/d")

    def test_falls_back_to_the_production_host(self):
        auth.PUBLIC_URL = ""
        self.assertEqual(serve._download_short_address(""), "screens.smartechworld.com/d")

    def test_held_back_message_prints_the_short_address(self):
        auth.PUBLIC_URL = "https://screens.smartechworld.com"
        held = serve._held_back_release({"versionName": "0.2.99", "versionCode": 299},
                                        "test", identified=False, client_ip="203.0.113.9")
        self.assertIn("screens.smartechworld.com/d ", held["versionName"])
        self.assertNotIn("/download", held["versionName"])


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved_public = auth.PUBLIC_URL
        auth.PUBLIC_URL = "https://screens.smartechworld.com"
        cls._downloads = []

        def fake_release_download(self, flavor):
            cls._downloads.append(flavor)
            body = f"apk:{flavor}".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        cls._saved_methods = {n: serve.Handler.__dict__[n]
                              for n in ("_serve_release_download", "_current_user", "_require_perm")}
        cls._saved_release_info = serve._release_info
        serve.Handler._serve_release_download = fake_release_download
        serve._release_info = lambda: {"versionName": "0.2.99", "releaseUrl": "", "publishedAt": ""}
        serve.Handler._current_user = lambda self: dict(OWNER)
        serve.Handler._require_perm = lambda self, perm: dict(OWNER)
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        auth.PUBLIC_URL = cls._saved_public
        serve._release_info = cls._saved_release_info
        for name, fn in cls._saved_methods.items():
            setattr(serve.Handler, name, fn)

    def _req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"} if data else {}
        h.update(headers or {})
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r, out

    # ── Short download routes ──

    def test_d_opens_the_download_page(self):
        for path in ("/d", "/D", "/d/", "/Download", "/DOWNLOAD", "/download", "/install", "/Install"):
            with self.subTest(path=path):
                r, body = self._req("GET", path)
                self.assertEqual(r.status, 200)
                self.assertIn(b"Install the player", body)

    def test_download_page_prints_the_short_address(self):
        r, body = self._req("GET", "/d")
        self.assertIn(b"screens.smartechworld.com/d</strong>", body)

    def test_apk_routes_ignore_case(self):
        self._downloads.clear()
        for path, flavor in (("/apk", "modern"), ("/APK", "modern"), ("/Apk/Legacy", "legacy"),
                             ("/apk/LEGACY", "legacy"), ("/Apk/Modern", "modern")):
            with self.subTest(path=path):
                r, body = self._req("GET", path)
                self.assertEqual((r.status, body), (200, f"apk:{flavor}".encode()))
        self.assertEqual(self._downloads, ["modern", "modern", "legacy", "legacy", "modern"])

    def test_other_short_paths_are_not_captured(self):
        r, _ = self._req("GET", "/dx")
        self.assertEqual(r.status, 404)

    # ── Phone setup: the redirect to the screen's page ──

    def _new_code(self, device_id):
        with serve._STATE_LOCK:
            serve._screens[device_id] = {"deviceSecret": "s3cret", "lastHeartbeat": time.time(),
                                         "deviceModel": "Test box", "appVersion": "0.2.25"}
        with serve._SETUP_COND:
            code, _entry = serve._setup_code_for_device(device_id, time.time())
        return code

    def test_setup_answers_with_the_screen_to_open(self):
        code = self._new_code("dev-redirect")
        r, body = self._req("POST", f"/api/setup/{code}", {
            "region": "UK", "city": "LDN", "storeId": "smartech-selfridges", "screenCode": "Z9"})
        self.assertEqual(r.status, 200, body)
        data = json.loads(body)
        self.assertEqual(data["name"], "Z9")
        self.assertEqual(data["deviceId"], "dev-redirect")
        self.assertEqual(data["storeId"], "smartech-selfridges")

    def test_setup_info_carries_the_device_id(self):
        code = self._new_code("dev-info")
        info = serve._setup_info(code)
        self.assertEqual(info["deviceId"], "dev-info")

    def test_setup_page_has_the_redirect_and_the_download_address(self):
        code = self._new_code("dev-page")
        r, body = self._req("GET", f"/setup/{code}")
        self.assertEqual(r.status, 200)
        html = body.decode("utf-8")
        blob = json.loads(re.search(r'<script id="d" type="application/json">(.*?)</script>', html).group(1))
        self.assertEqual(blob["downloadAddress"], "screens.smartechworld.com/d")
        self.assertEqual(blob["info"]["deviceId"], "dev-page")
        # The success screen opens the screen's own page in the CMS.
        self.assertIn("'/#/screens/'+encodeURIComponent(store||'unassigned')+'/'+encodeURIComponent(dev)", html)
        self.assertIn("location.assign(url)", html)

    def test_setup_page_stays_small(self):
        r, body = self._req("GET", "/setup", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertLess(len(body), 8 * 1024, "phone setup page should stay a few KB gzipped")

    def test_setup_page_uses_the_cms_tokens(self):
        r, body = self._req("GET", "/setup")
        html = body.decode("utf-8")
        tokens = (ROOT / "app" / "styles" / "tokens.css").read_text(encoding="utf-8")
        # Same Bone/Ink light ground and the dark "control room" ground + mint accent.
        for colour in ("#F7F6F2", "#141414", "#07090B", "#4EE7B4"):
            with self.subTest(colour=colour):
                self.assertIn(colour, tokens)
                self.assertIn(colour, html)
        self.assertIn("localStorage.getItem('screens.dark')", html)   # same theme switch as the CMS


    # ── The short host serves downloads only ──

    def test_short_host_serves_the_download_routes(self):
        with ShortHostEnv(SHORT):
            for path in ("/d", "/D", "/Download", "/install"):
                with self.subTest(path=path):
                    r, body = self._req("GET", path, headers={"Host": SHORT})
                    self.assertEqual(r.status, 200)
                    self.assertIn(b"s.smartechworld.com/d</strong>", body)
            r, body = self._req("GET", "/Apk/Legacy", headers={"Host": "S.SmartechWorld.com:443"})
            self.assertEqual((r.status, body), (200, b"apk:legacy"))

    def test_short_host_sends_everything_else_to_the_main_host(self):
        with ShortHostEnv(SHORT):
            for method, path, status in (
                ("GET", "/setup/ABC234?x=1", 301),
                ("GET", "/", 301),
                ("GET", "/api/auth/me", 301),
                ("HEAD", "/setup", 301),
                ("HEAD", "/d/extra", 301),
                ("POST", "/api/setup/ABC234", 308),
            ):
                with self.subTest(method=method, path=path):
                    r, _ = self._req(method, path, body={} if method == "POST" else None,
                                     headers={"Host": SHORT + ":443"})
                    self.assertEqual(r.status, status)
                    self.assertEqual(r.getheader("Location"), "https://screens.smartechworld.com" + path)

    def test_main_host_is_unaffected(self):
        with ShortHostEnv(SHORT):
            r, body = self._req("GET", "/setup", headers={"Host": "screens.smartechworld.com"})
            self.assertEqual(r.status, 200)
            self.assertIn(b"Set up a screen", body)

    def test_no_short_host_means_no_redirects(self):
        with ShortHostEnv(None):
            r, _ = self._req("GET", "/setup", headers={"Host": SHORT})
            self.assertEqual(r.status, 200)

    def test_release_check_carries_the_address_to_print(self):
        with ShortHostEnv(None):
            r, body = self._req("GET", "/api/release/latest?deviceId=dev-x&trigger=manual")
            self.assertEqual(json.loads(body)["downloadAddress"], "screens.smartechworld.com/d")
        with ShortHostEnv(SHORT):
            r, body = self._req("GET", "/api/release/latest?deviceId=dev-x&trigger=manual")
            self.assertEqual(json.loads(body)["downloadAddress"], "s.smartechworld.com/d")
            r, body = self._req("GET", "/d")
            self.assertIn(b"type <strong>s.smartechworld.com/d</strong>", body)
            code = self._new_code("dev-short")
            r, body = self._req("GET", f"/setup/{code}")
            blob = json.loads(re.search(r'<script id="d" type="application/json">(.*?)</script>',
                                        body.decode("utf-8")).group(1))
            self.assertEqual(blob["downloadAddress"], "s.smartechworld.com/d")


if __name__ == "__main__":
    unittest.main()
