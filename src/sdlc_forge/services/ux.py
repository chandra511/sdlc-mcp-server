"""UX design: who uses the app (personas), what they see (screens), how they get things done (journeys) and
how it looks (the design system).

The agent driving SDLC Forge proposes these from the requirements and stories; this module stores them,
checks them against the data model, the API (who may call what), the backlog and accessibility rules, writes
the UX documents (``docs/ux/README.md`` and low-fidelity wireframes in ``docs/ux/wireframes.html``) and
gives the frontend packs the screen list and design tokens they generate the app from.

Screen types:

* ``list``      a table of records (sortable, paged)
* ``catalogue`` cards for browsing, with an optional call to action ("Order this") that opens another
  entity's form with this record filled in
* ``board``     cards in columns by state (an enum field, usually the workflow state); workflow actions on
  each card
* ``calendar``  records on a month grid by a date field
* ``dashboard`` figures: counts, totals and counts per state
* ``form``      the create form of an entity, fields in the order given
* ``wizard``    the create form split into steps
"""

from __future__ import annotations

import colorsys
import html
import json
import re
from importlib import resources as pkg_resources
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity, Project, UserStory, UxDesign
from sdlc_forge.services import codegen_python as cg
from sdlc_forge.services import datamodel, sampledata

SCREEN_TYPES = ("list", "catalogue", "board", "calendar", "dashboard", "form", "wizard")
LISTING_TYPES = ("list", "catalogue", "board", "calendar")
WIDGET_KINDS = ("count", "sum", "by_state")
DEVICES = ("desktop", "mobile", "tablet")
VISITOR = "visitor"
RESERVED_ROUTES = {"/", "/login", "/register", "/healthz", "/readyz", "/api"}
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
ROUTE_RE = re.compile(r"^/[a-z0-9][a-z0-9-]{0,40}$")
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
NUMERIC = ("integer", "bigint", "float", "decimal")

FONTS = {
    "system": 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    "humanist": '"Segoe UI", Candara, "Gill Sans", "Trebuchet MS", sans-serif',
    "serif": 'Georgia, Cambria, "Times New Roman", serif',
    "rounded": 'ui-rounded, "SF Pro Rounded", "Nunito", system-ui, sans-serif',
    "mono": 'ui-monospace, "Cascadia Code", Menlo, Consolas, monospace',
}
RADII = {"none": "0px", "small": "4px", "medium": "8px", "large": "14px"}
DENSITY = {
    "compact": ("6px", "10px", "12px"),
    "comfortable": ("8px", "14px", "20px"),
    "spacious": ("10px", "18px", "28px"),
}
DEFAULT_THEME = {
    "brand": "#2952cc",
    "accent": None,
    "font": "system",
    "radius": "medium",
    "density": "comfortable",
    "mode": "auto",
}
AA = 4.5  # WCAG 2.2 AA contrast for normal text


def _issue(severity: str, rule: str, where: str, message: str) -> dict[str, Any]:
    return {"severity": severity, "rule": rule, "where": where, "message": message}


def kebab(name: str) -> str:
    return name.replace("_", "-")


def humanize(name: str) -> str:
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).replace("_", " ").replace("-", " ").split()
    text = " ".join(words).lower()
    return text[:1].upper() + text[1:]


# ---- storage -------------------------------------------------------------------------------------


def _row(s: Session, p: Project, *, create: bool = False) -> UxDesign | None:
    row = s.scalar(select(UxDesign).where(UxDesign.project_id == p.id))
    if row is None and create:
        row = UxDesign(project_id=p.id, personas=[], screens=[], journeys=[], theme={})
        s.add(row)
        s.flush()
    return row


def get(s: Session, p: Project) -> dict[str, Any]:
    row = _row(s, p)
    return {
        "personas": list(row.personas) if row else [],
        "screens": list(row.screens) if row else [],
        "journeys": list(row.journeys) if row else [],
        "theme": theme_settings(row.theme if row else {}),
    }


def _merge(
    current: list[dict[str, Any]], new: list[dict[str, Any]], replace: bool
) -> tuple[list[Any], dict[str, list[str]]]:
    if replace:
        old = {i["name"] for i in current}
        names = [i["name"] for i in new]
        return list(new), {
            "created": [n for n in names if n not in old],
            "updated": [n for n in names if n in old],
            "removed": sorted(old - set(names)),
        }
    by_name = {i["name"]: i for i in current}
    created: list[str] = []
    updated: list[str] = []
    for item in new:
        (updated if item["name"] in by_name else created).append(item["name"])
        by_name[item["name"]] = item
    order = [i["name"] for i in current] + [n for n in created if n not in {i["name"] for i in current}]
    return [by_name[n] for n in order], {"created": created, "updated": updated, "removed": []}


def _names(items: list[dict[str, Any]], kind: str) -> None:
    seen: set[str] = set()
    for i in items:
        name = str(i.get("name", ""))
        if not NAME_RE.match(name):
            raise SDLCError(f"{kind} name {name!r} must be snake_case, e.g. 'kitchen_board'")
        if name in seen:
            raise SDLCError(f"{kind} {name!r} is listed twice")
        seen.add(name)


def _list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def norm_persona(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(p["name"]).strip(),
        "title": str(p.get("title") or "").strip() or humanize(str(p["name"])),
        "role": str(p.get("role") or VISITOR).strip(),
        "description": str(p.get("description") or "").strip(),
        "goals": _list(p.get("goals")),
        "frustrations": _list(p.get("frustrations")),
        "devices": _list(p.get("devices")) or ["desktop"],
    }


