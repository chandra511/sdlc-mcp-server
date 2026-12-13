"""Realistic development seed data: values that look like the real thing ("Sourdough loaf", "Olivia Martin",
"4.50") instead of "name-1", so screens, demos and screenshots read like the product.

Values come from the field's ``examples`` (given by whoever designs the data model) or, failing that,
from small built-in word lists picked by the field and entity names. Every value respects the field's
rules (length, bounds, pattern); a field with no realistic values keeps the generic generated ones.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

PEOPLE = [
    "Olivia Martin",
    "Liam Chen",
    "Amara Okafor",
    "Noah Fischer",
    "Sofia Rossi",
    "Mateo Garcia",
    "Priya Sharma",
    "Lucas Dubois",
    "Hana Suzuki",
    "Ethan Walker",
    "Zara Ahmed",
    "Jonas Berg",
]
FIRST = [p.split()[0] for p in PEOPLE]
LAST = [p.split()[1] for p in PEOPLE]
PRODUCTS = [
    "Sourdough loaf",
    "Butter croissant",
    "Cinnamon roll",
    "Rye bread",
    "Almond tart",
    "Baguette",
    "Lemon drizzle cake",
    "Focaccia",
    "Chocolate eclair",
    "Seeded bagel",
    "Apple turnover",
    "Brioche bun",
]
COMPANIES = [
    "Northwind Traders",
    "Bluebird Logistics",
    "Greenleaf Farms",
    "Summit Analytics",
    "Harbor & Co",
    "Lumen Studio",
    "Oakridge Supplies",
    "Brightpath Health",
    "Copperline Foods",
    "Riverstone Bank",
]
PROJECTS = [
    "Website relaunch",
    "Mobile app beta",
    "Warehouse move",
    "Spring campaign",
    "Customer portal",
    "Data migration",
    "Office fit-out",
    "Partner onboarding",
]
TASKS = [
    "Draft the welcome email",
    "Review supplier contract",
    "Fix checkout rounding",
    "Plan the team offsite",
    "Update the price list",
    "Call back the landlord",
    "Prepare quarterly report",
    "Order new labels",
]
EVENTS = [
    "Morning briefing",
    "Product launch",
    "Quarterly review",
    "Team lunch",
    "Customer workshop",
    "Charity bake sale",
    "Board meeting",
    "Open day",
]
CATEGORIES = ["Bread", "Pastries", "Cakes", "Drinks", "Seasonal", "Gluten free", "Savoury", "Gifts"]
CITIES = ["Lisbon", "Toronto", "Melbourne", "Berlin", "Nairobi", "Osaka", "Austin", "Edinburgh"]
COUNTRIES = ["Portugal", "Canada", "Australia", "Germany", "Kenya", "Japan", "United States", "Scotland"]
STREETS = [
    "12 Harbour Street",
    "48 Elm Avenue",
    "7 Mill Lane",
    "301 King Road",
    "22 Orchard Way",
    "5 Station Square",
    "89 Park Crescent",
    "16 Rose Court",
]
SENTENCES = [
    "Ready for pickup after 9am.",
    "Please slice the loaf.",
    "No nuts, please - allergy.",
    "Gift wrap if possible.",
    "Customer will call on arrival.",
    "Extra icing on top.",
    "Deliver to the side entrance.",
    "Leave with the front desk.",
]
DESCRIPTIONS = [
    "Slow-fermented for 24 hours with a crisp, crackly crust.",
    "Flaky layers made with cultured French butter.",
    "Soft dough swirled with cinnamon sugar and topped with icing.",
    "Dense and hearty, baked with whole rye grain.",
    "Crisp pastry filled with almond cream and toasted flakes.",
    "Classic long loaf with an open, airy crumb.",
    "Light sponge soaked in lemon syrup.",
    "Olive-oil bread with rosemary and sea salt.",
]
PHONES = ["+1 555 0101", "+1 555 0102", "+1 555 0103", "+1 555 0104", "+1 555 0105", "+1 555 0106"]
COLORS = ["Crimson", "Teal", "Amber", "Navy", "Olive", "Coral", "Slate", "Ivory"]

PRICES = ["4.50", "3.20", "2.80", "5.00", "6.75", "2.40", "18.00", "4.10", "3.60", "2.90", "3.30", "1.80"]
QUANTITIES = [2, 1, 6, 3, 12, 4, 2, 1, 8, 5]

_PERSON_ENTITIES = {
    "user",
    "customer",
    "person",
    "employee",
    "member",
    "staff",
    "contact",
    "patient",
    "student",
}
_PRODUCT_ENTITIES = {"product", "item", "menuitem", "dish", "article", "good", "sku"}
_COMPANY_ENTITIES = {
    "company",
    "organization",
    "organisation",
    "supplier",
    "vendor",
    "client",
    "account",
    "tenant",
}


def _words(name: str) -> set[str]:
    return set(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower().split("_"))


def _entity_key(entity: str) -> str:
    return entity.lower().replace("_", "")


def _emails() -> list[str]:
    return [f"{p.split()[0].lower()}.{p.split()[1].lower()}@example.com" for p in PEOPLE]


def _texts(c: dict[str, Any], entity: str) -> list[str] | None:
    name, kind, ent = c["name"].lower(), c["type"], _entity_key(entity)
    words = _words(c["name"])
    if kind == "email":
        return _emails()
    if kind == "url":
        return [f"https://{w.lower().replace(' ', '').replace('&', 'and')}.example.com" for w in COMPANIES]
    if name in ("first_name", "given_name"):
        return FIRST
    if name in ("last_name", "surname", "family_name"):
        return LAST
    if name in ("full_name", "display_name") or (
        words & {"customer", "contact", "owner", "author"} and "name" in words
    ):
        return PEOPLE
    if words & {"phone", "mobile", "telephone"}:
        return PHONES
    if words & {"city", "town"}:
        return CITIES
    if "country" in words:
        return COUNTRIES
    if words & {"address", "street"}:
        return STREETS
    if words & {"color", "colour"}:
        return COLORS
    if words & {"company", "organization", "organisation", "supplier", "vendor"}:
        return COMPANIES
    if words & {"description", "details", "summary", "bio", "about"}:
        return DESCRIPTIONS
    if words & {"note", "notes", "comment", "comments", "message", "instructions"}:
        return SENTENCES
    if name in ("name", "title", "label"):
        if ent in _PERSON_ENTITIES:
            return PEOPLE
        if ent in _PRODUCT_ENTITIES:
            return PRODUCTS
        if ent in _COMPANY_ENTITIES:
            return COMPANIES
        if ent in ("project", "campaign", "initiative"):
            return PROJECTS
        if ent in ("task", "ticket", "issue", "todo", "chore"):
            return TASKS
        if ent in ("event", "meeting", "appointment", "session", "booking"):
            return EVENTS
        if ent in ("category", "tag", "group", "collection"):
            return CATEGORIES
        label = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", entity).replace("_", " ").strip().capitalize()
        return [f"{label} {chr(65 + i)}" for i in range(8)]
    if kind == "text":
        return SENTENCES
    return None


def _numbers(c: dict[str, Any]) -> list[Any] | None:
    words = _words(c["name"])
    if c["type"] == "decimal" and words & {"price", "amount", "cost", "fee", "total", "subtotal", "balance"}:
        return list(PRICES)
    if c["type"] in ("integer", "bigint") and words & {
        "quantity",
        "qty",
        "count",
        "stock",
        "seats",
        "guests",
    }:
        return list(QUANTITIES)
    if c["type"] in ("integer", "bigint") and "rating" in words:
        return [5, 4, 4, 3, 5, 2]
    return None


def _fits(c: dict[str, Any], value: Any) -> bool:
    t = c["type"]
    if t in ("integer", "bigint", "decimal", "float"):
        try:
            n = Decimal(str(value))
        except InvalidOperation:
            return False
        if t in ("integer", "bigint") and n != n.to_integral_value():
            return False
        if c.get("min") is not None and n < Decimal(str(c["min"])):
            return False
        return not (c.get("max") is not None and n > Decimal(str(c["max"])))
    text = str(value)
    if c.get("max_length") and len(text) > int(c["max_length"]):
        return False
    if c.get("min_length") and len(text) < int(c["min_length"]):
        return False
    return not (c.get("pattern") and re.fullmatch(c["pattern"], text) is None)


def samples(c: dict[str, Any], entity: str) -> list[Any] | None:
    """Realistic values for a column (at least one), or None to keep the generic generated values."""
    t = c["type"]
    if c.get("generated") or c.get("foreign_key") or c.get("server_set"):
        return None
    if t not in ("string", "text", "email", "url", "integer", "bigint", "decimal"):
        return None
    given = c.get("examples") or []
    if given:
        values = [v for v in given if _fits(c, v)]
        return values or None
    if c.get("pattern"):
        return None  # only the designer's examples are known to match
    found = _numbers(c) if t in ("integer", "bigint", "decimal") else _texts(c, entity)
    values = [v for v in found or [] if _fits(c, v)]
    return values or None


def py_expr(c: dict[str, Any], entity: str, table: dict[str, list[Any]], *, n: str = "n") -> str | None:
    """A Python seed expression reading the seed module's ``SAMPLES`` table (filled in here), or None."""
    values = samples(c, entity)
    if values is None:
        return None
    key = f"{entity}.{c['name']}"
    if c["type"] == "decimal":
        table[key] = [str(v) for v in values]
        return f"Decimal(_sample(SAMPLES[{key!r}], {n}))"
    if c["type"] in ("integer", "bigint"):
        table[key] = [int(v) for v in values]
        return f"_sample(SAMPLES[{key!r}], {n})"
    table[key] = [str(v) for v in values]
    extra = ", unique=True" if c.get("unique") else ""
    if c.get("max_length"):
        extra += f", max_len={int(c['max_length'])}"
    return f"_sample(SAMPLES[{key!r}], {n}{extra})"


