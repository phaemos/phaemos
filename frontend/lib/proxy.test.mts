// run with `npm test`, which uses the Node test runner with type stripping.
// calls the real proxy() from proxy.ts with constructed requests. proxy.ts reads its addresses and keys when it loads, so each
// configuration imports a fresh copy (a query on the address gives a new module). What the proxy decided is read from the response the
// way Next reads it: a Location header for a redirect, x-middleware-rewrite for a rewrite and x-middleware-next for a pass.
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { NextRequest } from 'next/server.js';

const KEYS = ['NEXT_PUBLIC_SITE_URL', 'NEXT_PUBLIC_APP_URL', 'NEXT_PUBLIC_API_URL', 'NEXT_PUBLIC_TURNSTILE_SITE_KEY', 'NEXT_PUBLIC_GA_ID', 'NODE_ENV'] as const;
// Next's types make NODE_ENV read-only. The tests set it like any other value.
const env = process.env as Record<string, string | undefined>;
const saved = Object.fromEntries(KEYS.map((k) => [k, env[k]]));
after(() => {
  for (const k of KEYS) {
    if (saved[k] === undefined) delete env[k];
    else env[k] = saved[k];
  }
});

type Env = Partial<Record<(typeof KEYS)[number], string>>;
type Proxy = typeof import('../proxy.ts');

let n = 0;
async function proxyWith(values: Env = {}): Promise<Proxy['proxy']> {
  for (const k of KEYS) {
    if (values[k] === undefined) delete env[k];
    else env[k] = values[k];
  }
  n += 1;
  return ((await import(`../proxy.ts?case=${n}`)) as Proxy).proxy;
}

const UUID = '3f2a6c1e-8b4d-4e7a-9c2f-1a2b3c4d5e6f';

function req(href: string, opts: { cookie?: string; host?: string } = {}) {
  const url = new URL(href);
  const headers: Record<string, string> = { host: opts.host ?? url.host };
  if (opts.cookie) headers.cookie = opts.cookie;
  return new NextRequest(url, { headers });
}

function outcome(res: Response) {
  return {
    status: res.status,
    location: res.headers.get('location'),
    rewrite: res.headers.get('x-middleware-rewrite'),
    next: res.headers.get('x-middleware-next') === '1',
    csp: res.headers.get('content-security-policy') ?? '',
    // the request headers a pass or rewrite hands on to the page
    nonceToPage: res.headers.get('x-middleware-request-x-nonce'),
    cspToPage: res.headers.get('x-middleware-request-content-security-policy'),
  };
}

const nonceIn = (csp: string) => /'nonce-([^']+)'/.exec(csp)?.[1] ?? null;
const SIGNED = 'signed_in=1';

// ---- one address ----

test('a private page without the marker goes to sign in with the page in next', async () => {
  const proxy = await proxyWith();
  const o = outcome(proxy(req(`https://phaemos.test/devices/${UUID}?range=24h`)));
  assert.equal(o.status, 307);
  const to = new URL(o.location ?? '');
  assert.equal(to.origin, 'https://phaemos.test');
  assert.equal(to.pathname, '/login');
  assert.equal(to.searchParams.get('next'), `/devices/${UUID}?range=24h`);
  // the page's own query goes inside next and nothing else from the request comes along
  assert.deepEqual([...to.searchParams.keys()], ['next']);
});

test('the overview without the marker goes to sign in with no next', async () => {
  const proxy = await proxyWith();
  const o = outcome(proxy(req('https://phaemos.test/dashboard')));
  assert.equal(o.status, 307);
  assert.equal(o.location, 'https://phaemos.test/login');
});

test('only signed_in=1 counts as the marker', async () => {
  const proxy = await proxyWith();
  for (const cookie of ['signed_in=0', 'signed_in=', 'token=abc.def.ghi', 'xsigned_in=1']) {
    assert.equal(outcome(proxy(req('https://phaemos.test/alerts', { cookie }))).status, 307, cookie);
  }
  assert.equal(outcome(proxy(req('https://phaemos.test/alerts', { cookie: `theme=dark; ${SIGNED}` }))).next, true);
});

test('every private path is guarded and a path that only starts the same is not', async () => {
  const proxy = await proxyWith();
  for (const p of ['/dashboard', '/devices', '/alerts', '/tickets/5', '/compare', '/models', '/admin/users', '/profile']) {
    assert.equal(outcome(proxy(req(`https://phaemos.test${p}`))).status, 307, p);
  }
  // not a dashboard path: the 404 page, not a sign-in
  const o = outcome(proxy(req('https://phaemos.test/dashboards')));
  assert.equal(o.next, true);
  assert.equal(o.location, null);
});

