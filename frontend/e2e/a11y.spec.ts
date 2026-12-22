import AxeBuilder from '@axe-core/playwright';
import type { BrowserContext, Locator, Page } from '@playwright/test';
import { API, SITE, expect, seededMachine, signedIn, storedConsent, test } from './fixtures';

// WCAG 2.2 AA through axe on every public page, the sign-in page and every signed-in page, plus the checks axe cannot
// make: a visible focus ring, focus order, 44 pixel targets, errors that do not rely on colour and reduced motion.
const WCAG_AA = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

async function axe(page: Page) {
  // a drawer or menu that is still sliding in is part transparent, so its colours would be measured half way. Every
  // animation that ends is let finish first. The spinner turns for ever and is left alone.
  await page.waitForFunction(() =>
    document.getAnimations().every((a) => a.playState !== 'running' || a.effect?.getComputedTiming().iterations === Infinity),
  );
  const result = await new AxeBuilder({ page })
    .withTags(WCAG_AA)
    // the Turnstile widget is Cloudflare's own frame and is not ours to change
    .exclude('iframe[src*="challenges.cloudflare.com"]')
    .analyze();
  // results axe could not decide (often contrast over an image or a gradient) are not failures, but they are listed on the
  // test so a reader of the report can check them by eye
  if (result.incomplete.length > 0) {
    test.info().annotations.push({
      type: 'axe could not decide',
      description: `${page.url()}: ${result.incomplete.map((r) => `${r.id} (${r.nodes.length})`).join(', ')}`,
    });
  }
  // the summary names each rule and where it fired, so a failure says what to fix
  return result.violations.map((v) => ({
    rule: v.id,
    impact: v.impact,
    help: v.help,
    targets: v.nodes.map((n) => n.target.join(' ')),
  }));
}

const PUBLIC_PAGES = ['/', '/about', '/contact', '/faq', '/docs', '/blog', '/changelog', '/status', '/support', '/security', '/privacy', '/cookies', '/terms', '/accessibility'];

// every page the sidebar links to, plus the account page. The admin tabs are scanned on their own below.
const SIGNED_IN_PAGES = ['/dashboard', '/devices', '/compare', '/models', '/alerts', '/tickets', '/profile', '/admin'];

// a theme is applied before the page renders by public/theme.js, which follows the system setting
async function inTheme(page: Page, scheme: 'light' | 'dark') {
  await page.emulateMedia({ colorScheme: scheme });
}

async function expectTheme(page: Page, scheme: 'light' | 'dark') {
  if (scheme === 'dark') await expect(page.locator('html')).toHaveClass(/(^|\s)dark(\s|$)/);
  else await expect(page.locator('html')).not.toHaveClass(/(^|\s)dark(\s|$)/);
}

// the signed-in shell scrolls inside main and not the document. Axe skips what that box has clipped. A tall window puts
// the whole page on screen, so rows below the first screenful are scanned too.
async function tall(page: Page, width = 1280) {
  await page.setViewportSize({ width, height: 3000 });
}

// a signed-in page is only scanned once it is the page asked for: a refused token would send it to /login, which also has
// a main landmark
async function openSignedIn(page: Page, path: string) {
  await page.goto(path);
  // compared as text: the whole address must match, with no pattern characters to escape
  await expect(page).toHaveURL(`${SITE}${path}`);
  await expect(page.getByRole('main')).toBeVisible();
  await page.waitForLoadState('networkidle');
}

