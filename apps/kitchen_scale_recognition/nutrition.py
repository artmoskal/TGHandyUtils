"""What Claude fills in, and the answers of ``/label``, ``/name``, ``/estimate`` and ``/photo`` made from it.

Claude copies or estimates numbers. All arithmetic is here.
"""

from __future__ import annotations

import re
from typing import Iterable, Literal

from pydantic import BaseModel, Field

MAX_NAME = 40
MAX_FOOD_NAME = 100  # of a food or pack; /estimate takes a name as long as this back
MAX_OTHER = 40
MAX_INGREDIENTS = 12
KJ_PER_KCAL = 4.184
SODIUM_PER_SALT = 1 / 2.5

Confidence = Literal["high", "medium", "low"]
Unit = Literal["g", "ml"]
PACK_UNITS = {"g": ("g", 1), "kg": ("g", 1000), "ml": ("ml", 1), "cl": ("ml", 10), "dl": ("ml", 100), "l": ("ml", 1000)}
GRAMS = {"g": 1, "mg": 1e-3, "µg": 1e-6, "μg": 1e-6, "ug": 1e-6, "mcg": 1e-6}  # both Unicode signs for micro
ENERGY = {"kcal": "energy_kcal", "cal": "energy_kcal", "calories": "energy_kcal", "kj": "energy_kj"}

MAIN = ("fat", "saturated_fat", "carbohydrates", "sugars", "fiber", "proteins", "salt", "sodium")
# As Open Food Facts spells them (its nutrient list, 27 Dec 2026).
LISTED = (
    "monounsaturated-fat", "polyunsaturated-fat", "trans-fat", "omega-3-fat", "omega-6-fat", "cholesterol",
    "added-sugars", "starch", "polyols", "soluble-fiber", "insoluble-fiber", "beta-glucan",
    "vitamin-a", "beta-carotene", "vitamin-d", "vitamin-e", "vitamin-k", "vitamin-c", "vitamin-b1", "vitamin-b2",
    "vitamin-pp", "vitamin-b6", "vitamin-b9", "vitamin-b12", "biotin", "pantothenic-acid",
    "potassium", "chloride", "calcium", "phosphorus", "iron", "magnesium", "zinc", "copper", "manganese", "fluoride",
    "selenium", "chromium", "molybdenum", "iodine", "bicarbonate", "caffeine", "taurine", "choline",
)


class Amount(BaseModel):
    value: float = Field(ge=0)
    unit: Literal["g", "kg", "ml", "cl", "dl", "l"]
    sure: bool


class Units(Amount):
    count: int = Field(ge=1)


class Serving(Amount):
    count: float | None = Field(ge=0, description="printed number of servings in the pack; null if not printed")


class Row(BaseModel):
    nutrient: Literal["energy", *MAIN, *LISTED, "other"]
    name: str = Field(description="only for other: the printed name in short plain English; else empty")
    value: float | None = Field(ge=0, description="number in the copied column; null if not printed there")
    unit: str = Field(description="unit printed with the number: kcal, kJ, g, mg, µg, IU")
    less_than: bool = Field(description="whether the number is printed as less than, such as <0.5")
    sure: bool


class Label(BaseModel):
    readable: bool
    per_100_unit: Unit | None = Field(description="g or ml, as printed with the 100; null if there is no such column")
    serving: Serving | None = Field(description="printed size of one serving")
    column: Literal["per_100", "per_serving"] = Field(description="the one column that all rows are copied from")
    fiber_included: bool = Field(description="whether the printed carbohydrates include the fiber")
    prepared_as: str = Field(description="empty when the copied column is for the food as sold")
    rows: list[Row]
    product: str = Field(description="printed product name, or empty")
    confidence: Confidence


class Named(BaseModel):
    name: str = Field(description="empty when not recognised")
    sure: bool
    also: list[str] = Field(description="up to two other plausible names")


