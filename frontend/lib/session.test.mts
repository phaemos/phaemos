// run with `npm test`, which uses the Node test runner with type stripping.
import { test, afterEach, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { installBrowser, fakeToken, type Browser } from './fakeBrowser.mts';
import {
  clearSession,
  forgetSession,
  isLeaving,
  leaveFor,
  NOT_RECOGNISED,
  refreshAccessToken,
  rememberReturn,
  storeSession,
  takeReturn,
  tokenExpiry,
  tokenIsFresh,
} from './session.ts';
import { safeNextPath } from './publicPaths.ts';
import { resetServerClock, noteServerTime } from './serverClock.ts';

let b: Browser;
beforeEach(() => {
  b = installBrowser();
  resetServerClock();
});
afterEach(() => b.restore());

const NOW = Date.UTC(2026, 11, 21, 12, 0, 0);
const expIn = (seconds: number) => fakeToken({ sub: 'u1', exp: Math.floor(NOW / 1000) + seconds });

// ---- store and clear ----

test('storing a session keeps the token and sets only the signed_in marker cookie', () => {
  // a copy of the old cookie, which carried the token itself, is still there from an earlier version
  b.cookies.doc.cookie = 'token=legacy; path=/';
  assert.equal(b.cookies.jar.get('token'), 'legacy');
  const token = expIn(900);
  storeSession(token);
  assert.equal(b.localStorage.getItem('token'), token);
  assert.equal(b.cookies.jar.get('signed_in'), '1');
  // the old cookie is expired on every sign-in. The marker is the only cookie left on any path and no write ever held the token.
  assert.deepEqual(b.cookies.all.map((c) => c.name), ['signed_in']);
  assert.ok(b.cookies.writes.every((w) => !w.includes(token)), 'the token never goes into a cookie');
  const marker = b.cookies.writes.find((w) => w.startsWith('signed_in=1'));
  assert.ok(marker, 'the marker was written');
  assert.match(marker, /; path=\/;/, 'for the whole site');
  assert.match(marker, /max-age=86400/);
  assert.match(marker, /SameSite=Strict/);
  assert.match(marker, /; Secure$/, 'over https the marker is Secure');
});

test('a session stored on a deep page is seen on every page', () => {
  // a refresh can store the session from any page. The proxy reads the marker on every path.
  b.goTo('/devices/abc');
  b.cookies.doc.cookie = 'token=legacy; path=/';
  storeSession('tok-a');
  for (const page of ['/dashboard', '/alerts', '/devices/abc/history']) {
    b.goTo(page);
    assert.equal(b.cookies.jar.get('signed_in'), '1', page);
    assert.equal(b.cookies.jar.has('token'), false, page);
  }
});

test('forgetting a session on a deep page removes the marker for the whole site', () => {
  storeSession('tok-a');
  b.cookies.doc.cookie = 'token=legacy; path=/';
  // lib/api.ts reads the marker to tell a session that is over from a refresh that failed, so it must be gone on every path
  b.goTo('/devices/abc');
  forgetSession();
  for (const page of ['/devices/abc', '/dashboard']) {
    b.goTo(page);
    assert.equal(b.cookies.jar.has('signed_in'), false, page);
    assert.equal(b.cookies.jar.has('token'), false, page);
  }
  assert.deepEqual(b.cookies.all, []);
});

test('over plain http (local development) the marker is not Secure', () => {
  b.restore();
  b = installBrowser({ href: 'http://localhost:3000/dashboard' });
  storeSession('tok-a');
  const marker = b.cookies.writes.find((w) => w.startsWith('signed_in=1')) ?? '';
  assert.doesNotMatch(marker, /Secure/);
});

test('forgetting a session removes the token and both cookies', () => {
  storeSession('tok-a');
  b.cookies.doc.cookie = 'token=legacy; path=/';
  forgetSession();
  assert.equal(b.localStorage.getItem('token'), null);
  assert.equal(b.cookies.jar.has('signed_in'), false);
  assert.equal(b.cookies.jar.has('token'), false);
});

test('blocked storage still lets the marker cookie go', () => {
  storeSession('tok-a');
  b.localStorage.blocked = true;
  assert.doesNotThrow(() => forgetSession());
  assert.equal(b.cookies.jar.has('signed_in'), false);
});

// ---- tokenExpiry and tokenIsFresh ----

test('tokenExpiry reads the exp claim and nothing else', () => {
  assert.equal(tokenExpiry(fakeToken({ exp: 1700000000 })), 1700000000);
  assert.equal(tokenExpiry(fakeToken({ sub: 'x' })), null, 'no exp');
  assert.equal(tokenExpiry(fakeToken({ exp: '1700000000' })), null, 'a string exp is not a time');
  assert.equal(tokenExpiry('not-a-token'), null);
  assert.equal(tokenExpiry('a.%%%.c'), null, 'a payload that is not base64 JSON');
  assert.equal(tokenExpiry(null), null);
  assert.equal(tokenExpiry(undefined), null);
});

test('tokenExpiry reads base64url payloads that need padding', () => {
  // a claim set whose encoding has - and _ and no padding
  for (const sub of ['?', '??', '???>', 'ÿÿ']) {
    const t = fakeToken({ sub, exp: 42 });
    assert.equal(tokenExpiry(t), 42, sub);
  }
});

test('tokenIsFresh needs more than the skew left', () => {
  assert.equal(tokenIsFresh(expIn(31), 30, NOW), true);
  assert.equal(tokenIsFresh(expIn(30), 30, NOW), false, 'exactly the skew left is not fresh');
  assert.equal(tokenIsFresh(expIn(-5), 30, NOW), false);
  assert.equal(tokenIsFresh(expIn(6), 5, NOW), true);
  assert.equal(tokenIsFresh(null, 30, NOW), false);
});

test('tokenIsFresh measures on the server clock by default', (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  try {
    const token = expIn(120);
    assert.equal(tokenIsFresh(token), true);
    // the server is three minutes ahead of this browser: the token has in truth run out
    noteServerTime(NOW + 180_000, NOW, NOW);
    assert.equal(tokenIsFresh(token), false);
  } finally {
    t.mock.timers.reset();
  }
});

// ---- the refresh lock ----

test('a refresh stores the new token and the marker', async () => {
  b.answers.push({ status: 200, body: { access_token: 'tok-new' } });
  const token = await refreshAccessToken('tok-old');
  assert.equal(token, 'tok-new');
  assert.equal(b.localStorage.getItem('token'), 'tok-new');
  assert.equal(b.cookies.jar.get('signed_in'), '1');
  assert.equal(b.calls.length, 1);
  assert.match(b.calls[0].url, /\/api\/v1\/auth\/refresh$/);
  assert.equal(b.calls[0].init?.method, 'POST');
  assert.equal(b.calls[0].init?.credentials, 'include', 'the refresh cookie must go with it');
});

test('callers in the same page share one refresh', async () => {
  let release: (v: { status: number; body: unknown }) => void = () => undefined;
  b.answers.push(() => new Promise((r) => { release = r; }));
  const first = refreshAccessToken('tok-old');
  const second = refreshAccessToken('tok-old');
  const third = refreshAccessToken(null);
  const same = first === second;
  // the refresh runs inside a Web Lock and a browser starts the lock's callback on a later turn, so wait for the call to /refresh before
  // answering it. The answer still comes before any assertion, so a failure here cannot leave the lock held for the tests after it.
  for (let i = 0; i < 200 && b.calls.length === 0; i++) await new Promise((r) => setTimeout(r, 5));
  release({ status: 200, body: { access_token: 'tok-shared' } });
  const results = await Promise.all([first, second, third]);
  assert.ok(same, 'the same promise');
  assert.deepEqual(results, ['tok-shared', 'tok-shared', 'tok-shared']);
  assert.equal(b.calls.length, 1, 'one call to /refresh');
  // once it has settled the next refresh is a new call
  b.answers.push({ status: 200, body: { access_token: 'tok-later' } });
  assert.equal(await refreshAccessToken('tok-shared'), 'tok-later');
  assert.equal(b.calls.length, 2);
});

test('the refresh runs inside the browser-wide lock', async () => {
  const names: string[] = [];
  b.setNavigator({ locks: { request: (name: string, fn: () => Promise<unknown>) => { names.push(name); return fn(); } } });
  b.answers.push({ status: 200, body: { access_token: 'tok-locked' } });
  assert.equal(await refreshAccessToken('tok-old'), 'tok-locked');
  assert.deepEqual(names, ['phaemos-refresh']);
});

test('without Web Locks the refresh still runs', async () => {
  b.setNavigator(undefined);
  b.answers.push({ status: 200, body: { access_token: 'tok-nolock' } });
  assert.equal(await refreshAccessToken('tok-old'), 'tok-nolock');
});

test('a tab that waited for the lock takes the fresh token another tab stored and does not spend the refresh cookie', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  try {
    const stored = expIn(900);
    b.localStorage.setItem('token', stored);
    assert.equal(await refreshAccessToken(expIn(-1)), stored);
    assert.equal(b.calls.length, 0);
  } finally {
    t.mock.timers.reset();
  }
});

