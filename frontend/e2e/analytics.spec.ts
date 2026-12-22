import { GA_ID, SITE, expect, settle, signedIn, storedConsent, test } from './fixtures';

// google analytics is only ever loaded after a visitor accepts it, only on the public site pages and stops once consent is
// withdrawn. Every Google host is answered inside the browser (see fixtures.ts), so these tests send nothing to Google.
const tagUrl = new RegExp(`^https://www\\.googletagmanager\\.com/gtag/js\\?id=${GA_ID}$`);

test.describe('analytics behind consent', () => {
  test('nothing goes to Google before a choice', async ({ page, google }) => {
    await page.goto('/');
    await expect(page.getByRole('dialog', { name: 'Cookies and analytics' })).toBeVisible();
    await settle(page);
    await page.goto('/about');
    await settle(page);
    expect(google.map((r) => r.url())).toEqual([]);
  });

  test('nothing goes to Google after Reject, on this page or the next', async ({ page, google }) => {
    await page.goto('/');
    await page.getByRole('button', { name: 'Reject non-essential' }).click();
    await expect(page.getByRole('dialog')).toBeHidden();
    await settle(page);
    await page.goto('/contact');
    await settle(page);
    expect(await page.evaluate(() => localStorage.getItem('cookie_consent'))).toBe('declined');
    expect(google.map((r) => r.url())).toEqual([]);
  });

  test('the tag is asked for only once Accept is pressed', async ({ page, google }) => {
    await page.goto('/');
    await settle(page);
    expect(google).toHaveLength(0);
    await page.getByRole('button', { name: 'Accept all' }).click();
    await expect.poll(() => google.map((r) => r.url())).toContainEqual(expect.stringMatching(tagUrl));
  });

  test('requests stop after consent is withdrawn through Cookie settings', async ({ context, page, google }) => {
    // four page loads and a reload: on a loaded machine this alone came close to the 60 second default
    test.setTimeout(120_000);
    await page.goto('/');
    await page.getByRole('button', { name: 'Accept all' }).click();
    await expect.poll(() => google.length).toBeGreaterThan(0);
    // the tag here is an empty stand-in that sets nothing, so the cookies a real tag leaves are put in place by hand
    await context.addCookies([
      { name: '_ga', value: 'GA1.1.123.456', url: SITE },
      { name: `_ga_${GA_ID.replace(/^G-/, '')}`, value: 'GS1.1.1', url: SITE },
    ]);
    await settle(page);
    const after = google.length;

    // withdrawing after the tag loaded reloads the page, so the tag is gone and not merely quiet
    const reloaded = page.waitForEvent('load');
    await page.getByRole('contentinfo').getByRole('button', { name: 'Cookie settings' }).click();
    await page.getByRole('button', { name: 'Reject non-essential' }).click();
    await reloaded;

    await settle(page);
    await page.goto('/about');
    await settle(page);
    await page.goto('/');
    await settle(page);
    expect(google.slice(after).map((r) => r.url())).toEqual([]);
    expect(await page.locator('script[src*="googletagmanager.com"]').count()).toBe(0);
    const cookies = await page.context().cookies();
    expect(cookies.filter((c) => c.name === '_ga' || c.name.startsWith('_ga_'))).toEqual([]);
  });

  test('nothing loads on the sign-in page, even for a visitor who accepted', async ({ context, page, google }) => {
    await storedConsent(context, 'accepted');
    await page.goto('/login');
    await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
    await settle(page);
    expect(google.map((r) => r.url())).toEqual([]);
  });

  test('following a link from a site page into sign-in drops the tag', async ({ context, page, google }) => {
    await storedConsent(context, 'accepted');
    await page.goto('/');
    await expect.poll(() => google.length).toBeGreaterThan(0);
    const before = google.length;
    // a client-side navigation, the case where the loaded tag would otherwise keep listening
    await page.getByRole('banner').getByRole('link', { name: 'Sign in' }).first().click();
    await expect(page).toHaveURL(/\/login$/);
    await settle(page);
    expect(google.slice(before).map((r) => r.url())).toEqual([]);
    expect(await page.locator('script[src*="googletagmanager.com"]').count()).toBe(0);
  });

  test('nothing loads on the dashboard for a signed-in person who accepted', async ({ context, page, google }) => {
    await storedConsent(context, 'accepted');
    await signedIn(context);
    await page.goto('/dashboard');
    await expect(page).toHaveURL(/\/dashboard$/);
    await expect(page.getByRole('main')).toBeVisible();
    await settle(page);
    expect(google.map((r) => r.url())).toEqual([]);
    // and the site pages do not count a person whose token is held in this browser
    await page.goto('/about');
    await settle(page);
    expect(google.map((r) => r.url())).toEqual([]);
  });
});
