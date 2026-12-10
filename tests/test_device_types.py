"""Device types (10/12/2026): what each screen is, and staff setting it."""

import http.client
import json
import os
import re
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

# Other test files stub these and then delete them (see test_windows_pcs.py).
_REAL_AUTH = {n: serve.Handler.__dict__[n] for n in ("_current_user", "_require_perm")}

# Every model in use on 10/12/2026.
IN_USE = {
    "tablet": ["rockchip WST36", "rockchip WST29", "Allwinner ADSA-OCT156V-T",
               "Allwinner ADSA OCT156V-T", "Xiaomi 21051182G"],
    "android-box": ["Google MBOX", "Droidlogic ADT-3", "Amlogic TX3 Mini-A3",
                    "Amlogic TX3 Mini", "Google TX3mini+", "Google T95ZPLUS",
                    "Google androidTV", "Xiaomi MiTV-AFKR0",
                    "Elo Touch Solutions Backpack-4-Value"],
    # Can't be told apart by model, so it says so rather than guess.
    "android": ["rockchip SWR3566_B", "OnePlus OnePlus8Pro", "Nothing A063", "", None],
}


class DetectedType(unittest.TestCase):
    def test_android_models(self):
        for want, models in IN_USE.items():
            for model in models:
                for flavor in ("modern", "legacy", None):
                    got = serve._device_type({"deviceModel": model, "appFlavor": flavor})
                    self.assertEqual(got, want, model)

    def test_a_model_we_have_not_seen_is_not_guessed(self):
        for model in ("Acme Padlock 9", "Tabula Rasa", "WST", "TX", 36, {"a": 1}):
            self.assertEqual(serve._device_type({"deviceModel": model}), "android", model)

    def test_web_players(self):
        def web(model, **more):
            return serve._device_type({"appFlavor": "web", "deviceModel": model, **more})
        self.assertEqual(web("Samsung Tizen 7.0 (Chromium 120)"), "samsung-tv")
        self.assertEqual(web("Web browser (Chromium 156)"), "web")
        self.assertEqual(web(None), "web")
        self.assertEqual(web("Windows PC (Chromium 158)"), "windows-pc")
        self.assertEqual(web("Web browser (Chromium 158)", windows={"app": "0.1.0"}), "windows-pc")
        self.assertEqual(web("Windows PC (Chromium 158)", windows={"app": "0.1.4", "form": "desktop"}), "windows-pc")
        self.assertEqual(web("Windows PC (Chromium 158)", windows={"app": "0.1.4", "form": "laptop"}), "windows-laptop")

    def test_staff_choice_wins_and_a_bad_one_is_ignored(self):
        s = {"deviceModel": "rockchip SWR3566_B", "appFlavor": "modern", "deviceTypeOverride": "tablet"}
        self.assertEqual(serve._device_type(s), "tablet")
        self.assertEqual(serve._detected_device_type(s), "android")
        s["deviceTypeOverride"] = "fridge"
        self.assertEqual(serve._device_type(s), "android")

    def test_the_cms_has_a_name_for_every_type(self):
        jsx = (ROOT / "app" / "components" / "data.jsx").read_text(encoding="utf-8")
        block = jsx.split("const DEVICE_TYPES = [", 1)[1].split("];", 1)[0]
        self.assertEqual(re.findall(r"\{ id: '([a-z-]+)'", block), list(serve.DEVICE_TYPES))


class LaptopAndControllers(unittest.TestCase):
    def report(self, **more):
        return serve._clean_windows_report({"app": "0.1.4", **more})

    def test_form(self):
        self.assertEqual(self.report(form="laptop")["form"], "laptop")
        self.assertEqual(self.report(form="desktop")["form"], "desktop")
        for junk in ("tower", "", None, 1, ["laptop"], {"a": 1}):
            self.assertNotIn("form", self.report(form=junk), junk)

    def test_controllers(self):
        self.assertEqual(self.report(controllers=["Thrustmaster\nT.16000M ", "Xbox"])["controllers"],
                         ["Thrustmaster T.16000M", "Xbox"])
        # Unplugged: an empty list, so the CMS stops showing the old one.
        self.assertEqual(self.report(controllers=[])["controllers"], [])
        for junk in (None, "stick", {"a": 1}, 3):
            self.assertNotIn("controllers", self.report(controllers=junk), junk)
        got = self.report(controllers=["x" * 500, {"a": 1}, None, "", True] + ["y"] * 20)["controllers"]
        self.assertEqual(got, ["x" * 64, "y", "y", "y"])   # 8 looked at, the junk dropped


