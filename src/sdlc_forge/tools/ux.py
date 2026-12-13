"""UX toolset: personas, screens, journeys, the design system, wireframes and the accessibility audit."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from sdlc_forge.services import ux
from sdlc_forge.services.common import get_project
from sdlc_forge.tools.architecture import StrictModel

if TYPE_CHECKING:
    from sdlc_forge.app import App

ScreenType = Literal["list", "catalogue", "board", "calendar", "dashboard", "form", "wizard"]


class PersonaSpec(StrictModel):
    name: str = Field(description="snake_case id, e.g. 'busy_parent'")
    title: str = Field("", description="display name, e.g. 'Maya, busy parent'")
    role: str = Field(
        "visitor", description="the app role this persona signs in with (User.role value), or 'visitor'"
    )
    description: str = ""
    goals: list[str] = Field(default_factory=list, description="what they want to get done")
    frustrations: list[str] = Field(default_factory=list, description="what gets in their way today")
    devices: list[Literal["desktop", "mobile", "tablet"]] = Field(default=["desktop"])


class WidgetSpec(StrictModel):
    title: str = ""
    entity: str = Field("", description="defaults to the screen's entity")
    kind: Literal["count", "sum", "by_state"] = "count"
    field: str | None = Field(None, description="number field for sum; enum field for by_state")


class StepSpec(StrictModel):
    title: str = ""
    fields: list[str] = Field(description="form fields on this step, in order")


class ActionSpec(StrictModel):
    label: str = Field("", description="button text, e.g. 'Order this'")
    entity: str = Field(description="entity whose create form the button opens, e.g. 'Order'")
    relation: str | None = Field(
        None, description="its many_to_one relation to the screen's entity (filled in); default: the first"
    )


class ScreenSpec(StrictModel):
    name: str = Field(description="snake_case id, e.g. 'kitchen_board'")
    title: str = ""
    type: ScreenType = Field(
        description="list (table), catalogue (cards + call to action), board (columns by state), calendar "
        "(month grid by a date), dashboard (figures), form (create form), wizard (create form in steps)"
    )
    entity: str | None = Field(None, description="the data-model entity it shows (not for dashboards)")
    route: str | None = Field(None, description="one path segment, default /<name in kebab-case>")
    roles: list[str] = Field(
        default_factory=list, description="who it is for (default: every role the API lets use it)"
    )
    nav: bool = Field(True, description="shown in the main navigation")
    description: str = ""
    stories: list[str] = Field(default_factory=list, description="story keys it serves (traceability)")
    fields: list[str] = Field(
        default_factory=list, description="fields shown (list columns, card lines) or form fields in order"
    )
    group_by: str | None = Field(None, description="board: enum field for the columns (default: workflow)")
    date_field: str | None = Field(None, description="calendar: the date or datetime field")
    widgets: list[WidgetSpec] = Field(default_factory=list, description="dashboard figures")
    steps: list[StepSpec] = Field(default_factory=list, description="wizard steps")
    action: ActionSpec | None = Field(None, description="catalogue: call to action on each card")


class JourneyStepSpec(StrictModel):
    screen: str = Field(description="screen name, or login / register / home / detail")
    action: str = Field("", description="what the persona does there, e.g. 'picks a loaf'")


class JourneySpec(StrictModel):
    name: str = Field(description="snake_case id, e.g. 'order_for_pickup'")
    title: str = ""
    persona: str
    goal: str = ""
    stories: list[str] = Field(default_factory=list)
    steps: list[JourneyStepSpec] = Field(default_factory=list)


def register(app: App) -> None:
    ts = app.toolsets

    def _define(project: str, kind: str, items: list[dict[str, Any]], replace: bool) -> dict[str, Any]:
        with app.db.session() as s:
            p = get_project(s, project)
            out = ux.define(s, p, kind, items, replace)
            out["documents"] = ux.document(s, app.workspace, p)
            return out

    @ts.tool("ux", title="Define personas", idempotent=True)
    def ux_personas_define(
        project: str, personas: list[PersonaSpec], replace: bool = False
    ) -> dict[str, Any]:
        """Add or update the people who use the app (by name): their app role, goals, frustrations and
        devices. Journeys are written per persona, and screens are checked against the persona's role.
        Returns the UX review and writes docs/ux/."""
        return _define(project, "personas", [x.model_dump() for x in personas], replace)

    @ts.tool("ux", title="Define screens", idempotent=True)
    def ux_screens_define(project: str, screens: list[ScreenSpec], replace: bool = False) -> dict[str, Any]:
        """Add or update the app's screens (by name). Each is checked against the data model and the API:
        the entity must exist and have the endpoint the screen needs, each role must be allowed by the API,
        fields must exist (form fields must be writable and cover the required ones), boards need an enum
        field or workflow, calendars a date field, catalogue actions a relation. frontend_generate builds
        them; without screens the app shows a plain list per entity. Returns the review and writes
        docs/ux/ (README and wireframes)."""
        return _define(project, "screens", [x.model_dump() for x in screens], replace)

    @ts.tool("ux", title="Define user journeys", idempotent=True)
    def ux_journeys_define(
        project: str, journeys: list[JourneySpec], replace: bool = False
    ) -> dict[str, Any]:
        """Add or update journeys (by name): a persona reaching a goal through screens, step by step, linked
        to stories. Each step's screen must be usable by the persona's role. Returns the review and writes
        docs/ux/ (with a Mermaid journey diagram each)."""
        return _define(project, "journeys", [x.model_dump() for x in journeys], replace)

    @ts.tool("ux", title="Remove a persona, screen or journey", destructive=True)
    def ux_remove(
        project: str, kind: Literal["personas", "screens", "journeys"], name: str
    ) -> dict[str, Any]:
        """Remove one persona, screen or journey by name."""
        with app.db.session() as s:
            p = get_project(s, project)
            out = ux.remove(s, p, kind, name)
            out["documents"] = ux.document(s, app.workspace, p)
            return out

    @ts.tool("ux", title="Set the design system", idempotent=True)
    def ux_design_system_set(
        project: str,
        brand_color: str | None = None,
        accent_color: str | None = None,
        font: str | None = None,
        radius: Literal["none", "small", "medium", "large"] | None = None,
        density: Literal["compact", "comfortable", "spacious"] | None = None,
        mode: Literal["auto", "light", "dark"] | None = None,
    ) -> dict[str, Any]:
        """Brand colour (#rrggbb), accent, font (system, humanist, serif, rounded, mono or a CSS font
        stack), corner radius, spacing density and colour mode (auto follows the device's light/dark
        setting). Light and dark palettes are derived with WCAG AA contrast (colours too light or dark to
        read are adjusted and reported); frontend_generate writes them to src/theme.css."""
        settings = {
            "brand": brand_color,
            "accent": accent_color,
            "font": font,
            "radius": radius,
            "density": density,
            "mode": mode,
        }
        with app.db.session() as s:
            p = get_project(s, project)
            out = ux.set_theme(s, p, {k: v for k, v in settings.items() if v is not None})
            out["documents"] = ux.document(s, app.workspace, p)
            return out

    @ts.tool("ux", title="Show the UX design", read_only=True, idempotent=True)
    def ux_get(project: str) -> dict[str, Any]:
        """Personas, screens, journeys, the design system with its colour tokens, and the review."""
        with app.db.session() as s:
            p = get_project(s, project, allow_archived=True)
            data = ux.get(s, p)
            data["tokens"] = ux.palette(data["theme"])
            data["review"] = ux.review(s, p)
            return data

    @ts.tool("ux", title="Review the UX design", read_only=True, idempotent=True)
    def ux_review(project: str) -> dict[str, Any]:
        """Check the UX design: roles and API access per screen and journey step, fields, story coverage
        (must-have stories without a screen), personas without a journey, colour contrast (WCAG AA) and
        fields whose demo data would look generic."""
        with app.db.session() as s:
            return ux.review(s, get_project(s, project, allow_archived=True))

    @ts.tool("ux", title="Audit screens for accessibility", open_world=False)
    async def ux_audit(project: str, install_browser: bool = False) -> dict[str, Any]:
        """Open every designed screen in a real browser (the generated app against a fresh seeded backend),
        signed in with the demo account of a role that may use it (<role>@example.com), check it with axe-core
        against WCAG 2.1 A/AA and save a full-page screenshot to docs/ux/screenshots/<screen>.png. Serious and
        critical problems fail the audit. Needs backend_install and frontend_install; install_browser=true
        installs Playwright's Chromium first."""
        from sdlc_forge.db.models import TestRun
        from sdlc_forge.services import frontend

        with app.db.session() as s:
            p = get_project(s, project)
            out = await frontend.ux_audit(app.workspace, app.runner, p, install_browser=install_browser)
            if out.get("audited"):
                s.add(
                    TestRun(
                        project_id=p.id,
                        kind="a11y",
                        tool="axe-core",
                        ok=bool(out["ok"]) and out["blocking"] == 0,
                        total=out["audited"],
                        passed=sum(1 for i in out["screens"] if not i["blocking"]),
                        failed=sum(1 for i in out["screens"] if i["blocking"]),
                        duration_seconds=float(out.get("duration_seconds") or 0),
                        failures=[
                            {"test": i["screen"], "kind": "a11y", "message": str(i["blocking"])[:500]}
                            for i in out["screens"]
                            if i["blocking"]
                        ],
                    )
                )
            return out

    @ts.tool("ux", title="Write the UX documents")
    def ux_document(project: str) -> dict[str, Any]:
        """Write docs/ux/README.md (personas, journey diagrams, screen inventory with story links, design
        tokens and contrast) and docs/ux/wireframes.html (low-fidelity wireframes with sample data)."""
        with app.db.session() as s:
            return ux.document(s, app.workspace, get_project(s, project))
