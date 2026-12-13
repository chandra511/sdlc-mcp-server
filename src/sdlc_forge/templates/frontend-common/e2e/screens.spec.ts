// UX audit: opens every designed screen (src/screens.meta.json) as a user who may use it, checks it with
// axe-core against WCAG 2.1 A/AA, and saves a screenshot to ../docs/ux/screenshots/<screen>.png.
// The findings go to test-results/ux-audit.json (ux_audit reads them). Serious or critical problems fail.
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";

import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

interface Screen { name: string; title: string; route: string; roles: string[] }

const screens = (JSON.parse(readFileSync("src/screens.meta.json", "utf-8")) as { screens: Screen[] }).screens;
const SEED_PASSWORD = "ChangeMe-Seed-123"; // the generated seed's development password
const SHOTS = "../docs/ux/screenshots";
const report: Record<string, unknown>[] = [];

test.describe.configure({ mode: "serial" });

test.afterAll(() => {
  mkdirSync("test-results", { recursive: true });
  writeFileSync("test-results/ux-audit.json", JSON.stringify({ screens: report }, null, 2));
});

test("screens are designed", () => {
  test.skip(screens.length === 0, "no screens in the UX design (ux_screens_define)");
  expect(new Set(screens.map((s) => s.route)).size).toBe(screens.length);
});

for (const screen of screens) {
  test(`${screen.title} is accessible`, async ({ page }) => {
    const role = screen.roles.find((r) => r !== "visitor") ?? "visitor";
    if (!screen.roles.includes("visitor")) {
      // demo accounts seeded per role: <role>@example.com
      await page.goto("/login");
      await page.getByLabel(/^Email/).fill(`${role}@example.com`);
      await page.getByLabel(/^Password/).fill(SEED_PASSWORD);
      await page.getByRole("button", { name: "Sign in" }).click();
      await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
    }
    await page.goto(screen.route);
    await expect(page.getByRole("heading", { level: 1, name: screen.title })).toBeVisible();
    await expect(page.getByRole("status")).toHaveCount(0, { timeout: 10_000 }); // data loaded
    mkdirSync(SHOTS, { recursive: true });
    await page.screenshot({ path: `${SHOTS}/${screen.name}.png`, fullPage: true });
    const result = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
    const violations = result.violations.map((v) => ({
      id: v.id,
      impact: v.impact,
      help: v.help,
      nodes: v.nodes.length,
      where: v.nodes.slice(0, 3).map((n) => `${n.target.join(" ")}: ${n.failureSummary ?? ""}`.slice(0, 300)),
    }));
    report.push({ screen: screen.name, route: screen.route, role, screenshot: `docs/ux/screenshots/${screen.name}.png`, violations });
    const blocking = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(blocking, JSON.stringify(blocking, null, 2)).toEqual([]);
  });
}
