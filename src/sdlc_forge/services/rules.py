"""Business rules in the data model: field constraints, who may set a field, status workflows, calculated
fields and checks against related records.

The rules live with the data model (field keys plus an entity's ``rules`` column) and are compiled into one
plain metadata dict per entity (:func:`metadata`). Every backend pack writes that dict into the generated app
next to a small rule engine, so FastAPI, Django and Express enforce exactly the same rules, and the frontend
gets the same dict to mirror them in forms and actions.

Field keys (all optional)::

    min, max          numbers (integer/bigint/float/decimal) or ISO dates (date/datetime)
    min_length        strings
    pattern           a regular expression the whole value must match (strings)
    date_rule         future | today_or_future | past | today_or_past (date/datetime)
    access            read_write (default) | create_only | read_only (set by the server, never by clients)
    write_roles       roles allowed to set or change the field; anyone else gets 403
    label             human label for screens and messages

Entity keys::

    workflow   {"field": "status", "initial": "new",
                "transitions": [{"name": "start_baking", "from": ["new"], "to": "baking",
                                 "roles": ["staff", "admin"], "label": "Start baking"}]}
    computed   [{"field": "total", "expression": "quantity * product.price"}]
    checks     [{"relation": "product", "field": "available", "equals": true,
                 "message": "This product is not available", "on": ["create", "update"]}]
"""

from __future__ import annotations

import re
from typing import Any

from sdlc_forge.core.errors import SDLCError

FIELD_ACCESS = ("read_write", "create_only", "read_only")
DATE_RULES = ("future", "today_or_future", "past", "today_or_past")
CHECK_ON = ("create", "update")
NUMERIC = ("integer", "bigint", "float", "decimal")
DATED = ("date", "datetime")
TEXTUAL = ("string", "text", "email", "url")

_SNAKE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_ROLE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")


# ---- normalisation ---------------------------------------------------------------------


def _num(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value
    return str(value)


def norm_field(f: dict[str, Any]) -> dict[str, Any]:
    """Rule keys of one field (merged into the normalised field by datamodel)."""
    roles = f.get("write_roles") or []
    if isinstance(roles, str):
        roles = [roles]
    return {
        "min": _num(f.get("min")),
        "max": _num(f.get("max")),
        "min_length": int(f["min_length"]) if f.get("min_length") is not None else None,
        "pattern": str(f["pattern"]) if f.get("pattern") else None,
        "date_rule": str(f["date_rule"]).strip() if f.get("date_rule") else None,
        "access": str(f.get("access") or "read_write").strip(),
        "write_roles": [str(r).strip() for r in roles if str(r).strip()],
        "label": str(f.get("label") or "").strip(),
        "example": f.get("example"),
        "examples": list(f.get("examples") or []),
    }


def norm_entity(spec: dict[str, Any]) -> dict[str, Any]:
    """The entity-level rules from a data_model_define entity spec."""
    out: dict[str, Any] = {"workflow": None, "computed": [], "checks": []}
    wf = spec.get("workflow")
    if wf:
        if not isinstance(wf, dict):
            raise SDLCError("workflow must be an object with field, initial and transitions")
        out["workflow"] = {
            "field": str(wf.get("field", "status")).strip(),
            "initial": wf.get("initial"),
            "transitions": [
                {
                    "name": str(t.get("name", "")).strip(),
                    "label": str(t.get("label") or "").strip()
                    or str(t.get("name", "")).replace("_", " ").capitalize(),
                    "from": [str(x) for x in _as_list(t.get("from"))],
                    "to": str(t.get("to", "")),
                    "roles": [str(r).strip() for r in _as_list(t.get("roles")) if str(r).strip()],
                }
                for t in wf.get("transitions") or []
            ],
        }
    for c in spec.get("computed") or []:
        out["computed"].append(
            {"field": str(c.get("field", "")).strip(), "expression": str(c.get("expression", ""))}
        )
    for c in spec.get("checks") or []:
        on = [str(x) for x in _as_list(c.get("on"))] or list(CHECK_ON)
        out["checks"].append(
            {
                "relation": str(c.get("relation", "")).strip(),
                "field": str(c.get("field", "")).strip(),
                "equals": c.get("equals", True),
                "message": str(c.get("message") or "").strip(),
                "on": on,
            }
        )
    return out


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, list | tuple) else [value]