class Guess(BaseModel):
    known: bool
    per: Unit
    energy_kcal: float | None = Field(ge=0)
    fat: float | None = Field(ge=0)
    saturated_fat: float | None = Field(ge=0)
    carbohydrates: float | None = Field(ge=0, description="without fiber")
    sugars: float | None = Field(ge=0)
    fiber: float | None = Field(ge=0)
    proteins: float | None = Field(ge=0)
    salt: float | None = Field(ge=0)
    confidence: Confidence


class Seen(BaseModel):
    barcode_seen: bool
    barcode_digits: str | None = Field(description="every printed digit, left to right")
    label: Label | None
    food: Named | None
    packed: bool
    net_quantity: Amount | None = Field(description="printed total of the whole pack")
    units: Units | None = Field(description="printed number of separate pieces and the amount in one of them")
    serving: Serving | None = Field(description="printed size of one serving; the same as in label")
    portion_grams: float | None = Field(ge=0)


class Ingredient(BaseModel):
    name: str
    also: list[str] = Field(description="up to two other names for the same food")
    grams: float = Field(ge=0)
    seen: bool
    energy_kcal: float | None = Field(ge=0, description="per 100 g, as the rest below")
    fat: float | None = Field(ge=0)
    carbohydrates: float | None = Field(ge=0, description="without fiber")
    sugars: float | None = Field(ge=0)
    fiber: float | None = Field(ge=0)
    proteins: float | None = Field(ge=0)
    salt: float | None = Field(ge=0)


class SeenMore(Seen):
    """For a request with several photos, with words, or for the ingredients."""

    other_barcodes: list[str] = Field(description="every printed digit of any further product barcode that differs from barcode_digits")
    conflict: bool = Field(description="whether the photos cannot be of one food or pack, or the words contradict them")
    ingredients: list[Ingredient] = Field(description="empty when no rules for it are given")


def label_answer(label: Label) -> dict:
    derived = label.column == "per_serving"
    serving = _printed(label.serving)
    one = serving or {"unit": None, "value": None, "sure": False}
    basis, size = (one["unit"], one["value"]) if derived else (label.per_100_unit, 100)
    if not basis or not size:  # g or ml is never assumed
        return {"state": "unreadable"}
    factor = 100 / size
    values: dict[str, dict] = {}
    other: list[dict] = []
    all_clear, conflict = True, False
    for row in label.rows:
        if row.value is None:
            continue
        sure = row.sure and (one["sure"] or not derived)
        below = {"less_than": True} if row.less_than else {}
        unit = row.unit.strip()
        if row.nutrient == "other" or row.nutrient in LISTED:
            name = row.name.strip()[:MAX_NAME].rstrip() if row.nutrient == "other" else row.nutrient
            if name:
                other.append({"name": name, "value": _times(row.value, factor),
                              "unit": unit[:10], "sure": sure, **below})
            continue
        if row.nutrient == "energy":
            key, scale = ENERGY.get(unit.lower()), 1
        else:
            key, scale = row.nutrient, GRAMS.get(unit.lower())
        if key is None or scale is None:  # a unit that cannot be right, such as fat in %
            all_clear = False
            continue
        value = {"value": _times(row.value, factor * scale), "sure": sure, **below}
        first = values.setdefault(key, value)
        if (first["value"], "less_than" in first) != (value["value"], row.less_than):  # the same nutrient read twice, differently
            values[key]["sure"], conflict = False, True
    if not label.readable or not values:
        return {"state": "unreadable"}
    confidence = label.confidence
    if confidence == "high" and not (all_clear and all(value["sure"] for value in values.values())):
        confidence = "medium"
    if conflict or contradictory({key: value["value"] for key, value in values.items()},
                                 less_than=[key for key, value in values.items() if "less_than" in value]):
        confidence = "low"
    return {"state": "ok", "basis": f"100 {basis}", "as": label.prepared_as.strip()[:MAX_NAME].rstrip(),
            "values": values, "other": other[:MAX_OTHER], "serving": serving, "confidence": confidence,
            "derived_from_serving": derived, "fiber_included": label.fiber_included and "fiber" in values,
            "name": label.product.strip()[:MAX_FOOD_NAME].rstrip()}


