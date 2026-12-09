// Starts the generated backend for end-to-end tests: a fresh SQLite database, migrated and seeded.
import { spawn, spawnSync } from "node:child_process";
import { existsSync, rmSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const port = process.argv[2] ?? "8001";
const backend = resolve(dirname(fileURLToPath(import.meta.url)), "..", "..", "backend");
const runtime = process.execPath;
if (!existsSync(runtime)) {
  console.error(`backend runtime not found at ${runtime}; run backend_install first`);
  process.exit(1);
}
const dbFile = join(backend, "e2e.db");
rmSync(dbFile, { force: true });
const env = { ...process.env, ENVIRONMENT: "test", DATABASE_URL: "sqlite:///./e2e.db", SECRET_KEY: "e2e-only-secret-key-0123456789abcdef" };

for (const args of [["node_modules/tsx/dist/cli.mjs", "src/db/cli.ts", "up", "--schema-if-empty"], ["node_modules/tsx/dist/cli.mjs", "src/seed.ts", "--count", "3", "--force"]]) {
  const r = spawnSync(runtime, args, { cwd: backend, env, stdio: "inherit" });
  if (r.status !== 0) process.exit(r.status ?? 1);
}
const server = spawn(runtime, ["node_modules/tsx/dist/cli.mjs", "src/server.ts", "--host", "127.0.0.1", "--port", port], {
  cwd: backend,
  env,
  stdio: "inherit",
});
const stop = () => server.kill();
process.on("SIGINT", stop);
process.on("SIGTERM", stop);
server.on("exit", (code) => process.exit(code ?? 0));
