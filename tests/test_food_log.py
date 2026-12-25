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
from calorify_server.access import Access
from calorify_server.foods import FoodFinder, off_food
from calorify_server.journal import MIGRATIONS, Journal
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
        self.journal = Journal(self.folder / "calorify.db", "America/Denver")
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

    def test_the_dashboard_starts_like_the_app_and_keeps_the_persons_choice(self):
        self.assertIsNone(self.journal.saved_dashboard())
        self.assertEqual(self.journal.dashboard()[0], {"nutrient": "calories", "size": "hero"})
        saved = self.journal.set_dashboard([{"nutrient": "sodium", "size": "hero"}, {"nutrient": "protein", "size": "hero"},
                                            {"nutrient": "calories", "size": "compact"}], {"sodium": 2000, "protein": 120})
        self.assertEqual([metric["size"] for metric in saved["dashboard"]], ["hero", "featured", "compact"])
        self.assertEqual(saved["targets"], {"sodium": 2000, "protein": 120})
        self.assertEqual(self.journal.saved_dashboard(), saved["dashboard"])
        self.assertEqual(self.journal.changes()["dashboard"], saved["dashboard"])
        other = self.journal.for_person("someone-else")
        self.assertIsNone(other.saved_dashboard())

    def test_a_bad_dashboard_changes_nothing(self):
        self.journal.set_targets({"calories": 2000})
        for metrics, targets in (([], None), ([{"nutrient": "fat", "size": "hero"}], None), ([{"nutrient": "iron", "size": "huge"}], None),
                                 ([{"nutrient": "iron", "size": "compact"}] * 2, None), ("calories", None),
                                 ([{"nutrient": "iron", "size": "compact"}], {"iron": -1})):
            with self.subTest(metrics=metrics, targets=targets), self.assertRaises(LogError):
                self.journal.set_dashboard(metrics, targets)
        self.assertIsNone(self.journal.saved_dashboard())
        self.assertEqual(self.journal.targets(self.journal.day()), {"calories": 2000})

    def test_history_has_each_days_targets(self):
        with self.clock(2026, 12, 1, 12):
            self.journal.set_targets({"calories": 2500, "fibre": 30})
            self.log({"name": "Soup", "calories": 150, "nutrients": {"fibre": 4}}, meal="lunch")
        with self.clock(2026, 12, 3, 12):
            self.journal.set_targets({"fibre": 35})
            history = self.journal.history("2026-12-01", "2026-12-03")
        self.assertEqual(history["days"][0]["targets"], {"calories": 2500, "fibre": 30})
        self.assertEqual(history["targets"], {"calories": 2500, "fibre": 35})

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
        reopened = Journal(self.folder / "calorify.db", "America/Denver")
        self.assertEqual(reopened.full_day()["eaten"]["calories"], 150)
        reopened.close()
        other = self.folder / "newer.db"
        with sqlite3.connect(other) as db:
            db.execute("PRAGMA user_version=99")
        db.close()
        with self.assertRaises(RuntimeError):
            Journal(other)