# ---- calculated-field expressions --------------------------------------------------------------------------

_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?)|(.))")


def parse_expression(text: str) -> dict[str, Any]:
    """Parse ``quantity * product.price + 2`` into a small tree the generated engines evaluate:
    {"num": "2"}, {"field": "quantity"}, {"rel": "product", "field": "price"} or
    {"op": "*", "left": ..., "right": ...}. Only + - * / and parentheses; no function calls."""
    tokens: list[tuple[str, str]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if m is None:  # pragma: no cover - the last alternative matches any character
            break
        pos = m.end()
        num, name, other = m.groups()
        if num is not None:
            tokens.append(("num", num))
        elif name is not None:
            tokens.append(("name", name))
        elif other is not None and other.strip():
            if other not in "+-*/()":
                raise SDLCError(f"expression {text!r}: unexpected {other!r} (use + - * / and parentheses)")
            tokens.append(("op", other))
    if not tokens:
        raise SDLCError("expression is empty")
    i = 0

    def peek() -> tuple[str, str] | None:
        return tokens[i] if i < len(tokens) else None

    def take() -> tuple[str, str]:
        nonlocal i
        tok = peek()
        if tok is None:
            raise SDLCError(f"expression {text!r} ends too early")
        i += 1
        return tok

    def expr() -> dict[str, Any]:
        node = term()
        while (tok := peek()) is not None and tok[1] in ("+", "-") and tok[0] == "op":
            take()
            node = {"op": tok[1], "left": node, "right": term()}
        return node

    def term() -> dict[str, Any]:
        node = factor()
        while (tok := peek()) is not None and tok[1] in ("*", "/") and tok[0] == "op":
            take()
            node = {"op": tok[1], "left": node, "right": factor()}
        return node

    def factor() -> dict[str, Any]:
        kind, value = take()
        if kind == "num":
            return {"num": value}
        if kind == "name":
            if "." in value:
                rel, fld = value.split(".", 1)
                return {"rel": rel, "field": fld}
            return {"field": value}
        if value == "(":
            node = expr()
            if take() != ("op", ")"):
                raise SDLCError(f"expression {text!r}: missing ')'")
            return node
        if value == "-":
            return {"op": "-", "left": {"num": "0"}, "right": factor()}
        raise SDLCError(f"expression {text!r}: unexpected {value!r}")

    tree = expr()
    if peek() is not None:
        raise SDLCError(f"expression {text!r}: unexpected {peek()[1]!r}")  # type: ignore[index]
    return tree


def expression_refs(tree: dict[str, Any]) -> list[tuple[str | None, str]]:
    """(relation or None, field) for every name in a parsed expression."""
    if "num" in tree:
        return []
    if "op" in tree:
        return expression_refs(tree["left"]) + expression_refs(tree["right"])
    return [(tree.get("rel"), tree["field"])]


# ---- what the server controls ---------------------------------------------------------------------


def _rules(ent: Any) -> dict[str, Any]:
    raw = getattr(ent, "rules", None) or {}
    return {
        "workflow": raw.get("workflow"),
        "computed": list(raw.get("computed") or []),
        "checks": list(raw.get("checks") or []),
    }


def server_set(ent: Any) -> set[str]:
    """Fields only the server sets: read_only fields, the workflow field and calculated fields."""
    r = _rules(ent)
    out = {f["name"] for f in ent.fields if f.get("access") == "read_only"}
    if r["workflow"]:
        out.add(r["workflow"]["field"])
    out |= {c["field"] for c in r["computed"]}
    return out


def create_only(ent: Any) -> set[str]:
    return {f["name"] for f in ent.fields if f.get("access") == "create_only"} - server_set(ent)


def has_rules(ent: Any) -> bool:
    return bool(metadata(ent, {}).get("active"))


# ---- validation ---------------------------------------------------------------------


def _issue(sev: str, rule: str, entity: str, msg: str) -> dict[str, Any]:
    return {"severity": sev, "rule": rule, "entity": entity, "message": msg}


def validate(ent: Any, by_name: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    fields = {f["name"]: f for f in ent.fields}
    r = _rules(ent)
    controlled = server_set(ent)
    for f in ent.fields:
        n, t = f["name"], f["type"]
        for key in ("min", "max"):
            v = f.get(key)
            if v is None:
                continue
            if t in NUMERIC:
                try:
                    float(v)
                except (TypeError, ValueError):
                    issues.append(_issue("error", "bad-bound", ent.name, f"{n}.{key} must be a number"))
            elif t in DATED:
                if not re.match(r"^\d{4}-\d{2}-\d{2}", str(v)):
                    issues.append(_issue("error", "bad-bound", ent.name, f"{n}.{key} must be an ISO date"))
            else:
                issues.append(
                    _issue("error", "bound-on-type", ent.name, f"{n}: min/max need a number or date field")
                )
        if f.get("min") is not None and f.get("max") is not None and t in NUMERIC:
            try:
                if float(f["min"]) > float(f["max"]):
                    issues.append(_issue("error", "min-above-max", ent.name, f"{n}: min is above max"))
            except (TypeError, ValueError):
                pass
        if f.get("min_length") is not None:
            if t not in TEXTUAL:
                issues.append(
                    _issue("error", "length-on-type", ent.name, f"{n}: min_length needs a text field")
                )
            elif f.get("max_length") and int(f["min_length"]) > int(f["max_length"]):
                issues.append(
                    _issue("error", "min-above-max", ent.name, f"{n}: min_length is above max_length")
                )
        if f.get("pattern"):
            if t not in TEXTUAL:
                issues.append(
                    _issue("error", "pattern-on-type", ent.name, f"{n}: pattern needs a text field")
                )
            try:
                re.compile(f["pattern"])
            except re.error as exc:
                issues.append(
                    _issue("error", "bad-pattern", ent.name, f"{n}: pattern does not compile: {exc}")
                )
            if unsafe_pattern(f["pattern"]):
                issues.append(
                    _issue(
                        "error",
                        "unsafe-pattern",
                        ent.name,
                        f"{n}: a repeated group that itself repeats (e.g. (a+)+) can take exponential "
                        "time on some inputs; rewrite it without nested repetition",
                    )
                )
            if re.search(r"\(\?P?<[^=!]|\(\?[aiLmsux]", f["pattern"]):
                issues.append(
                    _issue(
                        "error",
                        "pattern-portability",
                        ent.name,
                        f"{n}: use a pattern without named groups or inline flags "
                        "(it must work in Python and JavaScript)",
                    )
                )
        if f.get("pattern") and f.get("example") is None:
            issues.append(
                _issue(
                    "warning",
                    "pattern-without-example",
                    ent.name,
                    f"{n}: give an example value that matches the pattern (used for test and seed data)",
                )
            )
        if (
            f.get("pattern")
            and f.get("example") is not None
            and re.fullmatch(f["pattern"], str(f["example"])) is None
        ):
            issues.append(
                _issue(
                    "error",
                    "example-mismatch",
                    ent.name,
                    f"{n}: example {f['example']!r} does not match the pattern",
                )
            )
        for sample in f.get("examples") or []:
            if f.get("pattern") and re.fullmatch(f["pattern"], str(sample)) is None:
                issues.append(
                    _issue(
                        "warning",
                        "example-mismatch",
                        ent.name,
                        f"{n}: sample value {sample!r} does not match the pattern (seed data leaves it out)",
                    )
                )
        if f.get("date_rule"):
            if f["date_rule"] not in DATE_RULES:
                issues.append(
                    _issue(
                        "error",
                        "bad-date-rule",
                        ent.name,
                        f"{n}: date_rule must be one of {', '.join(DATE_RULES)}",
                    )
                )
            elif t not in DATED:
                issues.append(
                    _issue(
                        "error",
                        "date-rule-on-type",
                        ent.name,
                        f"{n}: date_rule needs a date or datetime field",
                    )
                )
        if f.get("access", "read_write") not in FIELD_ACCESS:
            issues.append(
                _issue(
                    "error", "bad-access", ent.name, f"{n}: access must be one of {', '.join(FIELD_ACCESS)}"
                )
            )
        for role in f.get("write_roles") or []:
            if not _ROLE.match(role):
                issues.append(_issue("error", "bad-role", ent.name, f"{n}: role {role!r} must be lower-case"))
        if (
            n in controlled
            and not f.get("nullable")
            and f.get("default") is None
            and not (r["workflow"] and r["workflow"]["field"] == n)
            and n not in {c["field"] for c in r["computed"]}
        ):
            issues.append(
                _issue(
                    "error",
                    "server-set-needs-default",
                    ent.name,
                    f"{n} is read_only, so it needs a default or nullable: true",
                )
            )
    wf = r["workflow"]
    if wf:
        f = fields.get(wf["field"])
        if f is None or f["type"] != "enum":
            issues.append(
                _issue(
                    "error",
                    "workflow-field",
                    ent.name,
                    f"workflow field {wf['field']!r} must be an enum field of {ent.name}",
                )
            )
        else:
            states = f["enum_values"]
            if wf["initial"] not in states:
                issues.append(
                    _issue(
                        "error",
                        "workflow-initial",
                        ent.name,
                        f"workflow initial {wf['initial']!r} is not one of {states}",
                    )
                )
            names: set[str] = set()
            reachable = {wf["initial"]}
            for t in wf["transitions"]:
                if not _SNAKE.match(t["name"]):
                    issues.append(
                        _issue(
                            "error",
                            "transition-name",
                            ent.name,
                            f"transition {t['name']!r} must be snake_case",
                        )
                    )
                if t["name"] in names:
                    issues.append(
                        _issue(
                            "error", "transition-name", ent.name, f"transition {t['name']!r} is defined twice"
                        )
                    )
                names.add(t["name"])
                bad = [s for s in [*t["from"], t["to"]] if s not in states]
                if bad:
                    issues.append(
                        _issue(
                            "error",
                            "transition-state",
                            ent.name,
                            f"transition {t['name']!r} uses unknown states {bad}",
                        )
                    )
                if not t["from"]:
                    issues.append(
                        _issue(
                            "error",
                            "transition-from",
                            ent.name,
                            f"transition {t['name']!r} needs at least one 'from' state",
                        )
                    )
                for role in t["roles"]:
                    if not _ROLE.match(role):
                        issues.append(
                            _issue(
                                "error",
                                "bad-role",
                                ent.name,
                                f"transition {t['name']!r}: role {role!r} must be lower-case",
                            )
                        )
            if not wf["transitions"]:
                issues.append(_issue("warning", "workflow-empty", ent.name, "workflow has no transitions"))
            changed = True
            while changed:
                changed = False
                for t in wf["transitions"]:
                    if set(t["from"]) & reachable and t["to"] not in reachable:
                        reachable.add(t["to"])
                        changed = True
            for s in states:
                if s not in reachable:
                    issues.append(
                        _issue(
                            "warning",
                            "unreachable-state",
                            ent.name,
                            f"state {s!r} can never be reached from {wf['initial']!r}",
                        )
                    )
    rels = {x["name"]: x for x in ent.relations if x["kind"] in ("many_to_one", "one_to_one")}
    for c in r["computed"]:
        f = fields.get(c["field"])
        if f is None or f["type"] not in NUMERIC:
            issues.append(
                _issue(
                    "error",
                    "computed-field",
                    ent.name,
                    f"computed field {c['field']!r} must be a number field of {ent.name}",
                )
            )
        try:
            tree = parse_expression(c["expression"])
        except SDLCError as exc:
            issues.append(_issue("error", "computed-expression", ent.name, str(exc)))
            continue
        for rel, name in expression_refs(tree):
            if rel is None:
                ref = fields.get(name)
                if ref is None or ref["type"] not in NUMERIC or name == c["field"]:
                    issues.append(
                        _issue(
                            "error",
                            "computed-ref",
                            ent.name,
                            f"{c['field']}: {name!r} is not another number field of {ent.name}",
                        )
                    )
                continue
            rr = rels.get(rel)
            target = by_name.get(rr["target"]) if rr else None
            tf = next((x for x in target.fields if x["name"] == name), None) if target else None
            if tf is None or tf["type"] not in NUMERIC:
                issues.append(
                    _issue(
                        "error",
                        "computed-ref",
                        ent.name,
                        f"{c['field']}: {rel}.{name} is not a number field of a referenced entity",
                    )
                )
    for c in r["checks"]:
        rr = rels.get(c["relation"])
        target = by_name.get(rr["target"]) if rr else None
        if target is None:
            issues.append(
                _issue(
                    "error",
                    "check-relation",
                    ent.name,
                    f"check: {c['relation']!r} is not a many_to_one/one_to_one relation of {ent.name}",
                )
            )
            continue
        if not any(x["name"] == c["field"] for x in target.fields):
            issues.append(
                _issue("error", "check-field", ent.name, f"check: {target.name} has no field {c['field']!r}")
            )
        bad_on = [x for x in c["on"] if x not in CHECK_ON]
        if bad_on:
            issues.append(
                _issue("error", "check-on", ent.name, f"check on {bad_on}: use create and/or update")
            )
    return issues


# ---- compiled metadata for the generated engines ---------------------------------------------------


def metadata(ent: Any, by_name: dict[str, Any]) -> dict[str, Any]:
    """Everything the generated rule engine and frontend need for one entity, as plain JSON."""
    r = _rules(ent)
    fields: dict[str, Any] = {}
    for f in ent.fields:
        spec = {
            k: f.get(k)
            for k in ("min", "max", "min_length", "pattern", "date_rule")
            if f.get(k) not in (None, "", [])
        }
        if f.get("write_roles"):
            spec["write_roles"] = list(f["write_roles"])
            spec["default"] = f.get("default")
        if spec:
            fields[f["name"]] = {"type": f["type"], "label": f.get("label") or _label(f["name"]), **spec}
    rels = {x["name"]: x for x in ent.relations if x["kind"] in ("many_to_one", "one_to_one")}
    computed = []
    for c in r["computed"]:
        f = next((x for x in ent.fields if x["name"] == c["field"]), None)
        try:
            tree = parse_expression(c["expression"])
        except SDLCError:
            continue
        computed.append(
            {
                "field": c["field"],
                "expression": c["expression"],
                "tree": tree,
                "type": f["type"] if f else "decimal",
                "scale": (f.get("scale") if f else None),
                "relations": sorted({rel: f"{rel}_id" for rel, _ in expression_refs(tree) if rel}.items()),
            }
        )
    checks = [
        {
            "fk": f"{c['relation']}_id",
            "relation": c["relation"],
            "target": rels[c["relation"]]["target"] if c["relation"] in rels else None,
            "field": c["field"],
            "equals": c["equals"],
            "message": c["message"]
            or f"{_label(c['relation'])}: {_label(c['field']).lower()} must be {c['equals']!r}",
            "on": c["on"],
        }
        for c in r["checks"]
    ]
    out = {
        "fields": fields,
        "server_set": sorted(server_set(ent)),
        "create_only": sorted(create_only(ent)),
        "workflow": r["workflow"],
        "computed": computed,
        "checks": checks,
    }
    out["active"] = bool(
        fields or out["server_set"] or out["create_only"] or r["workflow"] or computed or checks
    )
    return out


def _label(name: str) -> str:
    return name.replace("_", " ").capitalize()


def project_metadata(entities: list[Any]) -> dict[str, Any]:
    """{entity name: metadata} for the entities that have rules."""
    by_name = {e.name: e for e in entities}
    out = {}
    for e in entities:
        m = metadata(e, by_name)
        if m.pop("active"):
            out[e.name] = m
    return out


# A group whose content repeats, itself repeated: (a+)+, (\w*)*, (x+){2,}. Such patterns can backtrack
# exponentially (ReDoS). Generated code compiles designed patterns at run time, so they must not be.
_NESTED_REPEAT = re.compile(r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d*,\d*\})\)(?:[+*]|\{\d*,\d*\})")


def unsafe_pattern(pattern: str) -> bool:
    return bool(_NESTED_REPEAT.search(pattern))
