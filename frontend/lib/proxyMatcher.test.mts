// run with `npm test`, which uses the Node test runner with type stripping.
// Next decides from config.matcher in proxy.ts whether proxy() runs for a request at all. A path the matcher skips gets neither the sign-in
// guard nor any script policy (next.config.mjs sets none), so every page must reach proxy() and only the framework's static files may
// skip it. Checked with Next's own matcher (next/experimental/testing/server), in a file of its own because that needs the setup Next runs
// first on Node.
import { test } from 'node:test';
import assert from 'node:assert/strict';
// next loads this before anything else when it runs on Node: it puts AsyncLocalStorage on globalThis, which the helper needs to load.
// A static import runs before the dynamic imports below.
import 'next/dist/server/node-environment-baseline.js';

const { default: testing } = await import('next/experimental/testing/server.js');
const { config } = await import('../proxy.ts');
const { APP_PATHS, OTHER_PUBLIC_PATHS, SITE_PATHS } = await import('./publicPaths.ts');

const runs = (url: string, headers?: Record<string, string>): boolean => testing.unstable_doesMiddlewareMatch({ config, url, headers });

test('every page reaches proxy(), private paths that end like a file included', () => {
  const pages = ['/', ...APP_PATHS, ...SITE_PATHS, ...OTHER_PUBLIC_PATHS.filter((p) => p !== '/favicon.ico')];
  const more = ['/devices/3f2a6c1e-8b4d-4e7a-9c2f-1a2b3c4d5e6f/history', '/devices/photo.png', '/admin/export.json', '/api/anything', '/robots.txt', '/sitemap.xml'];
  for (const p of [...pages, ...more]) assert.equal(runs(p), true, p);
});

test('only the framework static files and the favicon skip it', () => {
  for (const p of ['/_next/static/chunks/main.js', '/_next/image', '/favicon.ico']) assert.equal(runs(p), false, p);
});

test('a router prefetch of a private page reaches proxy() too', () => {
  // a matcher that skips prefetches (the "missing" shape) would let a prefetch of a private page past the guard
  for (const headers of [{ 'next-router-prefetch': '1' }, { purpose: 'prefetch' }]) assert.equal(runs('/alerts', headers), true, JSON.stringify(headers));
});
