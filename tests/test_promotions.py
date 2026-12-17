"""Promotions on the product card (17/12/2026): what players are sent, New
York's Square promotions, the CMS form, and index price changes reaching
screens."""

import calendar
import http.client
import itertools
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

_REAL_AUTH = {n: serve.Handler.__dict__[n] for n in ("_current_user", "_require_perm")}

_VERSIONS = itertools.count(1)

# Midday in New York, 17 December 2026.
NOW = calendar.timegm((2026, 12, 17, 17, 0, 0))


def _promo(**over):
    raw = {"sku": "SP06H074", "city": "NYC", "name": "Christmas offer", "start": "2026-12-08",
           "end": "2026-12-30", "price": 550.79, "was": 679.99}
    raw.update(over)
    return serve._clean_promotion(raw, over.pop("source", "Test sheet"))


class Isolated(unittest.TestCase):
    """Keeps the server's promotion, screen and library state as it was."""

    def setUp(self):
        self._saved = (json.loads(json.dumps(serve._promotions)), dict(serve._per_screen),
                       dict(serve._screens), dict(serve._PRICE_WATCH))
        self._patch("_atomic_write_text", lambda *a, **k: None)
        self._patch("_log_activity", lambda *a, **k: None)
        self._patch("_save_per_screen_soon", lambda *a, **k: None)
        serve._promotions.clear()
        serve._promotions.update({"entries": [], "lastActive": [], "v": next(_VERSIONS)})
        serve._PROMO_INDEX.update({"v": None, "by": {}})

    def tearDown(self):
        promos, per, screens, watch = self._saved
        serve._promotions.clear()
        serve._promotions.update(promos)
        serve._per_screen.clear()
        serve._per_screen.update(per)
        serve._screens.clear()
        serve._screens.update(screens)
        serve._PRICE_WATCH.clear()
        serve._PRICE_WATCH.update(watch)

    def _patch(self, name, value):
        old = getattr(serve, name)
        setattr(serve, name, value)
        self.addCleanup(setattr, serve, name, old)

    def load(self, *entries):
        serve._promotions["entries"] = list(entries)
        serve._promotions["v"] = next(_VERSIONS)     # the server caches by this


class NameLine(unittest.TestCase):
    """Today's players show the promotion as a line above the name."""

    def test_a_short_offer_keeps_its_name(self):
        e = _promo(city="TOR", currency="cad", name="Black Friday", price=249.99, was=319.99)
        self.assertEqual(serve._promo_name_line(e, "Soundcore"), "Black Friday · Was $319.99\nSoundcore")

    def test_a_long_offer_becomes_sale_so_the_name_stays_on_the_card(self):
        line = serve._promo_name_line(_promo(), "HoverAir X1 Pro Combo")
        self.assertEqual(line, "Sale · Was $679.99\nHoverAir X1 Pro Combo")
        self.assertLessEqual(len(line.split("\n")[0]), serve._NAME_LINE_MAX)

    def test_no_was_price_no_was(self):
        self.assertEqual(serve._promo_name_line(_promo(was=None), "X"), "Christmas offer\nX")


class Currency(unittest.TestCase):
    def test_the_city_price_is_the_default(self):
        self.assertEqual(_promo()["currency"], "usd")
        self.assertEqual(_promo(city="BER")["currency"], "berlinEur")

    def test_euro_means_the_city_euro_price(self):
        self.assertEqual(_promo(city="ROM", currency="eur")["currency"], "romeEur")

    def test_a_price_the_city_never_shows_is_refused(self):
        with self.assertRaises(ValueError):
            _promo(city="LDN", currency="usd")
        with self.assertRaises(ValueError):
            _promo(city="TOR", currency="usd")

    def test_was_must_be_more_than_the_price(self):
        self.assertIsNone(_promo(was=500)["was"])


