"""Food log tests: maths, history, search, the JSON API, and MCP. All foods are made up."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from calorify_server import foods as foods_module
from calorify_server.foods import FoodFinder, off_food
from calorify_server.journal import Journal
from calorify_server.mcp import CURRENT_VERSION, MCPServer
from calorify_server.nutrition import LogError, check_label, servings_for, totals
from calorify_server.server import Config, make_handler
from calorify_server.store import Store, write_atomic

BAR = {"name": "Oat Bar", "brand": "Testco", "calories": 200, "serving_description": "1 bar (40 g)", "serving_grams": 40,
       "nutrients": {"protein": 10, "carbohydrate": 25, "total_fat": 7}, "barcode": "0123456789012"}
MENU = {"catalog": {"id": "tim-hortons-ca", "name": "Test Cafe Canada", "publisher": "Test Cafe"}, "foods": [
    {"id": "dd-s", "name": "Double Double, Small", "serving": {"description": "1 small (300 mL)", "millilitres": 300},
     "calories": 140, "nutrients": {"sugars": 15}},
    {"id": "dd-m", "name": "Double Double, Medium", "serving": {"description": "1 medium (400 mL)", "millilitres": 400},
     "calories": 210, "nutrients": {"sugars": 22}}]}
OFF_PRODUCT = {"code": "0999999999999", "product_name": "Rocket Crackers", "brands": ["en:Acme"], "serving_size": "8 crackers",
               "serving_quantity": 30, "nutriments": {"energy-kcal_100g": 450, "proteins_100g": 10, "sodium_100g": 0.9}}


class LogTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.store = Store(self.folder)
        write_atomic(self.store.catalog_path("tim-hortons-ca"), json.dumps(MENU).encode())
        self.journal = Journal(self.folder / "foodlog.db", "America/Denver")
        self.addCleanup(self.journal.close)
        self.finder = FoodFinder(self.store, self.journal)
        # No test may reach the internet.
        self.off = mock.patch.object(foods_module, "_off_get", side_effect=OSError("offline")).start()
        self.addCleanup(mock.patch.stopall)

    def log(self, *items, **options):
        return self.journal.log(list(items), finder=self.finder, **options)

    def clock(self, *when):
        moment = dt.datetime(*when, tzinfo=self.journal.zone)
        return mock.patch.object(self.journal, "now", return_value=moment)


class MathsTests(unittest.TestCase):
    def test_units_convert_and_need_a_known_serving_size(self):
        self.assertAlmostEqual(servings_for(80, "g", 40, None), 2)
        self.assertAlmostEqual(servings_for(1, "lb", 453.59237, None), 1)
        self.assertAlmostEqual(servings_for(0.5, "l", None, 250), 2)
        for unit in ("g", "ml", "cup"):
            with self.assertRaises(LogError):
                servings_for(1, unit, None, None)

    def test_totals_flag_nutrients_that_some_foods_do_not_state(self):
        result = totals([{"calories": 100, "nutrients": {"protein": 5, "carbohydrate": 10, "total_fat": 4, "fibre": 2}},
                         {"calories": 50, "nutrients": {"protein": 1, "carbohydrate": 10}},
                         {"calories": 0, "nutrients": {}}])
        self.assertEqual((result["calories"], result["nutrients"]["protein"]), (150, 6))
        self.assertEqual(set(result["partial"]), {"total_fat", "fibre"})

    def test_label_check_catches_misreads_but_allows_fibre_and_missing_values(self):
        self.assertIsNone(check_label(200, {"protein": 10, "carbohydrate": 25, "total_fat": 7}))
        self.assertIsNone(check_label(90, {"protein": 10, "carbohydrate": 30, "total_fat": 3, "fibre": 25}))
        self.assertIsNone(check_label(500, {"protein": 10}))
        self.assertIn("Check the numbers", check_label(20, {"protein": 10, "carbohydrate": 25, "total_fat": 7}))


class JournalTests(LogTestCase):
    def test_logging_scales_nutrition_and_reports_what_is_left(self):
        self.journal.set_targets({"calories": 2000, "protein": 100})
        ref = self.journal.save_food(BAR)["ref"]
        result = self.log({"ref": ref, "quantity": 60, "unit": "g"}, {"ref": "menu:tim-hortons-ca:dd-m"}, meal="breakfast")
        self.assertEqual([entry["calories"] for entry in result["logged"]], [300, 210])
        self.assertEqual(result["logged"][0]["nutrients"]["protein"], 15)
        self.assertEqual(result["day"]["remaining"], {"calories": 1490, "protein": 85})
        self.assertIn("protein", result["day"]["eaten"]["partial"])  # the drink doesn't state protein

    def test_a_bad_item_logs_nothing(self):
        with self.assertRaises(LogError):
            self.log({"name": "Fine", "calories": 100, "save": True}, {"ref": "my:missing"})
        with self.assertRaises(LogError):
            self.log({"name": "Fine", "calories": 100}, {"name": "Huge", "calories": 5000, "quantity": 5})
        self.assertEqual((self.journal.full_day()["entryCount"], self.journal.saved_foods()), (0, []))

    def test_editing_or_removing_a_food_keeps_past_days(self):
        ref = self.journal.save_food(BAR)["ref"]
        self.log({"ref": ref})
        changed = self.journal.save_food({"calories": 250, "nutrients": {"protein": 12}}, ref)
        self.assertEqual((changed["calories"], changed["nutrients"]["carbohydrate"]), (250, 25))
        self.journal.remove_food(ref)
        self.assertEqual(self.journal.full_day()["eaten"]["calories"], 200)
        with self.assertRaises(LogError):
            self.log({"ref": ref})

    def test_update_rescales_changes_units_and_overrides(self):
        ref = self.journal.save_food(BAR)["ref"]
        entry_id = self.log({"ref": ref})["logged"][0]["id"]
        self.assertEqual(self.journal.update_entry(entry_id, {"quantity": 2})["entry"]["calories"], 400)
        in_grams = self.journal.update_entry(entry_id, {"quantity": 20, "unit": "g"})["entry"]
        self.assertEqual((in_grams["calories"], in_grams["nutrients"]["protein"]), (100, 5))
        fixed = self.journal.update_entry(entry_id, {"calories": 120, "meal": "dinner", "day": "2026-01-02", "time": "18:30"})
        self.assertEqual((fixed["entry"]["calories"], fixed["entry"]["meal"], fixed["day"]["day"], fixed["entry"]["time"]),
                         (120, "dinner", "2026-01-02", "18:30"))
        with self.assertRaises(LogError):
            self.journal.update_entry(entry_id, {"quantity": 1, "unit": "ml"})

    def test_delete_and_restore(self):
        entry_id = self.log({"name": "Soup", "calories": 150})["logged"][0]["id"]
        self.assertEqual(self.journal.delete_entry(entry_id)["day"]["eaten"]["calories"], 0)
        with self.assertRaises(LogError):
            self.journal.delete_entry(entry_id)
        self.assertEqual(self.journal.restore_entry(entry_id)["day"]["eaten"]["calories"], 150)

    def test_days_follow_the_local_timezone_and_meals_follow_the_clock(self):
        with self.clock(2026, 12, 22, 23, 30):  # already Dec 23 in UTC
            entry = self.log({"name": "Toast", "calories": 90})["logged"][0]
            self.assertEqual((entry["day"], entry["meal"], entry["time"]), ("2026-12-22", "snack", "23:30"))
            self.assertEqual(self.log({"name": "Eggs", "calories": 140}, time="08:15")["logged"][0]["meal"], "breakfast")
            with self.assertRaisesRegex(LogError, "which meal"):
                self.log({"name": "Eggs", "calories": 140}, day="yesterday")
            self.assertEqual(self.log({"name": "Eggs", "calories": 140}, day="yesterday", meal="lunch")["day"]["day"], "2026-12-21")
        for bad in ("2026-02-30", "20261222", "tomorrow"):
            with self.assertRaises(LogError):
                self.journal.day(bad)

    def test_changing_targets_leaves_past_days_alone(self):
        with self.clock(2026, 12, 1, 12):
            self.journal.set_targets({"calories": 2500, "protein": 100})
        with self.clock(2026, 12, 10, 12):
            self.journal.set_targets({"calories": 2200, "protein": None})
        self.assertEqual(self.journal.targets("2026-11-30"), {})
        self.assertEqual(self.journal.targets("2026-12-09"), {"calories": 2500, "protein": 100})
        self.assertEqual(self.journal.targets("2026-12-10"), {"calories": 2200})

    def test_repeats_and_misread_labels_are_flagged(self):
        self.assertEqual(self.log({"name": "Soup", "calories": 150}, meal="lunch")["warnings"], [])
        self.assertIn("already logged", self.log({"name": "Soup", "calories": 150}, meal="lunch")["warnings"][0])
        misread = self.log({"name": "Bar", "calories": 20, "nutrients": BAR["nutrients"]})
        self.assertIn("Check the numbers", misread["warnings"][0])

    def test_a_guessed_portion_is_an_estimate(self):
        ref = self.journal.save_food(BAR)["ref"]
        self.assertFalse(self.log({"ref": ref})["logged"][0]["estimate"])
        self.assertTrue(self.log({"ref": ref, "quantity": 3, "estimate": True})["logged"][0]["estimate"])

    def test_weight_converts_and_compares_with_last_week(self):
        self.journal.log_weight(85, "kg", "2026-12-10")
        self.journal.log_weight(185, "lb", "2026-12-17")
        weight = self.journal.weight_on("2026-12-18")
        self.assertEqual((weight["kg"], weight["weekChange"]), (83.91, -1.09))
        self.assertIsNone(self.journal.weight_on("2026-12-11")["weekChange"])
        self.assertIsNone(self.journal.weight_on("2026-12-01"))
        with self.assertRaises(LogError):
            self.journal.log_weight(850, "kg")

    def test_history_leaves_today_out_of_the_average(self):
        with self.clock(2026, 12, 22, 9):
            self.log({"name": "A", "calories": 2000}, day="2026-12-20", meal="dinner")
            self.log({"name": "B", "calories": 1000}, day="2026-12-21", meal="dinner")
            self.log({"name": "C", "calories": 100})
            history = self.journal.history("2026-12-16")
        self.assertEqual((len(history["days"]), history["averageCalories"], history["averagedDays"]), (3, 1500, 2))

    def test_the_log_survives_a_restart_and_refuses_a_newer_file(self):
        self.log({"name": "Soup", "calories": 150})
        reopened = Journal(self.folder / "foodlog.db", "America/Denver")
        self.assertEqual(reopened.full_day()["eaten"]["calories"], 150)
        reopened.close()
        other = self.folder / "newer.db"
        with sqlite3.connect(other) as db:
            db.execute("PRAGMA user_version=99")
        db.close()
        with self.assertRaises(RuntimeError):
            Journal(other)


class SearchTests(LogTestCase):
    def names(self, query, **options):
        return [food["name"] for food in self.finder.search(query, **options)["foods"]]

    def test_ranking_sizes_accents_and_saved_foods_first(self):
        self.assertEqual(self.names("medium double doubles")[0], "Double Double, Medium")
        self.assertEqual(self.names("test cafe double small")[0], "Double Double, Small")
        self.assertEqual(self.names("boeuf hache")[0][:11], "Ground beef")
        self.journal.save_food({"name": "Usual coffee", "calories": 180, "aliases": ["double double"]})
        self.assertEqual(self.names("double double")[0], "Usual coffee")
        self.off.assert_not_called()

    def test_near_misses_say_what_is_missing(self):
        result = self.finder.search("large double double", online=False)
        self.assertEqual([food["missingWords"] for food in result["foods"]], [["large"], ["large"]])
        self.assertIn("missingWords", result["note"])

    def test_plurals_match_and_plain_versions_come_first(self):
        for name in ("Fry Box", "Coffee Decaf, Triple", "Coffee Original Blend, Triple"):
            self.journal.save_food({"name": name, "calories": 100})
        self.assertEqual(self.names("fries box")[0], "Fry Box")
        self.assertEqual(self.names("triple coffees")[0], "Coffee Original Blend, Triple")

    def test_empty_query_lists_what_is_logged_most(self):
        ref = self.journal.save_food(BAR)["ref"]
        self.log({"name": "Soup", "calories": 300, "quantity": 2})
        for _ in range(2):
            self.log({"ref": ref, "quantity": 2})
        foods = self.finder.search("")["foods"]
        self.assertEqual([(food["name"], food["calories"], food["timesLogged"]) for food in foods],
                         [("Oat Bar", 200, 2), ("Soup", 300, 1)])

    def test_open_food_facts_fills_in_only_when_nothing_matches(self):
        self.off.side_effect = None
        self.off.return_value = {"hits": [OFF_PRODUCT]}
        found = self.finder.search("rocket crackers")["foods"][0]
        self.assertEqual((found["ref"], found["brand"], found["calories"]), ("off:0999999999999", "Acme", 135))
        self.assertEqual(found["serving"], {"description": "8 crackers (30 g)", "grams": 30, "millilitres": None})
        self.assertEqual(found["nutrients"], {"protein": 3, "sodium": 270})

    def test_an_offline_lookup_is_explained(self):
        self.assertIn("didn't answer", self.finder.search("rocket crackers")["note"])
        with self.assertRaisesRegex(LogError, "didn't answer"):
            self.finder.barcode("0999999999999")

    def test_barcodes_prefer_saved_foods_and_ignore_leading_zeros(self):
        self.journal.save_food(BAR)
        self.assertEqual(self.finder.barcode("123456789012")["name"], "Oat Bar")
        self.assertIsNone(off_food({"code": "1", "product_name": "No calories", "nutriments": {}}))


class ServerTests(LogTestCase):
    def setUp(self):
        super().setUp()
        with mock.patch.dict(os.environ, {"API_TOKEN": "secret-token", "UPLOAD_TOKEN": "", "READ_TOKEN": "", "DATA_DIR": str(self.folder)}):
            config = Config()
        mock.patch("builtins.print").start()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, config, self.journal))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def request(self, method, path, body=None, headers=None, token="secret-token"):
        data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method, headers={
            **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})})
        try:
            with urllib.request.urlopen(request) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None, response.headers
        except urllib.error.HTTPError as error:
            with error:
                raw = error.read()
                return error.code, json.loads(raw) if raw else None, error.headers

    def test_every_food_log_route_needs_the_token(self):
        for method, path in (("GET", "/api/day"), ("GET", "/api/foods?q=x"), ("POST", "/api/entries"), ("PUT", "/api/targets"),
                             ("PATCH", "/api/entries/x"), ("DELETE", "/api/weights/x"), ("POST", "/mcp"), ("GET", "/mcp")):
            with self.subTest(path=path, method=method):
                self.assertEqual(self.request(method, path, token=None)[0], 401)
                self.assertEqual(self.request(method, path, token="wrong")[0], 401)

    def test_signing_in_sets_a_cookie_that_works_and_hides_the_token(self):
        self.assertEqual(self.request("POST", "/api/login", {"token": "nope"}, token=None)[0], 401)
        status, _, headers = self.request("POST", "/api/login", {"token": "secret-token"}, {"X-Forwarded-Proto": "https"}, None)
        cookie = headers["Set-Cookie"]
        self.assertEqual(status, 200)
        self.assertNotIn("secret-token", cookie)
        for flag in ("HttpOnly", "SameSite=Strict", "Secure"):
            self.assertIn(flag, cookie)
        cookie = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(self.request("GET", "/api/day", headers=cookie, token=None)[0], 200)
        self.assertEqual(self.request("GET", "/api/day", headers={**cookie, "Origin": "https://evil.test"}, token=None)[0], 403)

    def test_the_web_page_loads_signed_out_and_runs_nothing_inline(self):
        def fetch(path):
            with urllib.request.urlopen(self.base + path) as response:
                return response.read().decode("latin-1"), response.headers
        page, headers = fetch("/")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertNotRegex(page, r"<style|style=|<script(?![^>]*src=)| on[a-z]+=")  # the policy would block these
        for path in re.findall(r'(?:href|src)="(/[^"#]+)"', page):
            with self.subTest(path=path):
                self.assertTrue(fetch(path)[0])

    def test_pages_and_search_answer_while_a_menu_is_downloading(self):
        with self.store.lock:  # held by the refresh for as long as its download takes
            for path in ("/menus", "/api/foods?q=double", "/api/day"):
                with self.subTest(path=path):
                    request = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer secret-token"})
                    with urllib.request.urlopen(request, timeout=3) as response:
                        self.assertEqual(response.status, 200)

    def test_log_correct_and_undo_through_the_api(self):
        status, result, _ = self.request("POST", "/api/entries", {"items": [{"ref": "menu:tim-hortons-ca:dd-m"}], "meal": "lunch"})
        self.assertEqual((status, result["day"]["eaten"]["calories"]), (200, 210))
        path = f"/api/entries/{result['logged'][0]['id']}"
        self.assertEqual(self.request("PATCH", path, {"quantity": 2})[1]["entry"]["calories"], 420)
        self.assertEqual(self.request("DELETE", path)[1]["day"]["entryCount"], 0)
        self.assertEqual(self.request("POST", path + "/restore")[1]["day"]["entryCount"], 1)
        self.assertEqual(self.request("PUT", "/api/targets", {"calories": 2000})[1]["targets"], {"calories": 2000})
        self.assertEqual(self.request("GET", "/api/day")[1]["remaining"], {"calories": 1580})

    def test_problems_come_back_as_readable_errors(self):
        self.assertEqual(self.request("POST", "/api/entries", b"{")[0], 422)
        self.assertIn("Unknown nutrients", self.request("POST", "/api/foods", {"name": "X", "calories": 1, "nutrients": {"fat": 1}})[1]["error"])
        self.assertEqual(self.request("GET", "/api/nothing")[0], 404)

    # MARK: MCP

    def rpc(self, method, params=None, headers=None, request_id=1):
        return self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}, headers)

    def current(self, method, params=None, **changes):
        """A request in the current protocol, which repeats key fields in headers."""
        meta = {"io.modelcontextprotocol/protocolVersion": CURRENT_VERSION}
        headers = {"MCP-Protocol-Version": CURRENT_VERSION, "Mcp-Method": method}
        if params and "name" in params:
            headers["Mcp-Name"] = params["name"]
        return self.rpc(method, {**(params or {}), "_meta": meta}, {**headers, **changes})

    def test_older_clients_can_connect_and_log(self):
        status, reply, _ = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual((status, reply["result"]["protocolVersion"]), (200, "2025-06-18"))
        self.assertIn("search_foods", reply["result"]["instructions"])
        self.assertEqual(self.request("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        self.assertEqual(self.request("GET", "/mcp")[0], 405)
        _, reply, _ = self.rpc("tools/call", {"name": "log_food", "arguments": {
            "items": [{"ref": "menu:tim-hortons-ca:dd-s", "quantity": 1}], "meal": "breakfast"}}, {"MCP-Protocol-Version": "2025-06-18"})
        self.assertFalse(reply["result"]["isError"])
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"])["day"]["eaten"]["calories"], 140)

    def test_current_protocol_discovers_lists_and_checks_headers(self):
        status, reply, _ = self.current("server/discover")
        self.assertEqual((status, reply["result"]["supportedVersions"], reply["result"]["resultType"]), (200, [CURRENT_VERSION], "complete"))
        names = [tool["name"] for tool in self.current("tools/list")[1]["result"]["tools"]]
        self.assertIn("log_food", names)
        self.assertEqual(self.current("tools/call", {"name": "get_day", "arguments": {}})[1]["result"]["resultType"], "complete")
        for changes, code in (({"Mcp-Method": "ping"}, -32020), ({"Mcp-Name": "other"}, -32020), ({"MCP-Protocol-Version": "2099-01-01"}, -32020)):
            status, reply, _ = self.current("tools/call", {"name": "get_day", "arguments": {}}, **changes)
            self.assertEqual((status, reply["error"]["code"]), (400, code))
        self.assertEqual(self.current("nope/nope")[0], 404)

    def test_tool_mistakes_are_explained_to_the_agent(self):
        def failure(name, arguments):
            result = self.rpc("tools/call", {"name": name, "arguments": arguments})[1]["result"]
            self.assertTrue(result["isError"])
            return result["content"][0]["text"]
        self.assertIn("Missing items", failure("log_food", {}))
        self.assertIn("items[0].unit must be one of", failure("log_food", {"items": [{"name": "X", "calories": 1, "unit": "cup"}]}))
        self.assertIn("Unknown field items[0].kcal", failure("log_food", {"items": [{"name": "X", "kcal": 1}]}))
        self.assertIn("calories must be a number", failure("log_food", {"items": [{"name": "X"}]}))
        self.assertEqual(self.rpc("tools/call", {"name": "nope"})[1]["error"]["code"], -32602)

    def test_no_matches_is_an_empty_list_with_advice(self):
        result = self.rpc("tools/call", {"name": "search_foods", "arguments": {"query": "zzz"}})[1]["result"]
        found = json.loads(result["content"][0]["text"])
        self.assertEqual(found["foods"], [])
        self.assertIn("note", found)

    def test_unexpected_failures_do_not_leak_details(self):
        server = MCPServer(self.journal, self.finder)
        with mock.patch.object(self.journal, "full_day", side_effect=RuntimeError("private path")):
            result = server.call(server.tools["get_day"], {})
        self.assertTrue(result["isError"])
        self.assertNotIn("private", result["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