test('a signed-in private page passes with the strict policy and its nonce handed to the page', async () => {
  const proxy = await proxyWith({ NODE_ENV: 'production', NEXT_PUBLIC_API_URL: 'https://api.phaemos.test' });
  const o = outcome(proxy(req('https://phaemos.test/alerts', { cookie: SIGNED })));
  assert.equal(o.next, true);
  const nonce = nonceIn(o.csp);
  assert.ok(nonce, 'the policy carries a nonce');
  assert.match(o.csp, /'strict-dynamic'/);
  assert.match(o.csp, /'sha256-[A-Za-z0-9+/=]+'/, 'the theme script is allowed by its hash');
  assert.doesNotMatch(o.csp, /'unsafe-inline'[^;]*;?\s*$|script-src[^;]*'unsafe-inline'/, 'no inline script by default');
  assert.doesNotMatch(o.csp, /unsafe-eval/, 'production never allows eval');
  assert.match(o.csp, /connect-src 'self' https:\/\/api\.phaemos\.test wss:\/\/api\.phaemos\.test/);
  assert.equal(o.nonceToPage, nonce);
  assert.equal(o.cspToPage, o.csp);
});

test('each request gets its own nonce', async () => {
  const proxy = await proxyWith();
  const a = nonceIn(outcome(proxy(req('https://phaemos.test/alerts', { cookie: SIGNED }))).csp);
  const b = nonceIn(outcome(proxy(req('https://phaemos.test/alerts', { cookie: SIGNED }))).csp);
  assert.ok(a && b);
  assert.notEqual(a, b);
});

test('the sign-in, invitation and reset pages are open but get the strict policy', async () => {
  const proxy = await proxyWith();
  for (const p of ['/login', '/accept-invite', '/reset-password']) {
    const o = outcome(proxy(req(`https://phaemos.test${p}`)));
    assert.equal(o.next, true, p);
    assert.ok(nonceIn(o.csp), p);
  }
});

test('public site pages pass with the fixed site policy and no nonce', async () => {
  const proxy = await proxyWith();
  for (const p of ['/', '/blog/introducing-phaemos', '/privacy', '/status', '/contact']) {
    const o = outcome(proxy(req(`https://phaemos.test${p}`)));
    assert.equal(o.next, true, p);
    assert.equal(nonceIn(o.csp), null, p);
    assert.match(o.csp, /script-src 'self' 'unsafe-inline'/, p);
    assert.equal(o.nonceToPage, null, p);
  }
});

test('the site policy names Turnstile and the analytics tag only when their keys are set', async () => {
  let proxy = await proxyWith();
  let csp = outcome(proxy(req('https://phaemos.test/contact'))).csp;
  assert.doesNotMatch(csp, /challenges\.cloudflare\.com|googletagmanager/);
  proxy = await proxyWith({ NEXT_PUBLIC_TURNSTILE_SITE_KEY: '1x00000000000000000000AA', NEXT_PUBLIC_GA_ID: 'G-TEST000000' });
  csp = outcome(proxy(req('https://phaemos.test/contact'))).csp;
  assert.match(csp, /frame-src https:\/\/challenges\.cloudflare\.com/);
  assert.match(csp, /https:\/\/www\.googletagmanager\.com/);
});

test('the development server allows eval and production does not', async () => {
  let proxy = await proxyWith({ NODE_ENV: 'development' });
  assert.match(outcome(proxy(req('https://phaemos.test/blog'))).csp, /'unsafe-eval'/);
  proxy = await proxyWith({ NODE_ENV: 'production' });
  assert.doesNotMatch(outcome(proxy(req('https://phaemos.test/blog'))).csp, /'unsafe-eval'/);
});

test('/api/, framework, Vercel and static files are never sent to sign in', async () => {
  const proxy = await proxyWith();
  for (const p of ['/api/anything', '/api/v1/devices', '/_next/data/x.json', '/_vercel/insights/script.js', '/logo.png', '/robots.txt', '/.well-known/security.txt']) {
    const o = outcome(proxy(req(`https://phaemos.test${p}`)));
    assert.equal(o.next, true, p);
    assert.equal(o.location, null, p);
    assert.equal(nonceIn(o.csp), null, p);
  }
});

test('a private page that ends like a file still needs a session', async () => {
  const proxy = await proxyWith();
  assert.equal(outcome(proxy(req('https://phaemos.test/devices/photo.png'))).status, 307);
  assert.equal(outcome(proxy(req('https://phaemos.test/admin/export.json'))).status, 307);
});

test('a machine address whose id is not a UUID shows the not-found page', async () => {
  const proxy = await proxyWith();
  for (const id of ['not-a-uuid', '123', `${UUID}x`, '%E0%A4%A']) {
    const o = outcome(proxy(req(`https://phaemos.test/devices/${id}`, { cookie: SIGNED })));
    assert.equal(new URL(o.rewrite ?? 'https://x.invalid').pathname, '/not-a-machine', id);
    // what proxy() hands on with the rewrite. A production build answers /not-a-machine with its prerendered 404 page, which this
    // test cannot see.
    assert.ok(nonceIn(o.csp), `${id}: proxy() gives the rewrite the dashboard policy`);
    assert.equal(o.nonceToPage, nonceIn(o.csp), `${id}: and hands its nonce to the page`);
  }
  // %33 is "3", so the last one is the same id written another way: only decoding it makes it a UUID
  for (const id of [UUID, UUID.toUpperCase(), `%33${UUID.slice(1)}`]) {
    const o = outcome(proxy(req(`https://phaemos.test/devices/${id}/history`, { cookie: SIGNED })));
    assert.equal(o.rewrite, null, id);
    assert.equal(o.next, true, id);
  }
});

