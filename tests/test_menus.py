"""Tests use small made-up fixtures; no real menu data is stored in this repository."""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from calorify_server import a_and_w, dairy_queen, mcdonalds, subway, tim_hortons
from calorify_server.common import CatalogError, validate
from calorify_server.foods import FoodFinder
from calorify_server.sources import SOURCES
from calorify_server.store import Store

DQ_PAGE = """<html><head><link rel="canonical" href="https://example.test/dq"/></head><body>
<h3 class="table-group-sub-heading">Blizzard® Treats</h3>
<table><tr><th>Menu Item</th><th>Calories (kcal)</th></tr>
<tr><th>Oreo Blizzard - Small</th><td>610</td><td>22</td><td>12</td><td>0.5</td><td>45</td><td>380</td><td>93</td><td>1</td><td>73</td><td>13</td><td>Milk, Wheat</td></tr>
<tr><th>Broken Row</th><td>100</td><td>1</td></tr></table>
<h3 class="table-group-sub-heading">Signature StackburgersTM (precooked weight)</h3>
<table><tr><th>Bacon Burger - Double</th><td>770</td><td>46</td><td>16</td><td>1</td><td>130</td><td>1,630</td><td>45</td><td>2</td><td>13</td><td>46</td><td>M\\S</td></tr></table>
</body></html>""".encode()

SUBWAY_TEXT = """                                   CANADA NUTRITION INFORMATION
                                                      October 2026

                    Serving Size (g)   Total Fat (g)   Sodium (mg)
SANDWICHES
6" Classics Subs               Double values for footlong nutrition information

Pizza Sub                          223                440         20                8                  0           40          1490            47             3                  8          18             6            50
Turkey Breast                      233                430         19                5                  0           50          1150            46             3                  6          20             6            20
WRAPS
Classics Wraps                 Values include wrap
Turkey Breast                     265                 520          24               5                  0           50          1240            59              3                 5          20            10            20
BREADS & CONDIMENTS
Breads                                             Double values for footlong
                                                   Values are for amounts on 6-inch sandwich
Gluten Free Bread (as packaged)1**                     120      330       12         1        0        0     890      55        7        1        3        2        8
Seasonings (amount on 6-inch sub, salad or wrap)
Salt                                                     0        0        0       0        0        0      160        0        0       0        0        0        0
Broken Row                                              14      20         0       0        0        0
1
"""


def mcd_item(item_id: int, name: str, internal: str, category: str, calories: str, grams: str = "250") -> dict:
    nutrient = lambda key, value, uom="g": {"nutrient_name_id": key, "value": value, "uom": uom}  # noqa: E731
    return {
        "item_id": item_id, "item_marketing_name": name, "item_name": internal,
        "default_category": {"category": {"name": category}},
        "nutrient_facts": {"nutrient": [
            nutrient("calories", calories, "Cals"), nutrient("primary_serving_size", grams),
            nutrient("protein", "20"), nutrient("sodium", "900", "mg"), nutrient("caffeine", "0", {}),
        ]},
    }


def mcd_har() -> bytes:
    beef = {"items": {"item": [
        mcd_item(1, "Big Burger", "Big Burger", "Beef", "550"),
        mcd_item(2, "Wrap", "Wrap - Grilled", "Beef", "480"),
        mcd_item(3, "Wrap", "Wrap - Crispy", "Featured Items ", "610"),
    ]}}
    return json.dumps({"log": {"entries": [
        {"request": {"url": "https://example.test/page.html", "headers": [{"name": "Cookie", "value": "secret"}]},
         "response": {"content": {"text": "<html></html>"}}},
        {"request": {"url": "https://example.test/dnaapp/itemList?item=1", "headers": [{"name": "Cookie", "value": "secret"}]},
         "response": {"content": {"text": json.dumps(beef)}}},
    ]}}).encode()


def aw_item(slug: str, name: str, calories: float, size: float, options: tuple[str, ...] = (), **values) -> dict:
    """One size or variant, with the mix of numbers and number strings the site uses."""
    return {"slug": slug, "item": name, "item_fr": f"{name} FR", "calories": calories, "servingsize": size,
            "fat": "1.50", "satfat": "0.50", "transfat": "0.00", "cholesterol": 5, "sodium": 75, "carbohydrates": 39,
            "fibre": 0, "sugar": "38.00", "protein": "2.00", "calcium": "13.00", "calcium_pct": 25, "iron_pct": 10,
            "options": [{"slug": option} for option in options], **values}


