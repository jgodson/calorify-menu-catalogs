"""Nutrition maths shared by the food log: units, scaling, and sanity checks.

Every total in the log is calculated here, never by the agent that talks to it.
"""

from __future__ import annotations

# Nutrient ids match the Calorify app and catalogue format. Values: label, unit.
NUTRIENTS: dict[str, tuple[str, str]] = {
    "protein": ("Protein", "g"),
    "carbohydrate": ("Carbs", "g"),
    "total_fat": ("Fat", "g"),
    "fibre": ("Fibre", "g"),
    "sugars": ("Sugars", "g"),
    "sugar_alcohols": ("Sugar alcohols", "g"),
    "saturated_fat": ("Saturated fat", "g"),
    "trans_fat": ("Trans fat", "g"),
    "cholesterol": ("Cholesterol", "mg"),
    "sodium": ("Sodium", "mg"),
    "potassium": ("Potassium", "mg"),
    "calcium": ("Calcium", "mg"),
    "iron": ("Iron", "mg"),
    "vitamin_a": ("Vitamin A", "mcg"),
    "vitamin_c": ("Vitamin C", "mg"),
    "vitamin_d": ("Vitamin D", "mcg"),
}

GRAMS = {"g": 1.0, "kg": 1000.0, "oz": 28.349523125, "lb": 453.59237}
MILLILITRES = {"ml": 1.0, "l": 1000.0, "fl_oz": 29.5735295625}
UNITS = ["serving", *GRAMS, *MILLILITRES]

MAX_CALORIES = 10_000


class LogError(Exception):
    """A request the log can't carry out; the message is safe to show and says how to fix it."""


def number(value: object, name: str, *, minimum: float = 0, maximum: float = 1_000_000) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise LogError(f"{name} must be a number.")
    if not minimum <= value <= maximum:
        raise LogError(f"{name} must be between {minimum:g} and {maximum:g}.")
    return float(value)


def positive(value: object, name: str, maximum: float = 1_000_000) -> float:
    result = number(value, name, maximum=maximum)
    if result == 0:
        raise LogError(f"{name} must be more than 0.")
    return result


def clean_nutrients(values: object) -> dict[str, float]:
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise LogError("nutrients must be an object such as {\"protein\": 12}.")
    unknown = sorted(set(values) - set(NUTRIENTS))
    if unknown:
        raise LogError(f"Unknown nutrients: {', '.join(unknown)}. Use: {', '.join(NUTRIENTS)}.")
    return {key: number(value, key) for key, value in values.items() if value is not None}


def servings_for(quantity: float, unit: str, grams: float | None, millilitres: float | None) -> float:
    """How many servings a quantity is, given the size of one serving."""
    if unit == "serving":
        return quantity
    if unit in GRAMS:
        if not grams:
            raise LogError("This food's serving has no weight, so log it in servings.")
        return quantity * GRAMS[unit] / grams
    if unit in MILLILITRES:
        if not millilitres:
            raise LogError("This food's serving has no volume, so log it in servings.")
        return quantity * MILLILITRES[unit] / millilitres
    raise LogError(f"Unknown unit {unit}. Use: {', '.join(UNITS)}.")


def scale(nutrients: dict[str, float], factor: float) -> dict[str, float]:
    return {key: round(value * factor, 3) for key, value in nutrients.items()}


def totals(items: list[dict]) -> dict:
    """Sums calories and nutrients. `partial` lists nutrients some items don't state,
    so a total is never presented as complete when it isn't."""
    summed: dict[str, float] = {}
    counts: dict[str, int] = {}
    for item in items:
        for key, value in item["nutrients"].items():
            summed[key] = summed.get(key, 0) + value
            counts[key] = counts.get(key, 0) + 1
    # Zero-calorie items such as water rarely state anything, and don't make a total incomplete.
    stated = [item for item in items if item["calories"] > 0]
    partial = [key for key in ("protein", "carbohydrate", "total_fat")
               if any(key not in item["nutrients"] for item in stated)]
    partial += [key for key in counts if key not in partial
                and any(key not in item["nutrients"] for item in stated)]
    return {
        "calories": round(sum(item["calories"] for item in items), 1),
        "nutrients": {key: round(summed[key], 1) for key in NUTRIENTS if key in summed},
        "partial": partial,
    }


def check_label(calories: float, nutrients: dict[str, float]) -> str | None:
    """Catches misread labels: protein, carbs, and fat should roughly explain the calories."""
    if not all(key in nutrients for key in ("protein", "carbohydrate", "total_fat")):
        return None
    # Fibre and sugar alcohols carry fewer calories than other carbs, so the low end leaves them out.
    low_carbs = max(0, nutrients["carbohydrate"] - nutrients.get("fibre", 0) - nutrients.get("sugar_alcohols", 0))
    base = nutrients["protein"] * 4 + nutrients["total_fat"] * 9
    low, high = base + low_carbs * 4, base + nutrients["carbohydrate"] * 4
    slack = max(40, calories * 0.2)
    if low - slack <= calories <= high + slack:
        return None
    return (f"Protein, carbs, and fat add up to about {round(high)} kcal but calories are {round(calories)}. "
            "Check the numbers against the label (alcohol can also explain a gap).")
