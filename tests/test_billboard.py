"""Times Square billboard: the page SEDNA Creator plays, its reports, and the
Mac watcher.

Run: python -m unittest discover -s tests -v
Real HTTP against serve.py on throwaway state.
"""
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_STATE = tempfile.mkdtemp(prefix="screens-test-billboard-")
os.environ.setdefault("SCREENS_LIBRARY_PATH", os.path.join(_STATE, "library.json"))
os.environ.setdefault("SCREENS_USERS_PATH", os.path.join(_STATE, "users.json"))

import auth       # noqa: E402
import billboard  # noqa: E402
import serve      # noqa: E402

OWNER = {"id": "u1", "display_name": "Tester", "role": "owner", "status": "active"}
KEY = "A" * 32


class Pure(unittest.TestCase):
    def test_redact_masks_every_key_path(self):
        k = billboard.new_key()
        for path in (f"/billboard/{k}", f"/billboard/{k}?bg=transparent",
                     f"/api/billboard/{k}/report",
                     f"/billboard/watcher/{k}/install.sh",
                     f"/api/billboard/watcher/{k}/report",
                     f"/api/billboard/watcher/{k}/shot"):
            with self.subTest(path=path):
                line = billboard.redact(f'"GET {path} HTTP/1.1" 200 -')
                self.assertNotIn(k, line)
                self.assertIn("[key]", line)

    def test_redact_leaves_short_words(self):
        for path in ("/api/billboard", "/api/billboard/link", "/api/billboard/watcher-key",
                     "/api/billboard/watcher/shot"):
            self.assertEqual(billboard.redact(path), path)

    def test_new_keys_look_like_keys(self):
        k = billboard.new_key()
        self.assertTrue(billboard.looks_like_key(k))
        self.assertNotEqual(k, billboard.new_key())

    def test_owner_only_while_in_beta(self):
        for role in ("super_admin", "admin", "manager", "user", "viewer", "brand_partner"):
            u = {"id": "x", "role": role, "status": "active"}
            for perm in ("billboard.view", "billboard.edit"):
                with self.subTest(role=role, perm=perm):
                    self.assertFalse(auth.has_permission(u, perm))
        for perm in ("billboard.view", "billboard.edit"):
            self.assertTrue(auth.has_permission(dict(OWNER), perm))

    def test_key_matches_needs_both(self):
        self.assertFalse(billboard.key_matches("", ""))
        self.assertFalse(billboard.key_matches("", KEY))
        self.assertFalse(billboard.key_matches(KEY, ""))
        self.assertFalse(billboard.key_matches(KEY, "B" * 32))
        self.assertTrue(billboard.key_matches(KEY, KEY))

    def test_layout_rows_cover_the_ribbon_once(self):
        L = billboard.LAYOUT
        spans = sorted((p["src"]["x"], p["src"]["x"] + p["src"]["width"]) for p in L["placements"])
        self.assertEqual(spans[0][0], 0)
        self.assertEqual(spans[-1][1], L["ribbon"]["width"])
        self.assertEqual(spans[0][1], spans[1][0])
        for p in L["placements"]:
            self.assertLessEqual(p["dst"]["x"] + p["src"]["width"], L["canvas"]["width"])
            self.assertLessEqual(p["dst"]["y"] + L["ribbon"]["height"], L["canvas"]["height"])
        self.assertEqual(sum(s["width"] for s in L["sections"]), L["ribbon"]["width"])

    def test_clean_report_keeps_only_known_fields(self):
        self.assertIsNone(billboard.clean_report({"kind": "nope"}, now=1))
        self.assertIsNone(billboard.clean_report("x", now=1))
        r = billboard.clean_report({
            "kind": "load", "ua": "U" * 1000, "evil": "x",
            "codecs": {"h264_4k": "probably", "hevc": "<script>", "zzz": "probably"},
            "video": {"src": "https://elsewhere.example/v.mp4", "dropped": -5, "total": "12"},
            "fps": float("nan"),
        }, now=10)
        self.assertNotIn("evil", r)
        self.assertEqual(len(r["ua"]), 300)
        self.assertEqual(r["codecs"]["h264_4k"], "probably")
        self.assertEqual(r["codecs"]["hevc"], "")
        self.assertNotIn("zzz", r["codecs"])
        self.assertEqual(r["video"]["src"], "")
        self.assertEqual(r["video"]["dropped"], 0)
        self.assertEqual(r["video"]["total"], 12)
        self.assertIsNone(r["fps"])

    def test_summary_tops_up_load_with_its_heartbeat(self):
        load = billboard.clean_report({"kind": "load", "pageId": "p1", "fps": 30}, now=1)
        other = billboard.clean_report({"kind": "beat", "pageId": "zz", "fps": 5}, now=2)
        beat = billboard.clean_report({"kind": "beat", "pageId": "p1", "fps": 59}, now=3)
        s = billboard.summary([load, other, beat])
        self.assertEqual(s["engine"]["fps"], 59)
        self.assertEqual(s["lastSeenAt"], 3)
        self.assertIsNone(s["lastError"])

    def test_watcher_script_checks_what_goes_in(self):
        t = "S=__SERVER__ K=__KEY__ V=__VERSION__"
        self.assertIsNone(billboard.watcher_script(t, "https://x.example/$(rm -rf ~)", KEY))
        self.assertIsNone(billboard.watcher_script(t, "https://x.example", "short"))
        self.assertIsNone(billboard.watcher_script(t, "https://x.example", 'A"; rm -rf ~; "' + "A" * 30))
        out = billboard.watcher_script(t, "https://x.example/", KEY)
        self.assertEqual(out, f"S=https://x.example K={KEY} V={billboard.WATCHER_VERSION}")

    def test_clean_watch(self):
        r = billboard.clean_watch({
            "host": "Mac mini", "clock": 1000, "sedna": ["SEDNA Presenter", "SEDNA Presenter", "x" * 200],
            "displays": [{"name": "LED", "res": "3840 x 2160"}, "junk"], "diskFreeGB": 50,
        }, now=1010)
        self.assertEqual(r["sedna"][0], "SEDNA Presenter")
        self.assertEqual(len(r["sedna"]), 2)
        self.assertEqual(len(r["sedna"][1]), 80)
        self.assertEqual(r["displays"], [{"name": "LED", "res": "3840 x 2160"}])
        self.assertEqual(r["clockSkewS"], -10)
        s = billboard.watcher_summary([r], now=1010 + billboard.WATCHER_STALE_S + 1)
        self.assertTrue(s["stale"])


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._saved_public = auth.PUBLIC_URL
        auth.PUBLIC_URL = ""
        cls._saved_methods = {n: serve.Handler.__dict__[n] for n in ("_current_user", "_require_perm")}
        serve.Handler._current_user = lambda self: dict(OWNER)
        serve.Handler._require_perm = lambda self, perm: dict(OWNER)
        serve._billboard.clear()
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        auth.PUBLIC_URL = cls._saved_public
        for name, fn in cls._saved_methods.items():
            setattr(serve.Handler, name, fn)
        serve._billboard.clear()

    def _req(self, method, path, body=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r, out

    def _make_link(self):
        r, out = self._req("POST", "/api/billboard/link", body={})
        self.assertEqual(r.status, 200)
        st = json.loads(out)
        return st, st["link"].rsplit("/", 1)[1]

    def test_no_link_means_404(self):
        serve._billboard.clear()
        r, _ = self._req("GET", f"/billboard/{KEY}")
        self.assertEqual(r.status, 404)
        r, _ = self._req("POST", f"/api/billboard/{KEY}/report", body={"kind": "load"})
        self.assertEqual(r.status, 404)

    def test_link_page_and_report(self):
        st, key = self._make_link()
        self.assertTrue(st["hasLink"])
        self.assertTrue(st["link"].startswith(f"http://127.0.0.1:{self.port}/billboard/"))
        self.assertTrue(Path(serve.BILLBOARD_JSON).is_file())

        r, body = self._req("GET", f"/billboard/{key}?bg=transparent")
        self.assertEqual(r.status, 200)
        self.assertIn("no-store", r.getheader("Cache-Control"))
        html = body.decode()
        self.assertNotIn("__DATA__", html)
        self.assertIn(f"/api/billboard/{key}/report", html)

        r, _ = self._req("GET", f"/billboard/{'B' * 32}")
        self.assertEqual(r.status, 404)

        r, out = self._req("POST", f"/api/billboard/{key}/report", body={
            "kind": "load", "pageId": "abc", "viewport": {"w": 3840, "h": 2160},
            "codecs": {"h264_4k": "probably"}, "decode4k": {"supported": True, "smooth": True},
        })
        self.assertEqual(r.status, 200, out)
        r, out = self._req("GET", "/api/billboard")
        st = json.loads(out)
        self.assertEqual(st["summary"]["engine"]["pageId"], "abc")
        self.assertEqual(st["summary"]["engine"]["codecs"]["h264_4k"], "probably")

    def test_report_size_and_shape(self):
        _, key = self._make_link()
        r, _ = self._req("POST", f"/api/billboard/{key}/report",
                         raw=b"{" + b" " * (20 * 1024) + b"}", headers={"Content-Type": "application/json"})
        self.assertEqual(r.status, 413)
        r, _ = self._req("POST", f"/api/billboard/{key}/report", raw=b"not json",
                         headers={"Content-Type": "application/json"})
        self.assertEqual(r.status, 400)
        r, _ = self._req("POST", f"/api/billboard/{key}/report", body={"kind": "other"})
        self.assertEqual(r.status, 400)

    def test_new_link_retires_the_old_one(self):
        _, old = self._make_link()
        _, new = self._make_link()
        self.assertNotEqual(old, new)
        self.assertEqual(self._req("GET", f"/billboard/{old}")[0].status, 404)
        self.assertEqual(self._req("GET", f"/billboard/{new}")[0].status, 200)

    def test_link_hidden_from_viewers(self):
        self._make_link()
        viewer = {"id": "u2", "display_name": "Viewer", "role": "manager", "status": "active"}
        saved = serve.Handler.__dict__["_require_perm"]
        serve.Handler._require_perm = lambda self, perm: dict(viewer)
        try:
            r, out = self._req("GET", "/api/billboard")
        finally:
            serve.Handler._require_perm = saved
        st = json.loads(out)
        self.assertTrue(st["hasLink"])
        self.assertIsNone(st["link"])
        self.assertIsNone(st["watcher"]["install"])

    def test_request_log_never_shows_the_key(self):
        _, key = self._make_link()
        h = serve.Handler.__new__(serve.Handler)
        h.client_address = ("127.0.0.1", 1)
        buf = io.StringIO()
        saved = sys.stderr
        sys.stderr = buf
        try:
            h.log_message('"%s" %s %s', f"GET /billboard/{key} HTTP/1.1", "200", "-")
        finally:
            sys.stderr = saved
        self.assertNotIn(key, buf.getvalue())

    def test_watcher(self):
        r, out = self._req("POST", "/api/billboard/watcher-key", body={})
        self.assertEqual(r.status, 200)
        st = json.loads(out)
        cmd = st["watcher"]["install"]
        self.assertIn("/billboard/watcher/", cmd)
        url = cmd.split('"')[1]
        wkey = url.split("/watcher/")[1].split("/")[0]

        r, body = self._req("GET", url.split(str(self.port), 1)[1])
        self.assertEqual(r.status, 200)
        script = body.decode()
        self.assertNotIn("__SERVER__", script)
        self.assertNotIn("__KEY__", script)
        self.assertIn(wkey, script)
        self.assertNotIn("\r", script)
        self.assertTrue(script.isascii())
        bash = shutil.which("bash")
        if bash:
            with tempfile.NamedTemporaryFile("wb", suffix=".sh", delete=False) as f:
                f.write(script.encode("ascii"))
            try:
                res = subprocess.run([bash, "-n", f.name], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
            finally:
                os.unlink(f.name)

        self.assertEqual(self._req("GET", f"/billboard/watcher/{'C' * 32}/install.sh")[0].status, 404)

        r, _ = self._req("POST", f"/api/billboard/watcher/{wkey}/report", body={
            "host": "Billboard Mac", "sedna": ["SEDNA Presenter"], "clock": 1, "diskFreeGB": 80, "diskTotalGB": 250,
        })
        self.assertEqual(r.status, 200)
        r, _ = self._req("POST", f"/api/billboard/watcher/{wkey}/shot", raw=b"PNG...",
                         headers={"Content-Type": "image/jpeg"})
        self.assertEqual(r.status, 400)
        jpeg = bytes((0xFF, 0xD8, 0xFF, 0xE0)) + b"x" * 100
        r, _ = self._req("POST", f"/api/billboard/watcher/{wkey}/shot", raw=jpeg,
                         headers={"Content-Type": "image/jpeg"})
        self.assertEqual(r.status, 200)

        r, out = self._req("GET", "/api/billboard")
        w = json.loads(out)["watcher"]
        self.assertEqual(w["summary"]["latest"]["host"], "Billboard Mac")
        self.assertEqual(w["summary"]["latest"]["sedna"], ["SEDNA Presenter"])
        self.assertFalse(w["summary"]["stale"])
        self.assertTrue(w["shotAt"])
        r, out = self._req("GET", "/api/billboard/watcher/shot")
        self.assertEqual(r.status, 200)
        self.assertEqual(out, jpeg)

        # The Creator link and the watcher have separate keys.
        r, _ = self._req("POST", f"/api/billboard/watcher/{wkey}/report", body={"host": "x"})
        self.assertEqual(r.status, 200)
        self._make_link()
        r, _ = self._req("POST", f"/api/billboard/watcher/{wkey}/report", body={"host": "x"})
        self.assertEqual(r.status, 200)


if __name__ == "__main__":
    unittest.main()