class PhoneSyncTests(LogTestCase):
    def entry(self, **changes):
        return {"id": "health:app|2026-12-21", "day": "2026-12-21", "logged_at": "2026-12-21T19:00:00Z", "meal": "snack",
                "name": "Diary Daily Nutrition", "portion": "1 serving", "calories": 1800, "nutrients": {"protein": 90},
                "source": "Apple Health", **changes}

    def weight(self, **changes):
        return {"id": "weight:1", "measured_at": "2026-12-22T05:30:00Z", "kg": 80.25, "source": "Scale", **changes}

    def test_records_are_copied_once_and_follow_the_phone(self):
        for calories in (1800, 1800, 1950):
            result = self.journal.sync({"entries": [self.entry(calories=calories)], "weights": [self.weight()]})
            self.assertEqual((result["saved"], result["skipped"]), (2, []))
        day = self.journal.full_day("2026-12-21")
        self.assertEqual((day["entryCount"], day["eaten"]["calories"], day["eaten"]["nutrients"]), (1, 1950, {"protein": 90}))
        # 05:30 UTC is still the evening before in the log's time zone.
        self.assertEqual([(w["day"], w["kg"]) for w in self.journal.weights("2026-12-01", "2026-12-31")], [("2026-12-21", 80.25)])
        self.journal.sync({"deleted": {"entries": [self.entry()["id"]], "weights": ["weight:1"]}})
        self.assertEqual(self.journal.full_day("2026-12-21")["entryCount"], 0)
        self.assertEqual(self.journal.weights("2026-12-01", "2026-12-31"), [])

    def test_an_entry_deleted_here_stays_deleted_until_it_is_restored(self):
        self.journal.sync({"entries": [self.entry()]})
        entry_id = self.journal.entries("2026-12-21")[0]["id"]
        self.journal.delete_entry(entry_id)
        self.journal.sync({"entries": [self.entry(calories=2100)]})
        self.assertEqual(self.journal.entries("2026-12-21"), [])
        self.assertEqual(self.journal.restore_entry(entry_id)["day"]["eaten"]["calories"], 2100)

    def test_the_phone_only_touches_its_own_records(self):
        logged = self.log({"name": "Soup", "calories": 150}, day="2026-12-21", meal="lunch")["logged"][0]["id"]
        self.journal.log_weight(81, day="2026-12-21")
        self.journal.sync({"entries": [self.entry()], "deleted": {"entries": [logged, "health:other"], "weights": ["x"]}})
        self.assertEqual(self.journal.full_day("2026-12-21")["eaten"]["calories"], 1950)
        self.assertEqual(len(self.journal.weights("2026-12-21", "2026-12-21")), 1)

    def pull(self, since=0, **options):
        """What the phone would hear about: the changed records by name, then what was deleted."""
        found = self.journal.changes(since, **options)
        return [entry["name"] for entry in found["entries"]], found["deleted"]["entries"], found["cursor"]

    def test_the_phone_hears_about_everything_that_changed_here(self):
        entry_id = self.log({"name": "Soup", "calories": 150}, day="2026-12-21", meal="lunch")["logged"][0]["id"]
        weight_id = self.journal.log_weight(81, day="2026-12-21")["id"]
        self.journal.set_targets({"calories": 2100})
        found = self.journal.changes()
        soup = found["entries"][0]
        self.assertEqual((soup["id"], soup["day"], soup["quantity"], soup["unit"], soup["calories"], found["targets"], found["from"]),
                         (f"server:{entry_id}", "2026-12-21", 1, "serving", 150, {"calories": 2100}, 0))
        self.assertRegex(soup["logged_at"], r"^2026-12-21T\d\d:00:00Z$")
        self.assertEqual([(w["id"], w["kg"]) for w in found["weights"]], [(f"server:{weight_id}", 81)])

        cursor = found["cursor"]
        self.assertEqual(self.pull(cursor), ([], [], cursor))
        for change, expected in ((lambda: self.journal.update_entry(entry_id, {"quantity": 2}), (["Soup"], [])),
                                 (lambda: self.journal.delete_entry(entry_id), ([], [f"server:{entry_id}"])),
                                 (lambda: self.journal.restore_entry(entry_id), (["Soup"], []))):
            change()
            *heard, cursor = self.pull(cursor)
            self.assertEqual(tuple(heard), expected)
        self.journal.delete_weight(weight_id)
        self.assertEqual(self.journal.changes(cursor)["deleted"]["weights"], [f"server:{weight_id}"])

    def test_changes_arrive_in_pages_and_start_over_when_the_place_is_lost(self):
        for name in "ABC":
            self.log({"name": name, "calories": 1})
        names, _, cursor = self.pull(limit=2)
        self.assertEqual((names, self.journal.changes(limit=2)["more"]), (["A", "B"], True))
        self.assertEqual(self.pull(cursor)[0], ["C"])
        ahead = self.journal.changes(cursor + 1000)
        self.assertEqual((ahead["from"], len(ahead["entries"])), (0, 3))
        for bad in ("x", -1, "1; DROP", None):
            with self.subTest(since=bad), self.assertRaises(LogError):
                self.journal.changes(bad)

    def test_a_full_copy_leaves_out_what_the_phone_removed_itself(self):
        self.journal.sync({"entries": [self.entry(), self.entry(id="health:b", name="B")]})
        cursor = self.journal.changes()["cursor"]
        self.journal.sync({"deleted": {"entries": ["health:b"]}})
        self.assertEqual(self.pull(cursor)[1], ["health:b"])
        self.assertEqual(self.pull()[1], [])
        self.assertEqual(self.pull(cursor, full=True)[1], [])

    def test_the_phone_can_change_and_delete_food_logged_here(self):
        with self.clock(2026, 12, 21, 12):
            entry_id = self.log({"ref": self.journal.save_food(BAR)["ref"], "quantity": 2})["logged"][0]["id"]
        before = self.journal.entry(entry_id)
        sent = self.journal.changes()["entries"][0]
        record = {key: sent[key] for key in ("id", "day", "logged_at", "meal", "name", "brand", "calories", "nutrients")}
        cursor = self.journal.changes()["cursor"]
        self.journal.sync({"entries": [record]})
        self.assertEqual(self.journal.changes(cursor)["entries"], [], "Sending back the same thing isn't a change")
        self.journal.sync({"entries": [{**record, "meal": "dinner"}]})
        self.assertEqual(self.journal.entry(entry_id), {**before, "meal": "dinner"})

        self.journal.sync({"deleted": {"entries": [record["id"]]}})
        self.assertEqual(self.journal.entries("2026-12-21"), [])
        self.journal.sync({"entries": [record]})
        self.assertEqual(self.journal.entries("2026-12-21"), [], "A late edit doesn't bring it back")
        self.journal.restore_entry(entry_id)
        self.assertEqual(len(self.journal.entries("2026-12-21")), 1)

        weight = self.journal.log_weight(80)["id"]
        self.journal.sync({"deleted": {"weights": [f"server:{weight}"]}})
        self.assertIsNone(self.journal.full_day()["weight"])

    def test_apple_health_totals_are_deleted_here_but_not_edited(self):
        self.journal.sync({"entries": [self.entry()]})
        entry_id = self.journal.entries("2026-12-21")[0]["id"]
        with self.assertRaisesRegex(LogError, "Apple Health"):
            self.journal.update_entry(entry_id, {"calories": 5})
        self.journal.delete_entry(entry_id)
        self.assertEqual(self.pull()[:2], ([], [self.entry()["id"]]))

    def test_an_older_log_offers_what_it_already_had(self):
        path = self.folder / "older.db"
        db = sqlite3.connect(path)
        for version, script in enumerate(MIGRATIONS[:2], start=1):
            db.executescript(f"{script} PRAGMA user_version={version};")
        db.execute("INSERT INTO entries (id, person, day, logged_at, meal, name, quantity, unit, servings, calories, created_at, updated_at) "
                   "VALUES ('a', 'sam', '2026-12-21', '2026-12-21T19:00:00.123+00:00', 'lunch', 'Soup', 1, 'serving', 1, 150, '', '2026-12-21T19:00:00.123+00:00')")
        db.commit()
        db.close()
        journal = Journal(path)
        self.assertEqual([entry["id"] for entry in journal.for_person("sam").changes()["entries"]], ["server:a"])
        self.assertEqual(journal.for_person("alex").changes()["entries"], [])
        journal.close()

    def test_exercise_from_the_phone_raises_that_days_budget(self):
        with self.clock(2026, 12, 20, 9):
            self.journal.set_targets({"calories": 2000, "protein": 100})
        self.journal.sync({"entries": [self.entry(day="2026-12-22", calories=2100)]})
        self.assertEqual(self.journal.summary("2026-12-22")["remaining"]["calories"], -100)
        sent = {"exercise": [{"day": "2026-12-22", "calories": 320.25}, {"day": "2026-12-21", "calories": 90}]}
        self.assertEqual(self.journal.sync(sent), {"saved": 2, "deleted": 0, "skipped": []})
        day = self.journal.full_day("2026-12-22")
        self.assertEqual((day["exercise"], day["targets"]["calories"], day["remaining"]["calories"]), (320.2, 2000, 220.2))
        self.assertEqual(day["remaining"]["protein"], 100 - day["eaten"]["nutrients"].get("protein", 0))
        self.assertEqual([(found["day"], found["exercise"]) for found in self.journal.history("2026-12-20", "2026-12-22")["days"]],
                         [("2026-12-22", 320.2)])
        # Each total replaces the last one, and 0 clears it.
        self.journal.sync({"exercise": [{"day": "2026-12-22", "calories": 0}]})
        self.assertEqual(self.journal.exercise("2026-12-01", "2026-12-31"), {"2026-12-21": 90})
        bad = self.journal.sync({"exercise": [{"day": "2026-12-22", "calories": -5}, {"calories": 5}, {"day": "2026-12-20", "calories": 7}]})
        self.assertEqual((bad["saved"], [item["id"] for item in bad["skipped"]]), (1, ["2026-12-22", None]))
        self.assertEqual(self.journal.for_person("someone-else").exercise("2026-12-01", "2026-12-31"), {})

    def test_a_bad_record_is_named_and_does_not_hold_up_the_rest(self):
        result = self.journal.sync({
            "entries": [self.entry(), self.entry(id="a", calories=99_999), self.entry(id="b", nutrients={"fat": 1}),
                        self.entry(id="c", logged_at="2026-12-21T19:00:00"), self.entry(id="d", day=None), "nonsense"],
            "weights": [self.weight(), self.weight(id="e", kg=3), self.weight(id="f", measured_at=5)]})
        self.assertEqual(result["saved"], 2)
        self.assertEqual([item["id"] for item in result["skipped"]], ["a", "b", "c", "d", None, "e", "f"])
        for body in ({"entries": {}}, {"deleted": [1]}, {"deleted": {"entries": [1]}}, {"weights": [{}] * 1001}):
            with self.subTest(body=str(body)[:40]), self.assertRaises(LogError):
                self.journal.sync(body)

    def test_day_totals_are_not_offered_as_usual_foods(self):
        with self.clock(2026, 12, 22, 9):
            self.journal.sync({"entries": [self.entry(), self.entry(id="app:1", name="Toast", source="Calorify app")]})
            self.assertEqual([food["name"] for food in self.journal.frequent_foods(5)], ["Toast"])


