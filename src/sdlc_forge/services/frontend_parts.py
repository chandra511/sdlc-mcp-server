"""frontend_add_component and frontend_add_form: files the developer owns, written once.

Both work for every frontend pack (React + Vite and Next.js share src/components and the Vitest + Testing
Library setup). Forms use react-hook-form with a zod schema built from the entity's API fields (the same
metadata the generated pages use); enabling them adds the three packages to package.json.
"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.orm import Session

from sdlc_forge.core.codegen import CodeWriter, GenFile
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Project
from sdlc_forge.services import codegen_ts
from sdlc_forge.services import frontend as fe

COMPONENT_NAME = re.compile(r"^[A-Z][A-Za-z0-9]{1,40}$")
PROP_NAME = re.compile(r"^[a-z][A-Za-z0-9]{0,40}$")
PROP_TYPES = {
    "string": ("string", '"Example"'),
    "number": ("number", "42"),
    "boolean": ("boolean", "true"),
    "node": ("ReactNode", "<span>child</span>"),
    "callback": ("() => void", "() => undefined"),
    "string[]": ("string[]", '["a", "b"]'),
}
# packages a form needs; versions are the ones the add-on was tested with
FORM_PACKAGES = {"@hookform/resolvers": "^7.0.14", "react-hook-form": "^7.93.0", "zod": "^4.6.7"}
SKIPPED_TYPES = {"references", "json"}


def _client(project: Project) -> str:
    """Next.js renders server components by default; components with hooks or handlers must opt out."""
    return '"use client";\n\n' if fe.pack(project).framework == "nextjs" else ""


def _write(workspace: Workspace, project: Project, files: list[GenFile]) -> list[str]:
    for f in files:
        if workspace.project_path(project.slug, f.path).exists():
            raise SDLCError(f"{f.path} already exists; it is yours to edit (pick another name or delete it)")
    CodeWriter(workspace, project.slug).write(files)
    return [f.path for f in files]


# ---- components ----------------------------------------------------------------------------------


def add_component(
    workspace: Workspace, project: Project, *, name: str, props: list[dict[str, Any]], description: str
) -> dict[str, Any]:
    fe._require(project)
    if not COMPONENT_NAME.match(name):
        raise SDLCError("name must be PascalCase, e.g. 'PriceTag'")
    seen: set[str] = set()
    norm: list[tuple[str, str, str, bool]] = []
    for p in props:
        pname, ptype = str(p.get("name", "")), str(p.get("type", "string"))
        if not PROP_NAME.match(pname) or pname in seen or pname in ("key", "ref"):
            raise SDLCError(f"prop names must be unique camelCase identifiers (not key or ref): {pname!r}")
        if ptype not in PROP_TYPES:
            raise SDLCError(f"prop {pname}: type must be one of {sorted(PROP_TYPES)}")
        seen.add(pname)
        ts_type, sample = PROP_TYPES[ptype]
        norm.append((pname, ts_type, sample, bool(p.get("required", True))))

    react_imports = ["type ReactNode"] if any(t == "ReactNode" for _, t, _, _ in norm) else []
    lines = [
        "// Created by SDLC Forge (frontend_add_component). This component is yours to edit.",
        _client(project).rstrip("\n") if _client(project) else "",
    ]
    lines = [line for line in lines if line]
    if react_imports:
        lines += ["", f'import {{ {", ".join(react_imports)} }} from "react";']
    if norm:
        lines += ["", f"export interface {name}Props {{"]
        lines += [f"  {n}{'' if req else '?'}: {t};" for n, t, _, req in norm]
        lines += ["}"]
    lines.append("")
    if description:
        lines.append(f"/** {description.strip()} */")
    args = "{ " + ", ".join(n for n, _, _, _ in norm) + f" }}: {name}Props" if norm else ""
    lines += [f"export function {name}({args}) {{", "  return ("]
    lines.append(f'    <div className="{_kebab(name)}" data-testid="{_kebab(name)}">')
    for n, t, _, _ in norm:
        if t == "() => void":
            lines.append(f'      <button type="button" onClick={{{n}}}>')
            lines.append(f"        {_label(n)}")
            lines.append("      </button>")
        elif t == "ReactNode":
            lines.append(f"      {{{n}}}")
        elif t == "string[]":
            lines.append("      <ul>")
            lines.append(f"        {{({n} ?? []).map((item) => (")
            lines.append("          <li key={item}>{item}</li>")
            lines.append("        ))}")
            lines.append("      </ul>")
        elif t == "boolean":
            lines.append(f'      <span>{_label(n)}: {{{n} ? "yes" : "no"}}</span>')
        else:
            lines.append(f"      <span>{_label(n)}: {{{n}}}</span>")
    if not norm:
        lines.append(f"      {name}")
    lines += ["    </div>", "  );", "}"]
    component = "\n".join(lines) + "\n"

    sample_props = " ".join(f"{n}={{{s}}}" for n, t, s, _ in norm if t != "() => void")
    clicks = [n for n, t, _, _ in norm if t == "() => void"]
    test = [
        "// Created by SDLC Forge (frontend_add_component). These tests are yours to edit.",
        'import { render, screen } from "@testing-library/react";',
    ]
    if clicks:
        test.append('import userEvent from "@testing-library/user-event";')
    test += [
        f'import {{ describe, expect, it{", vi" if clicks else ""} }} from "vitest";',
        "",
        f'import {{ {name} }} from "./{name}";',
        "",
        f'describe("{name}", () => {{',
        f'  it("renders", {"async " if clicks else ""}() => {{',
    ]
    for n in clicks:
        test.append(f"    const {n} = vi.fn();")
    all_props = " ".join([sample_props, *(f"{n}={{{n}}}" for n in clicks)]).strip()
    test.append(f"    render(<{name}{' ' + all_props if all_props else ''} />);")
    test.append(f'    expect(screen.getByTestId("{_kebab(name)}")).toBeInTheDocument();')
    if any(t == "string" for _, t, _, _ in norm):
        test.append("    expect(screen.getByText(/Example/)).toBeInTheDocument();")
    for n in clicks:
        test.append(f'    await userEvent.click(screen.getByRole("button", {{ name: "{_label(n)}" }}));')
        test.append(f"    expect({n}).toHaveBeenCalledOnce();")
    test += ["  });", "});"]
    base = f"{fe.FRONTEND}/src/components/custom/{name}"
    written = _write(
        workspace,
        project,
        [
            GenFile(f"{base}.tsx", component, "once"),
            GenFile(f"{base}.test.tsx", "\n".join(test) + "\n", "once"),
        ],
    )
    return {
        "files": written,
        "import": f'import {{ {name} }} from "{_import_path(project)}components/custom/{name}";',
        "next_steps": [
            "frontend_test",
            "Use the component in a page (frontend_add_page) or a generated view",
        ],
    }


def _kebab(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()


def _label(name: str) -> str:
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", name)
    return words[:1].upper() + words[1:].lower()


def _import_path(project: Project) -> str:
    return "@/" if fe.pack(project).framework == "nextjs" else "../"


# ---- forms ---------------------------------------------------------------------------------------


def _zod(f: dict[str, Any], ref_ids: dict[str, str]) -> tuple[str, str]:
    """(zod expression, register options) for one API field."""
    t, required = f["type"], f["required"]
    msg = '{ error: "Required" }'
    if t == "boolean":
        return "z.boolean()", ""
    if t in ("integer", "bigint", "float") or (t == "reference" and ref_ids.get(f["name"]) == "integer"):
        expr = f"z.number({msg})" + (".int()" if t != "float" else "")
        return (expr if required else expr + ".optional()"), "number"
    if t == "enum":
        values = json.dumps(f.get("enumValues") or [])
        expr = f"z.enum({values}, {msg})"
        return (expr if required else expr + ".optional()"), "text"
    if t == "email":
        expr = 'z.email("Enter a valid email address")'
    elif t == "url":
        expr = 'z.url("Enter a valid URL")'
    elif t == "decimal":
        expr = 'z.string().regex(/^-?\\d+(\\.\\d+)?$/, "Enter a number")'
    elif t == "password":
        expr = 'z.string().min(8, "At least 8 characters")'
    else:
        expr = "z.string()"
    if f.get("maxLength"):
        expr += f".max({int(f['maxLength'])})"
    if required:
        expr += '.min(1, "Required")' if t not in ("email", "url", "password", "decimal") else ""
        return expr, "text"
    return expr + ".optional()", "text"


def add_form(
    s: Session, workspace: Workspace, project: Project, *, entity: str, operation: str
) -> dict[str, Any]:
    fe._require(project)
    if operation not in ("create", "update"):
        raise SDLCError("operation must be create or update")
    meta = _meta(s, project)
    ent = next((e for e in meta["entities"] if e["name"] == entity), None)
    if ent is None:
        names = sorted(e["name"] for e in meta["entities"])
        raise SDLCError(f"no API for entity {entity!r}; entities with CRUD endpoints: {names}")
    ids = {e["name"]: e["idType"] for e in meta["entities"]}
    fields = ent["createFields" if operation == "create" else "updateFields"]
    usable = [
        f for f in fields if f["type"] not in SKIPPED_TYPES and not f.get("reference", {}).get("currentUser")
    ]
    skipped = [f["name"] for f in fields if f not in usable]
    if not usable:
        raise SDLCError(f"{entity} has no fields a form can edit")
    ref_ids = {
        f["name"]: ids.get(f["reference"]["entity"], "integer") for f in usable if f["type"] == "reference"
    }
    name = f"{entity}{'Edit' if operation == 'update' else ''}Form"
    form = _form_tsx(project, name, entity, usable, ref_ids)
    test = _form_test(name, usable, ref_ids)
    if not fe.state(project).get("forms"):
        fe.set_state(project, forms=True)
    base = f"{fe.FRONTEND}/src/components/forms/{name}"
    written = _write(
        workspace, project, [GenFile(f"{base}.tsx", form, "once"), GenFile(f"{base}.test.tsx", test, "once")]
    )
    pkg = CodeWriter(workspace, project.slug).write(fe._static(project))
    return {
        "files": written,
        "fields": [f["name"] for f in usable],
        "skipped_fields": skipped,
        "packages": FORM_PACKAGES,
        "package_json": pkg.as_dict(include_diffs=False),
        "import": f'import {{ {name} }} from "{_import_path(project)}components/forms/{name}";',
        "usage": f"<{name} onSubmit={{async (values) => {{ await api.{operation}{entity}(...) }}}} />",
        "notes": [
            "Fields filled in by the API for the signed-in user, many-to-many links and JSON fields are left "
            "out" + (f" ({', '.join(skipped)})" if skipped else ""),
            "frontend_install adds react-hook-form, @hookform/resolvers and zod",
        ],
    }


def _meta(s: Session, project: Project) -> dict[str, Any]:
    from sqlalchemy import select

    from sdlc_forge.db.models import ApiEndpoint, DataEntity
    from sdlc_forge.services import backend as be

    entities = list(s.scalars(select(DataEntity).where(DataEntity.project_id == project.id)))
    endpoints = list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)))
    auth = be.backend_state(project).get("auth") == "jwt"
    user = next((e for e in entities if e.name == "User"), None)
    role = next((f for f in user.fields if f["name"] == "role"), None) if user else None
    default_role = (role.get("default") or (role.get("enum_values") or [None])[0]) if role else None
    return codegen_ts.build_meta(entities, endpoints, auth, default_role)


INPUT_TYPES = {
    "email": "email",
    "url": "url",
    "integer": "number",
    "bigint": "number",
    "float": "number",
    "date": "date",
    "datetime": "datetime-local",
    "time": "time",
    "password": "password",
}


def _form_tsx(
    project: Project, name: str, entity: str, fields: list[dict[str, Any]], ref_ids: dict[str, str]
) -> str:
    schema = []
    defaults = []
    controls = []
    for f in fields:
        expr, kind = _zod(f, ref_ids)
        schema.append(f"  {f['name']}: {expr},")
        if f.get("defaultValue") is not None:
            defaults.append(f"  {f['name']}: {json.dumps(f['defaultValue'])},")
        elif f["type"] == "boolean":
            defaults.append(f"  {f['name']}: false,")
        fid = f"{_kebab(name)}-{f['name']}"
        label = f["label"] + ("" if f["required"] or f["type"] == "boolean" else " (optional)")
        reg = f'register("{f["name"]}"'
        if kind == "number":
            reg += ", { setValueAs: toNumber }"
        elif kind == "text" and not f["required"]:
            reg += ", { setValueAs: emptyToUndefined }"
        reg += ")"
        err = f"errors.{f['name']}"
        aria = (
            f"aria-invalid={{{err} ? true : undefined}} "
            f'aria-describedby={{{err} ? "{fid}-error" : undefined}}'
        )
        if f["type"] == "boolean":
            controls += [
                '      <div className="field field-check">',
                f'        <input id="{fid}" type="checkbox" {{...{reg}}} />',
                f'        <label htmlFor="{fid}">{f["label"]}</label>',
                "      </div>",
            ]
            continue
        controls += ['      <div className="field">', f'        <label htmlFor="{fid}">{label}</label>']
        if f["type"] == "enum":
            controls.append(f'        <select id="{fid}" {aria} {{...{reg}}}>')
            controls.append('          <option value="">{"Choose…"}</option>')
            for v in f.get("enumValues") or []:
                controls.append(f"          <option value={json.dumps(v)}>{{{json.dumps(v)}}}</option>")
            controls.append("        </select>")
        elif f["type"] == "text":
            controls.append(f'        <textarea id="{fid}" rows={{4}} {aria} {{...{reg}}} />')
        else:
            itype = INPUT_TYPES.get(f["type"], "text")
            if f["type"] == "reference":
                itype = "number" if ref_ids.get(f["name"]) == "integer" else "text"
            extra = ' step="any"' if f["type"] == "float" else ""
            extra += ' inputMode="decimal"' if f["type"] == "decimal" else ""
            controls.append(f'        <input id="{fid}" type="{itype}"{extra} {aria} {{...{reg}}} />')
        controls += [
            f"        {{{err} && (",
            f'          <p id="{fid}-error" className="field-error" role="alert">',
            f"            {{{err}.message}}",
            "          </p>",
            "        )}",
            "      </div>",
        ]
    helpers = []
    body = "\n".join(controls)
    if "toNumber" in body:
        helpers.append(
            "/** Number inputs: empty means no value (the schema then reports a missing required field). */\n"
            "const toNumber = (v: unknown) =>\n"
            '  v === "" || v === null || v === undefined ? undefined : Number(v);'
        )
    if "emptyToUndefined" in body:
        helpers.append(
            "/** Optional text inputs: empty means no value rather than an empty string. */\n"
            'const emptyToUndefined = (v: unknown) => (v === "" ? undefined : v);'
        )
    default_block = "{\n" + "\n".join(defaults) + "\n}" if defaults else "{}"
    return (
        "// Created by SDLC Forge (frontend_add_form). This form is yours to edit.\n"
        f"{_client(project)}"
        'import { zodResolver } from "@hookform/resolvers/zod";\n'
        'import { useForm } from "react-hook-form";\n'
        'import { z } from "zod";\n\n'
        f"/** The {entity} fields this form edits, with the API's rules. */\n"
        f"export const {name[0].lower() + name[1:]}Schema = z.object({{\n" + "\n".join(schema) + "\n});\n\n"
        f"export type {name}Values = z.infer<typeof {name[0].lower() + name[1:]}Schema>;\n\n"
        f"const DEFAULTS: Partial<{name}Values> = {default_block};\n\n"
        + ("\n\n".join(helpers) + "\n\n" if helpers else "")
        + f"export interface {name}Props {{\n"
        f"  defaultValues?: Partial<{name}Values>;\n"
        f"  onSubmit: (values: {name}Values) => Promise<void> | void;\n"
        "  submitLabel?: string;\n"
        "}\n\n"
        f'export function {name}({{ defaultValues, onSubmit, submitLabel = "Save" }}: {name}Props) {{\n'
        "  const {\n"
        "    register,\n"
        "    handleSubmit,\n"
        "    formState: { errors, isSubmitting },\n"
        f"  }} = useForm<{name}Values>({{\n"
        f"    resolver: zodResolver({name[0].lower() + name[1:]}Schema),\n"
        "    defaultValues: { ...DEFAULTS, ...defaultValues },\n"
        "  });\n"
        "  return (\n"
        "    <form noValidate onSubmit={handleSubmit(onSubmit)}>\n"
        f"{body}\n"
        '      <button type="submit" disabled={isSubmitting}>\n'
        "        {submitLabel}\n"
        "      </button>\n"
        "    </form>\n"
        "  );\n"
        "}\n"
    )


def _sample(f: dict[str, Any], ref_ids: dict[str, str]) -> tuple[str, Any] | None:
    """(how to fill the field in a test, expected submitted value) for required fields."""
    t = f["type"]
    if t == "enum":
        v = (f.get("enumValues") or ["x"])[0]
        return f'await user.selectOptions(screen.getByLabelText("{f["label"]}"), {json.dumps(v)});', v
    if t in ("integer", "bigint", "float") or (t == "reference" and ref_ids.get(f["name"]) == "integer"):
        return f'await user.type(screen.getByLabelText("{f["label"]}"), "3");', 3
    samples = {
        "email": "ada@example.com",
        "url": "https://example.com",
        "decimal": "12.50",
        "date": "2026-01-31",
        "datetime": "2026-01-31T10:30",
        "time": "10:30",
        "password": "correct horse battery",
        "uuid": "3f2c8a8e-8d0b-4c6e-9b1a-2f6d1c0e7a11",
    }
    v = samples.get(t, "Sample")
    if f.get("maxLength") and len(v) > int(f["maxLength"]):
        v = v[: int(f["maxLength"])]
    return f'await user.type(screen.getByLabelText("{f["label"]}"), {json.dumps(v)});', v


def _form_test(name: str, fields: list[dict[str, Any]], ref_ids: dict[str, str]) -> str:
    required = [f for f in fields if f["required"] and f["type"] != "boolean"]
    fills = []
    expected: dict[str, Any] = {}
    for f in required:
        sample = _sample(f, ref_ids)
        if sample is None:
            continue
        action, value = sample
        if f["type"] in ("date", "datetime", "time"):
            action = action.replace("await user.type(", "fireEvent.change(").replace(
                f", {json.dumps(value)});", f", {{ target: {{ value: {json.dumps(value)} }} }});"
            )
        fills.append(f"    {action}")
        expected[f["name"]] = value
    uses_fire = any("fireEvent" in x for x in fills)
    lines = [
        "// Created by SDLC Forge (frontend_add_form). These tests are yours to edit.",
        f'import {{ {"fireEvent, " if uses_fire else ""}render, screen }} from "@testing-library/react";',
        'import userEvent from "@testing-library/user-event";',
        'import { describe, expect, it, vi } from "vitest";',
        "",
        f'import {{ {name} }} from "./{name}";',
        "",
        f'describe("{name}", () => {{',
    ]
    if required:
        lines += [
            '  it("reports missing required fields and does not submit", async () => {',
            "    const onSubmit = vi.fn();",
            "    const user = userEvent.setup();",
            f"    render(<{name} onSubmit={{onSubmit}} />);",
            '    await user.click(screen.getByRole("button", { name: "Save" }));',
            '    expect(await screen.findAllByRole("alert")).not.toHaveLength(0);',
            "    expect(onSubmit).not.toHaveBeenCalled();",
            "  });",
            "",
        ]
    lines += [
        '  it("submits valid values", async () => {',
        "    const onSubmit = vi.fn();",
        "    const user = userEvent.setup();",
        f"    render(<{name} onSubmit={{onSubmit}} />);",
        *fills,
        '    await user.click(screen.getByRole("button", { name: "Save" }));',
        "    await vi.waitFor(() => expect(onSubmit).toHaveBeenCalledOnce());",
        "    expect(onSubmit).toHaveBeenCalledWith(",
        f"      expect.objectContaining({json.dumps(expected)}),",
        "      expect.anything(),",
        "    );",
        "  });",
        "});",
    ]
    return "\n".join(lines) + "\n"