def aw_entry(slug: str, name: str) -> dict:
    return {"slug": slug, "item": {"en": name, "fr": f"{name} FR"}, "subcategory": ""}


def aw_site() -> dict[str, object]:
    """Paths under the menu API and what they return."""
    cola, mocha = ("fizz-small", "fizz-regular"), ("mocha-small", "mocha-regular", "mocha-large")
    zero, kids = ("zero-12oz", "zero-20oz"), ("kids-star-star-burger", "kids-star-juice-box", "kids-star-strips")
    wrap, milk = ("star-burger", "star-burger-wrapped"), ("latte-large-2-milk", "latte-large-oat-beverage")
    return {
        "": {
            "Burgers": {"items": [aw_entry("star-burger", "Star Burger™ "), aw_entry("star-burger", "Star Burger™"),
                                  aw_entry("ham-melt", "Ham & Melt")]},
            "Cold Drinks": {"items": [aw_entry("fizz", "A&W Fizz™"), aw_entry("zero", "Zero®"),
                                      aw_entry("coca-cola", "Coca-Cola®"), aw_entry("diet-coke", "diet Coke®")]},
            "Featured": {"items": [aw_entry("toy-bear", "Toy Bear")]},
            "Hot Drinks": {"items": [aw_entry("mocha", "Mocha"), aw_entry("latte", "Latte"), aw_entry("chai", "Chai Latte")]},
            "Kidspack": {"items": [aw_entry("kids-star", "Kids' Star Burger™"), aw_entry("kids-strips", "Kids' Strips")]},
            "Sides": {"items": [aw_entry("strips", "Strips"), aw_entry("dip", "Dip")]},
        },
        "star-burger/default": aw_item("star-burger", "Star Burger™", 500, 250, wrap),
        "star-burger-wrapped": aw_item("star-burger-wrapped", "Star Burger™(lettuce-wrapped)", 340, 200, wrap),
        "ham-melt/default": aw_item("ham-melt", "Ham & Melt", 400, 139, item_fr="Fondant au jambon*", fibre=None),
        "fizz/default": aw_item("fizz-small", "A&W Fizz™ (Small)", 160, 355, cola),
        "fizz-regular": aw_item("fizz-regular", "A&W Fizz™ (Regular)", 270, 591, cola),
        "zero/default": aw_item("zero-12oz", "Zero® (12oz)", 0, 355, zero),
        "zero-20oz": aw_item("zero-20oz", "Zero® (20oz)", 0, 591, zero),
        "coca-cola/default": aw_item("coca-cola-small", "Coca-Cola® (Small)", 140, 355),
        "diet-coke/default": aw_item("diet-coke-small", "diet Coke® (Small)", 0, 355),
        "latte/default": aw_item("latte-large-2-milk", "Latte (Large - 2% Milk)", 180, 535, milk),
        "latte-large-oat-beverage": aw_item("latte-large-oat-beverage", "Latte (Large - Oat Beverage)", 220, 535, milk),
        "chai/default": aw_item("chai-latte-large", "Chai Latte (Large)", 440, 535),
        "toy-bear/default": aw_item("toy-bear", "Toy Bear", 0, 0),
        "mocha/default": aw_item("mocha-small", "Mocha (Small)", 250, 295, mocha),
        "mocha-regular": aw_item("mocha-regular", "Mocha (Regular)", 350, 415, mocha),
        "mocha-large": aw_item("mocha-large", "Mocha (Large)", 450, 535, mocha),
        "kids-star/default": aw_item("kids-star-star-burger", "Kids' Star Burger™ (Star Burger)", 280, 95, kids[:2]),
        "kids-star-juice-box": aw_item("kids-star-juice-box", "Kids' Star Burger™ (Juice Box)", 100, 57, kids[:2]),
        "kids-strips/default": aw_item("kids-strips-strips-2", "Kids' Strips (Strips - 2)", 200, 100,
                                       ("kids-strips-strips-2", "kids-strips-juice-box")),
        "kids-strips-juice-box": aw_item("kids-strips-juice-box", "Kids' Strips (Juice Box)", 100, 57),
        "strips/default": aw_item("strips-3", "Strips (3)", 300, 150),
        "dip/default": aw_item("dip-60ml", "Dip (60ml)", 320, 60),
    }