// rows the empty test database cannot provide: one pending invitation, one service account and one signed webhook. Each
// is answered here so the controls drawn for a row are scanned too. Nothing is written to the API.
async function adminRows(context: BrowserContext) {
  const expires = new Date(Date.now() + 24 * 3600 * 1000).toISOString();
  await context.route((url) => url.pathname === '/api/v1/invitations', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify([{ id: 'inv-1', email: 'invitee@example.com', role: 'viewer', expires_at: expires, invited_by_name: 'E2E Admin' }]) }),
  );
  await context.route((url) => url.pathname === '/api/v1/webhooks', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      headers: { 'x-total-count': '1' },
      body: JSON.stringify([{ id: 'wh-1', name: 'Pump alerts', url: 'https://hooks.example.com/pump', enabled: true, format: 'json', template: null, has_secret: true }]),
    }),
  );
  await context.route((url) => url.pathname === '/api/v1/users', async (route) => {
    const real = await route.fetch();
    const people = (await real.json()) as unknown[];
    const service = { id: 'svc-1', name: 'Line two integration', email: 'svc-line-two@example.com', role: 'viewer', is_service: true, is_active: true };
    await route.fulfill({ response: real, json: Array.isArray(people) ? [...people, service] : people });
  });
}

// the rows global-setup seeded through the API, each waited for on the page that lists it, so a scan never runs on an
// empty state or a loading skeleton by mistake
async function expectSeededRows(page: Page, path: string) {
  const machine = seededMachine();
  const main = page.getByRole('main');
  if (path === '/devices' || path === '/models') await expect(main.getByRole('link', { name: machine.name }).first()).toBeVisible();
  if (path === '/alerts' || path.startsWith('/devices/')) await expect(main.getByText(machine.name).filter({ visible: true }).first()).toBeVisible();
  if (path === '/tickets') await expect(main.getByText('Check the press bearing temperature').first()).toBeVisible();
}

