"""A&W (Canada): reads the menu data aw.ca loads its own menu pages from."""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse

from .common import NUTRIENT_PRECISION, CatalogError, catalog_document, clean_text, http_json, rounded

CATALOG_ID = "a-and-w-ca"
NAME = "A&W (Canada)"
SOURCE_URL = "https://web.aw.ca/en/our-menu"
API = "https://web.aw.ca/api/menu/"
ATTEMPTS = 3
RETRY_SECONDS = 5

# Calcium, iron, vitamin A and vitamin C are only shown as % DV, so they're left out rather than converted
# with a guessed reference amount. (The data also has a calcium amount, but it contradicts the % DV.)
NUTRIENT_KEYS = {
    "fat": "total_fat", "satfat": "saturated_fat", "transfat": "trans_fat", "cholesterol": "cholesterol",
    "sodium": "sodium", "carbohydrates": "carbohydrate", "fibre": "fibre", "sugar": "sugars", "protein": "protein",
}
KIDS_PACK = "Kidspack"
CATEGORY_NAMES = {"Chicken": "Chicken & More", KIDS_PACK: "Kids' Pack"}
DRINK_CATEGORIES = {"Cold Drinks", "Hot Drinks"}
VOLUME_NAME = re.compile(r"\d\s*ml\b|milk2go", re.IGNORECASE)  # sold by volume outside the drinks sections
DETAIL = re.compile(r"\s*\(([^()]*)\)$")
SIZES = {"small": "small", "regular": "regular", "large": "large", "12oz": "small", "20oz": "regular"}
# Items people ask for by a plainer name than the menu's, which would otherwise find something else first:
# "coke" found Diet Coke, and "buddy burger with cheese" found the kids' one. The menu's name stays searchable.
COMMON_NAMES = {"Coca-Cola": "Coke", "Russet Thick-Cut Fries": "Fries", "Buddy Cheeseburger": "Buddy Burger (with cheese)"}
STANDARD_MILK = " - 2% Milk"


def fetch(path: str) -> object:
    url = API + urllib.parse.quote(path)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return http_json(url)
        except urllib.error.HTTPError:
            raise
        except ValueError:
            raise CatalogError("A&W's menu data couldn't be read; the site may have changed.") from None
        except OSError:  # a dropped connection shouldn't waste a download of about 200 requests
            if attempt == ATTEMPTS:
                raise
            time.sleep(RETRY_SECONDS)


def menu_items() -> list[tuple[str, dict, list[dict]]]:
    """Every menu entry once, as (category, entry, its sizes and variants)."""
    menu = fetch("")
    if not isinstance(menu, dict) or not any(isinstance(section, dict) and section.get("items") for section in menu.values()):
        raise CatalogError("A&W's menu list wasn't found; the site may have changed.")
    found, seen = [], set()
    for category, section in menu.items():
        for entry in section.get("items") or []:
            if entry["slug"] in seen:
                continue
            seen.add(entry["slug"])
            # The first size or variant comes with the entry; the others are separate documents.
            first = fetch(f"{entry['slug']}/default")
            others = [option["slug"] for option in first.get("options") or [] if option["slug"] != first["slug"]]
            found.append((category, entry, [first, *(fetch(slug) for slug in others)]))
    return found


def clean_name(text: str | None) -> str:
    """Drops trademark signs and footnote stars, which A&W uses differently from item to item."""
    return clean_text(re.sub(r"\s*\(", " (", re.sub(r"[™®*]", "", text or "")))


def detail(name: str) -> str:
    """The size or variant in brackets at the end of a name."""
    match = DETAIL.search(name)
    return match.group(1) if match else ""


def size_of(item: dict) -> str | None:
    return SIZES.get(detail(clean_name(item["item"])).split(" - ")[0].lower())


