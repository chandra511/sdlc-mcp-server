import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Entity, FieldMeta } from "../meta";
import { MAX_NAMED, RelatedValue } from "./RelatedValue";

const get = vi.fn(async (id: string) => {
  if (id === "404") throw new Error("not found");
  return { id: Number(id), name: `Item ${id}` };
});
const target: Entity = {
  name: "Item",
  label: "Item",
  plural: "Items",
  route: "/items",
  idType: "integer",
  titleField: "name",
  listFields: [],
  detailFields: [],
  createFields: [],
  updateFields: [],
  ops: { get: { auth: false, roles: [] } },
  api: { get },
};
const restricted: Entity = { ...target, name: "Secret", ops: { get: { auth: false, roles: ["admin"] } } };

vi.mock("../entities", () => ({
  entityByName: (name: string) => ({ Item: target, Secret: restricted })[name],
}));
vi.mock("../auth/AuthContext", () => ({ useAuth: () => ({ user: { id: 1, role: "customer" } }) }));

function field(entity: string, type: "reference" | "references" = "reference"): FieldMeta {
  return { name: "x", label: "X", type, required: false, nullable: true, reference: { entity } };
}

function show(f: FieldMeta, value: unknown) {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <p data-testid="v">
        <RelatedValue field={f} value={value} />
      </p>
    </QueryClientProvider>,
  );
}

describe("RelatedValue", () => {
  it("names a referenced record", async () => {
    show(field("Item"), 3);
    expect(await screen.findByText("Item 3")).toBeInTheDocument();
  });

  it("names linked records and keeps unreadable ones as ids", async () => {
    show(field("Item", "references"), [1, 404]);
    expect(await screen.findByText("Item 1, #404")).toBeInTheDocument();
  });

  it("counts links beyond the ones it looks up", async () => {
    const ids = Array.from({ length: MAX_NAMED + 2 }, (_, i) => i + 1);
    show(field("Item", "references"), ids);
    expect(await screen.findByText(/and 2 more$/)).toBeInTheDocument();
  });

  it("shows ids when the user may not read the target, and a dash when empty", () => {
    show(field("Secret"), 7);
    expect(screen.getByTestId("v")).toHaveTextContent("7");
    show(field("Item", "references"), []);
    expect(screen.getAllByTestId("v")[1]).toHaveTextContent("—");
  });
});
