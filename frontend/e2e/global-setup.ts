import { chmodSync, mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { request, type APIRequestContext } from '@playwright/test';

// the machine the seeded rows belong to. The accessibility scans open its page and the lists that show it.
const SEED_MACHINE = 'E2E press line one';

// a few real rows through the API, so the signed-in lists are scanned with a table and not only an empty state: one machine
// with one reading, one open alert raised by a rule on that reading and one ticket about the machine. A later run reuses
// them. Nothing here touches any database but the test API's own.
async function seedRows(ctx: APIRequestContext, api: string, token: string): Promise<{ id: string; name: string }> {
  const headers = { Authorization: `Bearer ${token}` };
  const ok = async (what: string, res: Awaited<ReturnType<APIRequestContext['get']>>) => {
    if (!res.ok()) throw new Error(`seeding ${what} failed with ${res.status()}: ${(await res.text()).slice(0, 200)}`);
    return res.json();
  };
  const machines = (await ok('the machine list', await ctx.get(`${api}/api/v1/devices`, { headers, params: { search: SEED_MACHINE } }))) as { id: string; name: string }[];
  let machine: { id: string; name: string } | undefined;
  for (const m of machines) {
    const open = (await ok('the alert list', await ctx.get(`${api}/api/v1/alerts`, { headers, params: { device_id: m.id, resolved: false } }))) as unknown[];
    if (open.length > 0) machine = m;
  }
  if (!machine) {
    // a machine's key is shown once, when it is made, so a machine without its alert is left and a new one is made
    const made = (await ok('a machine', await ctx.post(`${api}/api/v1/devices`, {
      headers,
      data: { name: machines.length === 0 ? SEED_MACHINE : `${SEED_MACHINE} ${Date.now()}`, location: 'Line one', type: 'esp32' },
    }))) as { id: string; name: string; api_key: string };
    // a rule with no hold raises its alert on the first reading over the limit
    await ok('an alert rule', await ctx.post(`${api}/api/v1/alert-rules`, {
      headers,
      data: { device_id: made.id, metric: 'temperature', condition: 'gt', threshold: 30, severity: 'warning', for_seconds: 0 },
    }));
    await ok('a reading', await ctx.post(`${api}/api/v1/telemetry`, {
      headers: { 'X-API-Key': made.api_key },
      data: { node_type: 'esp32', temperature: 45.5, humidity: 41.2, pressure: 1012.4, vibration_x: 0.02, vibration_y: 0.03, vibration_z: 0.98 },
    }));
    machine = { id: made.id, name: made.name };
  }
  const tickets = (await ok('the ticket list', await ctx.get(`${api}/api/v1/tickets`, { headers, params: { device_id: machine.id } }))) as unknown[];
  if (tickets.length === 0) {
    await ok('a ticket', await ctx.post(`${api}/api/v1/tickets`, {
      headers,
      data: { device_id: machine.id, title: 'Check the press bearing temperature', description: 'Raised for the accessibility scans.', priority: 'medium' },
    }));
  }
  return machine;
}

// signs the test account in once for the whole run, so the suite stays inside the API's limit of five sign-ins a
// minute from one address. The account and its password come from the environment and are never written to the repo.
export default async function globalSetup(): Promise<void> {
  const api = process.env.E2E_API_URL ?? 'http://localhost:8100';
  const email = process.env.E2E_EMAIL;
  const password = process.env.E2E_PASSWORD;
  if (!email || !password) {
    throw new Error('Set E2E_EMAIL and E2E_PASSWORD to an account in the test API (see e2e/README.md).');
  }
  const ctx = await request.newContext();
  try {
    // the first request to each kind of page is the slowest, so it is made here and not inside a timed test
    const site = process.env.E2E_BASE_URL ?? 'http://localhost:3100';
    for (const path of ['/', '/contact', '/login', '/dashboard']) await ctx.get(`${site}${path}`, { maxRedirects: 0 });

    const res = await ctx.post(`${api}/api/v1/auth/login`, { data: { email, password } });
    if (!res.ok()) throw new Error(`sign-in for the test account failed with ${res.status()}`);
    const body = (await res.json()) as { access_token?: string; mfa_required?: boolean };
    if (!body.access_token) throw new Error('the test account must not have two-step sign-in turned on');
    // playwright loads this file as CommonJS, so the folder comes from __dirname rather than import.meta
    const dir = join(__dirname, '..', 'playwright', '.auth');
    mkdirSync(dir, { recursive: true });
    // the token is a live credential for the test account, so only the owner of the file may read it
    const file = join(dir, 'session.json');
    writeFileSync(file, JSON.stringify({ access_token: body.access_token }), { mode: 0o600 });
    // the mode above only applies to a new file: one left by an earlier run keeps its own mode until set here
    chmodSync(file, 0o600);
    const machine = await seedRows(ctx, api, body.access_token);
    writeFileSync(join(dir, 'seed.json'), JSON.stringify(machine));
  } finally {
    await ctx.dispose();
  }
}
