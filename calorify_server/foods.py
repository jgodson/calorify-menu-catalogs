"""Finding foods: saved foods, restaurant menus, common whole foods, then Open Food Facts.

Every food has a `ref` that stays valid between searches:
    my:<id>                  a food saved in this log
    menu:<catalog>:<food>    a restaurant menu item
    whole:<code>             a common whole food (Health Canada, per 100 g)
    off:<barcode>            a packaged product from Open Food Facts
"""

from __future__ import annotations

import copy
import json
import re
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .nutrition import LogError
from .sources import SOURCES
from .store import Store

OFF_USER_AGENT = "calorify-server/1.0 (self-hosted food log)"
OFF_FIELDS = ("code,product_name,product_name_en,product_name_fr,brands,serving_size,serving_quantity,"
              "serving_quantity_unit,nutriments")
# Open Food Facts stores every nutrient in grams: (its key, our key, multiplier to our unit).
OFF_NUTRIENTS = [
    ("fat", "total_fat", 1), ("saturated-fat", "saturated_fat", 1), ("trans-fat", "trans_fat", 1),
    ("cholesterol", "cholesterol", 1e3), ("sodium", "sodium", 1e3), ("carbohydrates", "carbohydrate", 1),
    ("fiber", "fibre", 1), ("sugars", "sugars", 1), ("proteins", "protein", 1), ("potassium", "potassium", 1e3),
    ("calcium", "calcium", 1e3), ("iron", "iron", 1e3), ("vitamin-a", "vitamin_a", 1e6),
    ("vitamin-c", "vitamin_c", 1e3), ("vitamin-d", "vitamin_d", 1e6),
]


def fold(text: str) -> str:
    """Lowercase, without accents or punctuation, so "Crème brûlée" matches "creme brulee"."""
    text = unicodedata.normalize("NFKD", text.lower().replace("’", "'"))
    text = "".join(char for char in text if not unicodedata.combining(char)).replace("'", "")
    return re.sub(r"[^a-z0-9%]+", " ", text).strip()


# Words that describe the plain version of something, so they don't make a name a worse match.
PLAIN_WORDS = {"raw", "original", "blend", "regular", "classic", "item"}


def words(text: str) -> list[str]:
    """Search words with plurals evened out, so "eggs" finds "egg" and "fries" finds "fry"."""
    result = []
    for word in fold(text).split():
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        result.append(re.sub(r"(ie|y)$", "i", word) if len(word) > 2 else word)
    return result


def score(query: list[str], food: dict) -> tuple[float, list[str]]:
    """How well a food matches (higher is better), and the query words it's missing."""
    name = words(food["name"])
    others = words(" ".join([food.get("brand") or "", food.get("nameFr") or "", *food.get("aliases", [])]))
    points, missing = 0.0, []
    for word in query:
        if word in name:
            points += 3
        elif word in others:
            points += 2
        elif len(word) >= 3 and any(other.startswith(word) for other in name + others):
            points += 1
        else:
            missing.append(word)
    # Prefer names without extra words: "Big Mac" over "Big Mac Bacon Meal".
    extra = len([word for word in name if word not in query and word not in PLAIN_WORDS])
    return points / len(query) + 2 / (1 + extra), missing


def _off_number(value: object) -> float | None:
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