class WhatPlayersAreSent(Isolated):
    def test_a_single_product_card(self):
        self.load(_promo())
        card = serve._with_promos({"product": "HoverAir X1 Pro Combo", "prices": {"usd": 679.99}},
                                  "SP06H074", "NYC", now=NOW)
        self.assertEqual(card["prices"]["usd"], 550.79)
        self.assertEqual(card["product"], "Sale · Was $679.99\nHoverAir X1 Pro Combo")
        self.assertEqual(card["promo"], {"name": "Christmas offer", "currency": "usd", "price": 550.79,
                                         "was": 679.99, "end": "2026-12-30",
                                         "product": "HoverAir X1 Pro Combo", "savePct": 19})

    def test_the_saving_is_rounded_down(self):
        self.assertEqual(serve._save_pct({"was": 100.0, "price": 80.5}), 19)
        self.assertIsNone(serve._save_pct({"was": 100.0, "price": 99.5}))
        self.assertIsNone(serve._save_pct({"was": None, "price": 10}))

    def test_each_product_of_a_family_card_gets_its_own(self):
        self.load(_promo(sku="A1"))
        card = serve._with_promos({"products": [{"product": "One", "sku": "A1", "prices": {"usd": 679.99}},
                                                {"product": "Two", "sku": "B2", "prices": {"usd": 99}}]},
                                  None, "NYC", now=NOW)
        one, two = card["products"]
        self.assertEqual(one["promo"]["product"], "One")
        self.assertEqual(one["prices"]["usd"], 550.79)
        self.assertNotIn("promo", two)

    def test_other_cities_and_other_days_see_nothing(self):
        self.load(_promo())
        card = {"product": "X", "prices": {"usd": 679.99}}
        self.assertEqual(serve._with_promos(card, "SP06H074", "LDN", now=NOW), card)
        jan = calendar.timegm((2027, 1, 2, 17, 0, 0))
        self.assertEqual(serve._with_promos(card, "SP06H074", "NYC", now=jan), card)

    def test_two_starting_together_the_lower_price_wins(self):
        self.load(_promo(name="Holiday offer", price=600), _promo(price=550.79))
        self.assertEqual(serve._promo_for("SP06H074", "NYC", NOW)["price"], 550.79)


class SquareFromTheIndex(Isolated):
    ROWS = [
        {"sku": "SP06H074", "name": "HOVERAIR - X1 PRO RETAIL COMBO - Christmas Promo", "percentOff": 19,
         "price": 679.99, "promoPrice": 550.79, "start": "2026-12-08", "end": "2026-12-30"},
        # An undated rule: no time it sold at the "was" price, so left out.
        {"sku": "LOONA1", "name": "LOONA", "price": 499, "promoPrice": 429.14, "start": None, "end": None},
        # Two rules, same dates: the lower price.
        {"sku": "PS5", "name": "PS5 GHOST OF YOTEI - Peak Gifting Promo", "price": 69.99, "promoPrice": 34.99,
         "start": "2026-12-03", "end": "2026-12-27"},
        {"sku": "PS5", "name": "Peak Gifting Promo", "price": 69.99, "promoPrice": 39.99,
         "start": "2026-12-03", "end": "2026-12-27"},
        # Nothing off: nothing to show.
        {"sku": "FLAT", "name": "Christmas Promo", "price": 10, "promoPrice": 10,
         "start": "2026-12-08", "end": "2026-12-30"},
        "not a row",
    ]

    def test_rows_become_new_york_promotions(self):
        got = {e["sku"]: e for e in serve._square_promotions(self.ROWS).values()}
        self.assertEqual(sorted(got), ["PS5", "SP06H074"])
        hover = got["SP06H074"]
        self.assertEqual((hover["city"], hover["currency"], hover["name"], hover["price"], hover["was"],
                          hover["end"], hover["source"]),
                         ("NYC", "usd", "Christmas offer", 550.79, 679.99, "2026-12-30", serve._SQUARE_SOURCE))
        self.assertEqual((got["PS5"]["name"], got["PS5"]["price"]), ("Gift offer", 34.99))

    def test_labels(self):
        self.assertEqual(serve._offer_label("FORM - HOLIDAY PROMO"), "Holiday offer")
        self.assertEqual(serve._offer_label("VITURE - PRO MOBILE DOCK"), "Offer")
        self.assertEqual(serve._offer_label(None), "Offer")

    def test_sync_replaces_only_square_ones_and_writes_only_on_change(self):
        writes = []
        self._patch("_atomic_write_text", lambda path, text: writes.append(text))
        self._patch("_secrets", {"brandApiKey": {"value": "k"}})
        self._patch("_tmrw_get", lambda path, key, timeout=8: {"promotions": self.ROWS})
        self.load(_promo(sku="OTHER", source="Anker sheet"))
        self.assertIn("2 saved", serve._square_promo_sync())
        self.assertEqual(len(writes), 1)
        sources = sorted(e["source"] for e in serve._promotions["entries"])
        self.assertEqual(sources, ["Anker sheet", serve._SQUARE_SOURCE, serve._SQUARE_SOURCE])
        self.assertEqual(serve._square_promo_sync(), "no change")
        self.assertEqual(len(writes), 1)

    def test_an_index_without_the_endpoint_changes_nothing(self):
        self._patch("_secrets", {"brandApiKey": {"value": "k"}})
        self._patch("_tmrw_get", lambda path, key, timeout=8: None)
        self.load(_promo(source=serve._SQUARE_SOURCE))
        serve._square_promo_sync()
        self.assertEqual(len(serve._promotions["entries"]), 1)

    def test_an_index_that_is_down_keeps_the_last_lot(self):
        def down(*a, **k):
            raise OSError("down")
        self._patch("_secrets", {"brandApiKey": {"value": "k"}})
        self._patch("_tmrw_get", down)
        self.load(_promo(source=serve._SQUARE_SOURCE))
        self.assertIn("unreachable", serve._square_promo_sync())
        self.assertEqual(len(serve._promotions["entries"]), 1)