def py_block(table: dict[str, list[Any]]) -> list[str]:
    """The seed module's SAMPLES table and _sample helper (one value per line)."""
    lines = ["", "SAMPLES: dict[str, list[Any]] = {"]
    for key, values in table.items():
        lines.append(f"    {key!r}: [")
        lines += [f"        {v!r}," for v in values]
        lines.append("    ],")
    lines.append("}")
    return lines + PY_HELPER.splitlines()


PY_HELPER = '''

def _sample(values: list[Any], n: int, *, unique: bool = False, max_len: int | None = None) -> Any:
    """The n-th realistic value, numbered once the list runs out when the field must be unique."""
    value = values[(n - 1) % len(values)]
    if unique and n > len(values):
        stem, _, domain = str(value).partition("@")
        suffix = str((n - 1) // len(values) + 1)
        value = f"{stem}{suffix}@{domain}" if domain else f"{value} {suffix}"
    return value[:max_len] if max_len and isinstance(value, str) else value
'''


def ts_expr(c: dict[str, Any], entity: str, table: dict[str, list[Any]], *, n: str = "n") -> str | None:
    """A TypeScript seed expression reading the seed script's ``SAMPLES`` table, or None."""
    values = samples(c, entity)
    if values is None:
        return None
    key = f"{entity}.{c['name']}"
    if c["type"] in ("integer", "bigint"):
        table[key] = [int(v) for v in values]
        return f"sample(SAMPLES[{json.dumps(key)}]!, {n})"
    table[key] = [str(v) for v in values]
    unique = "true" if c.get("unique") else "false"
    limit = int(c.get("max_length") or 0)
    return f"sample(SAMPLES[{json.dumps(key)}]!, {n}, {unique}, {limit})"


