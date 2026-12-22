import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { test as base, expect, type BrowserContext, type Page, type Request } from '@playwright/test';

export { expect };

// the API the build was made against. It must match NEXT_PUBLIC_API_URL at build time.
export const API = process.env.E2E_API_URL ?? 'http://localhost:8100';
// the dashboard under test. playwright.config.ts serves it here and the API must allow it as an origin.
export const SITE = process.env.E2E_BASE_URL ?? 'http://localhost:3100';
export const AUTH = `${API}/api/v1/auth`;

// the placeholder measurement id the build carries, shaped like a real one
export const GA_ID = process.env.E2E_GA_ID ?? 'G-TEST000000';

// the hosts Google Analytics and the tag manager are known to call. The tag itself is never run here (it is answered with
// an empty script), so this list only has to catch the page asking for it.
const GOOGLE_HOST = /(^|\.)(googletagmanager\.com|google-analytics\.com|analytics\.google\.com|doubleclick\.net|google\.com)$/;

export function isGoogleAnalytics(url: string): boolean {
  try {
    return GOOGLE_HOST.test(new URL(url).hostname);
  } catch {
    return false;
  }
}

// records every request the page makes to a Google analytics or tag host and answers each one here, so nothing ever
// leaves the machine. The tag script is answered with an empty script: the dashboard decides whether to ask for it,
// which is what the tests check. The real tag is never run.
export async function blockGoogle(context: BrowserContext): Promise<Request[]> {
  const seen: Request[] = [];
  context.on('request', (request) => {
    if (isGoogleAnalytics(request.url())) seen.push(request);
  });
  await context.route((url) => isGoogleAnalytics(url.toString()), (route) =>
    route.fulfill({ status: 200, contentType: 'application/javascript', body: '' }),
  );
  return seen;
}

// the session global-setup made: an access token the API issued for the test account
export function sessionToken(): string {
  const raw = readFileSync(join(__dirname, '..', 'playwright', '.auth', 'session.json'), 'utf8');
  return (JSON.parse(raw) as { access_token: string }).access_token;
}

// the machine global-setup seeded, with one reading, one open alert and one ticket
export function seededMachine(): { id: string; name: string } {
  return JSON.parse(readFileSync(join(__dirname, '..', 'playwright', '.auth', 'seed.json'), 'utf8')) as { id: string; name: string };
}

// opens the dashboard as the test account: the token where the dashboard keeps it and the marker cookie the proxy reads
export async function signedIn(context: BrowserContext): Promise<void> {
  const token = sessionToken();
  await context.addInitScript((value) => {
    window.localStorage.setItem('token', value);
  }, token);
  await context.addCookies([{ name: 'signed_in', value: '1', url: SITE, sameSite: 'Strict' }]);
}

// the consent choice as a returning visitor would have it
export async function storedConsent(context: BrowserContext, choice: 'accepted' | 'declined'): Promise<void> {
  await context.addInitScript((value) => {
    window.localStorage.setItem('cookie_consent', value);
  }, choice);
}

// lets late requests (the tag loads after the page is interactive) happen before a count is taken
export async function settle(page: Page): Promise<void> {
  await page.waitForLoadState('networkidle');
  await page.waitForTimeout(500);
}

type Fixtures = { google: Request[] };

// every test blocks Google by default, so no browser test can ever send a real hit
export const test = base.extend<Fixtures>({
  // the second argument is Playwright's hand-over function, named so the React hook rule does not mistake it for use()
  // auto: the blocking is in place for every test, including the ones that never read the list
  google: [
    async ({ context }, provide) => {
      await provide(await blockGoogle(context));
    },
    { auto: true },
  ],
});
