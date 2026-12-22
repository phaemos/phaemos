// run with `npm test`, which uses the Node test runner with type stripping.
// drives the real axios instance from lib/api.ts through its interceptors. The network is a scripted axios adapter for API calls and
// the fake fetch for the refresh, which lib/session.ts makes with fetch and not with axios.
import { test, afterEach, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { AxiosError, AxiosHeaders, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios';
import { installBrowser, fakeToken, type Browser } from './fakeBrowser.mts';
import api, { getTelemetry } from './api.ts';
import { clearSession, storeSession } from './session.ts';

interface Sent {
  url: string;
  auth: string | null;
  params: unknown;
}

type Reply = { status: number; data?: unknown };

let b: Browser;
let sent: Sent[];
let replies: ((s: Sent) => Reply | Promise<Reply>)[];

function respond(config: InternalAxiosRequestConfig, reply: Reply): AxiosResponse {
  const response = { data: reply.data ?? null, status: reply.status, statusText: String(reply.status), headers: new AxiosHeaders(), config, request: {} };
  if (reply.status >= 400) throw new AxiosError(`Request failed with status code ${reply.status}`, AxiosError.ERR_BAD_REQUEST, config, {}, response);
  return response;
}

beforeEach(() => {
  b = installBrowser({ href: 'https://app.example.test/devices/abc?range=24h' });
  sent = [];
  replies = [];
  api.defaults.adapter = async (config) => {
    const s = { url: config.url ?? '', auth: (config.headers.Authorization as string | undefined) ?? null, params: config.params };
    sent.push(s);
    const next = replies.shift();
    if (!next) throw new Error(`no reply scripted for ${s.url}`);
    return respond(config, await next(s));
  };
});
afterEach(() => b.restore());

const ok = (data: unknown = { ok: true }) => () => ({ status: 200, data });
const expired = () => ({ status: 401, data: { code: 'token_expired', detail: 'Token expired' } });

test('every request carries the stored token', async () => {
  storeSession('tok-a');
  replies.push(ok());
  await api.get('/devices');
  assert.equal(sent[0].auth, 'Bearer tok-a');
});

test('a request with no token carries no Authorization header', async () => {
  replies.push(ok());
  await api.get('/status');
  assert.equal(sent[0].auth, null);
});

test('a 401 renews the token once and the request is sent again with the new one', async () => {
  storeSession('tok-old');
  replies.push(expired, ok({ id: 1 }));
  b.answers.push({ status: 200, body: { access_token: 'tok-new' } });
  const res = await api.get('/devices/1');
  assert.deepEqual(res.data, { id: 1 });
  assert.deepEqual(sent.map((s) => s.auth), ['Bearer tok-old', 'Bearer tok-new']);
  assert.equal(b.calls.length, 1, 'one refresh');
  assert.equal(b.localStorage.getItem('token'), 'tok-new');
  assert.equal(b.sent.length, 0, 'the page stays where it is');
});

test('a refused token that still looks fresh is handed to the refresh, which asks the API for a new one', async () => {
  // a token can be refused before its exp, for example when the session was ended elsewhere. Unless the refresh is told which token
  // failed, it takes that same token straight back from storage and the retry is refused again.
  const looksFresh = fakeToken({ sub: 'u1', exp: Math.floor(Date.now() / 1000) + 900 });
  storeSession(looksFresh);
  replies.push(expired, ok({ id: 1 }));
  b.answers.push({ status: 200, body: { access_token: 'tok-new' } });
  const res = await api.get('/devices/1');
  assert.deepEqual(res.data, { id: 1 });
  assert.equal(b.calls.length, 1, 'the refresh asked the API');
  assert.deepEqual(sent.map((s) => s.auth), [`Bearer ${looksFresh}`, 'Bearer tok-new']);
});

test('an address that looks absolute stays under the API base, so the token never goes to another host', () => {
  for (const url of ['https://elsewhere.example.test/x', '//elsewhere.example.test/x', 'HTTP://elsewhere.example.test/x']) {
    const full = api.getUri({ baseURL: 'https://api.example.test/api/v1', url });
    assert.ok(full.startsWith('https://api.example.test/api/v1/'), `${url} became ${full}`);
  }
});

test('a retry that meets a second 401 is not renewed again', async () => {
  storeSession('tok-old');
  replies.push(expired, expired);
  b.answers.push({ status: 200, body: { access_token: 'tok-new' } });
  await assert.rejects(api.get('/devices/1'), (e: AxiosError) => e.response?.status === 401);
  assert.equal(sent.length, 2);
  assert.equal(b.calls.length, 1);
});

test('parallel 401s share one refresh and each is retried with the new token', async () => {
  storeSession('tok-old');
  // all three are refused before the refresh answers
  let release: (r: { status: number; body: unknown }) => void = () => undefined;
  b.answers.push(() => new Promise((r) => { release = r; }));
  replies.push(expired, expired, expired, ok('a'), ok('b'), ok('c'));
  const all = Promise.all([api.get('/a'), api.get('/b'), api.get('/c')]);
  // let the three requests reach the refresh
  for (let i = 0; i < 20 && sent.length < 3; i++) await new Promise((r) => setTimeout(r, 1));
  await new Promise((r) => setTimeout(r, 5));
  release({ status: 200, body: { access_token: 'tok-shared' } });
  const results = await all;
  assert.deepEqual(results.map((r) => r.data), ['a', 'b', 'c']);
  assert.equal(b.calls.length, 1, 'one call to /refresh for all three');
  assert.deepEqual(sent.slice(3).map((s) => s.auth), ['Bearer tok-shared', 'Bearer tok-shared', 'Bearer tok-shared']);
});

test('a refresh the API refuses sends the person to sign in with the page they were on', async () => {
  storeSession('tok-old');
  replies.push(expired);
  b.answers.push({ status: 401 });
  await assert.rejects(api.get('/devices/abc'), (e: AxiosError) => e.response?.status === 401);
  assert.equal(b.cookies.jar.has('signed_in'), false, 'the session was forgotten');
  assert.equal(b.sent.length, 1);
  assert.equal(b.sent[0].how, 'replace');
  const to = new URL(b.sent[0].url);
  assert.equal(to.origin, 'https://app.example.test');
  assert.equal(to.pathname, '/login');
  assert.equal(to.searchParams.get('next'), '/devices/abc?range=24h');
});

test('a refresh that could not reach the API shows the error and does not loop to sign in', async () => {
  storeSession('tok-old');
  replies.push(expired);
  b.answers.push(new Error('offline'));
  await assert.rejects(api.get('/devices/abc'), (e: AxiosError) => e.response?.status === 401);
  assert.equal(b.sent.length, 0);
  assert.equal(b.cookies.jar.get('signed_in'), '1');
});

test('on the sign-in page itself a refused refresh does not send the page anywhere', async () => {
  b.goTo('/login');
  storeSession('tok-old');
  replies.push(expired);
  b.answers.push({ status: 401 });
  await assert.rejects(api.get('/auth/providers'));
  assert.equal(b.sent.length, 0);
});

test('the overview goes to sign in with no next', async () => {
  b.goTo('/dashboard');
  storeSession('tok-old');
  replies.push(expired);
  b.answers.push({ status: 401 });
  await assert.rejects(api.get('/devices'));
  assert.equal(new URL(b.sent[0].url).search, '');
});

test('a 401 on an auth route is never renewed', async () => {
  storeSession('tok-old');
  for (const path of ['/auth/login', '/auth/refresh', '/auth/logout', '/auth/2fa/verify']) {
    replies.push(expired);
    await assert.rejects(api.post(path, {}));
  }
  assert.equal(b.calls.length, 0);
  assert.equal(sent.length, 4);
});

test('a 401 whose code says renewing would not help is not renewed', async () => {
  storeSession('tok-old');
  for (const code of ['invalid_credentials', 'sign_in_again', 'refresh_missing', 'device_key_invalid']) {
    replies.push(() => ({ status: 401, data: { code } }));
    await assert.rejects(api.get('/devices'));
  }
  assert.equal(b.calls.length, 0);
});

test('other errors pass straight through', async () => {
  storeSession('tok-old');
  replies.push(() => ({ status: 403 }), () => ({ status: 500 }));
  await assert.rejects(api.get('/admin'), (e: AxiosError) => e.response?.status === 403);
  await assert.rejects(api.get('/devices'), (e: AxiosError) => e.response?.status === 500);
  assert.equal(b.calls.length, 0);
});

test('a request that carries a proof is never sent twice', async () => {
  storeSession(fakeToken({ exp: Math.floor(Date.now() / 1000) + 900 }));
  replies.push(expired);
  await assert.rejects(api.post('/auth/me/delete', { password: 'example-only' }));
  assert.equal(sent.length, 1);
  assert.equal(b.calls.length, 0);
});

test('a request that carries a proof renews a stale token before it is sent', async () => {
  const stale = fakeToken({ exp: Math.floor(Date.now() / 1000) + 2 });
  storeSession(stale);
  b.answers.push({ status: 200, body: { access_token: 'tok-fresh' } });
  replies.push(ok());
  await api.post('/auth/2fa/disable', { code: '123456' });
  assert.equal(sent[0].auth, 'Bearer tok-fresh');
  assert.equal(b.calls.length, 1);
});

test('getTelemetry asks for buckets or a limit, never both', async () => {
  replies.push(ok([]), ok([]));
  await getTelemetry('dev-1', { bucket: 300, limit: 50, fromTs: 'a', toTs: 'b', nodeType: 'esp32' });
  await getTelemetry('dev-1', { limit: 50 });
  assert.equal(sent[0].url, '/telemetry/dev-1');
  assert.deepEqual(sent[0].params, { bucket: 300, from: 'a', to: 'b', node_type: 'esp32' });
  assert.deepEqual(sent[1].params, { limit: 50 });
});

// last: once this browser is leaving, its module state stays that way
test('while this browser is signing out a refused refresh does not send it to sign in on top', async () => {
  storeSession('tok-old');
  b.answers.push(new Error('offline'));
  await clearSession({ anyway: true });
  storeSession('tok-old');
  replies.push(expired);
  b.answers.push({ status: 401 });
  await assert.rejects(api.get('/devices'));
  assert.equal(b.sent.length, 0);
});
