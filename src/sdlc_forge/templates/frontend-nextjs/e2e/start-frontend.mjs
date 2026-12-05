// Builds the app and starts the standalone production server (what the container runs) on 127.0.0.1:<port>.
// With E2E_DEV=1 it starts `next dev` instead. BACKEND_URL is read by the API route handlers at request time.
import { spawn, spawnSync } from "node:child_process";
import { cpSync, existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const port = process.argv[2] ?? process.env.PORT ?? "3000";
const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const next = join(root, "node_modules", "next", "dist", "bin", "next");
const run = (args, env) => spawn(process.execPath, args, { cwd: root, env: { ...process.env, ...env }, stdio: "inherit" });

let server;
if (process.env.E2E_DEV) {
  server = run([next, "dev", "--hostname", "127.0.0.1", "--port", port]);
} else {
  const build = spawnSync(process.execPath, [next, "build"], { cwd: root, stdio: "inherit" });
  if (build.status !== 0) process.exit(build.status ?? 1);
  const standalone = join(root, ".next", "standalone");
  cpSync(join(root, ".next", "static"), join(standalone, ".next", "static"), { recursive: true });
  if (existsSync(join(root, "public"))) cpSync(join(root, "public"), join(standalone, "public"), { recursive: true });
  server = run([join(standalone, "server.js")], { PORT: port, HOSTNAME: "127.0.0.1", NODE_ENV: "production" });
}
const stop = () => server.kill();
process.on("SIGINT", stop);
process.on("SIGTERM", stop);
server.on("exit", (code) => process.exit(code ?? 0));