def norm_screen(sc: dict[str, Any]) -> dict[str, Any]:
    name = str(sc["name"]).strip()
    out: dict[str, Any] = {
        "name": name,
        "title": str(sc.get("title") or "").strip() or humanize(name),
        "type": str(sc.get("type") or "list").strip(),
        "entity": str(sc.get("entity") or "").strip() or None,
        "route": str(sc.get("route") or "").strip() or "/" + kebab(name),
        "roles": _list(sc.get("roles")),
        "nav": bool(sc.get("nav", True)),
        "description": str(sc.get("description") or "").strip(),
        "stories": _list(sc.get("stories")),
        "fields": _list(sc.get("fields")),
    }
    if sc.get("group_by"):
        out["group_by"] = str(sc["group_by"])
    if sc.get("date_field"):
        out["date_field"] = str(sc["date_field"])
    if sc.get("widgets"):
        out["widgets"] = [
            {
                "title": str(w.get("title") or "").strip(),
                "entity": str(w.get("entity") or out["entity"] or "").strip(),
                "kind": str(w.get("kind") or "count").strip(),
                "field": str(w["field"]).strip() if w.get("field") else None,
            }
            for w in sc["widgets"]
        ]
    if sc.get("steps"):
        out["steps"] = [
            {"title": str(st.get("title") or f"Step {i + 1}").strip(), "fields": _list(st.get("fields"))}
            for i, st in enumerate(sc["steps"])
        ]
    if sc.get("action"):
        a = sc["action"]
        out["action"] = {
            "label": str(a.get("label") or "").strip(),
            "entity": str(a.get("entity") or "").strip(),
            "relation": str(a["relation"]).strip() if a.get("relation") else None,
        }
    return out


def norm_journey(j: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(j["name"]).strip(),
        "title": str(j.get("title") or "").strip() or humanize(str(j["name"])),
        "persona": str(j.get("persona") or "").strip(),
        "goal": str(j.get("goal") or "").strip(),
        "stories": _list(j.get("stories")),
        "steps": [
            {"screen": str(st.get("screen") or "").strip(), "action": str(st.get("action") or "").strip()}
            for st in j.get("steps") or []
        ],
    }


def define(s: Session, p: Project, kind: str, items: list[dict[str, Any]], replace: bool) -> dict[str, Any]:
    norm = {"personas": norm_persona, "screens": norm_screen, "journeys": norm_journey}[kind]
    _names(items, kind[:-1])
    clean = [norm(i) for i in items]
    row = _row(s, p, create=True)
    assert row is not None
    merged, changes = _merge(list(getattr(row, kind)), clean, replace)
    setattr(row, kind, merged)
    s.flush()
    return {**changes, "review": review(s, p)}


def remove(s: Session, p: Project, kind: str, name: str) -> dict[str, Any]:
    row = _row(s, p)
    items = list(getattr(row, kind)) if row else []
    if not any(i["name"] == name for i in items):
        raise SDLCError(f"no {kind[:-1]} named {name!r}")
    assert row is not None
    setattr(row, kind, [i for i in items if i["name"] != name])
    s.flush()
    return {"removed": name, "review": review(s, p)}


# ---- design system -------------------------------------------------------------------------------


def theme_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    return {**DEFAULT_THEME, **{k: v for k, v in (raw or {}).items() if v is not None}}


def _rgb(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16) / 255, int(h[2:4], 16) / 255, int(h[4:6], 16) / 255


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{round(max(0.0, min(1.0, c)) * 255):02x}" for c in rgb)


