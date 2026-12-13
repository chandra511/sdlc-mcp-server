// End-to-end: sign up, sign in, browse every list the user may see, and create every entity the user may
// create, through the real UI against the real API. Driven by the generated metadata.
import { readFileSync } from "node:fs";

import { expect, test, type Page } from "@playwright/test";

// Playwright runs from the frontend folder.
const meta = JSON.parse(readFileSync("src/entities.meta.json", "utf-8"));
const config = JSON.parse(readFileSync("src/app.config.json", "utf-8"));

interface Field { name: string; label: string; type: string; required: boolean; maxLength?: number; enumValues?: string[]; dateRule?: string; reference?: { entity: string; currentUser?: boolean } }
interface Op { auth: boolean; roles: string[] }
interface Meta { name: string; label: string; plural: string; route: string; createFields: Field[]; ops: Record<string, Op | undefined> }

const entities = meta.entities as unknown as Meta[];
const ROLE = config.defaultRole as string | null;
const allowed = (op?: Op) => Boolean(op) && (op!.roles.length === 0 || (ROLE !== null && op!.roles.includes(ROLE)));
const stamp = Date.now() % 100000;

// Dates relative to today, on the side the field's date rule allows.
function day(f: Field): string {
  const d = new Date();
  d.setDate(d.getDate() + (f.dateRule === "past" || f.dateRule === "today_or_past" ? -7 : 7));
  return d.toISOString().slice(0, 10);
}

function value(f: Field): string {
  switch (f.type) {
    case "integer": case "bigint": return "3";
    case "float": return "2.5";
    case "decimal": return "9.99";
    case "date": return day(f);
    case "datetime": return `${day(f)}T10:00`;
    case "time": return "10:00";
    case "email": return `e2e${stamp}@example.com`;
    case "url": return "https://example.com";
    case "uuid": return "00000000-0000-4000-8000-<revision>";
    case "json": return "{}";
    case "password": return "E2e-Passw0rd!";
    default: return `E2E ${f.name} ${stamp}`.slice(0, f.maxLength ?? 255);
  }
}

async function fill(page: Page, f: Field) {
  const input = page.getByLabel(new RegExp(`^${f.label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
  if (f.type === "boolean" || f.type === "references") return; // optional many-to-many links
  if (f.type === "enum") return input.selectOption(f.enumValues![0]);
  if (f.type === "reference") {
    const tag = await input.evaluate((el) => el.tagName);
    if (tag === "SELECT") {
      await expect(input.locator("option").nth(1)).toBeAttached();
      return input.selectOption({ index: 1 });
    }
    return input.fill("1");
  }
  return input.fill(value(f));
}

test("sign up, browse and create through the UI", async ({ page }) => {
  await page.goto("/");
  if (config.authEnabled) {
    await page.goto("/register");
    for (const f of config.registerFields as Field[]) await fill(page, f);
    await page.getByRole("button", { name: "Create account" }).click();
    await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
  }

  for (const e of entities.filter((x) => allowed(x.ops.list))) {
    await page.goto(e.route);
    await expect(page.getByRole("heading", { name: e.plural })).toBeVisible();
    await expect(page.getByRole("table").or(page.getByText(/yet\./))).toBeVisible();
  }

  for (const e of entities.filter((x) => allowed(x.ops.create))) {
    await page.goto(`${e.route}/new`);
    await expect(page.getByRole("heading", { name: `New ${e.label.toLowerCase()}` })).toBeVisible();
    for (const f of e.createFields.filter((x) => x.reference?.currentUser)) {
      // Filled in with the signed-in user; it must not be editable.
      await expect(page.getByLabel(new RegExp(`^${f.label}`))).toHaveCount(0);
    }
    for (const f of e.createFields.filter((x) => !x.reference?.currentUser)) await fill(page, f);
    await page.getByRole("button", { name: "Create" }).click();
    await expect(page.getByRole("alert").filter({ hasText: /\S/ })).toHaveCount(0);
    await expect(page.getByRole("heading", { name: new RegExp(e.label) }).first()).toBeVisible();
    await expect(page).not.toHaveURL(/\/new$/);
  }
});
