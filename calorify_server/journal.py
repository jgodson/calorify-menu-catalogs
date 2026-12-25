"""The food log: entries, saved foods, weights, targets, and the dashboard, in one SQLite file.

Entries keep a copy of the nutrition they were logged with, so editing or removing a food,
or a restaurant changing its menu, never rewrites past days.

Saved foods are shared by everyone on the server. Entries, weights, targets, and dashboards belong to one person,
and a Journal only ever reads and changes its own person's.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from .nutrition import (MAX_CALORIES, NUTRIENTS, UNITS, LogError, check_label, clean_nutrients, number, positive, scale,
                        servings_for, totals)

MEALS = ["breakfast", "lunch", "dinner", "snack"]
TARGETS = ["calories", *NUTRIENTS]
SIZES = ["hero", "featured", "compact"]
# What the dashboard shows until the person chooses, the same as the iPhone app's.
DEFAULT_DASHBOARD = [{"nutrient": "calories", "size": "hero"}, {"nutrient": "protein", "size": "featured"},
                     {"nutrient": "sodium", "size": "featured"}, {"nutrient": "fibre", "size": "featured"},
                     {"nutrient": "carbohydrate", "size": "compact"}, {"nutrient": "total_fat", "size": "compact"}]
MAX_SYNC_RECORDS = 1000
# Records made here, rather than on the phone, sync under this prefix and their own id.
SERVER_ID = "server:"

# Each item upgrades the database by one version (PRAGMA user_version).
MIGRATIONS = ["""
CREATE TABLE people (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, created_at TEXT NOT NULL);
CREATE TABLE tokens (
    id TEXT PRIMARY KEY, person TEXT NOT NULL REFERENCES people (id), label TEXT NOT NULL, manage INTEGER NOT NULL,
    token_hash TEXT NOT NULL UNIQUE, session_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_used_at TEXT
);
CREATE TABLE foods (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, brand TEXT, barcode TEXT, aliases TEXT NOT NULL DEFAULT '[]',
    serving_description TEXT NOT NULL, serving_grams REAL, serving_millilitres REAL,
    calories REAL NOT NULL, nutrients TEXT NOT NULL DEFAULT '{}',
    source TEXT, source_url TEXT, estimate INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT
);
CREATE TABLE entries (
    id TEXT PRIMARY KEY, person TEXT NOT NULL, day TEXT NOT NULL, logged_at TEXT NOT NULL, meal TEXT NOT NULL,
    food_ref TEXT, name TEXT NOT NULL, brand TEXT, serving_description TEXT,
    quantity REAL NOT NULL, unit TEXT NOT NULL, servings REAL NOT NULL,
    calories REAL NOT NULL, nutrients TEXT NOT NULL DEFAULT '{}',
    source TEXT, source_url TEXT, estimate INTEGER NOT NULL DEFAULT 0, note TEXT, external_id TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT, UNIQUE (person, external_id)
);
CREATE INDEX entries_day ON entries (person, day) WHERE deleted_at IS NULL;
CREATE TABLE weights (
    id TEXT PRIMARY KEY, person TEXT NOT NULL, day TEXT NOT NULL, measured_at TEXT NOT NULL, kg REAL NOT NULL,
    source TEXT, external_id TEXT, created_at TEXT NOT NULL, UNIQUE (person, external_id)
);
CREATE INDEX weights_day ON weights (person, day);
CREATE TABLE targets (person TEXT NOT NULL, day TEXT NOT NULL, amounts TEXT NOT NULL, PRIMARY KEY (person, day));
""", """
CREATE TABLE agents (person TEXT PRIMARY KEY REFERENCES people (id), url TEXT NOT NULL, key TEXT, model TEXT NOT NULL);
CREATE TABLE turns (
    person TEXT NOT NULL, id TEXT NOT NULL, text TEXT NOT NULL, photo_type TEXT, photo BLOB, state TEXT NOT NULL,
    reply TEXT, error TEXT, logged TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, finished_at TEXT,
    PRIMARY KEY (person, id)
);
""", """
-- The latest change to each record, in order, so a phone can ask for what it hasn't seen.
CREATE TABLE changes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, person TEXT NOT NULL, kind TEXT NOT NULL, record TEXT NOT NULL,
    UNIQUE (person, kind, record)
);
CREATE INDEX changes_order ON changes (person, seq);
INSERT INTO changes (person, kind, record) SELECT person, 'entries', COALESCE(external_id, 'server:' || id) FROM entries;
INSERT INTO changes (person, kind, record) SELECT person, 'weights', COALESCE(external_id, 'server:' || id) FROM weights;
CREATE TRIGGER entries_insert_change AFTER INSERT ON entries BEGIN
    DELETE FROM changes WHERE person = NEW.person AND kind = 'entries' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES (NEW.person, 'entries', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER entries_update_change AFTER UPDATE ON entries BEGIN
    DELETE FROM changes WHERE person = NEW.person AND kind = 'entries' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES (NEW.person, 'entries', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER entries_delete_change AFTER DELETE ON entries BEGIN
    DELETE FROM changes WHERE person = OLD.person AND kind = 'entries' AND record = COALESCE(OLD.external_id, 'server:' || OLD.id);
    INSERT INTO changes (person, kind, record) VALUES (OLD.person, 'entries', COALESCE(OLD.external_id, 'server:' || OLD.id));
END;
CREATE TRIGGER weights_insert_change AFTER INSERT ON weights BEGIN
    DELETE FROM changes WHERE person = NEW.person AND kind = 'weights' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES (NEW.person, 'weights', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER weights_update_change AFTER UPDATE ON weights BEGIN
    DELETE FROM changes WHERE person = NEW.person AND kind = 'weights' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES (NEW.person, 'weights', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER weights_delete_change AFTER DELETE ON weights BEGIN
    DELETE FROM changes WHERE person = OLD.person AND kind = 'weights' AND record = COALESCE(OLD.external_id, 'server:' || OLD.id);
    INSERT INTO changes (person, kind, record) VALUES (OLD.person, 'weights', COALESCE(OLD.external_id, 'server:' || OLD.id));
END;
""", """
-- Calories the phone adds to a day's budget: exercise entered in the app, and active energy if the person counts it.
CREATE TABLE exercise (person TEXT NOT NULL, day TEXT NOT NULL, calories REAL NOT NULL, PRIMARY KEY (person, day));
""", """
-- The metrics a person chose for their dashboard, in order, with each one's size. Targets stay in their own table.
CREATE TABLE dashboards (person TEXT PRIMARY KEY, metrics TEXT NOT NULL, updated_at TEXT NOT NULL);
""", """
-- Each person's preferences, such as showing weight in kg or lb. Weights themselves are always kept in kg.
CREATE TABLE settings (person TEXT PRIMARY KEY, weight_unit TEXT, updated_at TEXT NOT NULL);
""", """
-- Sync saved foods two ways with phones. Saved foods are shared, so their change rows use person = ''.
ALTER TABLE foods ADD COLUMN external_id TEXT;
CREATE UNIQUE INDEX foods_external_id ON foods (external_id) WHERE external_id IS NOT NULL;
INSERT INTO changes (person, kind, record) SELECT '', 'foods', COALESCE(external_id, 'server:' || id) FROM foods;
CREATE TRIGGER foods_insert_change AFTER INSERT ON foods BEGIN
    DELETE FROM changes WHERE person = '' AND kind = 'foods' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES ('', 'foods', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER foods_update_change AFTER UPDATE ON foods BEGIN
    DELETE FROM changes WHERE person = '' AND kind = 'foods' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES ('', 'foods', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER foods_delete_change AFTER DELETE ON foods BEGIN
    DELETE FROM changes WHERE person = '' AND kind = 'foods' AND record = COALESCE(OLD.external_id, 'server:' || OLD.id);
    INSERT INTO changes (person, kind, record) VALUES ('', 'foods', COALESCE(OLD.external_id, 'server:' || OLD.id));
END;
""", """
-- Track the last time an app synced for each person.
ALTER TABLE settings ADD COLUMN last_synced_at TEXT;
ALTER TABLE settings ADD COLUMN last_synced_by TEXT;
""", """
-- Track whether a saved food's numbers came directly from a nutrition label or official menu.
ALTER TABLE foods ADD COLUMN verified INTEGER NOT NULL DEFAULT 0;
""", """
-- Manual exercise entries synced two ways across web and phones (Apple Health daily totals stay in exercise).
CREATE TABLE exercise_entries (
    id TEXT PRIMARY KEY, person TEXT NOT NULL, day TEXT NOT NULL, recorded_at TEXT NOT NULL,
    calories REAL NOT NULL, note TEXT, external_id TEXT, created_at TEXT NOT NULL,
    UNIQUE (person, external_id)
);
CREATE INDEX exercise_entries_day ON exercise_entries (person, day);
CREATE TRIGGER exercise_entries_insert_change AFTER INSERT ON exercise_entries BEGIN
    DELETE FROM changes WHERE person = NEW.person AND kind = 'exercise_entries' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES (NEW.person, 'exercise_entries', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER exercise_entries_update_change AFTER UPDATE ON exercise_entries BEGIN
    DELETE FROM changes WHERE person = NEW.person AND kind = 'exercise_entries' AND record = COALESCE(NEW.external_id, 'server:' || NEW.id);
    INSERT INTO changes (person, kind, record) VALUES (NEW.person, 'exercise_entries', COALESCE(NEW.external_id, 'server:' || NEW.id));
END;
CREATE TRIGGER exercise_entries_delete_change AFTER DELETE ON exercise_entries BEGIN
    DELETE FROM changes WHERE person = OLD.person AND kind = 'exercise_entries' AND record = COALESCE(OLD.external_id, 'server:' || OLD.id);
    INSERT INTO changes (person, kind, record) VALUES (OLD.person, 'exercise_entries', COALESCE(OLD.external_id, 'server:' || OLD.id));
END;
""", """
-- Store each person's optional target body weight (always kept in kg alongside weights).
ALTER TABLE settings ADD COLUMN target_weight_kg REAL;
"""]


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def whole_seconds(moment: str) -> str:
    """A saved time as the phone writes them, like 2026-12-22T18:30:00Z."""
    return dt.datetime.fromisoformat(moment).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text(value: object, name: str, maximum: int = 200, required: bool = False) -> str | None:
    if value is None or value == "":
        if required:
            raise LogError(f"{name} is required.")
        return None
    if not isinstance(value, str):
        raise LogError(f"{name} must be text.")
    value = " ".join(value.split())
    if required and not value:
        raise LogError(f"{name} is required.")
    if len(value) > maximum:
        raise LogError(f"{name} can be at most {maximum} characters.")
    return value or None


def web_url(value: object) -> str | None:
    url = text(value, "source_url", 1000)
    if url and not re.match(r"https?://", url):
        raise LogError("source_url must start with http:// or https://.")
    return url


class Journal:
    def __init__(self, path: Path, timezone: str = "UTC"):
        self.person = ""  # nobody, until for_person
        self.zone = ZoneInfo(timezone)
        self.lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            self.db.close()
            raise RuntimeError(f"{path} was made by a newer version of this server.")
        for index, script in enumerate(MIGRATIONS[version:], start=version + 1):
            self.db.executescript(f"BEGIN; {script} PRAGMA user_version={index}; COMMIT;")

    def for_person(self, person: str) -> Journal:
        """The same database, as one person."""
        journal = copy.copy(self)
        journal.person = person
        return journal

    def close(self) -> None:
        with self.lock:
            self.db.close()

    @contextmanager
    def write(self):
        """One transaction: everything inside is saved, or nothing is."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def rows(self, sql: str, *values) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, values).fetchall()

    # MARK: Days and times

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.zone)

    def day(self, value: object = None) -> str:
        today = self.now().date()
        if value in (None, "", "today"):
            return today.isoformat()
        if value == "yesterday":
            return (today - dt.timedelta(days=1)).isoformat()
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
                raise ValueError
            return dt.date.fromisoformat(str(value)).isoformat()
        except ValueError:
            raise LogError("day must be today, yesterday, or a date like 2026-12-22.") from None

    def moment(self, day: str, time: object) -> dt.datetime:
        """The local time on a day; the current time when it's today and none was given."""
        if time in (None, ""):
            now = self.now()
            return now if day == now.date().isoformat() else dt.datetime.combine(
                dt.date.fromisoformat(day), dt.time(12), self.zone)
        if not isinstance(time, str) or not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", time):
            raise LogError("time must be 24-hour HH:MM, such as 18:30.")
        hour, minute = time.split(":")
        return dt.datetime.combine(dt.date.fromisoformat(day), dt.time(int(hour), int(minute)), self.zone)

    def meal(self, value: object, day: str, time: object, when: dt.datetime) -> str:
        if value in (None, ""):
            if time in (None, "") and day != self.now().date().isoformat():
                raise LogError("Say which meal this was, since it isn't for today.")
            # The same hours the Calorify app uses.
            return next((meal for start, end, meal in ((5, 11, "breakfast"), (11, 16, "lunch"), (16, 21, "dinner"))
                         if start <= when.hour < end), "snack")
        if value not in MEALS:
            raise LogError(f"meal must be one of: {', '.join(MEALS)}.")
        return str(value)

    # MARK: Saved foods

    @staticmethod
    def _food(row: sqlite3.Row) -> dict:
        return {
            "ref": f"my:{row['id']}", "name": row["name"], "brand": row["brand"], "barcode": row["barcode"],
            "aliases": json.loads(row["aliases"]),
            "serving": {"description": row["serving_description"], "grams": row["serving_grams"],
                        "millilitres": row["serving_millilitres"]},
            "calories": row["calories"], "nutrients": json.loads(row["nutrients"]),
            "source": row["source"], "sourceUrl": row["source_url"],
            "estimate": bool(row["estimate"]), "verified": bool(row["verified"]),
        }

    def saved_foods(self) -> list[dict]:
        return [self._food(row) for row in self.rows("SELECT * FROM foods WHERE archived_at IS NULL ORDER BY name COLLATE NOCASE")]

    def saved_food(self, food_id: str) -> dict | None:
        rows = self.rows("SELECT * FROM foods WHERE id = ? AND archived_at IS NULL", food_id)
        return self._food(rows[0]) if rows else None

    def food_values(self, food: dict) -> dict:
        """Checks a food described by the agent or the web page and returns its database columns."""
        aliases = food.get("aliases") or []
        if not isinstance(aliases, list) or len(aliases) > 20:
            raise LogError("aliases must be a list of up to 20 names.")
        barcode = re.sub(r"\D", "", str(food.get("barcode") or "")) or None
        if barcode and not 6 <= len(barcode) <= 14:
            raise LogError("A barcode has 6 to 14 digits.")
        size = {key: None if food.get(key) is None else positive(food[key], key, 100_000)
                for key in ("serving_grams", "serving_millilitres")}
        description = text(food.get("serving_description"), "serving_description")
        if not description:
            description = (f"{size['serving_grams']:g} g" if size["serving_grams"] else
                           f"{size['serving_millilitres']:g} mL" if size["serving_millilitres"] else "1 serving")
        estimate = bool(food.get("estimate"))
        verified = bool(food.get("verified")) and not estimate
        return {
            "name": text(food.get("name"), "name", required=True), "brand": text(food.get("brand"), "brand"),
            "barcode": barcode,
            "aliases": json.dumps([alias for alias in (text(alias, "alias") for alias in aliases) if alias], ensure_ascii=False),
            "serving_description": description, **size,
            "calories": number(food.get("calories"), "calories", maximum=MAX_CALORIES),
            "nutrients": json.dumps(clean_nutrients(food.get("nutrients"))),
            "source": text(food.get("source"), "source"), "source_url": web_url(food.get("source_url")),
            "estimate": int(estimate), "verified": int(verified),
        }

    def _insert_food(self, db: sqlite3.Connection, values: dict) -> str:
        food_id, now = uuid.uuid4().hex[:12], utc_now()
        row = {"id": food_id, **values, "created_at": now, "updated_at": now}
        db.execute(f"INSERT INTO foods ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        return food_id

    def save_food(self, food: dict, ref: str | None = None) -> dict:
        """Adds a food, or changes the given fields of a saved one."""
        with self.write() as db:
            if ref:
                current = self.saved_food(ref.removeprefix("my:"))
                if not ref.startswith("my:") or not current:
                    raise LogError("Only saved foods (refs starting with my:) can be changed.")
                merged = {
                    "name": current["name"], "brand": current["brand"], "barcode": current["barcode"],
                    "aliases": current["aliases"], "serving_description": current["serving"]["description"],
                    "serving_grams": current["serving"]["grams"], "serving_millilitres": current["serving"]["millilitres"],
                    "calories": current["calories"], "source": current["source"], "source_url": current["sourceUrl"],
                    "estimate": current["estimate"], "verified": current["verified"], **food,
                    "nutrients": {**current["nutrients"], **(food.get("nutrients") or {})},
                }
                values, food_id = self.food_values(merged), ref.removeprefix("my:")
                values["updated_at"] = utc_now()
                db.execute(f"UPDATE foods SET {', '.join(f'{key} = ?' for key in values)} WHERE id = ?",
                           [*values.values(), food_id])
            else:
                food_id = self._insert_food(db, self.food_values(food))
            return self.saved_food(food_id)

    def remove_food(self, ref: str) -> dict:
        with self.write() as db:
            food = self.saved_food(ref.removeprefix("my:")) if ref.startswith("my:") else None
            if not food:
                raise LogError("No saved food with that ref.")
            db.execute("UPDATE foods SET archived_at = ? WHERE id = ?", (utc_now(), ref.removeprefix("my:")))
            return food

    def frequent_foods(self, limit: int) -> list[dict]:
        """What gets logged most in the last 60 days, as it was last logged (per serving).
        Day totals from Apple Health aren't foods, so they're left out."""
        since = (self.now().date() - dt.timedelta(days=60)).isoformat()
        rows = self.rows("""
            SELECT *, COUNT(*) AS times, MAX(logged_at) AS latest FROM entries
            WHERE person = ? AND deleted_at IS NULL AND day >= ? AND servings > 0
              AND COALESCE(external_id, '') NOT LIKE 'health:%'
            GROUP BY COALESCE(food_ref, name || '|' || COALESCE(brand, ''))
            ORDER BY times DESC, latest DESC LIMIT ?""", self.person, since, limit)
        foods = []
        for row in rows:
            saved = self.saved_food(row["food_ref"][3:]) if (row["food_ref"] or "").startswith("my:") else None
            foods.append({**(saved or {
                "ref": row["food_ref"], "name": row["name"], "brand": row["brand"],
                "serving": {"description": row["serving_description"], "grams": None, "millilitres": None},
                "calories": round(row["calories"] / row["servings"], 1),
                "nutrients": scale(json.loads(row["nutrients"]), 1 / row["servings"]),
                "source": row["source"], "sourceUrl": row["source_url"], "estimate": bool(row["estimate"]),
            }), "timesLogged": row["times"], "usualQuantity": row["quantity"], "usualUnit": row["unit"]})
        return foods

    # MARK: Entries

    def _entry(self, row: sqlite3.Row) -> dict:
        return {
            "id": row["id"], "day": row["day"], "meal": row["meal"],
            "time": dt.datetime.fromisoformat(row["logged_at"]).astimezone(self.zone).strftime("%H:%M"),
            "name": row["name"], "brand": row["brand"], "foodRef": row["food_ref"],
            "quantity": row["quantity"], "unit": row["unit"], "servings": round(row["servings"], 4),
            "serving": row["serving_description"], "calories": round(row["calories"], 1),
            "nutrients": json.loads(row["nutrients"]), "source": row["source"], "sourceUrl": row["source_url"],
            "estimate": bool(row["estimate"]), "note": row["note"],
        }

    def entry(self, entry_id: str, deleted: bool = False) -> dict:
        rows = self.rows(f"SELECT * FROM entries WHERE person = ? AND id = ? AND deleted_at IS {'NOT ' if deleted else ''}NULL",
                         self.person, entry_id)
        if not rows:
            raise LogError(f"No {'deleted ' if deleted else ''}entry with id {entry_id}.")
        return self._entry(rows[0])

    def log(self, items: list[dict], *, finder, day: object = None, meal: object = None, time: object = None) -> dict:
        """Logs one or more foods together. Each item has a food `ref`, or its own name and calories."""
        if not isinstance(items, list) or not 1 <= len(items) <= 30:
            raise LogError("items must list 1 to 30 foods.")
        day = self.day(day)
        when = self.moment(day, time)
        meal = self.meal(meal, day, time, when)
        prepared, warnings = [], []
        # Look everything up before writing, so a slow lookup never holds the database.
        for item in items:
            if not isinstance(item, dict):
                raise LogError("Each item must be an object.")
            quantity, unit = positive(item.get("quantity", 1), "quantity", 100_000), item.get("unit") or "serving"
            if item.get("ref"):
                food, new = finder.get(str(item["ref"])), None
            else:
                new = self.food_values(item)
                food = {"ref": None, "name": new["name"], "brand": new["brand"],
                        "serving": {"description": new["serving_description"], "grams": new["serving_grams"],
                                    "millilitres": new["serving_millilitres"]},
                        "calories": new["calories"], "nutrients": json.loads(new["nutrients"]),
                        "source": new["source"], "sourceUrl": new["source_url"], "estimate": bool(new["estimate"])}
                if warning := check_label(food["calories"], food["nutrients"]):
                    warnings.append(f"{food['name']}: {warning}")
                if not item.get("save"):
                    new = None
            servings = servings_for(quantity, unit, food["serving"]["grams"], food["serving"]["millilitres"])
            calories = food["calories"] * servings
            if calories > MAX_CALORIES:
                raise LogError(f"{food['name']} would be {calories:,.0f} calories. Check the quantity and unit.")
            prepared.append((item, food, new, quantity, unit, servings, calories))

        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)).isoformat(timespec="milliseconds")
        ids = []
        with self.write() as db:
            for item, food, new, quantity, unit, servings, calories in prepared:
                ref = f"my:{self._insert_food(db, new)}" if new else food["ref"]
                if db.execute("SELECT 1 FROM entries WHERE person = ? AND deleted_at IS NULL AND day = ? AND meal = ? "
                              "AND name = ? AND quantity = ? AND unit = ? AND created_at > ?",
                              (self.person, day, meal, food["name"], quantity, unit, recent)).fetchone():
                    warnings.append(f"{food['name']} was already logged for this meal in the last 10 minutes. "
                                    "Delete one if this is a repeat.")
                now = utc_now()
                row = {
                    "id": uuid.uuid4().hex[:12], "person": self.person, "day": day, "logged_at": when.astimezone(dt.timezone.utc).isoformat(),
                    "meal": meal, "food_ref": ref, "name": food["name"], "brand": food["brand"],
                    "serving_description": food["serving"]["description"], "quantity": quantity, "unit": unit,
                    "servings": servings, "calories": round(calories, 3),
                    "nutrients": json.dumps(scale(food["nutrients"], servings)), "source": food["source"],
                    "source_url": food["sourceUrl"],
                    # A guessed portion makes the entry an estimate even when the food's label is exact.
                    "estimate": int(food["estimate"] or bool(item.get("estimate"))),
                    "note": text(item.get("note"), "note", 500), "created_at": now, "updated_at": now,
                }
                db.execute(f"INSERT INTO entries ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
                ids.append(row["id"])
        return {"logged": [self.entry(entry_id) for entry_id in ids], "warnings": warnings, "day": self.summary(day)}

    def update_entry(self, entry_id: str, changes: dict) -> dict:
        """Changes the portion (rescaling nutrition), the numbers themselves, or when it was eaten."""
        with self.write() as db:
            before = self.entry(entry_id)
            row = self.rows("SELECT * FROM entries WHERE person = ? AND id = ?", self.person, entry_id)[0]
            if (row["external_id"] or "").startswith("health:"):
                raise LogError("This is a day's total from Apple Health, so change it in the app it came from. Deleting it here works.")
            values: dict = {}
            calories, nutrients = row["calories"], json.loads(row["nutrients"])
            if "quantity" in changes or "unit" in changes:
                quantity = positive(changes.get("quantity", row["quantity"]), "quantity", 100_000)
                unit = changes.get("unit") or row["unit"]
                if unit == row["unit"]:
                    servings = row["servings"] * quantity / row["quantity"]
                else:
                    servings = self._reunit(row, quantity, unit)
                factor = servings / row["servings"]
                calories, nutrients = calories * factor, scale(nutrients, factor)
                values |= {"quantity": quantity, "unit": unit, "servings": servings}
            if changes.get("calories") is not None:
                calories = number(changes["calories"], "calories", maximum=MAX_CALORIES)
            if calories > MAX_CALORIES:
                raise LogError(f"That would be {calories:,.0f} calories. Check the quantity and unit.")
            if changes.get("nutrients") is not None:
                nutrients |= clean_nutrients(changes["nutrients"])
            values |= {"calories": round(calories, 3), "nutrients": json.dumps(nutrients)}
            if changes.get("name") is not None:
                values["name"] = text(changes["name"], "name", required=True)
            if "note" in changes:
                values["note"] = text(changes["note"], "note", 500)
            if changes.get("estimate") is not None:
                values["estimate"] = int(bool(changes["estimate"]))
            if changes.get("meal") is not None:
                values["meal"] = self.meal(changes["meal"], "", None, self.now())
            if changes.get("day") is not None or changes.get("time") is not None:
                day = self.day(changes["day"]) if changes.get("day") is not None else row["day"]
                values |= {"day": day, "logged_at": self.moment(day, changes.get("time") or before["time"])
                           .astimezone(dt.timezone.utc).isoformat()}
            values["updated_at"] = utc_now()
            db.execute(f"UPDATE entries SET {', '.join(f'{key} = ?' for key in values)} WHERE id = ?",
                       [*values.values(), entry_id])
            after = self.entry(entry_id)
        return {"before": before, "entry": after, "day": self.summary(after["day"])}

    def _reunit(self, row: sqlite3.Row, quantity: float, unit: str) -> float:
        """Servings for a new unit, using the size of one serving where it's known."""
        if unit not in UNITS:
            raise LogError(f"Unknown unit {unit}. Use: {', '.join(UNITS)}.")
        grams = millilitres = None
        if (row["food_ref"] or "").startswith("my:") and (food := self.saved_food(row["food_ref"][3:])):
            grams, millilitres = food["serving"]["grams"], food["serving"]["millilitres"]
        # "1 sandwich (219 g)" and "250 mL" state the size even when the food is gone.
        for amount, symbol in re.findall(r"(\d+(?:[.,]\d+)?)\s*(g|ml)\b", row["serving_description"] or "", re.IGNORECASE):
            if symbol.lower() == "g":
                grams = grams or float(amount.replace(",", "."))
            else:
                millilitres = millilitres or float(amount.replace(",", "."))
        return servings_for(quantity, unit, grams, millilitres)

    def delete_entry(self, entry_id: str) -> dict:
        with self.write() as db:
            entry = self.entry(entry_id)
            db.execute("UPDATE entries SET deleted_at = ? WHERE id = ?", (utc_now(), entry_id))
        return {"deleted": entry, "day": self.summary(entry["day"])}

    def restore_entry(self, entry_id: str) -> dict:
        with self.write() as db:
            entry = self.entry(entry_id, deleted=True)
            db.execute("UPDATE entries SET deleted_at = NULL WHERE id = ?", (entry_id,))
        return {"entry": entry, "day": self.summary(entry["day"])}

    # MARK: Targets and weight

    def targets(self, day: str) -> dict:
        """The targets in force on a day, so changing them doesn't rewrite the past."""
        rows = self.rows("SELECT amounts FROM targets WHERE person = ? AND day <= ? ORDER BY day DESC LIMIT 1", self.person, day)
        return json.loads(rows[0]["amounts"]) if rows else {}

    def set_targets(self, changes: dict) -> dict:
        """Sets daily targets from today on. A null amount removes that target."""
        self._check_targets(changes)
        with self.write() as db:
            return self._save_targets(db, changes)

    @staticmethod
    def _check_targets(changes: object) -> None:
        if not isinstance(changes, dict):
            raise LogError("targets must be an object.")
        unknown = sorted(set(changes) - set(TARGETS))
        if unknown:
            raise LogError(f"Unknown targets: {', '.join(unknown)}. Use: {', '.join(TARGETS)}.")

    def _save_targets(self, db: sqlite3.Connection, changes: dict) -> dict:
        today = self.day()
        amounts = self.targets(today)
        for key, value in changes.items():
            if value is None:
                amounts.pop(key, None)
            else:
                amounts[key] = positive(value, key, 100_000)
        db.execute("INSERT INTO targets (person, day, amounts) VALUES (?, ?, ?) "
                   "ON CONFLICT (person, day) DO UPDATE SET amounts = excluded.amounts",
                   (self.person, today, json.dumps(amounts)))
        return amounts

    # MARK: Dashboard

    def saved_dashboard(self) -> list[dict] | None:
        """The metrics the person chose, or None if they never have."""
        rows = self.rows("SELECT metrics FROM dashboards WHERE person = ?", self.person)
        return json.loads(rows[0]["metrics"]) if rows else None

    def dashboard(self) -> list[dict]:
        """The metrics to show, in order: the person's choice, or the same ones the app starts with."""
        return self.saved_dashboard() or copy.deepcopy(DEFAULT_DASHBOARD)

    def set_dashboard(self, metrics: object, targets: object = None) -> dict:
        """Saves the dashboard, and any targets changed with it, together.

        Each metric is {nutrient, size}. Only one can be the hero: any after the first become featured.
        """
        if not isinstance(metrics, list) or not 1 <= len(metrics) <= len(TARGETS):
            raise LogError(f"metrics must be a list of 1 to {len(TARGETS)} items.")
        cleaned, seen = [], set()
        for item in metrics:
            if not isinstance(item, dict) or item.get("nutrient") not in TARGETS:
                raise LogError(f"Each metric needs a nutrient, one of: {', '.join(TARGETS)}.")
            if item.get("size") not in SIZES:
                raise LogError(f"Each metric needs a size, one of: {', '.join(SIZES)}.")
            if item["nutrient"] in seen:
                raise LogError(f"{item['nutrient']} is on the dashboard twice.")
            seen.add(item["nutrient"])
            hero = item["size"] == "hero" and not any(metric["size"] == "hero" for metric in cleaned)
            cleaned.append({"nutrient": item["nutrient"], "size": "hero" if hero else "featured" if item["size"] == "hero" else item["size"]})
        if targets is not None:
            self._check_targets(targets)
        with self.write() as db:
            db.execute("INSERT INTO dashboards (person, metrics, updated_at) VALUES (?, ?, ?) "
                       "ON CONFLICT (person) DO UPDATE SET metrics = excluded.metrics, updated_at = excluded.updated_at",
                       (self.person, json.dumps(cleaned), utc_now()))
            amounts = self._save_targets(db, targets) if targets else self.targets(self.day())
        return {"dashboard": cleaned, "targets": amounts}

    # MARK: Settings

    def saved_weight_unit(self) -> str | None:
        """kg or lb, or None if the person never chose."""
        rows = self.rows("SELECT weight_unit FROM settings WHERE person = ?", self.person)
        return rows[0]["weight_unit"] if rows else None

    def weight_unit(self) -> str:
        return self.saved_weight_unit() or "kg"

    def target_weight_kg(self) -> float | None:
        """Optional target body weight in kg, or None if unset."""
        rows = self.rows("SELECT target_weight_kg FROM settings WHERE person = ?", self.person)
        if not rows or rows[0]["target_weight_kg"] is None:
            return None
        return round(float(rows[0]["target_weight_kg"]), 2)

    def set_settings(self, changes: object) -> dict:
        if not isinstance(changes, dict) or not changes or set(changes) - {"weight_unit", "target_weight_kg"}:
            raise LogError("Settings can only change weight_unit or target_weight_kg.")
        has_unit = "weight_unit" in changes
        has_target = "target_weight_kg" in changes
        if has_unit and changes["weight_unit"] not in ("kg", "lb"):
            raise LogError("weight_unit must be kg or lb.")
        target_kg = None
        if has_target and changes["target_weight_kg"] not in (None, ""):
            kg = positive(changes["target_weight_kg"], "target_weight_kg", 500)
            if not 20 <= kg <= 500:
                raise LogError(f"{kg:.1f} kg doesn't look right. Check the target weight.")
            target_kg = round(kg, 2)
        now = utc_now()
        with self.write() as db:
            current = db.execute("SELECT weight_unit, target_weight_kg FROM settings WHERE person = ?", (self.person,)).fetchone()
            next_unit = changes["weight_unit"] if has_unit else (current["weight_unit"] if current else None)
            next_target = target_kg if has_target else (current["target_weight_kg"] if current else None)
            db.execute(
                "INSERT INTO settings (person, weight_unit, target_weight_kg, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (person) DO UPDATE SET weight_unit = excluded.weight_unit, "
                "target_weight_kg = excluded.target_weight_kg, updated_at = excluded.updated_at",
                (self.person, next_unit, next_target, now),
            )
        return {"weight_unit": self.weight_unit(), "target_weight_kg": self.target_weight_kg()}

    def record_sync(self, device: str | None = None) -> None:
        now = utc_now()
        with self.write() as db:
            db.execute(
                "INSERT INTO settings (person, weight_unit, updated_at, last_synced_at, last_synced_by) VALUES (?, NULL, ?, ?, ?) "
                "ON CONFLICT (person) DO UPDATE SET last_synced_at = excluded.last_synced_at, last_synced_by = excluded.last_synced_by",
                (self.person, now, now, text(device, "device", 60)))

    def last_sync(self) -> dict | None:
        rows = self.rows("SELECT last_synced_at, last_synced_by FROM settings WHERE person = ? AND last_synced_at IS NOT NULL", self.person)
        return {"at": rows[0]["last_synced_at"], "by": rows[0]["last_synced_by"]} if rows else None

    def log_weight(self, weight: object, unit: object = "kg", day: object = None, time: object = None,
                   source: object = None) -> dict:
        if unit not in ("kg", "lb"):
            raise LogError("unit must be kg or lb.")
        kg = positive(weight, "weight", 2000) * (0.45359237 if unit == "lb" else 1)
        if not 20 <= kg <= 500:
            raise LogError(f"{kg:.1f} kg doesn't look right. Check the weight and unit.")
        day = self.day(day)
        with self.write() as db:
            weight_id = uuid.uuid4().hex[:12]
            db.execute("INSERT INTO weights (id, person, day, measured_at, kg, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (weight_id, self.person, day, self.moment(day, time).astimezone(dt.timezone.utc).isoformat(), kg,
                        text(source, "source"), utc_now()))
        return {"id": weight_id, "day": day, "kg": round(kg, 2)}

    def delete_weight(self, weight_id: str) -> dict:
        with self.write() as db:
            rows = db.execute("SELECT * FROM weights WHERE person = ? AND id = ?", (self.person, weight_id)).fetchall()
            if not rows:
                raise LogError(f"No weight with id {weight_id}.")
            db.execute("DELETE FROM weights WHERE id = ?", (weight_id,))
        return {"deleted": {"id": weight_id, "day": rows[0]["day"], "kg": round(rows[0]["kg"], 2)}}

    def weights(self, first: str, last: str) -> list[dict]:
        """The last weigh-in of each day."""
        rows = self.rows("SELECT id, day, kg, MAX(measured_at) FROM weights WHERE person = ? AND day BETWEEN ? AND ? "
                         "GROUP BY day ORDER BY day", self.person, first, last)
        return [{"id": row["id"], "day": row["day"], "kg": round(row["kg"], 2)} for row in rows]

    def weight_on(self, day: str) -> dict | None:
        """The latest weight up to a day, and how it compares with a week before."""
        def latest(until: str) -> sqlite3.Row | None:
            rows = self.rows("SELECT id, day, kg FROM weights WHERE person = ? AND day <= ? ORDER BY measured_at DESC LIMIT 1",
                             self.person, until)
            return rows[0] if rows else None
        current = latest(day)
        if not current:
            return None
        week_before = (dt.date.fromisoformat(current["day"]) - dt.timedelta(days=7)).isoformat()
        earlier = latest(week_before)
        # A comparison with something much older than a week would be misleading.
        if earlier and earlier["day"] < (dt.date.fromisoformat(week_before) - dt.timedelta(days=7)).isoformat():
            earlier = None
        return {"id": current["id"], "day": current["day"], "kg": round(current["kg"], 2),
                "weekChange": round(current["kg"] - earlier["kg"], 2) if earlier else None}

    # MARK: Phone sync

    def sync(self, body: dict) -> dict:
        """Takes the phone's changes. Sending the same record again changes nothing.

        A record the server can't accept is skipped and named, so it never holds up the rest. An entry
        deleted here stays deleted, even when the phone sends a newer copy of it.
        """
        deleted = body.get("deleted", {})
        if not isinstance(deleted, dict):
            raise LogError("deleted must be an object.")
        lists = [part.get(key, []) for part in (body, deleted) for key in ("entries", "weights", "foods", "exercise_entries")]
        if not all(isinstance(items, list) and len(items) <= MAX_SYNC_RECORDS for items in lists):
            raise LogError(f"entries, weights, foods, exercise_entries and their deleted lists must each hold at most {MAX_SYNC_RECORDS} items.")
        entries, weights, foods, exercise_entries, gone_entries, gone_weights, gone_foods, gone_exercise = lists
        exercise = body.get("exercise", [])
        if not isinstance(exercise, list) or len(exercise) > MAX_SYNC_RECORDS:
            raise LogError(f"exercise must be a list of up to {MAX_SYNC_RECORDS} days.")
        if not all(isinstance(item, str) for item in [*gone_entries, *gone_weights, *gone_foods, *gone_exercise]):
            raise LogError("Deleted records are named by id.")

        skipped, saved = [], 0
        with self.write() as db:
            for table, gone in (("entries", gone_entries), ("weights", gone_weights), ("exercise_entries", gone_exercise)):
                db.executemany(f"DELETE FROM {table} WHERE person = ? AND external_id = ?",
                               [(self.person, record) for record in gone if not record.startswith(SERVER_ID)])
                # Foods logged here can still be put back after the phone deletes them.
                remove = "UPDATE entries SET deleted_at = ?" if table == "entries" else f"DELETE FROM {table}"
                keep = " AND deleted_at IS NULL" if table == "entries" else ""
                db.executemany(f"{remove} WHERE person = ? AND id = ?{keep}",
                               [((utc_now(),) if table == "entries" else ()) + (self.person, record.removeprefix(SERVER_ID))
                                for record in gone if record.startswith(SERVER_ID)])
            now = utc_now()
            db.executemany("UPDATE foods SET archived_at = ?, updated_at = ? WHERE external_id = ? AND archived_at IS NULL",
                           [(now, now, record) for record in gone_foods if not record.startswith(SERVER_ID)])
            db.executemany("UPDATE foods SET archived_at = ?, updated_at = ? WHERE id = ? AND archived_at IS NULL",
                           [(now, now, record.removeprefix(SERVER_ID)) for record in gone_foods if record.startswith(SERVER_ID)])
            for table, items, read in (("entries", entries, self._phone_entry), ("weights", weights, self._phone_weight),
                                       ("exercise_entries", exercise_entries, self._phone_exercise_entry)):
                for item in items:
                    try:
                        row = read(item)
                    except LogError as error:
                        skipped.append({"id": item.get("id") if isinstance(item, dict) else None, "reason": str(error)})
                        continue
                    if row["external_id"].startswith(SERVER_ID):
                        saved += self._change_from_phone(table, row)
                        continue
                    changes = ", ".join(f"{key} = excluded.{key}" for key in row if key != "external_id")
                    row = {"id": uuid.uuid4().hex[:12], "person": self.person, "created_at": utc_now(), **row}
                    db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))}) "
                               f"ON CONFLICT (person, external_id) DO UPDATE SET {changes}", list(row.values()))
                    saved += 1
            for item in foods:
                try:
                    row = self._phone_food(item)
                except LogError as error:
                    skipped.append({"id": item.get("id") if isinstance(item, dict) else None, "reason": str(error)})
                    continue
                saved += self._save_food_from_phone(db, row)
            for item in exercise:
                try:
                    if not isinstance(item, dict) or not item.get("day"):
                        raise LogError("Each exercise total needs its day.")
                    day, calories = self.day(item["day"]), number(item.get("calories"), "calories", maximum=MAX_CALORIES)
                except LogError as error:
                    skipped.append({"id": item.get("day") if isinstance(item, dict) else None, "reason": str(error)})
                    continue
                # The day's Apple Health activity total, so 0 means there's none any more.
                db.execute("DELETE FROM exercise WHERE person = ? AND day = ?", (self.person, day))
                if calories:
                    db.execute("INSERT INTO exercise (person, day, calories) VALUES (?, ?, ?)", (self.person, day, calories))
                saved += 1
        return {"saved": saved, "deleted": len(gone_entries) + len(gone_weights) + len(gone_foods) + len(gone_exercise), "skipped": skipped}

    def _save_food_from_phone(self, db: sqlite3.Connection, row: dict) -> int:
        """Inserts or updates a saved food from the phone. An archived food stays archived."""
        external_id = row["external_id"]
        if external_id.startswith(SERVER_ID):
            rows = self.rows("SELECT * FROM foods WHERE id = ?", external_id.removeprefix(SERVER_ID))
            if not rows or rows[0]["archived_at"]:
                return 0
            before = rows[0]
            changed = self._food_diff(before, row)
            if changed:
                changed["updated_at"] = utc_now()
                db.execute(f"UPDATE foods SET {', '.join(f'{key} = ?' for key in changed)} WHERE id = ?",
                           [*changed.values(), before["id"]])
            return 1
        rows = self.rows("SELECT * FROM foods WHERE external_id = ?", external_id)
        if rows:
            if rows[0]["archived_at"]:
                return 0
            before = rows[0]
            changed = self._food_diff(before, row)
            if changed:
                changed["updated_at"] = utc_now()
                db.execute(f"UPDATE foods SET {', '.join(f'{key} = ?' for key in changed)} WHERE id = ?",
                           [*changed.values(), before["id"]])
            return 1
        now = utc_now()
        full = {"id": uuid.uuid4().hex[:12], "created_at": now, **row}
        db.execute(f"INSERT INTO foods ({', '.join(full)}) VALUES ({', '.join('?' * len(full))})", list(full.values()))
        return 1

    @staticmethod
    def _food_diff(before: sqlite3.Row, row: dict) -> dict:
        changed = {key: row[key] for key in ("name", "brand", "barcode", "aliases", "serving_description", "estimate", "verified")
                   if row[key] != before[key]}
        for key in ("serving_grams", "serving_millilitres"):
            old, new = before[key], row[key]
            if (old is None) != (new is None) or (old is not None and abs(old - new) > 0.001):
                changed[key] = new
        if abs(row["calories"] - before["calories"]) > 0.001:
            changed["calories"] = row["calories"]
        if json.loads(row["nutrients"]) != {key: round(value, 3) for key, value in json.loads(before["nutrients"]).items()}:
            changed["nutrients"] = row["nutrients"]
        if row["source"] is not None and row["source"] != before["source"]:
            changed["source"] = row["source"]
        return changed

    def _change_from_phone(self, table: str, row: dict) -> int:
        """Applies the phone's edit to a food logged here, keeping what the phone doesn't know, such as its source."""
        rows = self.rows(f"SELECT * FROM {table} WHERE person = ? AND id = ?", self.person,
                         row["external_id"].removeprefix(SERVER_ID))
        if table != "entries" or not rows or rows[0]["deleted_at"]:
            return 0
        before = rows[0]
        changed = {key: row[key] for key in ("day", "meal", "name", "brand") if row[key] != before[key]}
        if whole_seconds(row["logged_at"]) != whole_seconds(before["logged_at"]):
            changed["logged_at"] = row["logged_at"]
        if abs(row["calories"] - before["calories"]) > 0.001:
            changed["calories"] = row["calories"]
        if json.loads(row["nutrients"]) != {key: round(value, 3) for key, value in json.loads(before["nutrients"]).items()}:
            changed["nutrients"] = row["nutrients"]
        if changed:
            changed["updated_at"] = utc_now()
            self.db.execute(f"UPDATE entries SET {', '.join(f'{key} = ?' for key in changed)} WHERE id = ?",
                            [*changed.values(), before["id"]])
        return 1

    def changes(self, since: object = 0, full: bool = False, limit: int = 500) -> dict:
        """What changed after a point in time, for the phone. From 0, it's everything there is.

        `from` is 0 when the phone's place is no longer known, as after restoring a backup: it then starts over,
        asking for the later pages with `full`. A full copy leaves out records the phone itself removed, since an
        Apple Health total can return under the same id.
        """
        if not re.fullmatch(r"\d{1,15}", str(since)):
            raise LogError("since must be the cursor from the last sync, or 0.")
        since = int(since)
        with self.lock:
            newest = self.rows("SELECT seq FROM sqlite_sequence WHERE name = 'changes'")
            if since > (newest[0]["seq"] if newest else 0):
                since = 0
            full = full or since == 0
            found = self.rows("SELECT * FROM changes WHERE (person = ? OR person = '') AND seq > ? ORDER BY seq LIMIT ?",
                              self.person, since, limit + 1)
            page = found[:limit]
            result: dict = {"entries": [], "weights": [], "foods": [], "exercise_entries": [],
                            "deleted": {"entries": [], "weights": [], "foods": [], "exercise_entries": []},
                            "from": since, "cursor": page[-1]["seq"] if page else since, "more": len(found) > limit,
                            "targets": self.targets(self.day()), "dashboard": self.saved_dashboard(),
                            "weight_unit": self.saved_weight_unit(), "target_weight_kg": self.target_weight_kg(),
                            "zone": self.zone.key,
                            "chat": bool(self.rows("SELECT 1 FROM agents WHERE person = ?", self.person))}
            for change in page:
                kind, record = change["kind"], change["record"]
                column, value = ("id", record.removeprefix(SERVER_ID)) if record.startswith(SERVER_ID) else ("external_id", record)
                if kind == "foods":
                    rows = self.rows(f"SELECT * FROM foods WHERE {column} = ?", value)
                    if not rows and full:
                        continue
                    if not rows or rows[0]["archived_at"]:
                        result["deleted"]["foods"].append(record)
                    else:
                        result["foods"].append({"id": record, **self._food_for_phone(rows[0])})
                    continue
                rows = self.rows(f"SELECT * FROM {kind} WHERE person = ? AND {column} = ?", self.person, value)
                if not rows and full:
                    continue
                if not rows or (kind == "entries" and rows[0]["deleted_at"]):
                    result["deleted"][kind].append(record)
                else:
                    formatter = {
                        "entries": self._entry_for_phone,
                        "weights": self._weight_for_phone,
                        "exercise_entries": self._exercise_entry_for_phone,
                    }[kind]
                    result[kind].append({"id": record, **formatter(rows[0])})
        return result

    @staticmethod
    def _food_for_phone(row: sqlite3.Row) -> dict:
        return {
            "name": row["name"], "brand": row["brand"], "barcode": row["barcode"],
            "aliases": json.loads(row["aliases"]), "serving_description": row["serving_description"],
            "serving_grams": row["serving_grams"], "serving_millilitres": row["serving_millilitres"],
            "calories": row["calories"], "nutrients": json.loads(row["nutrients"]),
            "source": row["source"], "estimate": bool(row["estimate"]), "verified": bool(row["verified"]),
            "updated_at": whole_seconds(row["updated_at"]),
        }

    @staticmethod
    def _entry_for_phone(row: sqlite3.Row) -> dict:
        return {"day": row["day"], "logged_at": whole_seconds(row["logged_at"]), "meal": row["meal"], "name": row["name"],
                "brand": row["brand"], "portion": row["serving_description"], "quantity": row["quantity"], "unit": row["unit"],
                "servings": row["servings"], "calories": row["calories"], "nutrients": json.loads(row["nutrients"]),
                "source": row["source"], "updated_at": whole_seconds(row["updated_at"])}

    @staticmethod
    def _weight_for_phone(row: sqlite3.Row) -> dict:
        return {"measured_at": whole_seconds(row["measured_at"]), "kg": row["kg"], "source": row["source"]}

    @staticmethod
    def _exercise_entry_for_phone(row: sqlite3.Row) -> dict:
        return {"day": row["day"], "recorded_at": whole_seconds(row["recorded_at"]),
                "calories": row["calories"], "note": row["note"]}

    @staticmethod
    def _instant(value: object, name: str) -> dt.datetime:
        try:
            moment = dt.datetime.fromisoformat(value if isinstance(value, str) else "")
            if moment.tzinfo is None:
                raise ValueError
            return moment.astimezone(dt.timezone.utc)
        except (ValueError, OverflowError):
            raise LogError(f"{name} must be a time with its offset, like 2026-12-22T18:30:00Z.") from None

    def _phone_entry(self, item: object) -> dict:
        if not isinstance(item, dict):
            raise LogError("Each entry must be an object.")
        if item.get("meal") not in MEALS:
            raise LogError(f"meal must be one of: {', '.join(MEALS)}.")
        if not item.get("day"):
            raise LogError("day is required.")
        return {
            "external_id": text(item.get("id"), "id", 300, required=True),
            # The phone's own day: it knows which one the food was eaten on, wherever that was.
            "day": self.day(item["day"]), "logged_at": self._instant(item.get("logged_at"), "logged_at").isoformat(),
            "meal": item["meal"], "name": text(item.get("name"), "name", required=True), "brand": text(item.get("brand"), "brand"),
            "serving_description": text(item.get("portion"), "portion"), "quantity": 1, "unit": "serving", "servings": 1,
            "calories": number(item.get("calories"), "calories", maximum=MAX_CALORIES),
            "nutrients": json.dumps(clean_nutrients(item.get("nutrients"))), "source": text(item.get("source"), "source"),
            "updated_at": utc_now(),
        }

    def _phone_weight(self, item: object) -> dict:
        if not isinstance(item, dict):
            raise LogError("Each weight must be an object.")
        measured = self._instant(item.get("measured_at"), "measured_at")
        return {
            "external_id": text(item.get("id"), "id", 300, required=True),
            "day": measured.astimezone(self.zone).date().isoformat(), "measured_at": measured.isoformat(),
            "kg": number(item.get("kg"), "kg", minimum=20, maximum=500), "source": text(item.get("source"), "source"),
        }

    def _phone_food(self, item: object) -> dict:
        if not isinstance(item, dict):
            raise LogError("Each food must be an object.")
        return {
            "external_id": text(item.get("id"), "id", 300, required=True),
            **self.food_values(item),
            "updated_at": utc_now(),
        }

    def _phone_exercise_entry(self, item: object) -> dict:
        if not isinstance(item, dict):
            raise LogError("Each exercise entry must be an object.")
        recorded = self._instant(item.get("recorded_at"), "recorded_at")
        day = self.day(item["day"]) if item.get("day") else recorded.astimezone(self.zone).date().isoformat()
        return {
            "external_id": text(item.get("id"), "id", 300, required=True),
            "day": day, "recorded_at": recorded.isoformat(),
            "calories": positive(item.get("calories"), "calories", MAX_CALORIES),
            "note": text(item.get("note"), "note", 200),
        }

    # MARK: Reading

    def entries(self, day: str) -> list[dict]:
        return [self._entry(row) for row in
                self.rows("SELECT * FROM entries WHERE person = ? AND day = ? AND deleted_at IS NULL "
                          "ORDER BY logged_at, created_at, rowid", self.person, day)]

    def summary(self, day: str) -> dict:
        """Totals, targets, and what's left, without the entries."""
        entries, targets = self.entries(day), self.targets(day)
        eaten, exercise = totals(entries), self.exercise(day, day).get(day, 0)
        remaining = {key: round(amount + exercise - eaten["calories"] if key == "calories" else
                                amount - eaten["nutrients"].get(key, 0), 1) for key, amount in targets.items()}
        return {"day": day, "entryCount": len(entries), "eaten": eaten, "targets": targets, "exercise": exercise,
                "remaining": remaining}

    def log_exercise(self, calories: object, note: object = None, day: object = None, time: object = None) -> dict:
        """Adds a manual exercise-calorie entry to a day's budget."""
        amount = round(positive(calories, "calories", MAX_CALORIES), 1)
        note_text = text(note, "note", 200)
        day_str = self.day(day)
        when = self.moment(day_str, time)
        entry_id = uuid.uuid4().hex[:12]
        with self.write() as db:
            db.execute(
                "INSERT INTO exercise_entries (id, person, day, recorded_at, calories, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (entry_id, self.person, day_str, when.astimezone(dt.timezone.utc).isoformat(), amount, note_text, utc_now()),
            )
        return {
            "entry": {"id": entry_id, "day": day_str, "recordedAt": whole_seconds(when.astimezone(dt.timezone.utc).isoformat()),
                      "calories": amount, "note": note_text},
            "day": self.summary(day_str),
        }

    def delete_exercise(self, entry_id: str) -> dict:
        with self.write() as db:
            rows = self.rows("SELECT day FROM exercise_entries WHERE person = ? AND id = ?", self.person, entry_id)
            if not rows:
                raise LogError("No exercise entry with that id.")
            db.execute("DELETE FROM exercise_entries WHERE person = ? AND id = ?", (self.person, entry_id))
        return {"deleted": entry_id, "day": self.summary(rows[0]["day"])}

    def exercise_entries(self, day: str) -> list[dict]:
        return [
            {"id": row["id"], "day": row["day"], "recordedAt": whole_seconds(row["recorded_at"]),
             "calories": round(row["calories"], 1), "note": row["note"]}
            for row in self.rows(
                "SELECT id, day, recorded_at, calories, note FROM exercise_entries WHERE person = ? AND day = ? "
                "ORDER BY recorded_at, created_at, rowid", self.person, day
            )
        ]

    def health_exercise(self, first: str, last: str) -> dict[str, float]:
        """Apple Health activity calories synced from the phone for each day."""
        return {row["day"]: round(row["calories"], 1) for row in self.rows(
            "SELECT day, calories FROM exercise WHERE person = ? AND day BETWEEN ? AND ?", self.person, first, last)}

    def exercise(self, first: str, last: str) -> dict[str, float]:
        """Total calories added to each day's budget: Apple Health activity plus manual entries."""
        totals_by_day = self.health_exercise(first, last)
        for row in self.rows(
            "SELECT day, SUM(calories) AS total FROM exercise_entries WHERE person = ? AND day BETWEEN ? AND ? GROUP BY day",
            self.person, first, last,
        ):
            totals_by_day[row["day"]] = round(totals_by_day.get(row["day"], 0) + row["total"], 1)
        return totals_by_day

    def full_day(self, day: object = None) -> dict:
        day = self.day(day)
        entries = self.entries(day)
        return {
            **self.summary(day), "today": self.day(), "weight": self.weight_on(day), "weightUnit": self.weight_unit(),
            "targetWeightKg": self.target_weight_kg(),
            "healthExercise": self.health_exercise(day, day).get(day, 0),
            "exerciseEntries": self.exercise_entries(day),
            "meals": [{"meal": meal, "calories": round(sum(entry["calories"] for entry in found), 1), "entries": found}
                      for meal in MEALS if (found := [entry for entry in entries if entry["meal"] == meal])],
        }

    def history(self, first: object, last: object = None) -> dict:
        first, last = self.day(first), self.day(last)
        start, end = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
        if not 0 <= (end - start).days <= 366:
            raise LogError("The range must run forwards and cover at most a year.")
        days: dict[str, list[dict]] = {}
        for row in self.rows("SELECT day, calories, nutrients FROM entries WHERE person = ? AND day BETWEEN ? AND ? "
                             "AND deleted_at IS NULL", self.person, first, last):
            days.setdefault(row["day"], []).append({"calories": row["calories"], "nutrients": json.loads(row["nutrients"])})
        exercise = self.exercise(first, last)
        logged = [{"day": day, **totals(items), "target": (targets := self.targets(day)).get("calories"), "targets": targets,
                   "exercise": exercise.get(day, 0)} for day, items in sorted(days.items())]
        # Today is still being eaten, so it would drag the average down.
        complete = [day["calories"] for day in logged if day["day"] != self.day()]
        return {"from": first, "to": last, "days": logged, "targets": self.targets(last), "weights": self.weights(first, last),
                "targetWeightKg": self.target_weight_kg(),
                "averageCalories": round(sum(complete) / len(complete)) if complete else None,
                "averagedDays": len(complete)}