test.describe('axe at WCAG 2.2 AA', () => {
  for (const scheme of ['light', 'dark'] as const) {
    for (const path of PUBLIC_PAGES) {
      test(`public page ${path} with the cookie banner open in the ${scheme} theme`, async ({ page }) => {
        await inTheme(page, scheme);
        await page.goto(path);
        await expectTheme(page, scheme);
        await expect(page.getByRole('dialog', { name: 'Cookies and analytics' })).toBeVisible();
        await page.waitForLoadState('networkidle');
        expect(await axe(page)).toEqual([]);
      });
    }
  }

  test('the cookie banner customise view', async ({ page }) => {
    await page.goto('/');
    const dialog = page.getByRole('dialog', { name: 'Cookies and analytics' });
    await dialog.getByRole('button', { name: 'Customise' }).click();
    await expect(dialog.getByRole('checkbox', { name: /Analytics/ })).toBeVisible();
    expect(await axe(page)).toEqual([]);
  });

  test('public home page once a choice is made', async ({ context, page }) => {
    await storedConsent(context, 'declined');
    await page.goto('/');
    await page.waitForLoadState('networkidle');
    expect(await axe(page)).toEqual([]);
  });

  test('sign-in page', async ({ page }) => {
    await page.goto('/login');
    await page.waitForLoadState('networkidle');
    expect(await axe(page)).toEqual([]);
  });

  test('sign-in page with provider buttons and a refused sign-in', async ({ context, page }) => {
    await context.route(`${API}/api/v1/auth/providers`, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ providers: ['google', 'github'] }) }),
    );
    await context.route(`${API}/api/v1/auth/login`, (route) =>
      route.fulfill({ status: 401, contentType: 'application/json', body: JSON.stringify({ detail: 'Invalid credentials' }) }),
    );
    await page.goto('/login');
    await expect(page.getByRole('link', { name: 'Continue with GitHub' })).toBeVisible();
    await page.getByLabel(/^Email/).fill('nobody@example.com');
    await page.getByLabel(/^Password/).fill('not the password');
    await page.getByRole('button', { name: 'Sign in' }).click();
    await expect(page.getByRole('alert').filter({ hasText: /\S/ })).toHaveText('Invalid email or password.');
    expect(await axe(page)).toEqual([]);
  });

  for (const scheme of ['light', 'dark'] as const) {
    test(`every signed-in page in the ${scheme} theme`, async ({ context, page }) => {
      test.setTimeout(180_000);
      await signedIn(context);
      await adminRows(context);
      await inTheme(page, scheme);
      await tall(page);
      // the seeded machine's own page as well, with its reading, alert and ticket
      for (const path of [...SIGNED_IN_PAGES, `/devices/${seededMachine().id}`]) {
        await openSignedIn(page, path);
        await expectTheme(page, scheme);
        await expectSeededRows(page, path);
        expect(await axe(page), path).toEqual([]);
      }
    });
  }

  test('the two kinds of dialog, open', async ({ context, page }) => {
    await signedIn(context);
    await adminRows(context);
    await openSignedIn(page, '/admin');
    await page.getByRole('button', { name: /^Cancel invitation/ }).click();
    await expect(page.getByRole('dialog', { name: 'Cancel this invitation?' })).toBeVisible();
    expect(await axe(page), 'confirm dialog').toEqual([]);

    await openSignedIn(page, '/tickets');
    await page.getByRole('button', { name: 'New ticket' }).click();
    await expect(page.getByRole('dialog', { name: 'New ticket' })).toBeVisible();
    expect(await axe(page), 'ticket dialog').toEqual([]);
  });

  test('every admin tab, with a row in each list that needs one', async ({ context, page }) => {
    test.setTimeout(180_000);
    await signedIn(context);
    await adminRows(context);
    await tall(page);
    for (const tab of ['users', 'alert-rules', 'webhooks', 'maintenance', 'audit-log', 'firmware']) {
      const path = tab === 'users' ? '/admin' : `/admin?tab=${tab}`;
      await openSignedIn(page, path);
      if (tab === 'users') {
        // the rows are only there to be scanned: their names are axe's to judge, so these wait for the rows by text
        await expect(page.getByText('invitee@example.com').first()).toBeVisible();
        await expect(page.getByText('Line two integration').first()).toBeVisible();
      }
      if (tab === 'webhooks') await expect(page.getByText('Pump alerts').first()).toBeVisible();
      expect(await axe(page), path).toEqual([]);
    }
  });

  test('the open account menu', async ({ context, page }) => {
    await signedIn(context);
    await openSignedIn(page, '/dashboard');
    await page.getByRole('button', { name: /^Account menu for/ }).click();
    await expect(page.getByRole('menu', { name: 'Account' })).toBeVisible();
    expect(await axe(page)).toEqual([]);
  });

  test('the dashboard at 390 pixels wide, with the menu closed and open', async ({ context, page }) => {
    await tall(page, 390);
    await signedIn(context);
    await openSignedIn(page, '/dashboard');
    expect(await axe(page), 'menu closed').toEqual([]);
    await page.getByRole('button', { name: 'Open menu' }).click();
    await expect(page.getByRole('complementary', { name: 'Sidebar' })).toBeVisible();
    expect(await axe(page), 'menu open').toEqual([]);
  });

  for (const scheme of ['light', 'dark'] as const) {
    test(`sign-in page in the ${scheme} theme`, async ({ page }) => {
      await inTheme(page, scheme);
      await page.goto('/login');
      await expectTheme(page, scheme);
      await page.waitForLoadState('networkidle');
      expect(await axe(page)).toEqual([]);
    });
  }

  test('the home page at 390 pixels wide, with the site menu open', async ({ context, page }) => {
    await storedConsent(context, 'declined');
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/');
    await page.waitForLoadState('networkidle');
    expect(await axe(page), 'menu closed').toEqual([]);
    await page.getByRole('banner').getByRole('button', { name: 'Open menu' }).click();
    await expect(page.getByRole('navigation', { name: 'Mobile' })).toBeVisible();
    expect(await axe(page), 'menu open').toEqual([]);
  });
});

// the ring the page shows on the focused element: an outline of 2 pixels or more that is not transparent
async function focusRing(locator: Locator) {
  return locator.evaluate((el) => {
    const s = getComputedStyle(el);
    return { style: s.outlineStyle, width: parseFloat(s.outlineWidth), color: s.outlineColor };
  });
}

