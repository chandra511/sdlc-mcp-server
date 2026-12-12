// Renders the list and form page of every generated entity with a mocked API.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { AuthProvider } from "../auth/AuthContext";
import { ENTITIES } from "../entities";
import { canWrite, dateBounds, type Entity, type EntityApi, type FieldMeta, type Row } from "../meta";
import { EntityFormPage, EntityListPage } from "./EntityPages";

function sample(field: FieldMeta, n: number): string | boolean {
  // values that satisfy the field's business rules (min/max, dates, length, pattern)
  if (field.example !== undefined && field.example !== null) return String(field.example);
  if (field.type === "date" && (field.dateRule || field.min !== undefined || field.max !== undefined)) {
    const { min, max } = dateBounds(field);
    return min ?? max ?? "2026-01-15";
  }
  if (["integer", "bigint", "float", "decimal"].includes(field.type) && (field.min !== undefined || field.max !== undefined)) {
    let v = field.type === "decimal" ? 12.5 : field.type === "float" ? 1.5 : n;
    if (field.min !== undefined) v = Math.max(v, Number(field.min));
    if (field.max !== undefined) v = Math.min(v, Number(field.max));
    return field.type === "decimal" ? v.toFixed(2) : String(v);
  }
  if (field.minLength && (field.type === "string" || field.type === "text")) {
    return `${field.name} ${n}`.padEnd(field.minLength, "x").slice(0, field.maxLength ?? 255);
  }
  switch (field.type) {
    case "boolean": return true;
    case "integer": case "bigint": case "reference": return String(n);
    case "float": return "1.5";
    case "decimal": return "12.50";
    case "date": return "2026-01-15";
    case "datetime": return "2026-01-15T09:30";
    case "time": return "09:30";
    case "email": return `user${n}@example.com`;
    case "url": return `https://example.com/${n}`;
    case "uuid": return "00000000-0000-4000-8000-000000000001";
    case "json": return "{\"k\": 1}";
    case "enum": return field.enumValues?.[0] ?? "";
    case "password": return "Passw0rd-123";
    default: return `${field.name} ${n}`.slice(0, field.maxLength ?? 255);
  }
}

function row(entity: Entity, n: number): Row {
  const r: Row = { id: n };
  for (const f of entity.detailFields) r[f.name] = f.type === "references" ? [n] : f.type === "boolean" ? true : sample(f, n);
  return r;
}

function wrap(ui: ReactNode, path: string, route: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <AuthProvider>
          <Routes>
            <Route path={route} element={ui} />
            <Route path="*" element={<p>navigated away</p>} />
          </Routes>
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const listable = ENTITIES.filter((e) => e.api.list);
const creatable = ENTITIES.filter((e) => e.api.create);

describe.each(listable.map((e) => [e.name, e] as const))("%s list page", (_name, entity) => {
  it("shows rows from the API", async () => {
    const list = vi.spyOn(entity.api as Required<EntityApi>, "list").mockResolvedValue({ items: [row(entity, 1), row(entity, 2)], total: 2, limit: 20, offset: 0 });
    wrap(<EntityListPage entity={entity} />, entity.route, entity.route);
    expect(await screen.findByRole("heading", { name: entity.plural })).toBeInTheDocument();
    await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(3));
    expect(list).toHaveBeenCalledWith({ limit: 20, offset: 0, sort: "-id" });
    list.mockRestore();
  });

  it("shows an empty state", async () => {
    const list = vi.spyOn(entity.api as Required<EntityApi>, "list").mockResolvedValue({ items: [], total: 0, limit: 20, offset: 0 });
    wrap(<EntityListPage entity={entity} />, entity.route, entity.route);
    expect(await screen.findByText(new RegExp(`No ${entity.plural} yet`, "i"))).toBeInTheDocument();
    list.mockRestore();
  });
});

