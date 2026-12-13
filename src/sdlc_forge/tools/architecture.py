"""Architecture toolset: ADRs, components and C4 diagrams, data model, API design, NFRs, design review."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import api, architecture, datamodel, design_review
from sdlc_forge.services import proposal as proposals
from sdlc_forge.services.common import get_project

if TYPE_CHECKING:
    from sdlc_forge.app import App

FieldType = Literal[
    "string",
    "text",
    "integer",
    "bigint",
    "float",
    "decimal",
    "boolean",
    "date",
    "datetime",
    "time",
    "uuid",
    "json",
    "enum",
    "email",
    "url",
]
ComponentKind = Literal[
    "person",
    "frontend",
    "service",
    "worker",
    "database",
    "cache",
    "queue",
    "storage",
    "gateway",
    "external",
]
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]


class StrictModel(BaseModel):
    """Unknown keys are errors, so a misspelt option (e.g. "required" for "nullable") is never ignored."""

    model_config = {"extra": "forbid"}


class Alternative(BaseModel):
    name: str
    summary: str = ""
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)


class Relation(BaseModel):
    to: str = Field(description="Name of the component this one talks to")
    label: str = Field("uses", description="What it does, e.g. 'reads and writes data'")
    protocol: str = Field("", description="e.g. 'HTTPS/JSON', 'SQL/TLS', 'AMQP'")


class FieldSpec(StrictModel):
    name: str = Field(description="snake_case column name")
    type: FieldType = "string"
    nullable: bool = False
    unique: bool = False
    index: bool = False
    default: str | int | float | bool | None = None
    max_length: int | None = Field(None, description="for string fields")
    description: str = ""
    enum_values: list[str] | None = Field(None, description="required for enum fields")
    precision: int | None = Field(None, description="decimal total digits")
    scale: int | None = Field(None, description="decimal digits after the point")
    # ---- business rules (enforced by the generated backend, mirrored in frontend forms) ----
    min: int | float | str | None = Field(None, description="smallest allowed value (number, or ISO date)")
    max: int | float | str | None = Field(None, description="largest allowed value (number, or ISO date)")
    min_length: int | None = Field(None, description="shortest allowed text")
    pattern: str | None = Field(None, description="regular expression the whole text must match")
    date_rule: Literal["future", "today_or_future", "past", "today_or_past"] | None = Field(
        None, description="relative date rule for date/datetime fields, e.g. a pickup date in the future"
    )
    access: Literal["read_write", "create_only", "read_only"] = Field(
        "read_write",
        description="create_only: set on create, never changed; read_only: only the server sets it",
    )
    write_roles: list[str] = Field(
        default_factory=list, description="roles allowed to set or change this field (others get 403)"
    )
    label: str = Field("", description="human label for screens and messages, e.g. 'Pickup date'")
    example: str | int | float | bool | None = Field(
        None, description="a realistic sample value (used for test and seed data; required with pattern)"
    )
    examples: list[str | int | float] = Field(
        default_factory=list,
        description="realistic values for demo/seed data, e.g. ['Sourdough loaf', 'Croissant'] "
        "(without them, values are picked from the field and entity names)",
    )


class TransitionSpec(StrictModel):
    name: str = Field(
        description="snake_case action, e.g. 'start_baking'; becomes POST .../transitions/<name>"
    )
    from_: list[str] = Field(alias="from", description="states the record may be in")
    to: str = Field(description="state after the transition")
    roles: list[str] = Field(
        default_factory=list, description="roles allowed to perform it (empty: anyone who can see the record)"
    )
    label: str = Field("", description="button text, e.g. 'Start baking'")

    model_config = {"populate_by_name": True, "extra": "forbid"}


class WorkflowSpec(StrictModel):
    field: str = Field("status", description="the enum field holding the state")
    initial: str = Field(description="state of a new record")
    transitions: list[TransitionSpec] = Field(default_factory=list)


class ComputedSpec(StrictModel):
    field: str = Field(description="number field the server calculates (clients cannot set it)")
    expression: str = Field(
        description="+ - * / and parentheses over number fields and referenced fields, e.g. "
        "'quantity * product.price'"
    )


class CheckSpec(StrictModel):
    relation: str = Field(description="many_to_one relation, e.g. 'product'")
    field: str = Field(description="field of the referenced record, e.g. 'available'")
    equals: str | int | float | bool = Field(True, description="value it must have")
    message: str = Field("", description="error shown when the check fails")
    on: list[Literal["create", "update"]] = Field(default=["create", "update"])


class RelationSpec(StrictModel):
    name: str = Field(description="snake_case relation name, e.g. 'owner'; many_to_one adds column owner_id")
    target: str = Field(description="target entity name (PascalCase)")
    kind: Literal["many_to_one", "one_to_many", "one_to_one", "many_to_many"] = "many_to_one"
    required: bool = True
    on_delete: Literal["cascade", "set_null", "restrict"] = "restrict"
    back_populates: str | None = None
    description: str = ""


class IndexSpec(StrictModel):
    columns: list[str]
    unique: bool = False


class EntitySpec(StrictModel):
    name: str = Field(description="PascalCase entity name, e.g. 'Task'")
    description: str = ""
    table_name: str | None = Field(None, description="defaults to the snake_case plural, e.g. 'tasks'")
    id_type: Literal["integer", "uuid"] = "integer"
    fields: list[FieldSpec] = Field(default_factory=list)
    relations: list[RelationSpec] = Field(default_factory=list)
    indexes: list[IndexSpec] = Field(default_factory=list)
    timestamps: bool = Field(True, description="adds created_at / updated_at")
    soft_delete: bool = Field(False, description="adds deleted_at")
    workflow: WorkflowSpec | None = Field(
        None, description="status workflow: allowed transitions between states and who may make them"
    )
    computed: list[ComputedSpec] = Field(default_factory=list, description="fields the server calculates")
    checks: list[CheckSpec] = Field(
        default_factory=list, description="conditions on referenced records, e.g. product must be available"
    )


class QueryParam(BaseModel):
    name: str
    type: FieldType = "string"
    required: bool = False
    description: str = ""


class EndpointSpec(StrictModel):
    method: HttpMethod
    path: str = Field(description="e.g. /api/v1/tasks/{task_id}")
    summary: str = ""
    description: str = ""
    operation_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    component: str | None = Field(None, description="component that serves it, e.g. 'API'")
    auth_required: bool = True
    roles: list[str] = Field(default_factory=list)
    request_body: str | dict[str, Any] | None = Field(
        None, description="'Entity.create' / 'Entity.update' or an inline JSON schema"
    )
    response: str | dict[str, Any] | None = Field(
        None, description="'Entity.read' / 'Entity.list' or an inline JSON schema"
    )
    query_params: list[QueryParam] = Field(default_factory=list)
    status_codes: list[int] = Field(
        default_factory=list, description="first = success code; others documented"
    )
    requirement_keys: list[str] = Field(default_factory=list)


class CrudSpec(StrictModel):
    entity: str
    operations: list[Literal["list", "create", "get", "update", "delete", "transitions"]] | None = None
    auth_required: bool = True
    roles: list[str] | None = None
    base_path: str | None = None
    component: str | None = None
    requirement_keys: list[str] = Field(default_factory=list)
    stories: list[str] = Field(default_factory=list)


class ThemeSpec(StrictModel):
    brand: str | None = None
    accent: str | None = None
    font: str | None = None
    radius: str | None = None
    density: str | None = None
    mode: str | None = None


def check_proposal(doc: dict[str, Any]) -> dict[str, Any]:
    """Validate each part of a design proposal with the same models as the single-purpose tools, so a
    misspelt or unknown option is an error rather than silently dropped."""
    from pydantic import ValidationError

    from sdlc_forge.tools import ux as ux_tools

    class ProposalEndpoint(EndpointSpec):
        stories: list[str] = Field(default_factory=list)

    models: dict[str, Any] = {
        "entities": EntitySpec,
        "crud": CrudSpec,
        "endpoints": ProposalEndpoint,
        "personas": ux_tools.PersonaSpec,
        "screens": ux_tools.ScreenSpec,
        "journeys": ux_tools.JourneySpec,
    }
    out: dict[str, Any] = {}
    problems: list[str] = []
    for key, value in doc.items():
        if key == "replace":
            out[key] = bool(value)
        elif key == "theme":
            try:
                out[key] = ThemeSpec.model_validate(value or {}).model_dump(exclude_none=True)
            except ValidationError as exc:
                problems += [f"theme.{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        elif key in models:
            items = []
            for n, item in enumerate(value or []):
                try:
                    items.append(
                        models[key].model_validate(item).model_dump(by_alias=True, exclude_none=key == "crud")
                    )
                except ValidationError as exc:
                    name = item.get("name") or item.get("entity") or n if isinstance(item, dict) else n
                    problems += [
                        f"{key}[{name}].{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()
                    ]
            out[key] = items
        else:
            out[key] = value  # reported by the service as an unknown part
    if problems:
        raise SDLCError(
            "the proposal does not match the format (design_proposal_format): " + "; ".join(problems[:25])
        )
    return out


def register(app: App) -> None:
    ts = app.toolsets

    # ---- ADRs ----------------------------------------------------------------
    @ts.tool("architecture", title="Design proposal format", read_only=True)
    def design_proposal_format() -> dict[str, Any]:
        """The format of a design proposal for design_apply: data model, CRUD and custom endpoints, personas,
        screens, journeys and theme in one document, each endpoint and screen linked to the stories it
        serves. Includes a worked example."""
        return proposals.schema()

    @ts.tool("architecture", title="Check and apply a design proposal")
    def design_apply(project: str, proposal: dict[str, Any], dry_run: bool = True) -> dict[str, Any]:
        """Check a whole design proposal (see design_proposal_format) derived from the requirements and
        stories: the data model's rules, the API lint, the UX review and story coverage (every MUST story
        needs an endpoint, and a screen when there is a frontend). Nothing is stored while there are errors;
        with dry_run=false and no errors it is stored and docs/api/openapi.yaml and docs/ux are written."""
        with app.db.session() as s:
            doc = check_proposal(proposal)
            return proposals.apply(s, app.workspace, get_project(s, project), doc, dry_run=dry_run)

    @ts.tool("architecture", title="Record an architecture decision")
    def adr_create(
        project: str,
        title: str,
        context: str,
        decision: str = "",
        consequences: str = "",
        alternatives: list[Alternative] | None = None,
        status: Literal["proposed", "accepted"] = "proposed",
        deciders: list[str] | None = None,
        requirement_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create an Architecture Decision Record (MADR format) as docs/adr/NNNN-title.md, and refresh the ADR
        index. Record the context (forces, constraints), the options considered with pros/cons, the decision
        and its consequences. Only mark it 'accepted' when the user (or the deciders) agreed."""
        with app.db.session() as s:
            return architecture.create_adr(
                s,
                app.workspace,
                get_project(s, project),
                title=title,
                context=context,
                decision=decision,
                consequences=consequences,
                alternatives=[a.model_dump() for a in alternatives or []],
                status=status,
                deciders=deciders,
                requirement_keys=requirement_keys,
            )

    @ts.tool("architecture", title="Update an architecture decision")
    def adr_update(
        project: str,
        number: int,
        status: Literal["proposed", "accepted", "rejected", "deprecated"] | None = None,
        title: str | None = None,
        context: str | None = None,
        decision: str | None = None,
        consequences: str | None = None,
        alternatives: list[Alternative] | None = None,
        deciders: list[str] | None = None,
        requirement_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """Edit an ADR or change its status. Accepting needs context, decision and consequences. Accepted
        decisions are changed by superseding them (adr_supersede), not by editing."""
        changes = {
            k: v
            for k, v in {
                "status": status,
                "title": title,
                "context": context,
                "decision": decision,
                "consequences": consequences,
                "deciders": deciders,
                "requirement_keys": requirement_keys,
                "alternatives": [a.model_dump() for a in alternatives] if alternatives is not None else None,
            }.items()
            if v is not None
        }
        with app.db.session() as s:
            return architecture.update_adr(s, app.workspace, get_project(s, project), number, changes)

    @ts.tool("architecture", title="Supersede an architecture decision")
    def adr_supersede(
        project: str,
        number: int,
        title: str,
        context: str,
        decision: str,
        consequences: str,
        deciders: list[str] | None = None,
    ) -> dict[str, Any]:
        """Replace an accepted ADR with a new accepted one; the old one is marked superseded and both files
        link to each other."""
        with app.db.session() as s:
            return architecture.supersede_adr(
                s,
                app.workspace,
                get_project(s, project),
                number,
                title=title,
                context=context,
                decision=decision,
                consequences=consequences,
                deciders=deciders,
            )

    @ts.tool("architecture", title="List architecture decisions", read_only=True, idempotent=True)
    def adr_list(
        project: str,
        status: Literal["proposed", "accepted", "rejected", "deprecated", "superseded"] | None = None,
    ) -> list[dict[str, Any]]:
        """ADRs of the project, in order."""
        with app.db.session() as s:
            return architecture.list_adrs(s, get_project(s, project, allow_archived=True), status)

    # ---- components & diagrams ---------------------------------------------------
    @ts.tool("architecture", title="Add or update a component", idempotent=True)
    def component_add(
        project: str,
        name: str,
        kind: ComponentKind,
        technology: str = "",
        description: str = "",
        responsibilities: list[str] | None = None,
        relations: list[Relation] | None = None,
    ) -> dict[str, Any]:
        """Add (or replace) a C4 element: a person (user role), an external system, or a part of the system
        (frontend, service, worker, database, cache, queue, storage, gateway). Relations say who talks to whom
        and how (protocol). Calling again with the same name replaces it."""
        with app.db.session() as s:
            return architecture.upsert_component(
                s,
                get_project(s, project),
                name=name,
                kind=kind,
                technology=technology,
                description=description,
                responsibilities=responsibilities,
                relations=[r.model_dump() for r in relations or []],
            )

    @ts.tool("architecture", title="Remove a component", destructive=True)
    def component_remove(project: str, name: str) -> dict[str, Any]:
        """Remove a component. Reports components that still point at it."""
        with app.db.session() as s:
            return architecture.remove_component(s, get_project(s, project), name)

    @ts.tool("architecture", title="List components", read_only=True, idempotent=True)
    def component_list(project: str) -> list[dict[str, Any]]:
        """All components with technology, responsibilities and relations."""
        with app.db.session() as s:
            return architecture.list_components(s, get_project(s, project, allow_archived=True))

    @ts.tool("architecture", title="Architecture diagram", read_only=True, idempotent=True)
    def architecture_diagram(
        project: str, level: Literal["context", "container"] = "container"
    ) -> dict[str, Any]:
        """A C4-style Mermaid diagram: 'context' (the system, its users and external systems) or 'container'
        (the deployable parts and how they communicate)."""
        with app.db.session() as s:
            return {
                "level": level,
                "format": "mermaid",
                "diagram": architecture.diagram(s, get_project(s, project, allow_archived=True), level),
            }

    @ts.tool("architecture", title="Write the architecture document")
    def architecture_document(project: str, dry_run: bool = False) -> dict[str, Any]:
        """Write docs/architecture/README.md (context and container diagrams, components, ADRs, ER diagram,
        API summary, NFR measures, open review findings) and docs/security/threat-model.md."""
        with app.db.session() as s:
            return design_review.architecture_document(
                s, app.workspace, get_project(s, project), dry_run=dry_run
            )

    # ---- data model -----------------------------------------------------------
    @ts.tool("architecture", title="Define the data model")
    def data_model_define(project: str, entities: list[EntitySpec], replace: bool = False) -> dict[str, Any]:
        """Add or update entities (create or replace by name). Each entity gets an implicit `id` primary key
        (integer or uuid) and, by default, created_at/updated_at. Relations: many_to_one adds a `<name>_id`
        foreign key; one_to_many is the inverse side and needs a matching many_to_one on the target;
        many_to_many gets an association table. With replace=true, entities not listed are deleted.

        Business rules are part of the model and are enforced by every generated backend (and mirrored in
        the frontend): per field min/max, min_length, pattern, date_rule, access (create_only/read_only) and
        write_roles; per entity a status `workflow` (each transition becomes POST .../transitions/<name>
        with its own roles; clients can no longer set the state field directly), `computed` fields
        (e.g. total = quantity * product.price) and `checks` on referenced records. Returns the
        validation report and the ER diagram."""
        with app.db.session() as s:
            p = get_project(s, project)
            result = datamodel.upsert_entities(s, p, [e.model_dump(by_alias=True) for e in entities], replace)
            result["validation"] = datamodel.validate(s, p)
            if result["validation"]["entities"]:
                result["er_diagram"] = datamodel.er_diagram(s, p)
            return result

    @ts.tool("architecture", title="List entities", read_only=True, idempotent=True)
    def data_model_list(project: str, include_columns: bool = True) -> list[dict[str, Any]]:
        """Entities with fields and relations; with include_columns, also the physical columns (id, foreign
        keys, timestamps) they will produce."""
        with app.db.session() as s:
            p = get_project(s, project, allow_archived=True)
            ents = datamodel._entities(s, p)
            by_name = {e.name: e for e in ents}
            out = []
            for e in ents:
                d = datamodel.entity_dict(e)
                if include_columns:
                    d["columns"] = datamodel.columns(e, by_name)
                out.append(d)
            return out

    @ts.tool("architecture", title="Remove an entity", destructive=True)
    def data_entity_remove(project: str, name: str) -> dict[str, Any]:
        """Remove an entity from the data model. Reports entities whose relations still target it."""
        with app.db.session() as s:
            return datamodel.remove_entity(s, get_project(s, project), name)

    @ts.tool("architecture", title="Validate the data model", read_only=True, idempotent=True)
    def data_model_validate(project: str) -> dict[str, Any]:
        """Check names (PascalCase entities, snake_case fields), types, enums, money stored as float, string
        lengths, decimal precision, relation targets and on_delete rules, index columns, duplicate tables."""
        with app.db.session() as s:
            return datamodel.validate(s, get_project(s, project, allow_archived=True))

    @ts.tool("architecture", title="ER diagram", read_only=True, idempotent=True)
    def data_model_diagram(project: str) -> dict[str, Any]:
        """Mermaid erDiagram of the data model with PK/FK/UK markers and crow's-foot relations."""
        with app.db.session() as s:
            return {
                "format": "mermaid",
                "diagram": datamodel.er_diagram(s, get_project(s, project, allow_archived=True)),
            }

    # ---- API design -----------------------------------------------------------
    @ts.tool("architecture", title="Design API endpoints")
    def api_design(
        project: str, endpoints: list[EndpointSpec], replace: bool = False, write_spec: bool = True
    ) -> dict[str, Any]:
        """Add or update API endpoints (keyed by method + path), then regenerate docs/api/openapi.yaml
        (OpenAPI 3.1, schemas derived from the data model: <Entity>Read/Create/Update/List). Reference entity
        schemas as 'Task.create', 'Task.read', 'Task.list'. With replace=true, endpoints not listed are
        removed. Returns the lint report."""
        with app.db.session() as s:
            p = get_project(s, project)
            result = api.upsert_endpoints(s, p, [e.model_dump() for e in endpoints], replace)
            if write_spec:
                result["spec"] = api.write_openapi(s, app.workspace, p, dry_run=False)
            result["lint"] = api.lint(s, p)
            return result

    @ts.tool("architecture", title="Design CRUD endpoints for an entity")
    def api_crud_design(
        project: str,
        entity: str,
        operations: list[Literal["list", "create", "get", "update", "delete", "transitions"]] | None = None,
        base_path: str | None = None,
        auth_required: bool = True,
        roles: list[str] | None = None,
        component: str | None = None,
        requirement_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """Design the standard REST endpoints for a data-model entity (list with pagination, create, get,
        PATCH update, delete) under /api/v1/<plural>, then regenerate the OpenAPI spec. "transitions" (on by
        default) adds POST <item>/transitions/<name> for each action of the entity's workflow, with the
        action's roles."""
        ops = list(operations or ["list", "create", "get", "update", "delete", "transitions"])
        with app.db.session() as s:
            p = get_project(s, project)
            specs = api.crud_specs(
                s,
                p,
                entity=entity,
                base_path=base_path,
                auth_required=auth_required,
                roles=roles,
                component=component,
                requirement_keys=requirement_keys,
                operations=ops,
            )
            result = api.upsert_endpoints(s, p, specs, replace=False)
            result["spec"] = api.write_openapi(s, app.workspace, p, dry_run=False)
            result["lint"] = api.lint(s, p)
            return result

    @ts.tool("architecture", title="Remove an API endpoint", destructive=True)
    def api_endpoint_remove(project: str, method: HttpMethod, path: str) -> dict[str, Any]:
        """Remove a designed endpoint and regenerate the OpenAPI spec."""
        with app.db.session() as s:
            p = get_project(s, project)
            out = api.remove_endpoint(s, p, method, path)
            out["spec"] = api.write_openapi(s, app.workspace, p, dry_run=False)
            return out

    @ts.tool("architecture", title="List API endpoints", read_only=True, idempotent=True)
    def api_list(project: str) -> list[dict[str, Any]]:
        """Designed endpoints, sorted by path and method."""
        with app.db.session() as s:
            return api.list_endpoints(s, get_project(s, project, allow_archived=True))

    @ts.tool("architecture", title="Export the OpenAPI spec")
    def api_spec_export(project: str, dry_run: bool = False, include_spec: bool = False) -> dict[str, Any]:
        """(Re)write docs/api/openapi.yaml from the design. With include_spec, also return it as JSON."""
        with app.db.session() as s:
            p = get_project(s, project)
            out = api.write_openapi(s, app.workspace, p, dry_run=dry_run)
            if include_spec:
                out["spec"] = api.build_openapi(s, p)
            return out

    @ts.tool("architecture", title="Validate the API design", read_only=True, idempotent=True)
    def api_validate(project: str) -> dict[str, Any]:
        """Lint the API design (duplicate operation ids, bad schema references, bodies on GET/DELETE,
        missing /api/vN prefix, verbs or uppercase in paths, unauthenticated writes, unknown components,
        endpoints not linked to requirements) and compare it with routes implemented in backend/ (drift)."""
        with app.db.session() as s:
            p = get_project(s, project, allow_archived=True)
            out = api.lint(s, p)
            out["drift"] = api.drift(s, app.workspace, p)
            return out

    # ---- NFRs and review -------------------------------------------------------
    @ts.tool("architecture", title="NFR design checklist", read_only=True, idempotent=True)
    def nfr_checklist(project: str) -> dict[str, Any]:
        """For each non-functional requirement: whether the design addresses it, the measures recorded, and
        suggested measures for its category (performance, security, availability, ...)."""
        with app.db.session() as s:
            return architecture.nfr_checklist(s, get_project(s, project, allow_archived=True))

    @ts.tool("architecture", title="Record how an NFR is met", idempotent=True)
    def nfr_address(project: str, key: str, measures: list[str], append: bool = True) -> dict[str, Any]:
        """Record the concrete design measures that meet a non-functional requirement (e.g. 'Redis cache for
        GET /api/v1/tasks, 60 s TTL'). MUST NFRs need at least one measure to leave the design phase."""
        with app.db.session() as s:
            return architecture.nfr_address(s, get_project(s, project), key, measures, append)

    @ts.tool("architecture", name="design_review", title="Design review", read_only=True, idempotent=True)
    def design_review_run(project: str) -> dict[str, Any]:
        """Run every design check at once (components, ADRs, data model, API lint, requirement coverage,
        NFR measures, threat model) and return findings by severity plus questions for human reviewers."""
        with app.db.session() as s:
            return design_review.review(s, get_project(s, project, allow_archived=True))