test('the stored token is not taken when it is the one that failed, has run out or force is set', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: NOW });
  try {
    const stored = expIn(900);
    b.localStorage.setItem('token', stored);
    b.answers.push({ status: 200, body: { access_token: 'tok-1' } });
    assert.equal(await refreshAccessToken(stored), 'tok-1', 'the failed token itself');

    b.localStorage.setItem('token', expIn(10));
    b.answers.push({ status: 200, body: { access_token: 'tok-2' } });
    assert.equal(await refreshAccessToken('other'), 'tok-2', 'a stale stored token');

    b.localStorage.setItem('token', expIn(900));
    b.answers.push({ status: 200, body: { access_token: 'tok-3' } });
    assert.equal(await refreshAccessToken(null, true), 'tok-3', 'force after a provider sign-in');
    assert.equal(b.calls.length, 3);
  } finally {
    t.mock.timers.reset();
  }
});

test('a refresh the API refuses ends the session here and tells other tabs', async () => {
  storeSession('tok-old');
  const heard: unknown[] = [];
  const listener = new BroadcastChannel('phaemos-session');
  listener.onmessage = (e) => heard.push(e.data);
  try {
    b.answers.push({ status: 401 });
    assert.equal(await refreshAccessToken('tok-old'), null);
    assert.equal(b.localStorage.getItem('token'), null);
    assert.equal(b.cookies.jar.has('signed_in'), false);
    // the channel delivers on a later turn of the event loop
    for (let i = 0; i < 100 && heard.length === 0; i++) await new Promise((r) => setTimeout(r, 10));
    assert.deepEqual(heard, ['signed-out']);
    // a refused refresh never calls logout
    assert.equal(b.calls.length, 1);
  } finally {
    listener.close();
  }
});