def name_answer(named: Named) -> dict:
    name, also = _names(named)
    return {"state": "ok", "name": name, "sure": named.sure, "also": also} if name else {"state": "unknown"}


def _names(food: Named | Ingredient) -> tuple[str, list[str]]:
    name, *also = (text.strip()[:MAX_FOOD_NAME].rstrip() for text in [food.name, *food.also])
    others = {text.lower(): text for text in also if text and text.lower() != name.lower()}
    return name, list(others.values())[:2]


def estimate_answer(guess: Guess) -> dict:
    if not guess.known or guess.energy_kcal is None:
        return {"state": "unknown"}
    values = guess.model_dump(exclude={"known", "per", "confidence"}, exclude_none=True)
    values["energy_kj"] = _times(guess.energy_kcal, KJ_PER_KCAL)
    if guess.salt is not None:
        values["sodium"] = _times(guess.salt, SODIUM_PER_SALT)
    return {"state": "ok", "basis": f"100 {guess.per}", "values": {key: {"value": value} for key, value in values.items()},
            "estimate": True, "confidence": "low" if contradictory(values) else guess.confidence}


def photo_answer(seen: Seen) -> dict:
    label, serving = None, _printed(seen.serving)
    if seen.label:  # its values per serving are for the serving of the table, if that has one
        label = label_answer(seen.label.model_copy(update={"serving": seen.label.serving or seen.serving}))
        serving = _one_serving(_printed(seen.label.serving), serving)
        if label["state"] == "ok":
            label["serving"] = serving
    food = name_answer(seen.food) if seen.food else None
    if food and food["state"] == "unknown":
        food = None
    kinds = [kind for kind, shown in (("barcode", seen.barcode_seen), ("label", label), ("food", food)) if shown]
    if not kinds:
        return {"state": "unreadable"}
    portion = seen.portion_grams if food and not seen.packed else None
    return {"state": "ok", "kinds": kinds, "barcode": barcode(seen.barcode_digits or "") if seen.barcode_seen else None,
            "barcode_seen": seen.barcode_seen, "label": label, "food": food, "net_quantity": _printed(seen.net_quantity),
            "units": _printed(seen.units), "serving": serving,
            "portion_grams": {"value": round(portion), "sure": False} if portion else None}


def more_answer(seen: SeenMore, *, from_words: bool, ingredients: bool) -> dict:
    """The answer of ``photo_answer`` with ``conflict`` and, if asked for, the ingredients of a food without a pack."""

    codes = []
    if from_words:  # without a photo nothing was printed or seen
        seen = seen.model_copy(update={
            "barcode_seen": False, "label": None, "packed": False, "net_quantity": None, "units": None, "serving": None,
            "ingredients": [row.model_copy(update={"seen": False}) for row in seen.ingredients]})
    else:
        codes = [code for printed in [seen.barcode_digits, *seen.other_barcodes] if (code := barcode(printed or ""))]
        if codes:  # the first right one, also when another photo's digits could not be read
            seen = seen.model_copy(update={"barcode_seen": True, "barcode_digits": codes[0]})
    answer = photo_answer(seen)
    if answer["state"] != "ok":
        return answer
    two = len({code.zfill(13) for code in codes}) > 1  # a UPC-A is an EAN-13 without its first 0
    answer["conflict"] = seen.conflict or two
    if two:
        answer["barcode"] = None
    if answer["conflict"] and answer["food"]:
        answer["food"]["sure"] = False
    if ingredients:
        answer["ingredients"] = _shares(seen.ingredients) or None if answer["food"] and not seen.packed else None
    return answer