def luminance(hex_color: str) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(c) for c in _rgb(hex_color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return round((la + 0.05) / (lb + 0.05), 2)


def _shift(hex_color: str, lightness: float) -> str:
    h, _, s = colorsys.rgb_to_hls(*_rgb(hex_color))
    return _hex(colorsys.hls_to_rgb(h, max(0.0, min(1.0, lightness)), s))


def _readable(color: str, *backgrounds: str, darker: bool) -> str:
    """``color`` made darker (or lighter) until it reaches AA contrast on every one of ``backgrounds``."""
    h, light, s = colorsys.rgb_to_hls(*_rgb(color))
    candidate = color
    for _ in range(40):
        if min(contrast(candidate, b) for b in backgrounds) >= AA:
            return candidate
        light = light - 0.025 if darker else light + 0.025
        candidate = _hex(colorsys.hls_to_rgb(h, max(0.0, min(1.0, light)), s))
    return candidate


def _on(color: str) -> str:
    """Text colour for a filled button: white or near-black, whichever reads better."""
    return "#ffffff" if contrast("#ffffff", color) >= contrast("#111318", color) else "#111318"


def palette(theme: dict[str, Any]) -> dict[str, dict[str, str]]:
    brand = theme["brand"]
    accent = theme.get("accent") or brand
    light = {
        "bg": "#f7f7f8",
        "surface": "#ffffff",
        "text": "#1c1d21",
        "muted": "#5c5f6a",
        "border": "#d9dbe1",
        "danger": "#b3261e",
        "success": "#1e7b34",
        "focus": "#ffbf47",
    }
    light["primary"] = _readable(brand, light["surface"], light["bg"], darker=True)
    light["primary-text"] = _on(light["primary"])
    light["accent"] = _readable(accent, light["surface"], light["bg"], darker=True)
    dark = {
        "bg": "#141519",
        "surface": "#1d1f24",
        "text": "#e8e9ed",
        "muted": "#a3a6b1",
        "border": "#353841",
        "danger": "#ff8a80",
        "success": "#7bd88f",
        "focus": "#ffbf47",
    }
    dark["primary"] = _readable(_shift(brand, 0.68), dark["surface"], dark["bg"], darker=False)
    dark["primary-text"] = _on(dark["primary"])
    dark["accent"] = _readable(_shift(accent, 0.68), dark["surface"], dark["bg"], darker=False)
    return {"light": light, "dark": dark}


CONTRAST_PAIRS = (
    ("text", "bg", "body text"),
    ("text", "surface", "text on cards"),
    ("muted", "surface", "secondary text"),
    ("primary", "surface", "links"),
    ("primary", "bg", "links and badges on the page"),
    ("primary-text", "primary", "primary buttons"),
    ("danger", "surface", "errors"),
    ("success", "bg", "status badges"),
    ("accent", "surface", "accent text"),
)


def contrast_report(pal: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    out = []
    for mode, colors in pal.items():
        for fg, bg, use in CONTRAST_PAIRS:
            ratio = contrast(colors[fg], colors[bg])
            out.append(
                {
                    "mode": mode,
                    "use": use,
                    "fg": colors[fg],
                    "bg": colors[bg],
                    "ratio": ratio,
                    "aa": ratio >= AA,
                }
            )
    return out


def set_theme(s: Session, p: Project, settings: dict[str, Any]) -> dict[str, Any]:
    theme = theme_settings({**(_row(s, p).theme if _row(s, p) else {}), **settings})  # type: ignore[union-attr]
    for key in ("brand", "accent"):
        if theme.get(key) and not HEX_RE.match(str(theme[key])):
            raise SDLCError(f"{key} must be a colour like #2952cc")
    if theme["radius"] not in RADII:
        raise SDLCError(f"radius must be one of {', '.join(RADII)}")
    if theme["density"] not in DENSITY:
        raise SDLCError(f"density must be one of {', '.join(DENSITY)}")
    if theme["mode"] not in ("auto", "light", "dark"):
        raise SDLCError("mode must be auto, light or dark")
    row = _row(s, p, create=True)
    assert row is not None
    row.theme = {k: theme[k] for k in DEFAULT_THEME}
    s.flush()
    pal = palette(theme)
    adjusted = [
        f"{mode} primary {theme['brand']} -> {pal[mode]['primary']} for AA contrast"
        for mode in ("light",)
        if pal[mode]["primary"].lower() != theme["brand"].lower()
    ]
    return {"theme": row.theme, "tokens": pal, "contrast": contrast_report(pal), "adjusted": adjusted}


def theme_css(raw: dict[str, Any] | None) -> str:
    theme = theme_settings(raw)
    pal = palette(theme)
    gap, pad, section = DENSITY[theme["density"]]

    def block(colors: dict[str, str]) -> str:
        return "".join(f"  --{k}: {v};\n" for k, v in colors.items())

    shared = (
        f"  --radius: {RADII[theme['radius']]};\n  --gap: {gap};\n  --pad: {pad};\n  --section: {section};\n"
        f"  --font: {FONTS.get(theme['font'], theme['font'])};\n"
    )
    head = "/* Generated by SDLC Forge from the design system (ux_design_system_set). */\n"
    if theme["mode"] == "light":
        return head + ":root {\n  color-scheme: light;\n" + shared + block(pal["light"]) + "}\n"
    if theme["mode"] == "dark":
        return head + ":root {\n  color-scheme: dark;\n" + shared + block(pal["dark"]) + "}\n"
    return (
        head
        + ":root {\n  color-scheme: light dark;\n"
        + shared
        + block(pal["light"])
        + "}\n\n@media (prefers-color-scheme: dark) {\n  :root {\n"
        + "".join("  " + line + "\n" for line in block(pal["dark"]).splitlines())
        + "  }\n}\n"
    )


# ---- validation ----------------------------------------------------------------------------------


class _Ctx:
    """What the UX design is checked against: entities, their columns, the API and the roles."""

    def __init__(self, s: Session, p: Project) -> None:
        from sdlc_forge.services import backend as be

        self.entities = list(s.scalars(select(DataEntity).where(DataEntity.project_id == p.id)))
        self.by_name = {e.name: e for e in self.entities}
        self.endpoints = list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == p.id)))
        self.auth = be.backend_state(p).get("auth") == "jwt" or any(
            e.roles or e.auth_required for e in self.endpoints
        )
        self.crud = cg.classify(self.endpoints, self.entities, True).crud
        user = self.by_name.get("User")
        role = next((f for f in user.fields if f["name"] == "role"), None) if user else None
        self.roles = list(role.get("enum_values") or []) if role else []
        self.stories = {st.key: st for st in s.scalars(select(UserStory).where(UserStory.project_id == p.id))}
        self.entity_routes = {"/" + e.table_name.replace("_", "-") for e in self.entities}

    def columns(self, entity: str) -> dict[str, dict[str, Any]]:
        ent = self.by_name[entity]
        return {
            c["name"]: c for c in datamodel.columns(ent, self.by_name) if not datamodel.is_secret(c["name"])
        }

    def may(self, entity: str, op: str, role: str) -> bool:
        routes = self.crud.get(entity)
        ep = getattr(routes, op, None) if routes else None
        if ep is None:
            return False
        if role == VISITOR:
            return not ep.roles and not ep.auth_required
        return not ep.roles or role in ep.roles

    def known_role(self, role: str) -> bool:
        return role == VISITOR or not self.roles or role in self.roles

    def screen_roles(self, sc: dict[str, Any]) -> list[str]:
        """Who the screen is for: its roles, or everyone the API lets use it."""
        if sc["roles"]:
            return list(sc["roles"])
        everyone = [*(self.roles or ["user"]), VISITOR]
        op = "create" if sc["type"] in ("form", "wizard") else "list"
        entity = sc.get("entity")
        if sc["type"] == "dashboard":
            ents = {w["entity"] for w in sc.get("widgets") or []}
            return [
                r for r in everyone if ents and all(self.may(e, "list", r) for e in ents if e in self.by_name)
            ]
        if not entity or entity not in self.by_name:
            return everyone
        return [r for r in everyone if self.may(entity, op, r)]