test('a signed-out visit to a bad machine id goes to sign in first', async () => {
  const proxy = await proxyWith();
  assert.equal(outcome(proxy(req('https://phaemos.test/devices/not-a-uuid'))).status, 307);
});

// ---- two addresses ----

const SPLIT: Env = { NEXT_PUBLIC_SITE_URL: 'https://phaemos.test', NEXT_PUBLIC_APP_URL: 'https://dashboard.phaemos.test' };

test('split: the dashboard root is the overview and needs a session', async () => {
  const proxy = await proxyWith(SPLIT);
  const out = outcome(proxy(req('https://dashboard.phaemos.test/')));
  assert.equal(out.status, 307);
  assert.equal(out.location, 'https://dashboard.phaemos.test/login');
  // only signed_in=1 is the marker here too
  for (const cookie of ['signed_in=0', 'signed_in=']) {
    const o = outcome(proxy(req('https://dashboard.phaemos.test/', { cookie })));
    assert.deepEqual([o.status, o.location], [307, 'https://dashboard.phaemos.test/login'], cookie);
  }
  const inn = outcome(proxy(req('https://dashboard.phaemos.test/', { cookie: SIGNED })));
  assert.equal(new URL(inn.rewrite ?? '').pathname, '/dashboard');
  const nonce = nonceIn(inn.csp);
  assert.ok(nonce);
  // the rewrite must hand the nonce and the policy on to the page. Without them Next has no nonce for its scripts and the policy blocks
  // every one of them.
  assert.equal(inn.nonceToPage, nonce);
  assert.equal(inn.cspToPage, inn.csp);
});

test('split: sign-in on the dashboard address is built from its configured origin, never the request', async () => {
  const proxy = await proxyWith(SPLIT);
  // the URL the platform hands over can differ from the Host header. The configured origin wins.
  const o = outcome(proxy(req('http://internal.invalid:3000/alerts?x=1', { host: 'DASHBOARD.phaemos.test:443' })));
  const to = new URL(o.location ?? '');
  assert.equal(to.origin, 'https://dashboard.phaemos.test');
  assert.equal(to.searchParams.get('next'), '/alerts?x=1');
  assert.deepEqual([...to.searchParams.keys()], ['next'], 'the page asked for goes only in next');
});

test('split: a dashboard page asked for on the site address moves to the dashboard address', async () => {
  const proxy = await proxyWith(SPLIT);
  let o = outcome(proxy(req('https://phaemos.test/dashboard')));
  assert.deepEqual([o.status, o.location], [307, 'https://dashboard.phaemos.test/']);
  o = outcome(proxy(req('https://phaemos.test/devices?q=1')));
  assert.deepEqual([o.status, o.location], [307, 'https://dashboard.phaemos.test/devices?q=1']);
});

test('split: a site page asked for on the dashboard address moves to the site', async () => {
  const proxy = await proxyWith(SPLIT);
  const o = outcome(proxy(req('https://dashboard.phaemos.test/blog', { cookie: SIGNED })));
  assert.deepEqual([o.status, o.location], [307, 'https://phaemos.test/blog']);
  assert.equal(outcome(proxy(req('https://dashboard.phaemos.test/dashboard'))).location, 'https://dashboard.phaemos.test/');
});

test('split: www moves to the plain site address for good', async () => {
  const proxy = await proxyWith(SPLIT);
  const o = outcome(proxy(req('https://www.phaemos.test/about?a=1')));
  assert.deepEqual([o.status, o.location], [308, 'https://phaemos.test/about?a=1']);
});

test('split: the dashboard address has no sitemap', async () => {
  const proxy = await proxyWith(SPLIT);
  assert.equal(proxy(req('https://dashboard.phaemos.test/sitemap.xml')).status, 404);
  assert.equal(outcome(proxy(req('https://phaemos.test/sitemap.xml'))).next, true);
});

test('split: the site root is the public home page with the site policy', async () => {
  const proxy = await proxyWith(SPLIT);
  const o = outcome(proxy(req('https://phaemos.test/')));
  assert.equal(o.next, true);
  assert.equal(nonceIn(o.csp), null);
});

test('split: any other host, such as a preview address, is never redirected between halves', async () => {
  const proxy = await proxyWith(SPLIT);
  let o = outcome(proxy(req('https://phaemos-git-branch.vercel.app/')));
  assert.equal(o.next, true);
  o = outcome(proxy(req('https://phaemos-git-branch.vercel.app/alerts')));
  assert.equal(o.status, 307, 'but its private pages are still guarded');
  assert.equal(new URL(o.location ?? '').origin, 'https://phaemos-git-branch.vercel.app');
});

test('split: /api/ is exempt on both addresses', async () => {
  const proxy = await proxyWith(SPLIT);
  for (const host of ['phaemos.test', 'dashboard.phaemos.test']) {
    const o = outcome(proxy(req(`https://${host}/api/anything`)));
    assert.equal(o.next, true, host);
    assert.equal(o.location, null, host);
  }
});
