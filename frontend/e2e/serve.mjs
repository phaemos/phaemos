// serves the production build the way the Docker image does: the standalone server with the built static files beside
// it. `next start` warns that it does not support the standalone output, so the tests use what production runs.
import { cpSync, existsSync } from 'node:fs';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const standalone = `${root}.next/standalone`;
if (!existsSync(`${standalone}/server.js`)) {
  console.error('No production build found. Run npm run build first (see e2e/README.md).');
  process.exit(1);
}
cpSync(`${root}.next/static`, `${standalone}/.next/static`, { recursive: true });
cpSync(`${root}public`, `${standalone}/public`, { recursive: true });

const server = spawn(process.execPath, ['server.js'], {
  cwd: standalone,
  stdio: 'inherit',
  env: { ...process.env, PORT: process.env.PORT ?? '3100', HOSTNAME: 'localhost' },
});
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => server.kill(signal));
server.on('exit', (code) => process.exit(code ?? 0));