class SettingTheType(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = serve.ThreadedServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for name, fn in _REAL_AUTH.items():
            setattr(serve.Handler, name, fn)

    def setUp(self):
        self.sign_in("manager")
        serve.Handler._require_perm = _REAL_AUTH["_require_perm"]
        for d in ("dt-a", "dt-b"):
            self.call("/api/screens/register", {"deviceId": d, "name": d, "appFlavor": "modern",
                                                "deviceModel": "rockchip SWR3566_B"})
            self.addCleanup(serve._screens.pop, d, None)
            self.addCleanup(serve._per_screen.pop, d, None)

    def sign_in(self, role):
        user = role and {"id": 1, "role": role, "status": "active", "display_name": "Test"}
        serve.Handler._current_user = lambda handler: user

    def call(self, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        if body is None:
            c.request("GET", path)
        else:
            c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, None

    def set_type(self, kind, ids=("dt-a",)):
        return self.call("/api/screens/device-type", {"deviceIds": list(ids), "deviceType": kind})

    def listed(self, device="dt-a"):
        return next(s for s in self.call("/api/screens")[1]["screens"] if s["deviceId"] == device)

    def test_listed_with_what_was_detected(self):
        s = self.listed()
        self.assertEqual((s["deviceType"], s["deviceTypeDetected"]), ("android", "android"))

    def test_set_several_then_back_to_automatic(self):
        status, body = self.set_type("android-box", ["dt-a", "dt-b", "dt-b", "dt-gone"])
        self.assertEqual((status, body["screensTargeted"]), (200, 2))
        for d in ("dt-a", "dt-b"):
            self.assertEqual(self.listed(d)["deviceType"], "android-box")
            self.assertEqual(self.listed(d)["deviceTypeDetected"], "android")
        self.assertNotIn("dt-gone", serve._screens)
        self.assertEqual(self.set_type(None)[0], 200)
        self.assertEqual(self.listed()["deviceType"], "android")
        self.assertNotIn("deviceTypeOverride", serve._screens["dt-a"])

    def test_the_device_cannot_undo_it(self):
        self.set_type("tablet")
        secret = serve._screens["dt-a"]["deviceSecret"]
        says = {"deviceId": "dt-a", "deviceModel": "Google MBOX", "appFlavor": "modern",
                "deviceType": "web", "deviceTypeOverride": "web", "deviceTypeDetected": "web",
                "deviceSecret": secret}
        self.assertEqual(self.call("/api/screens/heartbeat", says)[0], 200)
        self.assertEqual(self.listed()["deviceType"], "tablet")
        self.assertEqual(self.call("/api/screens/register", says)[0], 200)
        s = self.listed()
        self.assertEqual((s["deviceType"], s["deviceTypeDetected"]), ("tablet", "android-box"))

    def test_saved_off_the_request(self):
        saved = serve._save_screens
        self.addCleanup(setattr, serve, "_save_screens", saved)
        serve._save_screens = lambda: self.fail("wrote to disk while someone waits")
        serve._screens_dirty = False
        self.assertEqual(self.set_type("tablet")[0], 200)
        self.assertTrue(serve._screens_dirty)

    def test_bad_requests(self):
        for kind in ("fridge", "", 3, ["tablet"], {"a": 1}):
            self.assertEqual(self.set_type(kind)[0], 400, kind)
        for ids in ([], "dt-a", None):
            self.assertEqual(self.call("/api/screens/device-type",
                                       {"deviceIds": ids, "deviceType": "tablet"})[0], 400, ids)
        self.assertEqual(self.listed()["deviceType"], "android")

    def test_only_people_who_can_edit_screens(self):
        self.sign_in(None)
        self.assertEqual(self.set_type("tablet")[0], 401)
        self.sign_in("viewer")
        self.assertEqual(self.set_type("tablet")[0], 403)
        self.assertNotIn("deviceTypeOverride", serve._screens["dt-a"])


if __name__ == "__main__":
    unittest.main()
