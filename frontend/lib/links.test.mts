// run with `npm test`, which uses the Node test runner with type stripping.
// lib/links.ts reads the two public addresses when it loads, so each case sets them and imports a fresh copy (a query on the
// address gives a new module).
import { test, after } from 'node:test';
import assert from 'node:assert/strict';

const saved = { site: process.env.NEXT_PUBLIC_SITE_URL, app: process.env.NEXT_PUBLIC_APP_URL };
after(() => {
  for (const [k, v] of [['NEXT_PUBLIC_SITE_URL', saved.site], ['NEXT_PUBLIC_APP_URL', saved.app]] as const) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
});

let n = 0;
async function linksWith(site?: string, app?: string): Promise<typeof import('./links.ts')> {
  if (site === undefined) delete process.env.NEXT_PUBLIC_SITE_URL;
  else process.env.NEXT_PUBLIC_SITE_URL = site;
  if (app === undefined) delete process.env.NEXT_PUBLIC_APP_URL;
  else process.env.NEXT_PUBLIC_APP_URL = app;
  n += 1;
  return import(`./links.ts?case=${n}`);
}

test('with one address every link is a plain path', async () => {
  for (const [site, app] of [[undefined, undefined], ['https://phaemos.com', undefined], ['https://phaemos.com', 'https://phaemos.com/']] as const) {
    const l = await linksWith(site, app);
    assert.equal(l.isSplit, false);
    assert.equal(l.siteHref('/blog'), '/blog');
    assert.equal(l.appHref('/dashboard'), '/dashboard');
    assert.equal(l.appHref('devices/1'), '/devices/1');
    assert.equal(l.appPath('/dashboard'), '/dashboard');
    assert.equal(l.isOverviewPath('/dashboard'), true);
    assert.equal(l.isOverviewPath('/'), false);
  }
});

test('with one address the main button follows the sign-in marker', async () => {
  const l = await linksWith();
  assert.deepEqual(l.dashboardCta(true), { href: '/dashboard', label: 'Open dashboard' });
  assert.deepEqual(l.dashboardCta(false), { href: '/login', label: 'Sign in' });
});

test('with two addresses a link that crosses is absolute and the overview is the dashboard root', async () => {
  const l = await linksWith('https://phaemos.com', 'https://dashboard.phaemos.com');
  assert.equal(l.isSplit, true);
  assert.equal(l.siteHref('/blog'), 'https://phaemos.com/blog');
  assert.equal(l.siteHref('/'), 'https://phaemos.com');
  assert.equal(l.appHref('/dashboard'), 'https://dashboard.phaemos.com/');
  assert.equal(l.appHref('/devices/1'), 'https://dashboard.phaemos.com/devices/1');
  assert.equal(l.appPath('/dashboard'), '/');
  assert.equal(l.appPath('/alerts'), '/alerts');
  assert.equal(l.isOverviewPath('/'), true);
  assert.equal(l.isOverviewPath('/dashboard'), true);
  assert.equal(l.isOverviewPath('/alerts'), false);
});

test('with two addresses the site cannot see the sign-in, so the button always reads Dashboard', async () => {
  const l = await linksWith('https://phaemos.com', 'https://dashboard.phaemos.com');
  assert.deepEqual(l.dashboardCta(true), { href: 'https://dashboard.phaemos.com/', label: 'Dashboard' });
  assert.deepEqual(l.dashboardCta(false), { href: 'https://dashboard.phaemos.com/', label: 'Dashboard' });
});

test('an address that cannot be read counts as one address', async () => {
  const l = await linksWith('https://phaemos.com', 'not a url');
  assert.equal(l.isSplit, false);
  assert.equal(l.appHref('/dashboard'), '/dashboard');
});

test('siteAbsolute prints the full site address', async () => {
  let l = await linksWith();
  assert.equal(l.siteAbsolute('/privacy'), 'https://phaemos.com/privacy', 'the production address by default');
  l = await linksWith('https://staging.example.test///');
  assert.equal(l.siteAbsolute('terms'), 'https://staging.example.test/terms', 'the configured one, with no trailing slashes');
  l = await linksWith('https://phaemos.com', 'https://dashboard.phaemos.com');
  assert.equal(l.siteAbsolute('/security'), 'https://phaemos.com/security');
});