function expectRing(ring: { style: string; width: number; color: string }, what: string) {
  expect(ring.style, what).not.toBe('none');
  expect(ring.width, what).toBeGreaterThanOrEqual(2);
  expect(ring.color, what).not.toMatch(/rgba\(\s*0,\s*0,\s*0,\s*0\s*\)|transparent/);
}

// presses Tab until each target has had focus, recording the order. Anything else that takes focus on the way (the
// Turnstile frame, a link inside the text) is allowed in between.
async function tabOrder(page: Page, targets: Locator[], limit = 40): Promise<number[]> {
  const handles = await Promise.all(targets.map((t) => t.elementHandle()));
  const order: number[] = [];
  for (let i = 0; i < limit && order.length < targets.length; i += 1) {
    await page.keyboard.press('Tab');
    for (let j = 0; j < handles.length; j += 1) {
      const isActive = await page.evaluate((el) => el === document.activeElement, handles[j]);
      if (isActive && !order.includes(j)) {
        order.push(j);
        expectRing(await focusRing(targets[j]), `focus ring on target ${j}`);
      }
    }
  }
  return order;
}

test.describe('keyboard and focus', () => {
  test('the contact form is reached in reading order with a visible ring on each control', async ({ context, page }) => {
    await storedConsent(context, 'declined');
    await page.goto('/contact');
    const fields = [
      page.getByLabel(/^Name/),
      page.getByLabel(/^Email/),
      page.getByLabel(/^Subject/),
      page.getByLabel(/^Message/),
      page.getByRole('main').getByRole('link', { name: 'privacy notice' }),
    ];
    await fields[0].focus();
    await page.keyboard.press('Shift+Tab');
    expect(await tabOrder(page, fields)).toEqual([0, 1, 2, 3, 4]);
    // the button is enabled by the always-pass test key once the widget has loaded
    const send = page.getByRole('button', { name: 'Send message' });
    await expect(send).toBeEnabled({ timeout: 30_000 });
    await send.focus();
    // Send comes straight after the privacy link: nothing else in the page sits between them in the tab order
    await page.keyboard.press('Shift+Tab');
    await expect(fields[4]).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(send).toBeFocused();
    expectRing(await focusRing(send), 'Send message');
  });

  test('the cookie banner is reached in order with a visible ring on each choice', async ({ page }) => {
    await page.goto('/');
    const dialog = page.getByRole('dialog', { name: 'Cookies and analytics' });
    const targets = [
      dialog.getByRole('link', { name: 'Cookies page' }),
      dialog.getByRole('button', { name: 'Accept all' }),
      dialog.getByRole('button', { name: 'Reject non-essential' }),
      dialog.getByRole('button', { name: 'Customise' }),
    ];
    // tabbing starts from the top of the freshly loaded document and the banner comes first in the page, so the first
    // four presses land on its four controls in order
    expect(await tabOrder(page, targets, targets.length)).toEqual([0, 1, 2, 3]);
    // the keyboard alone from here: the pressed button goes away and focus must move on to the view that replaces it
    await page.keyboard.press('Enter');
    const save = dialog.getByRole('button', { name: 'Save my choice' });
    const box = dialog.getByRole('checkbox', { name: /Analytics/ });
    await expect(box).toBeFocused();
    expectRing(await focusRing(box), 'analytics checkbox');
    await page.keyboard.press('Tab');
    await expect(save).toBeFocused();
    expectRing(await focusRing(save), 'Save my choice');
    await page.keyboard.press('Tab');
    await page.keyboard.press('Enter');
    await expect(targets[3]).toBeFocused();
  });

  test('the signed-in shell is reached in order: skip link, sidebar, then the page, each with a visible ring', async ({ context, page }) => {
    await storedConsent(context, 'declined');
    await signedIn(context);
    await openSignedIn(page, '/dashboard');
    // where each element that takes focus sits in the shell
    const regionOfFocus = () =>
      page.evaluate(() => {
        const el = document.activeElement;
        if (!el || el === document.body) return 'none';
        if (el.matches('a[href="#main"]')) return 'skip';
        if (el.closest('#app-sidebar')) return 'sidebar';
        if (el.closest('main')) return 'main';
        return 'bar';
      });
    const regions: string[] = [];
    for (let i = 0; i < 40 && regions[regions.length - 1] !== 'main'; i += 1) {
      await page.keyboard.press('Tab');
      const region = await regionOfFocus();
      const focused = page.locator(':focus');
      expectRing(await focusRing(focused), `focus ring on press ${i + 1} (${region}: ${await focused.evaluate((el) => el.outerHTML.slice(0, 80))})`);
      if (regions[regions.length - 1] !== region) regions.push(region);
    }
    // the skip link comes first, then the whole sidebar, then the top bar and last the page itself. A region seen twice
    // would mean focus jumped back and forth between them.
    expect(regions[0]).toBe('skip');
    expect(regions.filter((r) => r !== 'bar')).toEqual(['skip', 'sidebar', 'main']);

    // the skip link takes a keyboard user straight past the sidebar into the page
    await page.reload();
    await page.waitForLoadState('networkidle');
    await page.keyboard.press('Tab');
    const skip = page.getByRole('link', { name: 'Skip to content' });
    await expect(skip).toBeFocused();
    await expect(skip).toBeVisible();
    expectRing(await focusRing(skip), 'skip link');
    await page.keyboard.press('Enter');
    await expect(page.getByRole('main')).toBeFocused();
    await page.keyboard.press('Tab');
    expect(await regionOfFocus()).toBe('main');
  });

  test('Cookie settings moves focus into the banner and back on Escape', async ({ context, page }) => {
    await storedConsent(context, 'declined');
    await page.goto('/');
    const settings = page.getByRole('contentinfo').getByRole('button', { name: 'Cookie settings' });
    await settings.focus();
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('dialog', { name: 'Cookies and analytics' });
    await expect(dialog).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(settings).toBeFocused();
  });
});