class PeopleTests(LogTestCase):
    def setUp(self):
        super().setUp()
        self.sam, self.alex = self.journal.for_person("sam"), self.journal.for_person("alex")

    def test_each_person_sees_and_changes_only_their_own_log(self):
        for journal, calories in ((self.sam, 300), (self.alex, 500)):
            journal.log([{"name": "Soup", "calories": calories}], finder=self.finder)
            journal.log_weight(calories / 5)
            journal.set_targets({"calories": calories * 4})
        for journal, calories in ((self.sam, 300), (self.alex, 500)):
            day, history = journal.full_day(), journal.history("today")
            self.assertEqual((day["eaten"]["calories"], day["remaining"], day["weight"]["kg"]),
                             (calories, {"calories": calories * 3}, calories / 5))
            self.assertEqual(([d["calories"] for d in history["days"]], [w["kg"] for w in history["weights"]]),
                             ([calories], [calories / 5]))
            self.assertEqual([food["calories"] for food in journal.frequent_foods(5)], [calories])
        entry, weight = self.sam.entries(self.sam.day())[0]["id"], self.sam.full_day()["weight"]["id"]
        self.alex.sync({"deleted": {"entries": [f"server:{entry}"], "weights": [f"server:{weight}"]}})
        self.assertEqual((self.sam.full_day()["entryCount"], self.sam.full_day()["weight"]["id"]), (1, weight))
        self.assertNotIn(f"server:{entry}", str(self.alex.changes()))
        for change in (lambda: self.alex.update_entry(entry, {"calories": 1}), lambda: self.alex.delete_entry(entry),
                       lambda: self.alex.delete_weight(weight)):
            with self.assertRaises(LogError):
                change()
        self.sam.delete_entry(entry)
        with self.assertRaises(LogError):
            self.alex.restore_entry(entry)

    def test_a_repeat_by_someone_else_is_not_a_repeat(self):
        for journal in (self.sam, self.alex):
            self.assertEqual(journal.log([{"name": "Soup", "calories": 300}], finder=self.finder)["warnings"], [])

    def test_the_same_phone_record_from_two_people_stays_apart(self):
        record = {"id": "health:app|2026-12-21", "day": "2026-12-21", "logged_at": "2026-12-21T19:00:00Z", "meal": "snack", "name": "Total"}
        weight = {"id": "weight:1", "measured_at": "2026-12-21T19:00:00Z"}
        self.sam.sync({"entries": [{**record, "calories": 1800}], "weights": [{**weight, "kg": 80}]})
        self.alex.sync({"entries": [{**record, "calories": 2200}], "weights": [{**weight, "kg": 60}]})
        self.alex.sync({"deleted": {"entries": [record["id"]], "weights": [weight["id"]]}})
        day = self.sam.full_day("2026-12-21")
        self.assertEqual((day["eaten"]["calories"], day["weight"]["kg"]), (1800, 80))
        self.assertEqual((self.alex.full_day("2026-12-21")["entryCount"], self.alex.full_day("2026-12-21")["weight"]), (0, None))

    def test_saved_foods_are_shared(self):
        ref = self.sam.save_food(BAR)["ref"]
        self.assertEqual(self.finder.for_person(self.alex).search("oat bar")["foods"][0]["ref"], ref)

    def test_saved_foods_sync_both_ways_and_share_across_people(self):
        saved = self.sam.save_food(BAR)
        server_id = "server:" + saved["ref"].removeprefix("my:")
        pull = self.alex.changes(0)
        self.assertEqual([food["id"] for food in pull["foods"]], [server_id])
        self.assertEqual(pull["foods"][0]["calories"], 200)
        self.assertFalse(pull["chat"])

        # Phone pushes a new food and edits the server's saved food.
        phone_food = {
            "id": "food:11111111-1111-1111-1111-111111111111", "name": "Trail Mix", "brand": "Home",
            "serving_description": "1 handful (30 g)", "serving_grams": 30, "calories": 150,
            "nutrients": {"protein": 5, "total_fat": 10}, "source": "Calorify app",
        }
        reply = self.alex.sync({"foods": [phone_food, {**BAR, "id": server_id, "calories": 210}]})
        self.assertEqual((reply["saved"], reply["skipped"]), (2, []))

        # Both people see the new food and edit; re-sending identical data creates no duplicate.
        next_pull = self.sam.changes(pull["cursor"])
        by_id = {food["id"]: food for food in next_pull["foods"]}
        self.assertEqual(by_id[phone_food["id"]]["name"], "Trail Mix")
        self.assertEqual(by_id[server_id]["calories"], 210)
        self.alex.sync({"foods": [phone_food]})
        self.assertEqual(len(self.sam.saved_foods()), 2)

        # Archiving from the phone propagates as a deletion and keeps it archived.
        self.sam.sync({"deleted": {"foods": [phone_food["id"]]}})
        gone = self.alex.changes(next_pull["cursor"])
        self.assertEqual(gone["deleted"]["foods"], [phone_food["id"]])
        self.assertEqual(len(self.sam.saved_foods()), 1)
        self.alex.sync({"foods": [{**phone_food, "calories": 160}]})
        self.assertEqual(len(self.sam.saved_foods()), 1, "Archived food stays archived")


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