test('a refresh that fails for another reason keeps the session', async () => {
  storeSession('tok-old');
  b.answers.push({ status: 503 });
  assert.equal(await refreshAccessToken('tok-old'), null);
  b.answers.push(new Error('offline'));
  assert.equal(await refreshAccessToken('tok-old'), null);
  assert.equal(b.localStorage.getItem('token'), 'tok-old');
  assert.equal(b.cookies.jar.get('signed_in'), '1');
});

// ---- leaveFor ----

test('leaveFor goes to a listed provider over https', () => {
  leaveFor('https://accounts.google.com/o/oauth2/auth?x=1', ['google']);
  assert.deepEqual(b.sent, [{ how: 'assign', url: 'https://accounts.google.com/o/oauth2/auth?x=1' }]);
});

test('leaveFor goes to this page origin', () => {
  leaveFor('https://app.example.test/profile', []);
  assert.equal(b.sent.length, 1);
});

test('leaveFor refuses anything else and goes nowhere', () => {
  for (const address of [
    'https://accounts.google.com.evil.test/',
    'https://github.com/login',
    'http://accounts.google.com/',
    'https://user:pw@accounts.google.com/',
    'javascript:alert(1)',
    'not an address',
  ]) {
    assert.throws(() => leaveFor(address, ['google']), new Error(NOT_RECOGNISED), address);
  }
  assert.equal(b.sent.length, 0);
});

