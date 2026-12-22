// builds the production bundle locally with wrangler's dry run. nothing is deployed or sent anywhere.
// it reads wrangler.toml itself, so the bundle is built with the same compatibility date a deploy uses.
import { execFileSync } from "node:child_process";
import { statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
execFileSync(
  join(root, "node_modules", ".bin", "wrangler"),
  ["deploy", "--dry-run", "--outdir", "dist", "--config", "wrangler.toml"],
  { cwd: root, stdio: "inherit", env: { ...process.env, WRANGLER_SEND_METRICS: "false", CI: "1" } },
);
const bytes = statSync(join(root, "dist", "index.js")).size;
console.log(`bundle: dist/index.js, ${bytes} bytes (${(bytes / 1024).toFixed(1)} KiB)`);