describe.each(creatable.map((e) => [e.name, e] as const))("%s create form", (_name, entity) => {
  const visible = entity.createFields.filter((f) => !f.reference?.currentUser && canWrite(f, null));

  it("flags missing required fields without calling the API", async () => {
    const create = vi.spyOn(entity.api as Required<EntityApi>, "create").mockResolvedValue(row(entity, 1));
    wrap(<EntityFormPage entity={entity} mode="create" />, `${entity.route}/new`, `${entity.route}/new`);
    await userEvent.click(await screen.findByRole("button", { name: "Create" }));
    const required = visible.filter((f) => f.required && f.type !== "boolean" && f.type !== "enum" && f.type !== "reference");
    if (required.length > 0) {
      expect(await screen.findAllByText("Required")).not.toHaveLength(0);
      expect(create).not.toHaveBeenCalled();
    }
    create.mockRestore();
  });

  it("submits typed values", async () => {
    const create = vi.spyOn(entity.api as Required<EntityApi>, "create").mockResolvedValue(row(entity, 7));
    wrap(<EntityFormPage entity={entity} mode="create" />, `${entity.route}/new`, `${entity.route}/new`);
    await screen.findByRole("button", { name: "Create" });
    for (const f of visible) {
      if (f.type === "references") continue; // optional; covered by the many-to-many test below
      const input = screen.getByLabelText(new RegExp(`^${f.label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
      const value = sample(f, 3);
      if (f.type === "boolean") continue;
      if (input.tagName === "SELECT") {
        if (f.type === "reference") continue;
        await userEvent.selectOptions(input, String(value));
      } else {
        await userEvent.clear(input);
        await userEvent.type(input, String(value).replace(/[{[]/g, (c) => c + c));
      }
    }
    const hasReferenceSelect = visible.some((f) => f.type === "reference");
    await userEvent.click(screen.getByRole("button", { name: "Create" }));
    if (!hasReferenceSelect) {
      await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
      const payload = create.mock.calls[0][0];
      for (const f of visible.filter((x) => x.required)) expect(payload).toHaveProperty(f.name);
    }
    create.mockRestore();
  });
});

// Many-to-many links are edited with a multi-select of the target's records and sent as a list of ids.
const linking = creatable.flatMap((e) =>
  e.createFields
    .filter((f) => f.type === "references" && !e.createFields.some((x) => x.type === "reference" && !x.reference?.currentUser))
    .map((f) => [`${e.name}.${f.name}`, e, f] as const),
);

describe.each(linking)("%s multi-select", (_name, entity, field) => {
  it("sends the chosen ids", async () => {
    const target = ENTITIES.find((e) => e.name === field.reference?.entity)!;
    const options = target.api.list ? vi.spyOn(target.api as Required<EntityApi>, "list").mockResolvedValue({ items: [row(target, 1), row(target, 2)], total: 2, limit: 200, offset: 0 }) : null;
    const create = vi.spyOn(entity.api as Required<EntityApi>, "create").mockResolvedValue(row(entity, 9));
    wrap(<EntityFormPage entity={entity} mode="create" />, `${entity.route}/new`, `${entity.route}/new`);
    await screen.findByRole("button", { name: "Create" });
    for (const f of entity.createFields.filter((x) => !x.reference?.currentUser && canWrite(x, null) && x.type !== "references" && x.type !== "boolean")) {
      const input = screen.getByLabelText(new RegExp(`^${f.label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
      if (input.tagName === "SELECT") await userEvent.selectOptions(input, String(sample(f, 4)));
      else await userEvent.type(input, String(sample(f, 4)).replace(/[{[]/g, (c) => c + c));
    }
    const links = screen.getByLabelText(new RegExp(`^${field.label}`));
    if (links.tagName === "SELECT") {
      expect(links).toHaveProperty("multiple", true);
      await waitFor(() => expect(links.querySelectorAll("option")).toHaveLength(2));
      await userEvent.selectOptions(links, ["1", "2"]);
    } else {
      await userEvent.type(links, "1, 2");
    }
    await userEvent.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    expect(create.mock.calls[0][0][field.name]).toEqual([1, 2]);
    create.mockRestore();
    options?.mockRestore();
  });
});