def ts_block(table: dict[str, list[Any]]) -> list[str]:
    """The seed script's SAMPLES table (left as written by Prettier) and sample helper."""
    lines = ["", "// prettier-ignore", "const SAMPLES: Record<string, (string | number)[]> = {"]
    for key, values in table.items():
        lines.append(f"  {json.dumps(key)}: [")
        lines += [f"    {json.dumps(v)}," for v in values]
        lines.append("  ],")
    lines.append("};")
    return lines + TS_HELPER.splitlines()


TS_HELPER = """
/** The n-th realistic value, numbered once the list runs out when the field must be unique. */
function sample<T>(values: T[], n: number, unique = false, maxLen = 0): T {
  let value: unknown = values[(n - 1) % values.length];
  if (unique && n > values.length && typeof value === "string") {
    const suffix = String(Math.floor((n - 1) / values.length) + 1);
    const at = value.indexOf("@");
    value = at > 0 ? `${value.slice(0, at)}${suffix}${value.slice(at)}` : `${value} ${suffix}`;
  }
  if (maxLen > 0 && typeof value === "string") value = value.slice(0, maxLen);
  return value as T;
}
"""


def demo_roles(entity: Any) -> list[str]:
    """Roles that get a demo account (<role>@example.com, the seed password) when seeding the User entity:
    one per value of its role field, so every role can be tried out (and audited) right away."""
    if getattr(entity, "name", None) != "User":
        return []
    names = {f["name"] for f in entity.fields}
    role = next((f for f in entity.fields if f["name"] == "role" and f.get("type") == "enum"), None)
    has_secret = any("password" in n for n in names)
    if "email" not in names or not has_secret:
        return []
    return [str(v) for v in role.get("enum_values") or []] if role else ["user"]


def demo_sets_role(entity: Any) -> bool:
    return any(f["name"] == "role" and f.get("type") == "enum" for f in entity.fields)
