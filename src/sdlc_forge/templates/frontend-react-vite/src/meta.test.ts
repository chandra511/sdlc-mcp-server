import { describe, expect, it } from "vitest";

import { canDo, formatValue, initialValues, toPayload, type EntityMeta, type FieldMeta } from "./meta";

const f = (over: Partial<FieldMeta>): FieldMeta => ({ name: "x", label: "X", type: "string", required: false, nullable: false, ...over });

describe("toPayload", () => {
  it("coerces types and reports errors", () => {
    const fields = [
      f({ name: "qty", type: "integer", required: true }),
      f({ name: "price", type: "decimal", required: true }),
      f({ name: "note", type: "text", nullable: true }),
      f({ name: "email", type: "email", required: true }),
      f({ name: "ok", type: "boolean" }),
      f({ name: "data", type: "json" }),
      f({ name: "title", type: "string", required: true, maxLength: 3 }),
    ];
    const { payload, errors } = toPayload(fields, {
      qty: "2", price: "12.50", note: "", email: "bad", ok: true, data: "{\"a\":1}", title: "long",
    });
    expect(payload).toEqual({ qty: 2, price: "12.50", note: null, ok: true, data: { a: 1 } });
    expect(errors).toEqual({ email: "Must be an email address", title: "At most 3 characters" });
  });

  it("requires required fields on create and sends only changes on edit", () => {
    const fields = [f({ name: "a", required: true }), f({ name: "b" })];
    expect(toPayload(fields, { a: "", b: "" }).errors).toEqual({ a: "Required" });
    const original = initialValues(fields, { id: 1, a: "x", b: "y" });
    expect(toPayload(fields, { ...original, b: "z" }, true, original).payload).toEqual({ b: "z" });
  });
});

describe("canDo", () => {
  const entity = {
    ops: { list: { auth: false, roles: [] }, create: { auth: true, roles: [] }, delete: { auth: true, roles: ["staff"] } },
  } as unknown as EntityMeta;

  it("checks sign-in and roles", () => {
    expect(canDo(entity, "list", null)).toBe(true);
    expect(canDo(entity, "create", null)).toBe(false);
    expect(canDo(entity, "create", { id: 1, role: "customer" })).toBe(true);
    expect(canDo(entity, "delete", { id: 1, role: "customer" })).toBe(false);
    expect(canDo(entity, "delete", { id: 1, role: "staff" })).toBe(true);
    expect(canDo(entity, "update", { id: 1, role: "staff" })).toBe(false);
  });
});

describe("formatValue", () => {
  it("formats empty and boolean values", () => {
    expect(formatValue(f({}), null)).toBe("—");
    expect(formatValue(f({ type: "boolean" }), true)).toBe("Yes");
  });
});
