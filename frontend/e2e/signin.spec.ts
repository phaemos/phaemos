import { request as apiRequest } from '@playwright/test';
import { AUTH, SITE, expect, test } from './fixtures';

// the dashboard side of a provider sign-in. The provider leg is faked at the network layer: the browser's navigation to
// the API's /auth/<provider> address is answered here with the redirect the API sends once the provider has handed the
// person back, to /login?step=oauth, with the API's real refresh cookie already in the browser. The page must then finish
// the sign-in through the real refresh call. The API's own exchange with the provider is tested in the backend suite.
for (const provider of [{ id: 'google', label: 'Google' }, { id: 'github', label: 'GitHub' }]) {
  test(`returning from ${provider.label} completes sign-in through the refresh call`, async ({ context, page }) => {
    // the API lists only the providers it has keys for. The test API has none, so the list is answered here.
    await context.route(`${AUTH}/providers`, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ providers: ['google', 'github'] }) }),
    );

    // what the API's callback does after a provider sign-in: it opens a session and sets the refresh cookie. A real
    // sign-in gives this browser a real cookie, so the refresh call below is answered by the real API.
    const email = process.env.E2E_EMAIL ?? '';
    const password = process.env.E2E_PASSWORD ?? '';
    const res = await context.request.post(`${AUTH}/login`, { data: { email, password } });
    expect(res.ok()).toBe(true);
    // the login answer's own access token is dropped: the page must get its own from the refresh cookie
    const stored = await context.cookies();
    expect(stored.some((c) => c.name === 'refresh_token')).toBe(true);

    let providerHit = false;
    await context.route(`${AUTH}/${provider.id}`, (route) => {
      providerHit = true;
      return route.fulfill({ status: 302, headers: { Location: `${SITE}/login?step=oauth` } });
    });

    await page.goto('/login');
    const refresh = page.waitForResponse((r) => r.url() === `${AUTH}/refresh`);
    await page.getByRole('link', { name: `Continue with ${provider.label}` }).click();
    const refreshed = await refresh;
    expect(providerHit).toBe(true);
    expect(refreshed.status()).toBe(200);
    expect(refreshed.request().method()).toBe('POST');

    await expect(page).toHaveURL(/\/dashboard$/);
    const token = await page.evaluate(() => localStorage.getItem('token'));
    expect(token).toBeTruthy();
    const marker = (await context.cookies(SITE)).find((c) => c.name === 'signed_in');
    expect(marker?.value).toBe('1');
  });
}

test('only the providers the API returns get a button', async ({ context, page }) => {
  await context.route(`${AUTH}/providers`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ providers: ['github'] }) }),
  );
  await page.goto('/login');
  await expect(page.getByRole('link', { name: 'Continue with GitHub' })).toBeVisible();
  await expect(page.getByRole('link', { name: /Continue with/ })).toHaveCount(1);
});

test('no provider button when the providers call fails', async ({ context, page }) => {
  await context.route(`${AUTH}/providers`, (route) => route.abort('connectionrefused'));
  await page.goto('/login');
  await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
  await page.waitForLoadState('networkidle');
  await expect(page.getByRole('link', { name: /Continue with/ })).toHaveCount(0);
});

test('the test API itself lists no provider, so the page shows none', async ({ page }) => {
  const ctx = await apiRequest.newContext();
  const listed = (await (await ctx.get(`${AUTH}/providers`)).json()) as { providers: string[] };
  await ctx.dispose();
  await page.goto('/login');
  await page.waitForLoadState('networkidle');
  await expect(page.getByRole('link', { name: /Continue with/ })).toHaveCount(listed.providers.length);
});

test('an unsafe next address is ignored after a hand-back', async ({ context, page }) => {
  const res = await context.request.post(`${AUTH}/login`, {
    data: { email: process.env.E2E_EMAIL ?? '', password: process.env.E2E_PASSWORD ?? '' },
  });
  expect(res.ok()).toBe(true);
  await page.goto('/login?step=oauth&next=%2F%2Fevil.example%2Fdashboard');
  await expect(page).toHaveURL(`${SITE}/dashboard`);
});