async function expectTarget(locator: Locator, what: string) {
  await expect(locator, what).toBeVisible();
  const box = await locator.boundingBox();
  expect(box, what).not.toBeNull();
  expect(box!.width, `${what} width`).toBeGreaterThanOrEqual(44);
  expect(box!.height, `${what} height`).toBeGreaterThanOrEqual(44);
}

test.describe('44 pixel targets on primary controls', () => {
  for (const width of [390, 1440]) {
    test(`at ${width} pixels wide`, async ({ context, page }) => {
      await page.setViewportSize({ width, height: 900 });
      await page.goto('/');
      const dialog = page.getByRole('dialog', { name: 'Cookies and analytics' });
      for (const name of ['Accept all', 'Reject non-essential', 'Customise']) await expectTarget(dialog.getByRole('button', { name }), name);
      await dialog.getByRole('button', { name: 'Reject non-essential' }).click();
      await expectTarget(page.getByRole('contentinfo').getByRole('button', { name: 'Cookie settings' }), 'Cookie settings');

      await page.goto('/contact');
      await expectTarget(page.getByRole('button', { name: 'Send message' }), 'Send message');
      for (const label of [/^Name/, /^Email/, /^Subject/]) await expectTarget(page.getByLabel(label), String(label));

      await context.route(`${API}/api/v1/auth/providers`, (route) =>
        route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ providers: ['google', 'github'] }) }),
      );
      await page.goto('/login');
      await expectTarget(page.getByRole('button', { name: 'Sign in' }), 'Sign in');
      await expectTarget(page.getByRole('button', { name: 'Show password' }), 'Show password');
      await expectTarget(page.getByRole('link', { name: 'Continue with Google' }), 'Continue with Google');
      await expectTarget(page.getByRole('link', { name: 'PHAEMOS home' }), 'PHAEMOS home');
    });

    test(`site header and signed-in controls at ${width} pixels wide`, async ({ context, page }) => {
      await page.setViewportSize({ width, height: 900 });
      await storedConsent(context, 'declined');
      await page.goto('/');
      const header = page.getByRole('banner');
      await expectTarget(header.getByRole('link', { name: 'PHAEMOS home' }), 'site home link');
      if (width < 1024) {
        await expectTarget(header.getByRole('button', { name: 'Open menu' }), 'site menu button');
        await header.getByRole('button', { name: 'Open menu' }).click();
      }
      const nav = page.getByRole('navigation', { name: width < 1024 ? 'Mobile' : 'Main' });
      for (const link of await nav.getByRole('link').all()) await expectTarget(link, `site link ${await link.textContent()}`);

      await signedIn(context);
      await openSignedIn(page, '/dashboard');
      if (width < 768) {
        await expectTarget(page.getByRole('button', { name: 'Open menu' }), 'dashboard menu button');
        await page.getByRole('button', { name: 'Open menu' }).click();
      }
      const sidebar = page.getByRole('complementary', { name: 'Sidebar' });
      for (const link of await sidebar.getByRole('link').all()) await expectTarget(link, `sidebar link ${await link.getAttribute('href')}`);
      await expectTarget(sidebar.getByRole('button', { name: /^Account menu for/ }), 'account button');
    });
  }
});

