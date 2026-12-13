// Renders every screen of the UX design (src/screens.meta.json) with a mocked API.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen as view } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AuthProvider } from "../auth/AuthContext";
import { ENTITIES } from "../entities";
import type { FieldMeta, Row } from "../meta";
import { SCREENS, type ScreenMeta } from "../screens";
import { TestRouter } from "../test/router";
import { ScreenPage } from "./ScreenPage";

function value(f: FieldMeta, n: number): unknown {
  if (f.example !== undefined && f.example !== null) return f.example;
  switch (f.type) {
    case "boolean":
      return true;
    case "integer":
    case "bigint":
    case "reference":
      return n;
    case "float":
    case "decimal":
      return "12.50";
    case "date":
      return new Date().toISOString().slice(0, 10);
    case "datetime":
      return new Date().toISOString();
    case "enum":
      return f.enumValues?.[n % (f.enumValues.length || 1)] ?? "";
    case "references":
      return [n];
    default:
      return `${f.label} ${n}`;
  }
}

function rows(entityName: string, count: number): Row[] {
  const entity = ENTITIES.find((e) => e.name === entityName)!;
  return Array.from({ length: count }, (_, i) => {
    const r: Row = { id: i + 1 };
    for (const f of entity.detailFields) if (f.name !== "id") r[f.name] = value(f, i + 1);
    return r;
  });
}

function wrap(ui: ReactNode, path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <TestRouter path={path}>
        <AuthProvider>{ui}</AuthProvider>
      </TestRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.restoreAllMocks());

describe("screen design", () => {
  it("gives every screen its own route", () => {
    const routes = SCREENS.map((s) => s.route);
    expect(new Set(routes).size).toBe(routes.length);
  });
});

const entityNames = (s: ScreenMeta): string[] => [...new Set([s.entity, ...(s.widgets ?? []).map((w) => w.entity)].filter((n): n is string => Boolean(n)))];

describe.each(SCREENS.map((s) => [s.name, s] as const))("%s screen", (_name, s) => {
  it("renders with data from the API", async () => {
    for (const name of entityNames(s)) {
      const entity = ENTITIES.find((e) => e.name === name);
      if (entity?.api.list) {
        const items = rows(name, 3);
        vi.spyOn(entity.api, "list").mockResolvedValue({ items, total: items.length, limit: 200, offset: 0 });
      }
    }
    wrap(<ScreenPage screen={s} />, s.route);
    expect(await view.findByRole("heading", { level: 1, name: s.title })).toBeInTheDocument();
    if (s.type === "form" || s.type === "wizard") {
      const multi = s.type === "wizard" && (s.steps?.length ?? 0) > 1;
      expect(view.getByRole("button", { name: multi ? "Next" : "Create" })).toBeInTheDocument();
    }
    if (s.type === "board") {
      for (const column of s.columns ?? []) expect((await view.findAllByText(column)).length).toBeGreaterThan(0);
    }
    if (s.type === "calendar") expect(await view.findByRole("table")).toBeInTheDocument();
  });
});