class IndexPriceChanges(Isolated):
    def setUp(self):
        super().setUp()
        self.lib = {"videos": [{"id": "v1", "mediaUrl": "/media/abc", "prices": {"gbp": 549.99}}]}
        self.etag = 1
        self._patch("_library_with_logos", lambda: (self.lib, self.etag))
        serve._PRICE_WATCH.update({"etag": None, "prints": None})
        serve._per_screen["pw-a"] = {"productCard": True, "revision": 4, "items": [{"url": "/media/abc"}]}
        serve._per_screen["pw-b"] = {"productCard": False, "revision": 4, "items": [{"url": "/media/abc"}]}
        serve._screens["pw-a"] = {"name": "A"}

    def reprice(self, prices):
        self.lib = {"videos": [{"id": "v1", "mediaUrl": "/media/abc", "prices": prices}]}
        self.etag += 1

    def test_a_changed_price_refreshes_card_screens_showing_it(self):
        self.assertEqual(serve._price_watch_tick(), [])          # first look
        self.reprice({"gbp": 449.99})
        self.assertEqual(serve._price_watch_tick(), ["A"])
        self.assertEqual(serve._per_screen["pw-a"]["revision"], 5)
        self.assertEqual(serve._per_screen["pw-b"]["revision"], 4)
        self.assertEqual(serve._price_watch_tick(), [])          # nothing new

    def test_a_price_that_disappears_refreshes_nothing(self):
        serve._price_watch_tick()
        self.reprice(None)
        self.assertEqual(serve._price_watch_tick(), [])
        self.assertEqual(serve._per_screen["pw-a"]["revision"], 4)

    def test_too_many_at_once_is_taken_for_a_glitch(self):
        many = [{"id": f"v{i}", "mediaUrl": f"/media/{i}", "prices": {"gbp": 1}}
                for i in range(serve._PRICE_WATCH_MAX + 1)]
        self.lib = {"videos": many}
        serve._price_watch_tick()
        self.lib = {"videos": [{**v, "prices": {"gbp": 2}} for v in many]}
        self.etag += 1
        self.assertEqual(serve._price_watch_tick(), [])