class ServerTestCase(LogTestCase):
    def setUp(self):
        super().setUp()
        with mock.patch.dict(os.environ, {"UPLOAD_TOKEN": "", "READ_TOKEN": "", "DATA_DIR": str(self.folder)}):
            config = Config()
        self.access = Access(self.journal)
        self.token = self.access.set_up(self.access.setup_code, "Sam")
        mock.patch("builtins.print").start()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, config, self.journal, self.access))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def request(self, method, path, body=None, headers=None, token=""):
        token = self.token if token == "" else token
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


class ServerTests(ServerTestCase):
    def test_every_food_log_route_needs_the_token(self):
        for method, path in (("GET", "/api/day"), ("GET", "/api/foods?q=x"), ("POST", "/api/entries"), ("POST", "/api/sync"), ("PUT", "/api/targets"), ("PUT", "/api/dashboard"), ("PUT", "/api/settings"),
                             ("PATCH", "/api/entries/x"), ("DELETE", "/api/weights/x"), ("POST", "/mcp"), ("GET", "/mcp"), ("GET", "/api/people"), ("GET", "/api/me")):
            with self.subTest(path=path, method=method):
                self.assertEqual(self.request(method, path, token=None)[0], 401)
                self.assertEqual(self.request(method, path, token="wrong")[0], 401)

    def test_signing_in_sets_a_cookie_that_works_and_hides_the_token(self):
        self.assertEqual(self.request("POST", "/api/login", {"token": "nope"}, token=None)[0], 401)
        status, _, headers = self.request("POST", "/api/login", {"token": self.token}, {"X-Forwarded-Proto": "https"}, None)
        cookie = headers["Set-Cookie"]
        self.assertEqual(status, 200)
        self.assertNotIn(self.token, cookie)
        for flag in ("HttpOnly", "SameSite=Strict", "Secure"):
            self.assertIn(flag, cookie)
        cookie = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(self.request("GET", "/api/day", headers=cookie, token=None)[0], 200)
        self.assertEqual(self.request("GET", "/api/day", headers={**cookie, "Origin": "https://evil.test"}, token=None)[0], 403)

    def test_setting_up_needs_the_code_and_works_once(self):
        journal = Journal(self.folder / "new.db", "America/Denver")
        self.addCleanup(journal.close)
        access = Access(journal)
        with self.assertRaises(LogError):
            access.set_up("guess", "Sam")
        self.assertTrue(access.needs_setup())
        token = access.set_up(access.setup_code, "Sam")
        self.assertEqual((access.by_token(token).name, access.by_token(token).manage), ("Sam", True))
        with self.assertRaises(LogError):
            access.set_up(access.setup_code, "Alex")
        self.assertEqual(self.request("GET", "/api/setup", token=None)[1], {"needed": False})
        self.assertEqual(self.request("POST", "/api/setup", {"code": self.access.setup_code, "name": "Alex"}, token=None)[0], 422)

    def test_devices_reach_their_own_log_cannot_make_tokens_and_can_be_turned_off(self):
        alex = self.request("POST", "/api/people", {"name": "Alex"})[1]["id"]
        self.assertEqual(self.request("POST", "/api/people", {"name": "alex"})[0], 422)
        phone = self.request("POST", f"/api/people/{alex}/tokens", {"label": "Phone"})[1]["token"]
        self.request("POST", "/api/entries", {"items": [{"name": "Soup", "calories": 300}]}, token=phone)
        self.assertEqual(self.request("GET", "/api/day", token=phone)[1]["eaten"]["calories"], 300)
        self.assertEqual(self.request("GET", "/api/day")[1]["entryCount"], 0)
        for method, path in (("GET", "/api/people"), ("POST", "/api/people"), ("POST", f"/api/people/{alex}/tokens"),
                             ("PATCH", f"/api/people/{alex}"), ("DELETE", "/api/tokens/x")):
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path, {"name": "X", "label": "X", "manage": True}, token=phone)[0], 403)
        cookie = self.request("POST", "/api/login", {"token": phone}, token=None)[2]["Set-Cookie"].split(";")[0]
        listed = self.request("GET", "/api/people")[1]["people"][1]
        self.assertEqual((listed["name"], listed["tokens"][0]["label"], listed["tokens"][0]["manage"]), ("Alex", "Phone", False))
        self.assertNotIn(phone, json.dumps(listed))
        self.assertEqual(self.request("DELETE", f"/api/tokens/{listed['tokens'][0]['id']}")[0], 200)
        self.assertEqual(self.request("GET", "/api/day", token=phone)[0], 401)
        self.assertEqual(self.request("GET", "/api/day", headers={"Cookie": cookie}, token=None)[0], 401)

    def test_the_last_managing_token_stays_and_the_database_holds_no_tokens(self):
        token_id = self.request("GET", "/api/me")[1]["tokenId"]
        self.assertEqual(self.request("DELETE", f"/api/tokens/{token_id}")[0], 422)
        new = self.access.recover("Sam")
        self.assertEqual(self.request("DELETE", f"/api/tokens/{token_id}", token=new)[0], 200)
        self.assertEqual(len(self.access.people()), 1)
        self.assertNotIn(new, "\n".join(self.journal.db.iterdump()))

    def test_agents_are_told_whose_log_it_is(self):
        def instructions():
            return self.rpc("initialize", {"protocolVersion": "2025-06-18"})[1]["result"]["instructions"]
        self.assertIn("Sam's private food log", instructions())
        self.assertNotIn("Saved foods are shared", instructions())
        self.access.add_person("Alex")
        self.assertIn("Saved foods are shared", instructions())

    def test_the_web_page_loads_signed_out_and_runs_nothing_inline(self):
        def fetch(path):
            with urllib.request.urlopen(self.base + path) as response:
                return response.read().decode("latin-1"), response.headers
        page, headers = fetch("/")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("img-src 'self' data:", headers["Content-Security-Policy"])
        self.assertNotRegex(page, r"<style|style=|<script(?![^>]*src=)| on[a-z]+=")  # the policy would block these
        for path in re.findall(r'(?:href|src)="(/[^"#]+)"', page):
            with self.subTest(path=path):
                self.assertTrue(fetch(path)[0])

    def test_pages_and_search_answer_while_a_menu_is_downloading(self):
        with self.store.source_locks["tim-hortons"]:  # held by the refresh for as long as its download takes
            for path in ("/api/status", "/api/foods?q=double", "/api/day"):
                with self.subTest(path=path):
                    request = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {self.token}"})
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

    def test_the_phone_syncs_through_the_api(self):
        body = {"weights": [{"id": "weight:1", "measured_at": "2026-12-22T15:00:00Z", "kg": 80}]}
        self.assertEqual(self.request("POST", "/api/sync", body)[:2], (200, {"saved": 1, "deleted": 0, "skipped": []}))
        self.assertEqual(self.request("GET", "/api/day?day=2026-12-22")[1]["weight"]["kg"], 80)
        status, reply, _ = self.request("GET", "/api/sync")
        self.assertEqual((status, [weight["id"] for weight in reply["weights"]]), (200, ["weight:1"]))
        self.assertEqual(self.request("GET", f"/api/sync?since={reply['cursor']}")[1]["weights"], [])
        self.assertEqual(self.request("GET", "/api/sync", headers={"Authorization": "Bearer wrong"})[0], 401)

    def test_problems_come_back_as_readable_errors(self):
        self.assertEqual(self.request("POST", "/api/entries", b"{")[0], 422)
        self.assertIn("Unknown nutrients", self.request("POST", "/api/foods", {"name": "X", "calories": 1, "nutrients": {"fat": 1}})[1]["error"])
        self.assertEqual(self.request("GET", "/api/nothing")[0], 404)

    def test_the_web_page_reads_and_saves_the_dashboard(self):
        self.assertEqual(self.request("GET", "/api/day")[1]["dashboard"][0], {"nutrient": "calories", "size": "hero"})
        self.assertIsNone(self.request("GET", "/api/sync")[1]["dashboard"])
        metrics = [{"nutrient": "protein", "size": "hero"}, {"nutrient": "calories", "size": "featured"}]
        status, reply, _ = self.request("PUT", "/api/dashboard", {"metrics": metrics, "targets": {"protein": 140, "calories": 2100}})
        self.assertEqual((status, reply["dashboard"], reply["targets"]), (200, metrics, {"protein": 140, "calories": 2100}))
        day = self.request("GET", "/api/day")[1]
        self.assertEqual((day["dashboard"], day["targets"]["protein"]), (metrics, 140))
        self.assertEqual(self.request("GET", "/api/sync")[1]["dashboard"], metrics)
        self.assertEqual(self.request("PUT", "/api/dashboard", {"metrics": []})[0], 422)

    def test_the_weight_unit_is_one_setting_for_the_web_phone_and_agent(self):
        self.assertEqual(self.request("GET", "/api/day")[1]["weightUnit"], "kg")
        self.assertIsNone(self.request("GET", "/api/day")[1]["targetWeightKg"])
        self.assertIsNone(self.request("GET", "/api/sync")[1]["weight_unit"])
        self.assertIsNone(self.request("GET", "/api/sync")[1]["target_weight_kg"])
        self.assertEqual(
            self.request("PUT", "/api/settings", {"weight_unit": "lb"})[1],
            {"weight_unit": "lb", "target_weight_kg": None},
        )
        self.assertEqual(self.request("GET", "/api/day")[1]["weightUnit"], "lb")
        self.assertEqual(self.request("GET", "/api/sync")[1]["weight_unit"], "lb")
        self.assertEqual(
            self.request("PUT", "/api/settings", {"target_weight_kg": 79.38})[1],
            {"weight_unit": "lb", "target_weight_kg": 79.38},
        )
        self.assertEqual(self.request("GET", "/api/day")[1]["targetWeightKg"], 79.38)
        self.assertEqual(self.request("GET", "/api/history?from=2026-12-20&to=2026-12-22")[1]["targetWeightKg"], 79.38)
        self.assertEqual(self.request("GET", "/api/sync")[1]["target_weight_kg"], 79.38)
        # Updating weight_unit preserves target_weight_kg, and explicit null clears it.
        self.assertEqual(
            self.request("PUT", "/api/settings", {"weight_unit": "kg"})[1],
            {"weight_unit": "kg", "target_weight_kg": 79.38},
        )
        self.assertEqual(
            self.request("PUT", "/api/settings", {"target_weight_kg": None})[1],
            {"weight_unit": "kg", "target_weight_kg": None},
        )
        for body in ({}, {"weight_unit": "stone"}, {"weight_unit": "kg", "theme": "dark"}, {"target_weight_kg": 5}):
            self.assertEqual(self.request("PUT", "/api/settings", body)[0], 422)
        self.assertEqual(self.journal.for_person("someone-else").weight_unit(), "kg")
        self.assertIsNone(self.journal.for_person("someone-else").target_weight_kg())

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

    def test_agent_can_read_and_change_the_dashboard(self):
        def call(name, arguments):
            result = self.rpc("tools/call", {"name": name, "arguments": arguments})[1]["result"]
            return result["isError"], result["content"][0]["text"] if result["isError"] else json.loads(result["content"][0]["text"])
        self.assertEqual(call("get_dashboard", {})[1]["dashboard"][0]["nutrient"], "calories")
        failed, message = call("set_dashboard", {"metrics": [{"nutrient": "sodium", "size": "big"}]})
        self.assertTrue(failed)
        self.assertIn("metrics[0].size must be one of", message)
        failed, result = call("set_dashboard", {"metrics": [{"nutrient": "sodium", "size": "hero"}], "targets": {"sodium": 1800}})
        self.assertEqual((failed, result["dashboard"], result["targets"]), (False, [{"nutrient": "sodium", "size": "hero"}], {"sodium": 1800}))

    def test_no_matches_is_an_empty_list_with_advice(self):
        result = self.rpc("tools/call", {"name": "search_foods", "arguments": {"query": "zzz"}})[1]["result"]
        found = json.loads(result["content"][0]["text"])
        self.assertEqual(found["foods"], [])
        self.assertIn("note", found)

    def test_saved_food_verified_flag_and_sync(self):
        # Defaults to unverified; MCP save_food can mark verified from a label or official menu.
        _, plain, _ = self.request("POST", "/api/foods", {"name": "Oatmeal", "calories": 150})
        self.assertFalse(plain["verified"])

        reply = self.rpc("tools/call", {"name": "save_food", "arguments": {
            "name": "Chicken Fillets", "calories": 240, "source": "Label photo", "verified": True}})[1]["result"]
        self.assertFalse(reply["isError"])
        saved = json.loads(reply["content"][0]["text"])
        self.assertTrue(saved["verified"])

        # An estimate can never be verified.
        reply = self.rpc("tools/call", {"name": "save_food", "arguments": {
            "name": "Mystery Soup", "calories": 300, "estimate": True, "verified": True}})[1]["result"]
        estimated = json.loads(reply["content"][0]["text"])
        self.assertTrue(estimated["estimate"])
        self.assertFalse(estimated["verified"])

        # Phone sync receives verified and can push verified foods up.
        status, changes, _ = self.request("GET", "/api/sync")
        self.assertEqual(status, 200)
        by_name = {food["name"]: food for food in changes["foods"]}
        self.assertFalse(by_name["Oatmeal"]["verified"])
        self.assertTrue(by_name["Chicken Fillets"]["verified"])
        self.assertFalse(by_name["Mystery Soup"]["verified"])

        sync_body = {"foods": [{
            "id": "food:phone-1", "name": "Scanned Bar", "serving_description": "1 bar (40 g)",
            "calories": 180, "nutrients": {}, "verified": True, "estimate": False,
        }]}
        self.assertEqual(self.request("POST", "/api/sync", sync_body)[:2], (200, {"saved": 1, "deleted": 0, "skipped": []}))
        saved_by_name = {food["name"]: food for food in self.request("GET", "/api/foods/saved")[1]["foods"]}
        self.assertTrue(saved_by_name["Scanned Bar"]["verified"])

    def test_manual_exercise_entries_sum_with_health_and_sync_both_ways(self):
        # Apple Health daily total from phone + manual entry logged on web both raise the budget.
        self.request("PUT", "/api/targets", {"calories": 2000})
        self.request("POST", "/api/sync", {"exercise": [{"day": "2026-12-25", "calories": 220}]})
        status, added, _ = self.request("POST", "/api/exercise", {"day": "2026-12-25", "calories": 150, "note": "Evening walk"})
        self.assertEqual((status, added["day"]["exercise"], added["day"]["remaining"]["calories"]), (200, 370, 2370))

        day = self.request("GET", "/api/day?day=2026-12-25")[1]
        self.assertEqual((day["exercise"], day["healthExercise"]), (370, 220))
        self.assertEqual(len(day["exerciseEntries"]), 1)
        self.assertEqual(day["exerciseEntries"][0]["note"], "Evening walk")

        # Web-logged entry appears in /api/sync for the phone.
        changes = self.request("GET", "/api/sync")[1]
        self.assertEqual([e["calories"] for e in changes["exercise_entries"]], [150])

        # Phone-logged manual entry syncs up and deletes cleanly.
        phone_sync = {"exercise_entries": [{
            "id": "exercise:phone-1", "day": "2026-12-25", "recorded_at": "2026-12-25T15:00:00Z",
            "calories": 100, "note": "Bike ride",
        }]}
        self.assertEqual(self.request("POST", "/api/sync", phone_sync)[:2], (200, {"saved": 1, "deleted": 0, "skipped": []}))
        self.assertEqual(self.request("GET", "/api/day?day=2026-12-25")[1]["exercise"], 470)

        entry_id = added["entry"]["id"]
        self.assertEqual(self.request("DELETE", f"/api/exercise/{entry_id}")[1]["day"]["exercise"], 320)
        self.assertEqual(self.request("POST", "/api/sync", {"deleted": {"exercise_entries": ["exercise:phone-1"]}})[0], 200)
        self.assertEqual(self.request("GET", "/api/day?day=2026-12-25")[1]["exercise"], 220)

        # Agent can log and delete manual exercise over MCP, and it syncs to the phone.
        mcp_log = self.rpc("tools/call", {"name": "log_exercise", "arguments": {
            "calories": 180, "note": "Rowing", "day": "2026-12-25"}})[1]["result"]
        self.assertFalse(mcp_log["isError"])
        logged = json.loads(mcp_log["content"][0]["text"])
        self.assertEqual(logged["day"]["exercise"], 400)
        mcp_id = logged["entry"]["id"]
        self.assertIn(f"server:{mcp_id}", [e["id"] for e in self.request("GET", "/api/sync")[1]["exercise_entries"]])

        mcp_del = self.rpc("tools/call", {"name": "delete_exercise", "arguments": {"entry_id": mcp_id}})[1]["result"]
        self.assertFalse(mcp_del["isError"])
        self.assertEqual(json.loads(mcp_del["content"][0]["text"])["day"]["exercise"], 220)

    def test_unexpected_failures_do_not_leak_details(self):
        server = MCPServer(self.journal, self.finder, "Sam")
        with mock.patch.object(self.journal, "full_day", side_effect=RuntimeError("private path")):
            result = server.call(server.tools["get_day"], {})
        self.assertTrue(result["isError"])
        self.assertNotIn("private", result["content"][0]["text"])

    def test_serve_exits_promptly_on_sigterm(self):
        import os
        import signal
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as folder:
            env = {**os.environ, "DATA_DIR": folder, "PORT": "0"}
            code = "from calorify_server import server; server.Scheduler.run = lambda self: self.stop.wait(); server.serve()"
            proc = subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                line = proc.stdout.readline()
                self.assertIn("[serve] listening", line)
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
                proc.stderr.close()

    def test_me_reports_app_sync_time_and_chat_connection(self):
        status, me, _ = self.request("GET", "/api/me")
        self.assertEqual(status, 200)
        self.assertEqual(me["chat"], {"connected": False, "model": None})
        self.assertIsNone(me["lastSyncedAt"])
        self.assertIsNone(me["lastSyncedBy"])

        phone = self.access.add_token(self.access.people()[0]["id"], "Jason's iPhone", False)["token"]
        self.assertEqual(self.request("GET", "/api/sync?since=0", token=phone)[0], 200)
        self.assertEqual(self.request("PUT", "/api/settings", {"weight_unit": "lb"})[0], 200)

        status, me, _ = self.request("GET", "/api/me")
        self.assertEqual(status, 200)
        self.assertIsNotNone(me["lastSyncedAt"])
        self.assertEqual(me["lastSyncedBy"], "Jason's iPhone")


if __name__ == "__main__":
    unittest.main()
