// run with `npm test`, which uses the Node test runner with type stripping.
// leaveFor with the site and the dashboard on two addresses. lib/links.ts reads both addresses once when it loads, so they are set before
// lib/session.ts is imported. The test runner gives each test file a process of its own, so no other file sees them.
import { test, after, afterEach, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { installBrowser, type Browser } from './fakeBrowser.mts';

const saved = { site: process.env.NEXT_PUBLIC_SITE_URL, app: process.env.NEXT_PUBLIC_APP_URL };
process.env.NEXT_PUBLIC_SITE_URL = 'https://phaemos.test';
process.env.NEXT_PUBLIC_APP_URL = 'https://dashboard.phaemos.test';
const { leaveFor, NOT_RECOGNISED } = await import('./session.ts');

after(() => {
  for (const [k, v] of [['NEXT_PUBLIC_SITE_URL', saved.site], ['NEXT_PUBLIC_APP_URL', saved.app]] as const) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
});

let b: Browser;
// the page is on neither configured address (a preview deployment), so only the configured pair can let the browser go to either
beforeEach(() => {
  b = installBrowser({ href: 'https://phaemos-git-branch.vercel.app/profile' });
});
afterEach(() => b.restore());

test('with two addresses leaveFor may go to either configured address', () => {
  leaveFor('https://phaemos.test/privacy', []);
  leaveFor('https://dashboard.phaemos.test/profile', []);
  assert.deepEqual(
    b.sent.map((s) => s.url),
    ['https://phaemos.test/privacy', 'https://dashboard.phaemos.test/profile'],
  );
});

test('with two addresses a look-alike of either is still refused', () => {
  for (const address of ['https://phaemos.test.evil.test/', 'http://dashboard.phaemos.test/', 'https://www.phaemos.test/', 'https://dashboard.phaemos.test:8443/']) {
    assert.throws(() => leaveFor(address, []), new Error(NOT_RECOGNISED), address);
  }
  assert.equal(b.sent.length, 0);
});