def off_food(product: dict) -> dict | None:
    """An Open Food Facts product as a food, or None when it has no usable name or calories."""
    nutriments = product.get("nutriments") or {}
    name = next((text.strip() for key in ("product_name_en", "product_name", "product_name_fr")
                 if isinstance(text := product.get(key), str) and text.strip()), None)
    code = str(product.get("code") or "")
    if not name or not code.isdigit():
        return None
    size = _off_number(product.get("serving_quantity")) or None
    unit = "ml" if str(product.get("serving_quantity_unit") or "").lower() == "ml" else "g"

    def amount(key: str) -> float | None:
        if size and (per_serving := _off_number(nutriments.get(f"{key}_serving"))) is not None:
            return per_serving
        per_100 = _off_number(nutriments.get(f"{key}_100g"))
        return None if per_100 is None else per_100 * (size or 100) / 100

    calories = amount("energy-kcal")
    if calories is None and (kilojoules := amount("energy-kj")) is not None:
        calories = kilojoules / 4.184
    if calories is None or not 0 <= calories < 10_000:
        return None
    printed = str(product.get("serving_size") or "").strip()
    if not size:
        description = f"100 {unit}"
    elif not printed or re.fullmatch(r"[\d.,]+\s*(g|ml)", printed, re.IGNORECASE):
        description = f"{size:g} {unit}"
    else:
        description = printed if "(" in printed else f"{printed} ({size:g} {unit})"
    brands = product.get("brands")
    brand = (brands[0] if isinstance(brands, list) and brands else str(brands or "").split(",")[0]).strip()
    brand = re.sub(r"^[a-z]{2}:", "", brand)  # search results prefix brands with a language
    return {
        "ref": f"off:{code}", "name": name, "brand": brand or None, "barcode": code,
        "serving": {"description": description, "grams": (size or 100) if unit == "g" else None,
                    "millilitres": (size or 100) if unit == "ml" else None},
        "calories": round(calories),
        "nutrients": {ours: round(value * factor, 1 if factor == 1 else 0) for theirs, ours, factor in OFF_NUTRIENTS
                      if (value := amount(theirs)) is not None and value >= 0},
        "source": "Open Food Facts", "sourceUrl": f"https://world.openfoodfacts.org/product/{code}",
        "estimate": False,
    }