// ---- rememberReturn and takeReturn ----

test('a remembered page is taken once and comes back through safeNextPath', () => {
  rememberReturn('/profile?tab=security');
  assert.equal(safeNextPath(takeReturn()), '/profile?tab=security');
  assert.equal(takeReturn(), null, 'it is removed once read');
  // only the path is checked for dot segments: the query and the fragment are not a path
  rememberReturn('/devices/abc?from=../x#a/../b');
  assert.equal(safeNextPath(takeReturn()), '/devices/abc?from=../x#a/../b');
  // a fragment with no query before it is not a path either
  rememberReturn('/devices/abc#a/../b');
  assert.equal(safeNextPath(takeReturn()), '/devices/abc#a/../b');
});

test('a remembered address that is not a dashboard path is dropped by safeNextPath', () => {
  // a dot segment is refused even when the path it resolves to is a dashboard page: the value handed back is the one that was checked
  const dots = ['/devices/../admin', '/devices/%2e%2e/admin', '/devices/.%2E/admin', '/devices/./abc', '/devices/%2e/abc', '/devices/abc/..'];
  for (const bad of ['https://evil.test/', '//evil.test/x', '/blog', '/login', '/devices/../blog', '/devices/../login', ...dots]) {
    rememberReturn(bad);
    assert.equal(safeNextPath(takeReturn()), null, bad);
  }
});

test('blocked session storage loses the page quietly', () => {
  b.sessionStorage.blocked = true;
  assert.doesNotThrow(() => rememberReturn('/profile'));
  assert.equal(takeReturn(), null);
});

// ---- clearSession (last: a confirmed sign-out leaves this module in its leaving state) ----

test('a sign-out the API could not confirm leaves this browser signed in', async (t) => {
  storeSession('tok-a');
  b.answers.push(new Error('offline'));
  assert.equal(await clearSession(), false);
  assert.equal(b.localStorage.getItem('token'), 'tok-a');
  assert.equal(isLeaving(), false);
  b.answers.push({ status: 500 });
  assert.equal(await clearSession(), false);
  assert.equal(b.cookies.jar.get('signed_in'), '1');
  assert.ok(b.calls.every((c) => c.init?.method === 'POST' && /\/auth\/logout$/.test(c.url)));
  t.diagnostic('logout is asked with the refresh cookie and a time limit');
  assert.equal(b.calls[0].init?.credentials, 'include');
  assert.ok(b.calls[0].init?.signal instanceof AbortSignal);
});

test('anyway clears this browser when the API cannot be reached', async () => {
  storeSession('tok-a');
  b.answers.push(new Error('offline'));
  assert.equal(await clearSession({ anyway: true }), false);
  assert.equal(b.localStorage.getItem('token'), null);
  assert.equal(b.cookies.jar.has('signed_in'), false);
  assert.equal(isLeaving(), true);
});

test('a confirmed sign-out clears this browser and reports true', async () => {
  storeSession('tok-a');
  b.answers.push({ status: 204 });
  assert.equal(await clearSession(), true);
  assert.equal(b.localStorage.getItem('token'), null);
  assert.equal(isLeaving(), true);
});
