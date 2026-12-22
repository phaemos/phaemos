import { defineConfig, devices } from '@playwright/test';

// browser tests against a production build of the dashboard served on port 3100 (or E2E_BASE_URL), talking to an API on
// port 8100 (or E2E_API_URL).
// Build first with the values in e2e/README.md, then `npm run test:e2e`. The browser binaries are downloaded at run
// time (`npx playwright install chromium`) and never committed.
const SITE = process.env.E2E_BASE_URL ?? 'http://localhost:3100';
const PORT = new URL(SITE).port || '80';

export default defineConfig({
  testDir: 'e2e',
  globalSetup: './e2e/global-setup.ts',
  // two at a time: the API rate limits sign-in to five a minute from one address and the suite stays light on the machine
  workers: 2,
  retries: process.env.CI ? 1 : 0,
  forbidOnly: Boolean(process.env.CI),
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  use: {
    baseURL: SITE,
    trace: 'retain-on-failure',
    ...devices['Desktop Chrome'],
  },
  webServer: {
    command: 'node e2e/serve.mjs',
    env: { PORT: String(PORT) },
    url: SITE,
    // a server already on the port is reused only when asked for, so a run never tests some other app that took it
    reuseExistingServer: Boolean(process.env.E2E_REUSE_SERVER),
    timeout: 120_000,
  },
});
