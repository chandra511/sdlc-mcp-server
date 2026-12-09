import { defineConfig, devices } from "@playwright/test";

// End-to-end tests run the real backend (fresh SQLite database, migrated and seeded) and the Vite dev server.
const BACKEND_PORT = 8011;
const FRONTEND_PORT = 5183;

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: [["list"], ["junit", { outputFile: "test-results/e2e-junit.xml" }]],
  use: {
    baseURL: `http://127.0.0.1:${FRONTEND_PORT}`,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command: `node e2e/start-backend.mjs ${BACKEND_PORT}`,
      url: `http://127.0.0.1:${BACKEND_PORT}/healthz`,
      timeout: 120_000,
      reuseExistingServer: false,
    },
    {
      command: `npx vite --host 127.0.0.1 --port ${FRONTEND_PORT} --strictPort`,
      url: `http://127.0.0.1:${FRONTEND_PORT}`,
      timeout: 120_000,
      reuseExistingServer: false,
      env: { BACKEND_URL: `http://127.0.0.1:${BACKEND_PORT}` },
    },
  ],
});