test.describe('errors do not rely on colour', () => {
  test('a contact form error is a sentence with a shape, announced as an alert', async ({ context, page }) => {
    await storedConsent(context, 'declined');
    await context.route(`${API}/api/v1/contact`, (route) =>
      route.fulfill({ status: 429, contentType: 'application/json', body: JSON.stringify({ detail: 'slow down' }) }),
    );
    await page.goto('/contact');
    await page.getByLabel(/^Name/).fill('A');
    await page.getByLabel(/^Email/).fill('a@example.com');
    await page.getByLabel(/^Subject/).fill('B');
    await page.getByLabel(/^Message/).fill('C');
    const send = page.getByRole('button', { name: 'Send message' });
    await expect(send).toBeEnabled({ timeout: 30_000 });
    await send.click();
    const alert = page.getByRole('main').getByRole('alert');
    await expect(alert).toHaveText(/Too many messages sent/);
    await expect(alert.locator('svg')).toHaveCount(1);
    // with every colour drawn as grey the message still reads the same: the meaning is in the words and the shape
    await page.addStyleTag({ content: 'html { filter: grayscale(1) !important; }' });
    await expect(alert).toHaveText(/Wait an hour/);
  });

  test('a refused sign-in is a sentence announced as an alert', async ({ context, page }) => {
    // answered here, so the API's limit of five sign-ins a minute is left for the tests that need a real one
    await context.route(`${API}/api/v1/auth/login`, (route) =>
      route.fulfill({ status: 401, contentType: 'application/json', body: JSON.stringify({ detail: 'Invalid credentials' }) }),
    );
    await page.goto('/login');
    await page.getByLabel(/^Email/).fill('nobody@example.com');
    await page.getByLabel(/^Password/).fill('not the password');
    await page.getByRole('button', { name: 'Sign in' }).click();
    await expect(page.getByRole('alert').filter({ hasText: /\S/ })).toHaveText('Invalid email or password.');
  });
});