def number(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def kids_pack_food(entry: dict, item: dict) -> tuple[str, str, str]:
    """The id and names of one part of a Kids' Pack.

    A&W lists the drink and snack as variants of the burger, such as "Kids' Buddy Burger (Apple Slices)",
    so each part gets a name of its own.
    """
    pack, pack_fr = clean_name(entry["item"]["en"]), clean_name(entry["item"].get("fr"))
    part, part_fr = detail(clean_name(item["item"])), detail(clean_name(item.get("item_fr")))
    if not part or set(re.findall(r"\w+", part.lower())) & set(re.findall(r"\w+", pack.lower())):
        count = re.search(r" - (\d+)$", part)
        suffix = f" ({count.group(1)})" if count else ""
        return item["slug"], pack + suffix, pack_fr and pack_fr + suffix
    food_id = "kids-pack-" + item["slug"].removeprefix(f"{entry['slug']}-")
    return food_id, f"{part} (Kids' Pack)", part_fr and f"{part_fr} (menu enfant)"


def make_food(category: str, entry: dict, item: dict, sizes: set[str | None]) -> dict | None:
    calories, amount = number(item.get("calories")), number(item.get("servingsize"))
    if calories is None or not (calories or amount):
        return None  # toys and jam packets are listed with zeros for everything
    if category == KIDS_PACK:
        food_id, name, french = kids_pack_food(entry, item)
    else:
        food_id, name, french = item["slug"], clean_name(item["item"]), clean_name(item.get("item_fr"))

    name = name[:1].upper() + name[1:]
    aliases = []
    for published, common in COMMON_NAMES.items():
        if name.startswith(published):
            name = common + name.removeprefix(published)
            aliases.append(published)
    if "&" in name:
        aliases.append(clean_text(name.replace("&", " and ")))
    size = size_of(item)
    portion = f"1 {size}" if size else "1 item"
    if size and size not in name.lower():
        aliases.append(size)
    if size == "regular" and "large" in sizes:
        aliases.append("medium")
    elif size == "regular" and len(sizes) > 1:
        # Asking for a large should find the biggest one there is, and say that's what it is.
        aliases.append("large")
        portion += ", the largest size listed"
    elif pieces := re.fullmatch(r"(\d+)(?:pc)?", detail(name)):
        portion = f"{pieces.group(1)} pieces"
    if STANDARD_MILK in name:
        # The usual milk goes in the serving, so "large latte" finds a plain latte before a chai latte.
        name = name.replace(STANDARD_MILK, "")
        portion += ", with 2% milk"
        aliases.append("2% milk")
    elif "Oat Beverage" in name:
        aliases.append("oat milk")

    serving: dict = {"description": portion}
    if amount:
        # The site labels every amount "g", but drink sizes are cup volumes: 355 is a 12 oz cup.
        by_volume = category in DRINK_CATEGORIES or VOLUME_NAME.search(name)
        size_amount = rounded(amount, 0)
        serving = {"description": f"{portion} ({size_amount} {'mL' if by_volume else 'g'})",
                   "millilitres" if by_volume else "grams": size_amount}
    food = {
        "id": food_id,
        "name": name,
        "brand": "A&W",
        "category": CATEGORY_NAMES.get(category, category),
        "serving": serving,
        "calories": rounded(calories, 0),
        "nutrients": {ours: rounded(value, NUTRIENT_PRECISION[ours]) for theirs, ours in NUTRIENT_KEYS.items()
                      if (value := number(item.get(theirs))) is not None},
    }
    if french and french != name:
        food["nameFr"] = french
    if aliases:
        food["aliases"] = aliases
    return food


def foods_from_items(found: list[tuple[str, dict, list[dict]]]) -> list[dict]:
    foods: dict[str, dict] = {}  # every Kids' Pack repeats the same drink and snacks
    for category, entry, items in found:
        sizes = {size_of(item) for item in items}
        for item in items:
            food = make_food(category, entry, item, sizes)
            if food:
                foods.setdefault(food["id"], food)
    return list(foods.values())


def build() -> dict:
    return catalog_document(CATALOG_ID, NAME, "A&W", SOURCE_URL, foods_from_items(menu_items()))