class TheCmsForm(Isolated):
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
        super().setUp()
        self.sign_in("manager")
        serve.Handler._require_perm = _REAL_AUTH["_require_perm"]
        lib = {"videos": [{"id": "h1", "mediaUrl": "/media/hover", "title": "HoverAir", "sku": "SP06H074",
                           "prices": {"usd": 679.99}}]}
        self._patch("_library_with_logos", lambda: (lib, 1))

    def sign_in(self, role):
        user = role and {"id": 1, "role": role, "status": "active", "display_name": "Test Manager"}
        serve.Handler._current_user = lambda handler: user

    def call(self, path, body):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw)

    FORM = {"mediaUrl": "/media/hover", "sku": "SP06H074", "city": "NYC", "name": "Christmas offer",
            "start": "2026-12-08", "end": "2026-12-30", "price": "550.79", "was": "679.99"}

    def test_a_was_price_needs_confirming(self):
        status, body = self.call("/api/promotions/add", self.FORM)
        self.assertEqual((status, body["error"]), (400, "was_unconfirmed"))
        self.assertEqual(serve._promotions["entries"], [])

    def test_add_then_remove(self):
        status, body = self.call("/api/promotions/add", {**self.FORM, "wasConfirmed": True})
        self.assertEqual(status, 200, body)
        e = serve._promotions["entries"][0]
        self.assertEqual((e["source"], e["by"], e["was"], e["currency"]),
                         (serve._CMS_SOURCE, "Test Manager", 679.99, "usd"))
        listed = body["sheet"]["promos"]
        self.assertEqual([p["id"] for p in listed], [e["id"]])
        self.assertEqual(body["sheet"]["rows"][0]["sku"], "SP06H074")
        status, body = self.call("/api/promotions/remove", {"id": e["id"], "mediaUrl": "/media/hover"})
        self.assertEqual(status, 200, body)
        self.assertEqual(serve._promotions["entries"], [])

    def test_no_was_needs_no_confirming(self):
        status, body = self.call("/api/promotions/add", {**self.FORM, "was": ""})
        self.assertEqual(status, 200, body)
        self.assertNotIn("by", serve._promotions["entries"][0])

    def test_a_was_below_the_price_is_refused(self):
        status, body = self.call("/api/promotions/add", {**self.FORM, "was": "500", "wasConfirmed": True})
        self.assertEqual(status, 400)

    def test_square_ones_are_changed_in_square(self):
        self.load(_promo(source=serve._SQUARE_SOURCE))
        status, body = self.call("/api/promotions/remove", {"id": serve._promotions["entries"][0]["id"]})
        self.assertEqual((status, body["error"]), (400, "from_square"))
        self.assertEqual(len(serve._promotions["entries"]), 1)

    def test_staff_cannot(self):
        self.sign_in("staff")
        status, _ = self.call("/api/promotions/add", {**self.FORM, "wasConfirmed": True})
        self.assertEqual(status, 403)

    def test_square_and_cms_are_not_sheet_names(self):
        for source in (serve._SQUARE_SOURCE, serve._CMS_SOURCE):
            status, _ = self.call("/api/promotions", {"source": source, "promotions": []})
            self.assertEqual(status, 400)


class WhatPlayersCanRead(unittest.TestCase):
    """v0.2.29 players read a family video's products: one price they can't
    read would make them ignore the whole playlist."""

    def test_prices_are_numbers_only(self):
        self.assertEqual(serve._player_prices({"usd": "1,299.99", "gbp": 549, "eur": "n/a", "cad": True,
                                               "romeEur": 0, "xyz": 5}),
                         {"usd": 1299.99, "gbp": 549.0})
        self.assertIsNone(serve._player_prices("549"))
        self.assertIsNone(serve._player_prices({"usd": None}))

    def test_products_keep_only_what_the_player_reads(self):
        got = serve._player_products([
            {"product": "One", "sku": "A1", "prices": {"usd": "29.99"}, "extra": {"x": 1}, "description": 5},
            {"product": None, "prices": {"usd": 1}},
            "junk",
            {"product": "Two", "prices": {"usd": "free"}},
        ])
        self.assertEqual(got, [{"product": "One", "sku": "A1", "prices": {"usd": 29.99}}, {"product": "Two"}])
        self.assertIsNone(serve._player_products(None))


if __name__ == "__main__":
    unittest.main()