// every element that animates or transitions right now, described by tag and class so a failure says where. The
// backdrop of an open native dialog is a pseudo-element, which querySelectorAll never returns, so it is read on its own.
async function whatMoves(page: Page) {
  return page.evaluate(() => {
    const animated: string[] = [];
    const transitioned: string[] = [];
    const check = (s: CSSStyleDeclaration, name: string) => {
      if (s.animationName !== 'none' && parseFloat(s.animationDuration) > 0) animated.push(name);
      if (s.transitionDuration.split(',').some((d) => parseFloat(d) > 0) && s.transitionProperty !== 'none') transitioned.push(name);
    };
    for (const el of Array.from(document.querySelectorAll('*'))) {
      check(getComputedStyle(el), `${el.tagName.toLowerCase()}.${String(el.getAttribute('class') ?? '').slice(0, 60)}`);
    }
    for (const dialog of Array.from(document.querySelectorAll('dialog[open]'))) check(getComputedStyle(dialog, '::backdrop'), 'dialog::backdrop');
    return { animated, transitioned };
  });
}

// the states in which the product animates: the spinner while a provider sign-in finishes (the refresh call is held so it
// keeps spinning), the phone drawer with its backdrop and both native dialogs (ConfirmDialog and TicketDialog) with
// theirs. The pages at load only have transitions.
async function openMovingStates(page: Page, context: BrowserContext, visit: (what: string) => Promise<void>) {
  for (const path of ['/', '/contact', '/login']) {
    await page.goto(path);
    await page.waitForLoadState('networkidle');
    await visit(path);
  }
  await context.route(`${API}/api/v1/auth/refresh`, () => {
    // never answered: the page stays on its spinner
  });
  await page.goto('/login?step=oauth');
  await expect(page.getByRole('status').filter({ hasText: 'Finishing sign-in' })).toBeVisible();
  await visit('/login?step=oauth spinner');
  await context.unroute(`${API}/api/v1/auth/refresh`);

  await signedIn(context);
  await page.setViewportSize({ width: 390, height: 844 });
  await openSignedIn(page, '/dashboard');
  await page.getByRole('button', { name: 'Open menu' }).click();
  await expect(page.getByRole('complementary', { name: 'Sidebar' })).toBeVisible();
  await visit('dashboard drawer open');

  await page.setViewportSize({ width: 1280, height: 900 });
  await adminRows(context);
  await openSignedIn(page, '/admin');
  await page.getByRole('button', { name: /^Cancel invitation/ }).click();
  await expect(page.getByRole('dialog', { name: 'Cancel this invitation?' })).toBeVisible();
  await visit('confirm dialog open');

  await openSignedIn(page, '/tickets');
  await page.getByRole('button', { name: 'New ticket' }).click();
  await expect(page.getByRole('dialog', { name: 'New ticket' })).toBeVisible();
  await visit('ticket dialog open');
}

test.describe('reduced motion', () => {
  test('no animation or transition runs when the system asks for less motion', async ({ context, page }) => {
    test.setTimeout(120_000);
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await openMovingStates(page, context, async (what) => {
      expect(await whatMoves(page), what).toEqual({ animated: [], transitioned: [] });
      expect(await page.evaluate(() => getComputedStyle(document.documentElement).scrollBehavior), what).toBe('auto');
    });
  });

  test('the same states do move without the preference, so the check above can fail', async ({ context, page }) => {
    test.setTimeout(120_000);
    await page.emulateMedia({ reducedMotion: 'no-preference' });
    const seen: Record<string, { animated: string[]; transitioned: string[] }> = {};
    await openMovingStates(page, context, async (what) => {
      seen[what] = await whatMoves(page);
    });
    expect(seen['/login'].transitioned.length).toBeGreaterThan(0);
    expect(seen['/login?step=oauth spinner'].animated.length).toBeGreaterThan(0);
    expect(seen['dashboard drawer open'].animated.length).toBeGreaterThan(0);
    // the dialog itself scales in and its backdrop fades in
    for (const what of ['confirm dialog open', 'ticket dialog open']) {
      expect(seen[what].animated, what).toContain('dialog::backdrop');
      expect(seen[what].animated.some((name) => name.startsWith('dialog.')), what).toBe(true);
    }
  });
});