def _off_get(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": OFF_USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=12) as response:
        return json.load(response)


class FoodFinder:
    def __init__(self, store: Store, journal):
        self.store = store
        self.journal = journal
        self.lock = threading.Lock()
        self.menu_cache: dict[str, tuple[int, list[dict]]] = {}
        data = json.loads((Path(__file__).parent / "data" / "health_canada_cnf_2026.json").read_text(encoding="utf-8"))
        self.whole = [{
            "ref": f"whole:{food['foodCode']}", "name": food["name"], "nameFr": food.get("nameFr"), "brand": None,
            "aliases": food.get("searchAliases", []),
            "serving": {"description": "100 g", "grams": 100, "millilitres": None},
            "calories": float(food["calories"]),
            "nutrients": {key: float(value) for key, value in food["nutrients"].items()},
            "source": "Health Canada, Canadian Nutrient File 2026", "sourceUrl": None, "estimate": False,
        } for food in data["foods"]]

    def for_person(self, journal) -> FoodFinder:
        """The same foods and menu cache, with someone else's usual foods."""
        finder = copy.copy(self)
        finder.journal = journal
        return finder

    def menu(self) -> list[dict]:
        """Every restaurant item, re-read only when a catalogue file changes."""
        foods = []
        for source in SOURCES.values():
            path = self.store.catalog_path(source.catalog_id)
            try:
                modified = path.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            with self.lock:
                cached = self.menu_cache.get(source.catalog_id)
                if not cached or cached[0] != modified:
                    document = json.loads(path.read_text(encoding="utf-8"))
                    cached = (modified, [{
                        "ref": f"menu:{source.catalog_id}:{food['id']}", "name": food["name"],
                        "nameFr": food.get("nameFr"), "aliases": food.get("aliases") or [],
                        # The restaurant's name is searchable even when an item has no brand.
                        "brand": food.get("brand") or document["catalog"].get("publisher"),
                        "serving": {"description": food["serving"]["description"],
                                    "grams": food["serving"].get("grams"),
                                    "millilitres": food["serving"].get("millilitres")},
                        "calories": food["calories"], "nutrients": food.get("nutrients") or {},
                        "source": document["catalog"]["name"], "sourceUrl": document["catalog"].get("sourceUrl"),
                        "estimate": False,
                    } for food in document["foods"]])
                    self.menu_cache[source.catalog_id] = cached
            foods += cached[1]
        return foods

    def search(self, query: str, limit: int = 8, online: bool | None = None) -> dict:
        """Best matches. `online` None asks Open Food Facts only when nothing local matches."""
        wanted = words(query)
        if not wanted:
            return {"foods": self.journal.frequent_foods(limit), "note": "Foods you log most, most recent first."}
        original = dict(zip(wanted, fold(query).split()))
        exact, near = [], []
        # The bonus keeps the person's own foods first, and plain foods ahead of menu toppings: "banana".
        for bonus, foods in ((2.0, self.journal.saved_foods()), (0.0, self.menu()), (0.25, self.whole)):
            for food in foods:
                points, missing = score(wanted, food)
                if not missing:
                    exact.append((points + bonus, food))
                elif len(missing) == 1 and len(wanted) > 1:
                    near.append((points + bonus, {**food, "missingWords": [original[word] for word in missing]}))
        for matches in (exact, near):
            matches.sort(key=lambda pair: (-pair[0], len(pair[1]["name"])))
        found = [food for _, food in exact[:limit]]
        result: dict = {"foods": found}
        if online or (online is None and not found):
            try:
                known = {food.get("barcode") for food in found}
                found += [food for food in self.search_online(query, limit) if food["barcode"] not in known]
                result["foods"] = found[:limit] if not online else found[:limit * 2]
            except (OSError, ValueError) as error:
                result["note"] = f"Open Food Facts didn't answer ({type(error).__name__})."
        # Near misses show what does exist, such as fries without the size asked for.
        if near and len(result["foods"]) < min(limit, 2):
            result["foods"] = [*result["foods"], *[food for _, food in near[:min(limit, 4) - len(result["foods"])]]]
            result["note"] = " ".join(filter(None, [
                result.get("note"), "Foods with missingWords only match part of the search, so check before using one."]))
        if not result["foods"]:
            result.setdefault("note", "Nothing matched. Try fewer words, look it up on the web, or ask for the label.")
        return result

    def search_online(self, query: str, limit: int) -> list[dict]:
        terms = " ".join(re.findall(r"[\w'&]+", query)[:12])
        parameters = urllib.parse.urlencode({"q": terms, "page_size": 30, "langs": "en,fr", "fields": OFF_FIELDS})
        foods: list[dict] = []
        for product in _off_get(f"https://search.openfoodfacts.org/search?{parameters}").get("hits", []):
            food = off_food(product)
            # The database often has the same product under several barcodes.
            if food and not any((fold(food["name"]), food["brand"], food["calories"])
                                == (fold(other["name"]), other["brand"], other["calories"]) for other in foods):
                foods.append(food)
        # Search can't filter by country, but barcodes registered in Canada and the US start with these digits.
        foods.sort(key=lambda food: not food["barcode"].zfill(13).startswith(("0", "754", "755")))
        return foods[:limit]

    def barcode(self, code: str) -> dict:
        digits = re.sub(r"\D", "", code)
        if not 6 <= len(digits) <= 14:
            raise LogError("A barcode has 6 to 14 digits.")
        # UPC-A and EAN-13 are the same code with and without a leading zero.
        saved = next((food for food in self.journal.saved_foods()
                      if food["barcode"] and food["barcode"].lstrip("0") == digits.lstrip("0")), None)
        if saved:
            return saved
        try:
            product = _off_get(f"https://world.openfoodfacts.org/api/v2/product/{digits}.json?fields={OFF_FIELDS}").get("product")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise LogError(f"Open Food Facts returned an error ({error.code}). Use the label instead.") from error
            product = None
        except (OSError, ValueError) as error:
            raise LogError("Open Food Facts didn't answer. Try again, or use the label.") from error
        food = off_food(product) if product else None
        if not food:
            raise LogError(f"No nutrition found for barcode {digits}. Use the label instead.")
        return food

    def get(self, ref: str) -> dict:
        kind, _, rest = ref.partition(":")
        if kind == "my":
            food = self.journal.saved_food(rest)
        elif kind == "menu":
            food = next((food for food in self.menu() if food["ref"] == ref), None)
        elif kind == "whole":
            food = next((food for food in self.whole if food["ref"] == ref), None)
        elif kind == "off":
            food = self.barcode(rest)
        else:
            food = None
        if not food:
            raise LogError(f"No food with ref {ref!r}. Use a ref returned by a search.")
        return food