def _check_screen(ctx: _Ctx, sc: dict[str, Any], routes: dict[str, str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    where = f"screen {sc['name']}"
    kind = sc["type"]
    if kind not in SCREEN_TYPES:
        return [_issue("error", "screen-type", where, f"type must be one of {', '.join(SCREEN_TYPES)}")]
    route = sc["route"]
    if not ROUTE_RE.match(route):
        out.append(
            _issue("error", "screen-route", where, "route must be one path segment like /kitchen-board")
        )
    elif route in RESERVED_ROUTES or route in ctx.entity_routes:
        out.append(_issue("error", "screen-route", where, f"{route} is already used by the app"))
    elif route in routes:
        out.append(
            _issue("error", "screen-route", where, f"{route} is also the route of screen {routes[route]}")
        )
    routes.setdefault(route, sc["name"])
    for role in sc["roles"]:
        if not ctx.known_role(role):
            out.append(
                _issue("error", "unknown-role", where, f"role {role!r} is not one of {', '.join(ctx.roles)}")
            )
    for key in sc["stories"]:
        if key not in ctx.stories:
            out.append(_issue("error", "unknown-story", where, f"story {key} does not exist"))
    if kind == "dashboard":
        if not sc.get("widgets"):
            out.append(_issue("error", "dashboard-widgets", where, "a dashboard needs widgets"))
        for w in sc.get("widgets") or []:
            out += _check_widget(ctx, where, w)
        return out
    entity = sc.get("entity")
    if not entity or entity not in ctx.by_name:
        return [*out, _issue("error", "screen-entity", where, f"entity {entity!r} is not in the data model")]
    cols = ctx.columns(entity)
    routes_of = ctx.crud.get(entity)
    need = "create" if kind in ("form", "wizard") else "list"
    if routes_of is None or getattr(routes_of, need) is None:
        out.append(
            _issue("error", "screen-api", where, f"{entity} has no {need} endpoint (api_crud_design adds it)")
        )
        return out
    for role in sc["roles"]:
        if ctx.known_role(role) and not ctx.may(entity, need, role):
            out.append(
                _issue(
                    "error",
                    "screen-access",
                    where,
                    f"role {role!r} is not allowed to {need} {entity} by the API; "
                    "change the screen's roles or the endpoint's roles",
                )
            )
    if not ctx.screen_roles(sc):
        out.append(_issue("warning", "screen-unreachable", where, "no role may use this screen"))
    for f in sc["fields"]:
        if f not in cols:
            out.append(_issue("error", "unknown-field", where, f"{entity} has no field {f!r}"))
    if kind == "board":
        group = sc.get("group_by") or ((ctx.by_name[entity].rules or {}).get("workflow") or {}).get("field")
        if not group:
            out.append(
                _issue("error", "board-group", where, "a board needs group_by (an enum field) or a workflow")
            )
        elif group not in cols or cols[group]["type"] != "enum":
            out.append(
                _issue("error", "board-group", where, f"group_by {group!r} must be an enum field of {entity}")
            )
    if kind == "calendar":
        date = sc.get("date_field")
        if not date or date not in cols or cols[date]["type"] not in ("date", "datetime"):
            out.append(
                _issue(
                    "error",
                    "calendar-date",
                    where,
                    f"date_field must be a date or datetime field of {entity}",
                )
            )
    if kind in ("form", "wizard"):
        writable = {n for n, c in cols.items() if datamodel.is_writable(c, "create")}
        writable |= {
            datamodel.m2m_ids_field(r) for r in datamodel.m2m_relations(ctx.by_name[entity], ctx.by_name)
        }
        listed = (
            [f for st in sc.get("steps") or [] for f in st["fields"]] if kind == "wizard" else sc["fields"]
        )
        if kind == "wizard" and len(sc.get("steps") or []) < 2:
            out.append(_issue("error", "wizard-steps", where, "a wizard needs at least two steps"))
        for f in listed:
            if f in cols and f not in writable:
                out.append(
                    _issue("error", "field-not-writable", where, f"{f} is set by the server, not in forms")
                )
            elif f not in cols and f not in writable:
                out.append(_issue("error", "unknown-field", where, f"{entity} has no field {f!r}"))
        required = {
            n
            for n, c in cols.items()
            if n in writable
            and not c.get("nullable")
            and c.get("default") is None
            and not c.get("foreign_key")
        }
        if listed:
            missing = sorted(required - set(listed))
            if missing:
                out.append(
                    _issue(
                        "error",
                        "form-missing-required",
                        where,
                        f"required fields not on the form: {', '.join(missing)}",
                    )
                )
    if kind == "catalogue" and sc.get("action"):
        out += _check_action(ctx, where, entity, sc["action"])
    return out


def _check_widget(ctx: _Ctx, where: str, w: dict[str, Any]) -> list[dict[str, Any]]:
    entity = w["entity"]
    if entity not in ctx.by_name:
        return [
            _issue(
                "error",
                "widget-entity",
                where,
                f"widget {w['title'] or w['kind']}: unknown entity {entity!r}",
            )
        ]
    if ctx.crud.get(entity) is None or ctx.crud[entity].list is None:
        return [_issue("error", "widget-api", where, f"{entity} has no list endpoint")]
    if w["kind"] not in WIDGET_KINDS:
        return [
            _issue("error", "widget-kind", where, f"widget kind must be one of {', '.join(WIDGET_KINDS)}")
        ]
    cols = ctx.columns(entity)
    if w["kind"] == "sum" and (not w["field"] or cols.get(w["field"], {}).get("type") not in NUMERIC):
        return [_issue("error", "widget-field", where, f"a sum widget needs a number field of {entity}")]
    if w["kind"] == "by_state":
        field = w["field"] or ((ctx.by_name[entity].rules or {}).get("workflow") or {}).get("field")
        if not field or cols.get(field, {}).get("type") != "enum":
            return [
                _issue("error", "widget-field", where, f"a by_state widget needs an enum field of {entity}")
            ]
    return []


def _check_action(ctx: _Ctx, where: str, entity: str, action: dict[str, Any]) -> list[dict[str, Any]]:
    target = action["entity"]
    if target not in ctx.by_name:
        return [_issue("error", "action-entity", where, f"action entity {target!r} is not in the data model")]
    if ctx.crud.get(target) is None or ctx.crud[target].create is None:
        return [_issue("error", "action-api", where, f"{target} has no create endpoint")]
    rels = [
        r
        for r in ctx.by_name[target].relations
        if r.get("kind", "many_to_one") == "many_to_one" and r["target"] == entity
    ]
    if action.get("relation") and action["relation"] not in {r["name"] for r in rels}:
        return [
            _issue(
                "error",
                "action-relation",
                where,
                f"{target} has no relation {action['relation']!r} to {entity}",
            )
        ]
    if not rels:
        return [
            _issue("error", "action-relation", where, f"{target} has no many_to_one relation to {entity}")
        ]
    return []


def action_field(ctx: _Ctx, entity: str, action: dict[str, Any]) -> str | None:
    rels = [
        r
        for r in ctx.by_name[action["entity"]].relations
        if r.get("kind", "many_to_one") == "many_to_one" and r["target"] == entity
    ]
    rel = next((r for r in rels if r["name"] == action.get("relation")), rels[0] if rels else None)
    return f"{rel['name']}_id" if rel else None


def review(s: Session, p: Project) -> dict[str, Any]:
    """Check personas, screens, journeys and the design system against the design and the backlog."""
    ctx = _Ctx(s, p)
    data = get(s, p)
    issues: list[dict[str, Any]] = []
    personas = {x["name"]: x for x in data["personas"]}
    screens = {x["name"]: x for x in data["screens"]}
    for x in data["personas"]:
        where = f"persona {x['name']}"
        if not ctx.known_role(x["role"]):
            issues.append(
                _issue(
                    "error", "unknown-role", where, f"role {x['role']!r} is not one of {', '.join(ctx.roles)}"
                )
            )
        if not x["goals"]:
            issues.append(_issue("warning", "persona-goals", where, "say what this persona wants to achieve"))
        for d in x["devices"]:
            if d not in DEVICES:
                issues.append(
                    _issue("error", "persona-device", where, f"device must be one of {', '.join(DEVICES)}")
                )
    routes: dict[str, str] = {}
    for sc in data["screens"]:
        issues += _check_screen(ctx, sc, routes)
    covered = {k for sc in data["screens"] for k in sc["stories"]} | {
        k for j in data["journeys"] for k in j["stories"]
    }
    journeyed = {j["persona"] for j in data["journeys"]}
    used_screens = {st["screen"] for j in data["journeys"] for st in j["steps"]}
    for j in data["journeys"]:
        where = f"journey {j['name']}"
        persona = personas.get(j["persona"])
        if persona is None:
            issues.append(
                _issue("error", "journey-persona", where, f"persona {j['persona']!r} does not exist")
            )
        if not j["steps"]:
            issues.append(_issue("error", "journey-steps", where, "a journey needs steps"))
        for key in j["stories"]:
            if key not in ctx.stories:
                issues.append(_issue("error", "unknown-story", where, f"story {key} does not exist"))
        for st in j["steps"]:
            sc = screens.get(st["screen"])
            if sc is None and st["screen"] not in ("login", "register", "home", "detail"):
                issues.append(
                    _issue("error", "journey-screen", where, f"screen {st['screen']!r} does not exist")
                )
            elif sc is not None and persona is not None and persona["role"] not in ctx.screen_roles(sc):
                issues.append(
                    _issue(
                        "error",
                        "journey-access",
                        where,
                        f"{persona['name']} ({persona['role']}) cannot use screen {sc['name']}",
                    )
                )
    if data["screens"] or data["personas"]:
        for st in ctx.stories.values():
            if st.priority == "must" and st.key not in covered:
                issues.append(
                    _issue(
                        "warning",
                        "story-without-screen",
                        st.key,
                        f"must-have story {st.key} is on no screen or journey",
                    )
                )
        for name in personas:
            if name not in journeyed:
                issues.append(
                    _issue(
                        "warning", "persona-without-journey", f"persona {name}", "give this persona a journey"
                    )
                )
        for sc in data["screens"]:
            if not sc["nav"] and sc["name"] not in used_screens:
                issues.append(
                    _issue(
                        "info", "screen-hidden", f"screen {sc['name']}", "not in the navigation or a journey"
                    )
                )
    for item in contrast_report(palette(data["theme"])):
        if not item["aa"]:
            issues.append(
                _issue(
                    "error",
                    "contrast",
                    f"theme ({item['mode']})",
                    f"{item['use']}: {item['fg']} on {item['bg']} is {item['ratio']}:1 (needs {AA}:1)",
                )
            )
    for ent in ctx.entities:
        for c in ctx.columns(ent.name).values():
            if (
                c["type"] in ("string", "text")
                and not c.get("foreign_key")
                and sampledata.samples(c, ent.name) is None
                and not c.get("example")
            ):
                issues.append(
                    _issue(
                        "info",
                        "generic-sample-data",
                        f"{ent.name}.{c['name']}",
                        "demo data will read like 'name-1'; give the field realistic examples",
                    )
                )
    counts = {sev: sum(1 for i in issues if i["severity"] == sev) for sev in ("error", "warning", "info")}
    return {
        "valid": counts["error"] == 0,
        "counts": counts,
        "personas": len(data["personas"]),
        "screens": len(data["screens"]),
        "journeys": len(data["journeys"]),
        "issues": issues,
    }


# ---- frontend metadata ---------------------------------------------------------------------------


def screens_meta(s: Session, p: Project) -> dict[str, Any]:
    """src/screens.meta.json for the frontend packs: the screens, who sees them, each role's home screen."""
    data = get(s, p)
    if not data["screens"]:
        return {"screens": [], "home": {}}
    ctx = _Ctx(s, p)
    out = []
    for sc in data["screens"]:
        item: dict[str, Any] = {
            "name": sc["name"],
            "title": sc["title"],
            "type": sc["type"],
            "route": sc["route"],
            "roles": ctx.screen_roles(sc),
            "nav": sc["nav"],
            "description": sc["description"],
        }
        if sc.get("entity"):
            item["entity"] = sc["entity"]
        if sc["fields"]:
            item["fields"] = sc["fields"]
        entity = sc.get("entity")
        wf = ((ctx.by_name[entity].rules or {}).get("workflow") or {}) if entity in ctx.by_name else {}
        if sc["type"] == "board":
            item["groupBy"] = sc.get("group_by") or wf.get("field")
            cols = ctx.columns(entity) if entity in ctx.by_name else {}
            item["columns"] = list(cols.get(item["groupBy"] or "", {}).get("enum_values") or [])
        if sc["type"] == "calendar":
            item["dateField"] = sc.get("date_field")
        if sc["type"] == "dashboard":
            widgets = []
            for w in sc.get("widgets") or []:
                rules = (ctx.by_name[w["entity"]].rules or {}) if w["entity"] in ctx.by_name else {}
                field = w["field"] or (
                    (rules.get("workflow") or {}).get("field") if w["kind"] == "by_state" else None
                )
                widgets.append(
                    {
                        "title": w["title"] or _widget_title(w["kind"], w["entity"], field),
                        "entity": w["entity"],
                        "kind": w["kind"],
                        **({"field": field} if field else {}),
                    }
                )
            item["widgets"] = widgets
        if sc["type"] == "wizard":
            item["steps"] = sc.get("steps") or []
        if sc["type"] == "catalogue" and sc.get("action") and entity in ctx.by_name:
            a = sc["action"]
            target = ctx.by_name.get(a["entity"])
            item["action"] = {
                "label": a["label"] or f"New {humanize(a['entity']).lower()}",
                "entity": a["entity"],
                "field": action_field(ctx, entity, a) if target else None,
            }
        out.append(item)
    home = {}
    for role in [*(ctx.roles or ["user"]), VISITOR]:
        first = next(
            (x for x in out if x["type"] == "dashboard" and role in x["roles"]),
            next((x for x in out if x["nav"] and role in x["roles"]), None),
        )
        if first:
            home[role] = first["route"]
    return {"screens": out, "home": home}


def _widget_title(kind: str, entity: str, field: str | None) -> str:
    plural = humanize(entity).lower() + "s"
    if kind == "sum" and field:
        return f"Total {humanize(field).lower()}"
    if kind == "by_state":
        return f"{humanize(entity)}s by {humanize(field or 'state').lower()}"
    return f"All {plural}"


# ---- documents -----------------------------------------------------------------------------------


def _data_of(sc: dict[str, Any]) -> str:
    return str(sc.get("entity") or ", ".join(sorted({w["entity"] for w in sc.get("widgets") or []})))


def _mermaid_text(text: str) -> str:
    return re.sub(r"[:;#\n]", " ", text).strip() or "-"


def document(s: Session, workspace: Workspace, p: Project) -> dict[str, Any]:
    """Write docs/ux/README.md (personas, journeys, screens, design system) and docs/ux/wireframes.html."""
    data = get(s, p)
    rev = review(s, p)
    ctx = _Ctx(s, p)
    pal = palette(data["theme"])
    lines = [
        f"# UX design: {p.name}",
        "",
        "Generated by SDLC Forge from the UX design (ux_* tools).",
        "Wireframes: [wireframes.html](wireframes.html).",
        "",
        "## Personas",
        "",
    ]
    if not data["personas"]:
        lines.append("_None yet._")
    for x in data["personas"]:
        lines += [
            f"### {x['title']} ({x['role']})",
            "",
            *([x["description"], ""] if x["description"] else []),
            f"- **Goals:** {'; '.join(x['goals']) or '-'}",
            f"- **Frustrations:** {'; '.join(x['frustrations']) or '-'}",
            f"- **Devices:** {', '.join(x['devices'])}",
            "",
        ]
    lines += ["## Journeys", ""]
    if not data["journeys"]:
        lines.append("_None yet._")
    screen_titles = {x["name"]: x["title"] for x in data["screens"]}
    persona_titles = {x["name"]: x["title"] for x in data["personas"]}
    for j in data["journeys"]:
        lines += [
            f"### {j['title']}",
            "",
            f"{persona_titles.get(j['persona'], j['persona'])}: {j['goal']}"
            + (f" (stories: {', '.join(j['stories'])})" if j["stories"] else ""),
            "",
            "```mermaid",
            "journey",
            f"    title {_mermaid_text(j['title'])}",
            f"    section {_mermaid_text(persona_titles.get(j['persona'], j['persona']))}",
        ]
        lines += [
            "      "
            + _mermaid_text(st["action"] or screen_titles.get(st["screen"], st["screen"]))
            + f": 5: {_mermaid_text(persona_titles.get(j['persona'], j['persona']).split(',')[0])}"
            for st in j["steps"]
        ]
        lines += ["```", ""]
    lines += [
        "## Screens",
        "",
        "| Screen | Type | Route | Data | For | Stories |",
        "|---|---|---|---|---|---|",
    ]
    for sc in data["screens"]:
        lines.append(
            f"| {sc['title']} | {sc['type']} | `{sc['route']}` | {_data_of(sc)} "
            f"| {', '.join(ctx.screen_roles(sc))} | {', '.join(sc['stories']) or '-'} |"
        )
    lines += [
        "",
        "## Design system",
        "",
        f"Brand {data['theme']['brand']}, font {data['theme']['font']}, corners {data['theme']['radius']}, "
        f"density {data['theme']['density']}, colour mode {data['theme']['mode']}.",
        "",
        "| Mode | Use | Colours | Contrast | WCAG AA |",
        "|---|---|---|---|---|",
    ]
    for item in contrast_report(pal):
        lines.append(
            f"| {item['mode']} | {item['use']} | {item['fg']} on {item['bg']} | {item['ratio']}:1 "
            f"| {'pass' if item['aa'] else 'FAIL'} |"
        )
    lines += [
        "",
        "## Review",
        "",
        f"{rev['counts']['error']} errors, {rev['counts']['warning']} warnings.",
        "",
    ]
    lines += [
        f"- **{i['severity']}** {i['where']}: {i['message']}"
        for i in rev["issues"]
        if i["severity"] != "info"
    ]
    root = workspace.project_path(p.slug, "docs/ux")
    readme = root / "README.md"
    wires = root / "wireframes.html"
    workspace.write_text(readme, "\n".join(lines).rstrip() + "\n")
    workspace.write_text(wires, wireframes_html(ctx, p, data, pal))
    return {"readme": workspace.relative(readme), "wireframes": workspace.relative(wires)}


def _samples_for(ctx: _Ctx, entity: str, field: str, n: int) -> list[str]:
    cols = ctx.columns(entity)
    c = cols.get(field)
    if c is None:
        return ["…"] * n
    if c["type"] == "enum":
        vals = c.get("enum_values") or ["…"]
        return [str(vals[i % len(vals)]) for i in range(n)]
    if c["type"] == "boolean":
        return ["Yes", "No"] * n
    if c["type"] in ("date", "datetime"):
        return [f"2026-0{1 + i % 9}-1{i % 9}" for i in range(n)]
    if c.get("foreign_key"):
        rel = next((r for r in ctx.by_name[entity].relations if f"{r['name']}_id" == field), None)
        if rel and rel["target"] in ctx.by_name:
            target = ctx.columns(rel["target"])
            title = next(
                (
                    k
                    for k, v in target.items()
                    if v["type"] in ("string", "email") and not v.get("foreign_key")
                ),
                None,
            )
            if title:
                return _samples_for(ctx, rel["target"], title, n)
    values = sampledata.samples(c, entity) or (
        [c["example"]] if c.get("example") is not None else [humanize(field)]
    )
    return [str(values[i % len(values)]) for i in range(n)]


def _fields_of(ctx: _Ctx, sc: dict[str, Any]) -> list[str]:
    if sc["fields"]:
        return list(sc["fields"])
    cols = ctx.columns(sc["entity"])
    return [n for n, c in cols.items() if not c.get("generated") and c["type"] not in ("text", "json")][:4]


WIREFRAME_CSS = (
    pkg_resources.files("sdlc_forge")
    .joinpath("templates", "_ux", "wireframes.css")
    .read_text(encoding="utf-8")
)


def wireframes_html(ctx: _Ctx, p: Project, data: dict[str, Any], pal: dict[str, dict[str, str]]) -> str:
    """Low-fidelity wireframes of every screen, filled with realistic sample values (static HTML)."""
    e = html.escape
    light = pal["light"]
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>Wireframes: {e(p.name)}</title>",
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<style>",
        f":root{{--primary:{light['primary']};--on:{light['primary-text']};--border:#c9ccd3;--muted:#5c5f6a}}",
        WIREFRAME_CSS,
        "</style></head><body>",
        f'<header class="top"><strong>{e(p.name)}</strong> - wireframes (low fidelity, sample data)</header>',
        "<main>",
    ]
    if not data["screens"]:
        parts.append('<p class="frame">No screens designed yet (ux_screens_define).</p>')
    for sc in data["screens"]:
        roles = ", ".join(ctx.screen_roles(sc)) or "nobody"
        parts.append(f'<section class="frame" aria-label="{e(sc["title"])}">')
        parts.append(f"<h2>{e(sc['title'])}</h2>")
        parts.append(
            f'<p class="meta">{e(sc["type"])} · {e(sc["route"])} · for {e(roles)}'
            + (f" · stories {e(', '.join(sc['stories']))}" if sc["stories"] else "")
            + "</p>"
        )
        if sc["description"]:
            parts.append(f"<p>{e(sc['description'])}</p>")
        try:
            parts.append(_wire_body(ctx, sc))
        except (KeyError, TypeError, IndexError):
            parts.append('<p class="meta">(fix the review errors of this screen to draw it)</p>')
        parts.append("</section>")
    parts += ["</main></body></html>", ""]
    return "\n".join(parts)


def _wire_body(ctx: _Ctx, sc: dict[str, Any]) -> str:
    e = html.escape
    kind = sc["type"]
    if kind == "dashboard":
        tiles = []
        for w in sc.get("widgets") or []:
            title = w["title"] or _widget_title(w["kind"], w["entity"], w.get("field"))
            figure = "€ 1,240.50" if w["kind"] == "sum" else "42"
            if w["kind"] == "by_state":
                cols = ctx.columns(w["entity"])
                field = w["field"] or ((ctx.by_name[w["entity"]].rules or {}).get("workflow") or {}).get(
                    "field"
                )
                states = cols.get(field or "", {}).get("enum_values") or []
                figure = " · ".join(f"{st} {3 + i}" for i, st in enumerate(states[:5]))
                tiles.append(f'<div class="tile">{e(title)}<p>{e(figure)}</p></div>')
                continue
            tiles.append(f'<div class="tile">{e(title)}<b>{e(figure)}</b></div>')
        return '<div class="tiles">' + "".join(tiles) + "</div>"
    entity = sc["entity"]
    fields = _fields_of(ctx, sc)
    cols = ctx.columns(entity)
    labels = [cols[f].get("label") or humanize(f.removesuffix("_id")) for f in fields if f in cols]
    fields = [f for f in fields if f in cols]
    head = (
        f'<div class="bar"><strong>{e(humanize(entity))}s</strong>'
        f'<span class="btn">New {e(humanize(entity).lower())}</span></div>'
    )
    if kind == "list":
        vals = {f: _samples_for(ctx, entity, f, 4) for f in fields}
        rows = "".join(
            "<tr>" + "".join(f"<td>{e(vals[f][i])}</td>" for f in fields) + "</tr>" for i in range(4)
        )
        return (
            head
            + "<table><thead><tr>"
            + "".join(f"<th>{e(lb)}</th>" for lb in labels)
            + "</tr></thead><tbody>"
            + rows
            + "</tbody></table>"
        )
    if kind == "catalogue":
        vals = {f: _samples_for(ctx, entity, f, 6) for f in fields}
        label = (sc.get("action") or {}).get("label") or "View"
        cards = "".join(
            '<div class="card"><div class="img"></div>'
            + "".join(
                f"<div>{'<strong>' if j == 0 else ''}{e(vals[f][i])}{'</strong>' if j == 0 else ''}</div>"
                for j, f in enumerate(fields)
            )
            + f'<p><span class="btn">{e(label)}</span></p></div>'
            for i in range(6)
        )
        return f'<div class="cards">{cards}</div>'
    if kind == "board":
        group = sc.get("group_by") or ((ctx.by_name[entity].rules or {}).get("workflow") or {}).get("field")
        states = cols[str(group)]["enum_values"]
        title_f = fields[0] if fields else "id"
        titles = _samples_for(ctx, entity, title_f, 12)
        columns = "".join(
            f'<div class="col"><h3>{e(st)}</h3>'
            + "".join(
                f'<div class="card">{e(titles[(i * 3 + k) % 12])}</div>'
                for k in range(2 if i % 2 == 0 else 1)
            )
            + "</div>"
            for i, st in enumerate(states)
        )
        return f'<div class="cols">{columns}</div>'
    if kind == "calendar":
        title_f = fields[0] if fields else "id"
        titles = _samples_for(ctx, entity, title_f, 8)
        days = "".join(
            f'<div class="day">{d}'
            + (f'<span class="chip">{e(titles[d % 8])}</span>' if d % 4 == 1 else "")
            + "</div>"
            for d in range(1, 29)
        )
        return (
            '<div class="bar"><span class="btn ghost">&lsaquo;</span><strong>December 2026</strong>'
            '<span class="btn ghost">&rsaquo;</span></div>' + f'<div class="cal">{days}</div>'
        )
    steps = sc.get("steps") or [{"title": "Details", "fields": fields}]
    first = steps[0]
    nav = ""
    if kind == "wizard":
        nav = (
            '<div class="steps">'
            + "".join(
                f'<span class="step{" on" if i == 0 else ""}">{i + 1}. {e(st["title"])}</span>'
                for i, st in enumerate(steps)
            )
            + "</div>"
        )
    inputs = "".join(
        f'<div class="field"><label>{e(cols[f].get("label") or humanize(f.removesuffix("_id")))}</label>'
        f'<span class="input">{e(_samples_for(ctx, entity, f, 1)[0])}</span></div>'
        for f in first["fields"]
        if f in cols
    )
    button = "Next" if kind == "wizard" and len(steps) > 1 else "Create"
    return nav + inputs + f'<span class="btn">{button}</span>'


def as_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2) + "\n"
