import { API, expect, test } from './fixtures';

// the contact form end to end: the real Turnstile widget with Cloudflare's always-pass test site key in the build and the
// matching test secret in the API, which sends the token to Cloudflare and answers 204. With the test secret Cloudflare
// passes any token that is not empty, so this proves the widget, the form and the API work together and not the bot check
// itself (the API's own tests cover a refused token). The test site key hands out Cloudflare's fixed dummy token, which
// the request must carry. This needs network access to challenges.cloudflare.com from the browser and from the API. The
// API sends at most three messages an hour from one address, so run this once per API start (or clear its rate limit
// store) when repeating it locally.
const DUMMY_TOKEN = 'XXXX.DUMMY.TOKEN.XXXX';

test('a message goes through with the Turnstile test keys', async ({ page }) => {
  await page.goto('/contact');
  const send = page.getByRole('button', { name: 'Send message' });
  await expect(send).toBeDisabled();

  await page.getByLabel(/^Name/).fill('End to end test');
  await page.getByLabel(/^Email/).fill('e2e@example.com');
  await page.getByLabel(/^Subject/).fill('Browser test');
  await page.getByLabel(/^Message/).fill('Sent by the browser tests with the Turnstile test keys.');

  // the test key passes on its own once the widget has loaded, which enables the button
  await expect(send).toBeEnabled({ timeout: 30_000 });

  const reply = page.waitForResponse((r) => r.url() === `${API}/api/v1/contact` && r.request().method() === 'POST');
  await send.click();
  const res = await reply;
  expect(res.status()).toBe(204);
  const sent = JSON.parse(res.request().postData() ?? '{}');
  // the token the widget gave the form, not one made up on the way
  expect(sent.turnstile_token).toBe(DUMMY_TOKEN);
  await expect(page).toHaveURL(/\/contact\/sent$/);
  // the thank-you page says so only after the API accepted the message
  // exact, as the page's other heading ("No message sent from this page") also holds these words
  await expect(page.getByRole('heading', { name: 'Message sent', exact: true })).toBeVisible();
});