def aw_responses(site: dict[str, object]):
    return mock.patch.object(a_and_w, "http_json", side_effect=lambda url: site[url.removeprefix(a_and_w.API)])


class ConverterTests(unittest.TestCase):
    def test_dairy_queen_reads_tables_categories_and_skips_misaligned_rows(self):
        catalog, skipped = dairy_queen.build([DQ_PAGE])
        foods = {food["id"]: food for food in catalog["foods"]}
        self.assertEqual(set(foods), {"oreo-blizzard-small", "bacon-burger-double"})
        self.assertEqual(foods["oreo-blizzard-small"]["category"], "Blizzard Treats")
        self.assertEqual(foods["bacon-burger-double"]["category"], "Signature Stackburgers")
        self.assertEqual(foods["bacon-burger-double"]["nutrients"]["sodium"], 1630)
        self.assertEqual(catalog["catalog"]["sourceUrl"], "https://example.test/dq")
        self.assertEqual(len(skipped), 1)
        self.assertEqual(validate(catalog), [])

    def test_dairy_queen_rejects_pages_without_tables(self):
        with self.assertRaises(CatalogError):
            dairy_queen.build([b"<html>nothing</html>"])

    def test_mcdonalds_keeps_only_item_lists_and_disambiguates_variants(self):
        prepared = SOURCES["mcdonalds"].prepare(mcd_har())
        self.assertNotIn(b"secret", prepared)
        catalog, notes = SOURCES["mcdonalds"].convert(prepared)
        names = sorted(food["name"] for food in catalog["foods"])
        self.assertEqual(names, ["Big Burger", "Wrap - Crispy", "Wrap - Grilled"])
        burger = next(food for food in catalog["foods"] if food["id"] == "1")
        self.assertEqual(burger["category"], "Beef")
        self.assertEqual(burger["serving"], {"description": "1 item (250 g)", "grams": 250})
        self.assertEqual(burger["nutrients"], {"protein": 20, "sodium": 900})
        self.assertEqual(notes, ["1 calculator categories"])
        self.assertEqual(validate(catalog), [])

    def test_mcdonalds_rejects_unrelated_files(self):
        with self.assertRaises(CatalogError):
            mcdonalds.extract_item_lists(b"not json")
        with self.assertRaises(CatalogError):
            SOURCES["mcdonalds"].prepare(json.dumps({"log": {"entries": []}}).encode())

    def test_subway_names_forms_adds_footlongs_and_skips_short_rows(self):
        catalog, notes = subway.build(SUBWAY_TEXT)
        foods = {food["name"]: food for food in catalog["foods"]}
        self.assertEqual(set(foods), {
            "Pizza Sub (6-inch)", "Pizza Sub (Footlong)", "Turkey Breast (6-inch)", "Turkey Breast (Footlong)",
            "Turkey Breast (Wrap)", "Gluten Free Bread (as packaged)", "Salt"})
        footlong = foods["Turkey Breast (Footlong)"]
        self.assertEqual(footlong["serving"], {"description": "1 footlong (466 g)", "grams": 466})
        self.assertEqual((footlong["calories"], footlong["nutrients"]["sodium"]), (860, 2300))
        self.assertNotIn("calcium", footlong["nutrients"])
        self.assertEqual(foods["Turkey Breast (Wrap)"]["category"], "Classics Wraps")
        self.assertEqual(foods["Gluten Free Bread (as packaged)"]["category"], "Breads")
        self.assertEqual(foods["Salt"]["serving"], {"description": "1 serving"})
        self.assertEqual(catalog["catalog"]["version"], "October 2026")
        self.assertEqual(len(notes), 1)
        self.assertIn("Broken Row", notes[0])
        self.assertEqual(validate(catalog), [])

    def test_subway_rejects_files_that_are_not_pdfs(self):
        with self.assertRaises(CatalogError):
            SOURCES["subway"].prepare(b"<html></html>")
        with self.assertRaises(CatalogError):
            subway.build("nothing here")

    def test_tim_hortons_filters_packs_and_reusable_cups_and_adds_coffee_orders(self):
        def option(name, choices):
            return {"name": {"en": name}, "options": [
                {"modifierMultiplier": {"_ref": f"modifierMultiplier_{whole}-00-1"}, "nutrition": nutrition}
                for whole, nutrition in choices]}

        coffee = {
            "_id": "item_1", "name": {"en": "Medium Coffee Original Blend", "fr": "Café moyen"},
            "nutritionWithModifiers": {"calories": 4, "proteins": 0.5},
            "options": [option("Cream", [(1, {"calories": 70, "fat": 6}), (2, {"calories": 140, "fat": 12})]),
                        option("Sugar", [(1, {"calories": 36, "sugar": 9}), (2, {"calories": 72, "sugar": 18})])],
        }
        items = {
            "item_1": coffee,
            "item_2": {"_id": "item_2", "name": {"en": "Medium Iced Latte - Reusable Cup"}, "nutrition": {"calories": 150}},
            "item_3": {"_id": "item_3", "name": {"en": "12 Assorted Muffins"}, "nutrition": {"calories": 5040}},
        }
        found = {"item_1": "Hot Drinks", "item_2": "Cold Drinks", "item_3": "Baked Goods"}
        foods = {food["name"]: food for food in tim_hortons.foods_from_items(found, items)}
        self.assertNotIn("12 Assorted Muffins", foods)
        self.assertIn("Medium Iced Latte", foods)
        double_double = foods["Medium Coffee Original Blend, Double Double"]
        self.assertEqual(double_double["calories"], 216)
        self.assertEqual(double_double["nutrients"]["sugars"], 18)
        self.assertEqual(double_double["id"], "item_1-double-double")
        self.assertEqual(double_double["nameFr"], "Café moyen, Double Double")

    def aw_foods(self) -> dict[str, dict]:
        with aw_responses(aw_site()) as requests:
            catalog = a_and_w.build()
        self.assertEqual(validate(catalog), [])
        self.assertEqual(requests.call_count, len(aw_site()))  # everything once, even entries listed twice
        return {food["name"]: food for food in catalog["foods"]}

    def test_a_and_w_reads_sizes_variants_and_nutrition(self):
        foods = self.aw_foods()
        self.assertEqual(set(foods), {
            "Star Burger", "Star Burger (lettuce-wrapped)", "Ham & Melt", "A&W Fizz (Small)", "A&W Fizz (Regular)",
            "Zero (12oz)", "Zero (20oz)", "Coke (Small)", "Diet Coke (Small)", "Latte (Large)", "Latte (Large - Oat Beverage)",
            "Chai Latte (Large)", "Mocha (Small)", "Mocha (Regular)", "Mocha (Large)", "Kids' Star Burger",
            "Kids' Strips (2)", "Juice Box (Kids' Pack)", "Strips (3)", "Dip (60ml)"})
        burger = foods["Star Burger"]
        self.assertEqual((burger["id"], burger["brand"], burger["category"]), ("star-burger", "A&W", "Burgers"))
        self.assertEqual((burger["calories"], burger["serving"]), (500, {"description": "1 item (250 g)", "grams": 250}))
        # Calcium and iron are left out: they're only shown as % DV.
        self.assertEqual(burger["nutrients"], {
            "total_fat": 1.5, "saturated_fat": 0.5, "trans_fat": 0, "cholesterol": 5, "sodium": 75,
            "carbohydrate": 39, "fibre": 0, "sugars": 38, "protein": 2})
        self.assertNotIn("fibre", foods["Ham & Melt"]["nutrients"])
        self.assertEqual(foods["Ham & Melt"]["nameFr"], "Fondant au jambon")
        self.assertEqual(foods["A&W Fizz (Small)"]["serving"], {"description": "1 small (355 mL)", "millilitres": 355})
        self.assertEqual(foods["A&W Fizz (Regular)"]["serving"],
                         {"description": "1 regular, the largest size listed (591 mL)", "millilitres": 591})
        self.assertEqual(foods["Mocha (Regular)"]["serving"]["description"], "1 regular (415 mL)")
        self.assertEqual(foods["Latte (Large)"]["serving"]["description"], "1 large, with 2% milk (535 mL)")
        self.assertEqual(foods["Strips (3)"]["serving"], {"description": "3 pieces (150 g)", "grams": 150})
        self.assertEqual(foods["Dip (60ml)"]["serving"]["millilitres"], 60)

    def test_a_and_w_names_each_part_of_a_kids_pack(self):
        foods = self.aw_foods()
        self.assertEqual((foods["Kids' Star Burger"]["calories"], foods["Kids' Star Burger"]["category"]), (280, "Kids' Pack"))
        self.assertEqual(foods["Kids' Strips (2)"]["serving"]["description"], "2 pieces (100 g)")
        self.assertEqual((foods["Juice Box (Kids' Pack)"]["id"], foods["Juice Box (Kids' Pack)"]["calories"]),
                         ("kids-pack-juice-box", 100))

    def test_a_and_w_survives_a_dropped_connection_and_reports_a_changed_site(self):
        with mock.patch.object(a_and_w.time, "sleep"):
            with mock.patch.object(a_and_w, "http_json", side_effect=[ConnectionResetError(), {"slug": "x"}]):
                self.assertEqual(a_and_w.fetch("x"), {"slug": "x"})
            with mock.patch.object(a_and_w, "http_json", side_effect=ConnectionResetError()) as requests:
                with self.assertRaises(ConnectionResetError):
                    a_and_w.fetch("x")
                self.assertEqual(requests.call_count, a_and_w.ATTEMPTS)
        for reply in ({"": []}, {"": {"Burgers": {"items": []}}}):
            with aw_responses(reply), self.assertRaises(CatalogError):
                a_and_w.build()
        with mock.patch.object(a_and_w, "http_json", side_effect=json.JSONDecodeError("bad", "<html>", 0)):
            with self.assertRaises(CatalogError):
                a_and_w.build()


class StoreAndServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.directory.name))

    def tearDown(self):
        self.directory.cleanup()

    def test_upload_stores_sanitized_input_and_rebuilds_from_it(self):
        summary = self.store.upload(SOURCES["mcdonalds"], mcd_har())
        self.assertEqual(summary["foodCount"], 3)
        stored = self.store.input_path(SOURCES["mcdonalds"]).read_bytes()
        self.assertNotIn(b"secret", stored)
        first_etag = self.store.read_catalog("mcdonalds-ca")[1]
        self.store.rebuild_uploaded()
        self.assertEqual(self.store.read_catalog("mcdonalds-ca")[1], first_etag)

    def test_failed_upload_keeps_previous_catalogue_and_records_error(self):
        self.store.upload(SOURCES["dairy-queen"], DQ_PAGE)
        with self.assertRaises(CatalogError):
            self.store.upload(SOURCES["dairy-queen"], b"<html></html>")
        self.assertIsNotNone(self.store.read_catalog("dairy-queen-ca"))
        self.assertIn("No Dairy Queen", self.store.status()["dairy-queen"]["lastError"])

    def test_a_and_w_search_finds_the_size_asked_for(self):
        with aw_responses(aw_site()):
            self.assertEqual(self.store.refresh(SOURCES["a-and-w"])["foodCount"], 20)
        finder = FoodFinder(self.store, mock.Mock(saved_foods=lambda: []))
        for query, expected in {
            "star burger": "Star Burger", "a&w lettuce wrapped star burger": "Star Burger (lettuce-wrapped)",
            "small fizz": "A&W Fizz (Small)", "large fizz": "A&W Fizz (Regular)", "a and w regular fizz": "A&W Fizz (Regular)",
            "medium mocha": "Mocha (Regular)", "large mocha": "Mocha (Large)", "large zero": "Zero (20oz)",
            "small zero": "Zero (12oz)", "ham and melt": "Ham & Melt", "juice box": "Juice Box (Kids' Pack)",
            "coke": "Coke (Small)", "coca cola": "Coke (Small)", "large latte": "Latte (Large)",
            "large latte 2% milk": "Latte (Large)", "oat milk latte": "Latte (Large - Oat Beverage)",
        }.items():
            with self.subTest(query=query):
                self.assertEqual(finder.search(query, online=False)["foods"][0]["name"], expected)

    def serve(self, **env):
        from calorify_server.server import Config, make_handler
        with mock.patch.dict(os.environ, {"DATA_DIR": self.directory.name, **env}, clear=False):
            config = Config()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, config))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def request(self, url, data=None, headers=None, method=None):
        request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), error.read()

    def test_uploads_need_the_token_and_catalogues_support_etags(self):
        base = self.serve(UPLOAD_TOKEN="upload-secret", READ_TOKEN="")
        status, _, _ = self.request(f"{base}/api/sources/dairy-queen/upload", DQ_PAGE, method="POST")
        self.assertEqual(status, 401)
        status, _, body = self.request(f"{base}/api/sources/dairy-queen/upload", DQ_PAGE,
                                       {"Authorization": "Bearer upload-secret"}, "POST")
        self.assertEqual((status, json.loads(body)["foodCount"]), (200, 2))

        status, headers, body = self.request(f"{base}/catalogs/dairy-queen-ca.catalog.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["catalog"]["id"], "dairy-queen-ca")
        status, _, _ = self.request(f"{base}/catalogs/dairy-queen-ca.catalog.json", headers={"If-None-Match": headers["ETag"]})
        self.assertEqual(status, 304)

        listed = {item["source"]: item for item in json.loads(self.request(f"{base}/api/status")[2])}
        self.assertEqual((listed["dairy-queen"]["foodCount"], listed["dairy-queen"]["available"]), (2, True))

    def test_uploads_run_side_by_side_while_another_menu_downloads(self):
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def download():
            started.set()
            finish.wait(10)
            raise CatalogError("The download stopped.")
        base, auth = self.serve(UPLOAD_TOKEN="upload-secret"), {"Authorization": "Bearer upload-secret"}
        slow = dataclasses.replace(SOURCES["tim-hortons"], fetch=download)
        with mock.patch.dict(SOURCES, {"tim-hortons": slow}):
            for _ in range(2):  # asking again while it runs changes nothing
                self.assertEqual(self.request(f"{base}/api/sources/tim-hortons/refresh", b"", auth, "POST")[0], 202)
            self.assertTrue(started.wait(5))
            results = {}
            uploads = [threading.Thread(target=lambda key=key, data=data: results.update(
                {key: self.request(f"{base}/api/sources/{key}/upload", data, auth, "POST")[0]}))
                for key, data in (("dairy-queen", DQ_PAGE), ("mcdonalds", mcd_har()))]
            for upload in uploads:
                upload.start()
            for upload in uploads:
                upload.join(5)
            self.assertEqual(results, {"dairy-queen": 200, "mcdonalds": 200})
            self.assertEqual(self.store.refreshing, {"tim-hortons"})
            finish.set()
            for _ in range(100):
                if not self.store.refreshing:
                    break
                time.sleep(0.02)
        status = self.store.status()
        self.assertEqual((status["dairy-queen"]["foodCount"], status["mcdonalds"]["foodCount"]), (2, 3))
        self.assertEqual(status["tim-hortons"]["lastError"], "The download stopped.")

    def test_uploads_are_disabled_without_a_token_and_read_token_is_enforced(self):
        base = self.serve(UPLOAD_TOKEN="", READ_TOKEN="read-secret")
        status, _, _ = self.request(f"{base}/api/sources/dairy-queen/upload", DQ_PAGE,
                                    {"Authorization": "Bearer anything"}, "POST")
        self.assertEqual(status, 401)
        self.store.upload(SOURCES["dairy-queen"], DQ_PAGE)
        self.assertEqual(self.request(f"{base}/catalogs/dairy-queen-ca.catalog.json")[0], 401)
        self.assertEqual(self.request(f"{base}/catalogs/dairy-queen-ca.catalog.json?token=read-secret")[0], 200)


if __name__ == "__main__":
    unittest.main()