def _shares(ingredients: list[Ingredient]) -> list[dict]:
    """The largest first, with shares of the weight that add up to 100. Claude's grams are too rough to pass on."""

    rows = sorted((row for row in ingredients if row.name.strip() and row.grams), key=lambda row: -row.grams)[:MAX_INGREDIENTS]
    total = sum(row.grams for row in rows)
    shares = [round(row.grams * 100 / total, 1) for row in rows]
    if shares:
        shares[0] = round(100 - sum(shares[1:]), 1)
    answer = []
    for row, share in zip(rows, shares):
        if share:
            name, also = _names(row)
            values = row.model_dump(exclude={"name", "also", "grams", "seen"}, exclude_none=True)
            answer.append({"name": name, "also": also, "share": share, "seen": row.seen,
                           "values": {key: {"value": value} for key, value in values.items()}})
    return answer


def _one_serving(table: dict | None, pack: dict | None) -> dict | None:
    """The table's serving, or else the pack's. A number of servings printed only on the pack is kept if it is for the same size."""

    if not table or not pack:
        return table or pack
    if table["count"] is None and (table["value"], table["unit"]) == (pack["value"], pack["unit"]):
        return {**table, "count": pack["count"], "sure": table["sure"] and (pack["sure"] or pack["count"] is None)}
    return table


def _printed(amount: Amount | None) -> dict | None:
    """In g or ml. Pieces or servings are never multiplied into a total: that is the caller's decision."""

    if amount is None or not amount.value:
        return None
    unit, factor = PACK_UNITS[amount.unit]
    count = {}
    if isinstance(amount, (Units, Serving)):
        whole = amount.count is not None and float(amount.count).is_integer()
        count = {"count": (int(amount.count) if whole else amount.count) or None}
    return {**count, "value": _times(amount.value, factor), "unit": unit, "sure": amount.sure}


def barcode(printed: str) -> str | None:
    """The digits of an EAN-13, EAN-8 or UPC-A whose check digit is right.

    Only spaces, dashes and the ">" of an EAN-13 are taken out. Anything else, such as "?", stands for a digit that was not read.
    """
    digits = re.sub(r"[\s>-]", "", printed)
    if not re.fullmatch(r"[0-9]{8}|[0-9]{12,13}", digits):
        return None
    total = sum(int(digit) * (3 if place % 2 else 1) for place, digit in enumerate(reversed(digits)))
    return digits if total and total % 10 == 0 else None


def contradictory(values: dict[str, float], less_than: Iterable[str] = ()) -> bool:
    """Whether the numbers cannot all be right. A check whose numbers are missing is left out.

    A value in ``less_than`` can be anything from 0 to its number. So each check takes the two numbers, and the slack
    for them, that are closest to agreeing.
    """
    least = {**values, **dict.fromkeys(less_than, 0)}
    kcal, kj = values.get("energy_kcal"), values.get("energy_kj")
    least_kcal, least_kj = least.get("energy_kcal"), least.get("energy_kj")
    if kcal is not None and kj is not None and (least_kj - kcal * KJ_PER_KCAL > 10 + 0.05 * least_kj
                                                or least_kcal * KJ_PER_KCAL - kj > 10 + 0.05 * kj):
        return True
    for part, whole in (("sugars", "carbohydrates"), ("saturated_fat", "fat")):
        if part in values and whole in values and least[part] > values[whole]:
            return True
    if kcal is None and kj is not None:
        kcal, least_kcal = kj / KJ_PER_KCAL, least_kj / KJ_PER_KCAL
    if kcal is None or not {"proteins", "carbohydrates", "fat"} <= values.keys():
        return False
    expected, least_expected = (4 * of["proteins"] + 4 * of["carbohydrates"] + 9 * of["fat"] for of in (values, least))
    fiber = values.get("fiber", 0)  # counted inside the carbohydrates (USA) or beside them (EU), with less energy

    def slack(kcal: float, expected: float) -> float:  # labels round
        return 20 + 0.15 * max(kcal, expected)

    return (least_expected - 4 * fiber - slack(kcal, least_expected) > kcal
            or least_kcal > expected + 2 * fiber + slack(least_kcal, expected))


def _times(value: float, factor: float) -> float:
    return value if factor == 1 else float(f"{value * factor:.4g}")
