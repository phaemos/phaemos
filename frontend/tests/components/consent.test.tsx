import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { hydrateRoot } from 'react-dom/client';
import { renderToString } from 'react-dom/server';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AnalyticsGuard from '@/components/AnalyticsGuard';
import CookieBanner from '@/components/CookieBanner';
import CookieSettingsButton from '@/components/CookieSettingsButton';
import GoogleAnalytics from '@/components/GoogleAnalytics';
import { CONSENT_KEY, getPromptOpen, openConsentPrompt, writeConsent } from '@/lib/consent';

// a placeholder measurement id in the shape of a real one
const GA_ID = 'G-TEST000000';
const disabled = () => (window as unknown as Record<string, unknown>)[`ga-disable-${GA_ID}`];
const gtagScript = () => document.querySelector('script[src*="googletagmanager.com/gtag/js"]');

let pathname = '/';
vi.mock('next/navigation', () => ({ usePathname: () => pathname }));

// jsdom cannot reload and its location.reload cannot be redefined, so the page's location is swapped for one that
// forwards everything to the real location except reload, which is counted
function watchReloads() {
  const real = window.location;
  const reload = vi.fn();
  // an empty target: a proxy over the real location may not answer differently for its locked reload property
  vi.stubGlobal('location', new Proxy({}, {
    get(_target, key) {
      if (key === 'reload') return reload;
      const value = Reflect.get(real, key, real);
      return typeof value === 'function' ? value.bind(real) : value;
    },
  }));
  return () => reload.mock.calls.length;
}

// next/script remembers every address it has inserted for the life of the module and never inserts it twice, so each
// test that expects the tag uses its own placeholder id
let idCount = 0;
function freshId() {
  idCount += 1;
  const id = `G-TEST${String(idCount).padStart(6, '0')}`;
  vi.stubEnv('NEXT_PUBLIC_GA_ID', id);
  return id;
}
const disabledFor = (id: string) => (window as unknown as Record<string, unknown>)[`ga-disable-${id}`];
const switches = () => Object.keys(window).filter((k) => k.startsWith('ga-disable-'));

beforeEach(() => {
  pathname = '/';
  for (const key of switches()) delete (window as unknown as Record<string, unknown>)[key];
});

describe('CookieBanner', () => {
  it('is absent when no analytics id is set, as there is nothing to ask about', () => {
    vi.stubEnv('NEXT_PUBLIC_GA_ID', '');
    const { container } = render(<CookieBanner />);
    expect(container.innerHTML).toBe('');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  describe('with an analytics id', () => {
    beforeEach(() => vi.stubEnv('NEXT_PUBLIC_GA_ID', GA_ID));

    it('asks before any choice, with three equal choices of 44 pixels or more', () => {
      render(<CookieBanner />);
      const dialog = screen.getByRole('dialog', { name: 'Cookies and analytics' });
      expect(dialog.getAttribute('aria-describedby')).toBe('cookie-banner-text');
      const buttons = ['Accept all', 'Reject non-essential', 'Customise'].map((name) => screen.getByRole('button', { name }));
      const classes = new Set(buttons.map((b) => b.className));
      expect(classes.size).toBe(1);
      expect(buttons[0].className).toContain('min-h-[44px]');
      expect(buttons[0].className).toContain('focus-visible:outline');
    });

    it('keeps the policy link large enough and the choices reachable on short screens', () => {
      render(<CookieBanner />);
      expect(screen.getByRole('link', { name: 'Cookies page' }).className).toContain('min-h-[44px]');
      expect(screen.getByRole('dialog').className).toContain('overflow-y-auto');
    });

    it('stays hidden once a choice is stored', () => {
      window.localStorage.setItem(CONSENT_KEY, 'declined');
      render(<CookieBanner />);
      expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('stores accepted and closes on Accept all', async () => {
      render(<CookieBanner />);
      await userEvent.setup().click(screen.getByRole('button', { name: 'Accept all' }));
      expect(window.localStorage.getItem(CONSENT_KEY)).toBe('accepted');
      expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('stores declined and closes on Reject non-essential', async () => {
      render(<CookieBanner />);
      await userEvent.setup().click(screen.getByRole('button', { name: 'Reject non-essential' }));
      expect(window.localStorage.getItem(CONSENT_KEY)).toBe('declined');
      expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('customise starts unticked and saving unticked declines', async () => {
      const user = userEvent.setup();
      render(<CookieBanner />);
      await user.click(screen.getByRole('button', { name: 'Customise' }));
      const box = screen.getByRole('checkbox', { name: /Analytics/ }) as HTMLInputElement;
      expect(box.checked).toBe(false);
      await user.click(screen.getByRole('button', { name: 'Save my choice' }));
      expect(window.localStorage.getItem(CONSENT_KEY)).toBe('declined');
    });

    it('customise with analytics ticked accepts and Back returns to the three choices', async () => {
      const user = userEvent.setup();
      render(<CookieBanner />);
      await user.click(screen.getByRole('button', { name: 'Customise' }));
      await user.click(screen.getByRole('button', { name: 'Back' }));
      expect(screen.getByRole('button', { name: 'Accept all' })).toBeTruthy();
      await user.click(screen.getByRole('button', { name: 'Customise' }));
      await user.click(screen.getByRole('checkbox', { name: /Analytics/ }));
      await user.click(screen.getByRole('button', { name: 'Save my choice' }));
      expect(window.localStorage.getItem(CONSENT_KEY)).toBe('accepted');
    });

    it('Escape does not dismiss the first ask, since no choice exists yet', async () => {
      render(<CookieBanner />);
      screen.getByRole('dialog').focus();
      await userEvent.setup().keyboard('{Escape}');
      expect(screen.getByRole('dialog')).toBeTruthy();
    });

    it('Escape leaves the first ask open and focused when Cookie settings was pressed before any choice', async () => {
      const user = userEvent.setup();
      render(<><CookieSettingsButton /><CookieBanner /></>);
      await user.click(screen.getByRole('button', { name: 'Cookie settings' }));
      const dialog = screen.getByRole('dialog');
      expect(document.activeElement).toBe(dialog);
      await user.keyboard('{Escape}');
      expect(getPromptOpen()).toBe(true);
      expect(document.activeElement).toBe(dialog);
    });

    it('keeps keyboard focus in the banner when Customise and Back swap the view', async () => {
      const user = userEvent.setup();
      render(<CookieBanner />);
      screen.getByRole('button', { name: 'Customise' }).focus();
      await user.keyboard('{Enter}');
      expect(document.activeElement).toBe(screen.getByRole('checkbox', { name: /Analytics/ }));
      screen.getByRole('button', { name: 'Back' }).focus();
      await user.keyboard('{Enter}');
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Customise' }));
    });

    it('leaves focus alone when the banner first appears', () => {
      const before = document.activeElement;
      render(<CookieBanner />);
      expect(document.activeElement).toBe(before);
    });

    it('a customise view closed with Escape is not shown again at the next opening', async () => {
      window.localStorage.setItem(CONSENT_KEY, 'declined');
      const user = userEvent.setup();
      render(<><CookieSettingsButton /><CookieBanner /></>);
      await user.click(screen.getByRole('button', { name: 'Cookie settings' }));
      await user.click(screen.getByRole('button', { name: 'Customise' }));
      await user.click(screen.getByRole('checkbox', { name: /Analytics/ }));
      screen.getByRole('dialog').focus();
      await user.keyboard('{Escape}');
      expect(screen.queryByRole('dialog')).toBeNull();
      act(() => openConsentPrompt());
      expect(screen.getByRole('button', { name: 'Accept all' })).toBeTruthy();
      expect(screen.queryByRole('checkbox', { name: /Analytics/ })).toBeNull();
    });

    it('is not drawn in the server render, before the stored choice can be read', () => {
      expect(renderToString(<CookieBanner />)).toBe('');
    });

    it('reopens from Cookie settings with focus inside, shows the earlier accept ticked and hands focus back on Escape', async () => {
      window.localStorage.setItem(CONSENT_KEY, 'accepted');
      const user = userEvent.setup();
      render(<><CookieSettingsButton /><CookieBanner /></>);
      expect(screen.queryByRole('dialog')).toBeNull();
      const settings = screen.getByRole('button', { name: 'Cookie settings' });
      await user.click(settings);
      const dialog = screen.getByRole('dialog');
      expect(document.activeElement).toBe(dialog);
      await user.click(screen.getByRole('button', { name: 'Customise' }));
      expect((screen.getByRole('checkbox', { name: /Analytics/ }) as HTMLInputElement).checked).toBe(true);
      dialog.focus();
      await user.keyboard('{Escape}');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(document.activeElement).toBe(settings);
      expect(window.localStorage.getItem(CONSENT_KEY)).toBe('accepted');
    });

    it('withdrawing through Cookie settings stores declined', async () => {
      window.localStorage.setItem(CONSENT_KEY, 'accepted');
      const user = userEvent.setup();
      render(<><CookieSettingsButton /><CookieBanner /></>);
      await user.click(screen.getByRole('button', { name: 'Cookie settings' }));
      await user.click(screen.getByRole('button', { name: 'Reject non-essential' }));
      expect(window.localStorage.getItem(CONSENT_KEY)).toBe('declined');
      expect(screen.queryByRole('dialog')).toBeNull();
    });

    it('reserves its height for the page while shown and gives it back when closed', async () => {
      render(<CookieBanner />);
      expect(document.documentElement.style.getPropertyValue('--cookie-banner-height')).not.toBe('');
      await userEvent.setup().click(screen.getByRole('button', { name: 'Accept all' }));
      expect(document.documentElement.style.getPropertyValue('--cookie-banner-height')).toBe('');
    });
  });
});

describe('CookieSettingsButton', () => {
  it('is absent without an analytics id', () => {
    vi.stubEnv('NEXT_PUBLIC_GA_ID', '');
    render(<CookieSettingsButton />);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('opens the consent prompt and is a 44 pixel target', async () => {
    vi.stubEnv('NEXT_PUBLIC_GA_ID', GA_ID);
    render(<CookieSettingsButton />);
    const button = screen.getByRole('button', { name: 'Cookie settings' });
    expect(button.className).toContain('min-h-[44px]');
    expect(getPromptOpen()).toBe(false);
    await userEvent.setup().click(button);
    expect(getPromptOpen()).toBe(true);
  });
});

describe('GoogleAnalytics', () => {
  it('renders nothing and touches no switch without an id', () => {
    vi.stubEnv('NEXT_PUBLIC_GA_ID', '');
    window.localStorage.setItem(CONSENT_KEY, 'accepted');
    render(<GoogleAnalytics />);
    expect(gtagScript()).toBeNull();
    expect(switches()).toEqual([]);
  });

  // every test that expects no tag takes its own id too: once one address has been inserted, next/script would not
  // insert it again, so a shared id could hide a tag that should not be there
  describe('with an id', () => {
    it('loads no tag before a choice and holds the off switch', () => {
      const id = freshId();
      render(<GoogleAnalytics />);
      expect(gtagScript()).toBeNull();
      expect(disabledFor(id)).toBe(true);
    });

    it('loads no tag in the server render or while hydrating it, before the stored choice can be read', async () => {
      const id = freshId();
      const container = document.createElement('div');
      container.innerHTML = renderToString(<GoogleAnalytics />);
      document.body.appendChild(container);
      const root = await act(async () => hydrateRoot(container, <GoogleAnalytics />));
      await new Promise((r) => setTimeout(r, 50));
      expect(gtagScript()).toBeNull();
      expect(disabledFor(id)).toBe(true);
      act(() => root.unmount());
      container.remove();
    });

    it('loads no tag after a decline and clears cookies an earlier accept left', () => {
      const id = freshId();
      document.cookie = '_ga=GA1.1.123.456; path=/';
      document.cookie = '_ga_TEST000000=GS1.1.1; path=/';
      document.cookie = 'theme=dark; path=/';
      window.localStorage.setItem(CONSENT_KEY, 'declined');
      render(<GoogleAnalytics />);
      expect(gtagScript()).toBeNull();
      expect(disabledFor(id)).toBe(true);
      expect(document.cookie).not.toContain('_ga');
      expect(document.cookie).toContain('theme=dark');
    });

    it('loads the tag after an accept with the switch off and cookies kept to this address', async () => {
      const id = freshId();
      window.localStorage.setItem(CONSENT_KEY, 'accepted');
      render(<GoogleAnalytics />);
      await waitFor(() => expect(gtagScript()).not.toBeNull());
      expect(gtagScript()?.getAttribute('src')).toBe(`https://www.googletagmanager.com/gtag/js?id=${id}`);
      expect(disabledFor(id)).toBe(false);
      // the config call is the one place the id and the cookie scope reach the tag
      await waitFor(() => expect(document.getElementById('ga4-init')).not.toBeNull());
      const init = (document.getElementById('ga4-init')?.textContent ?? '').replace(/\s+/g, ' ');
      expect(init).toContain(`gtag('config', "${id}", { cookie_domain: 'none' });`);
    });

    it('never loads the tag while this browser holds an access token', async () => {
      const id = freshId();
      window.localStorage.setItem(CONSENT_KEY, 'accepted');
      window.localStorage.setItem('token', 'fake.header.payload');
      render(<GoogleAnalytics />);
      await new Promise((r) => setTimeout(r, 50));
      expect(gtagScript()).toBeNull();
      expect(disabledFor(id)).toBe(true);
    });

    it('never loads the tag while the signed-in marker is set', async () => {
      const id = freshId();
      window.localStorage.setItem(CONSENT_KEY, 'accepted');
      document.cookie = 'signed_in=1; path=/';
      render(<GoogleAnalytics />);
      await new Promise((r) => setTimeout(r, 50));
      expect(gtagScript()).toBeNull();
      expect(disabledFor(id)).toBe(true);
    });

    it('switches off and reloads once when consent is withdrawn after the tag loaded', async () => {
      const reloads = watchReloads();
      const id = freshId();
      window.localStorage.setItem(CONSENT_KEY, 'accepted');
      render(<GoogleAnalytics />);
      await waitFor(() => expect(gtagScript()).not.toBeNull());
      expect(reloads()).toBe(0);
      act(() => writeConsent('declined'));
      expect(disabledFor(id)).toBe(true);
      expect(reloads()).toBe(1);
    });

    it('unloads the tag when another tab clears the choice', async () => {
      const reloads = watchReloads();
      const id = freshId();
      writeConsent('accepted');
      render(<GoogleAnalytics />);
      await waitFor(() => expect(gtagScript()).not.toBeNull());
      act(() => {
        window.localStorage.clear();
        window.dispatchEvent(new StorageEvent('storage', { key: null }));
      });
      expect(disabledFor(id)).toBe(true);
      expect(reloads()).toBe(1);
    });

    it('honours withdrawal when storage still reads the old choice but refuses writes', async () => {
      const reloads = watchReloads();
      const id = freshId();
      writeConsent('accepted');
      render(<><GoogleAnalytics /><CookieSettingsButton /><CookieBanner /></>);
      await waitFor(() => expect(gtagScript()).not.toBeNull());
      vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('full'); });
      const user = userEvent.setup();
      await user.click(screen.getByRole('button', { name: 'Cookie settings' }));
      await user.click(screen.getByRole('button', { name: 'Reject non-essential' }));
      expect(disabledFor(id)).toBe(true);
      expect(window.localStorage.getItem(CONSENT_KEY)).not.toBe('accepted');
      expect(reloads()).toBe(0);
    });

    it('does not reload on a decline when the tag never loaded', () => {
      const reloads = watchReloads();
      freshId();
      render(<GoogleAnalytics />);
      act(() => writeConsent('declined'));
      expect(reloads()).toBe(0);
    });

    it('follows a choice made in another tab through the storage event', async () => {
      freshId();
      render(<GoogleAnalytics />);
      expect(gtagScript()).toBeNull();
      act(() => {
        window.localStorage.setItem(CONSENT_KEY, 'accepted');
        window.dispatchEvent(new StorageEvent('storage', { key: CONSENT_KEY }));
      });
      await waitFor(() => expect(gtagScript()).not.toBeNull());
    });
  });
});

describe('AnalyticsGuard', () => {
  it('leaves history alone without an id', () => {
    vi.stubEnv('NEXT_PUBLIC_GA_ID', '');
    const before = window.history.pushState;
    render(<AnalyticsGuard />);
    expect(window.history.pushState).toBe(before);
  });

  describe('with an id', () => {
    beforeEach(() => vi.stubEnv('NEXT_PUBLIC_GA_ID', GA_ID));

    it('leaves the switch alone on a site page', () => {
      pathname = '/about';
      render(<AnalyticsGuard />);
      expect(disabled()).toBeUndefined();
    });

    it.each(['/dashboard', '/login', '/devices/42'])('switches analytics off on %s', (path) => {
      pathname = path;
      render(<AnalyticsGuard />);
      expect(disabled()).toBe(true);
    });

    it('reloads a page outside the site only when the tag had loaded', () => {
      const reloads = watchReloads();
      pathname = '/dashboard';
      const { unmount } = render(<AnalyticsGuard />);
      expect(reloads()).toBe(0);
      unmount();
      const tag = document.createElement('script');
      tag.src = `https://www.googletagmanager.com/gtag/js?id=${GA_ID}`;
      document.head.appendChild(tag);
      render(<AnalyticsGuard />);
      expect(reloads()).toBe(1);
    });

    it.each(['pushState', 'replaceState'] as const)('sets the switch before a client %s into the dashboard reaches history', (method) => {
      pathname = '/';
      let seenWhenChanged: unknown;
      const original = window.history[method];
      const restore = window.history.replaceState;
      window.history[method] = function (this: History, ...args: Parameters<History['pushState']>) {
        seenWhenChanged = disabled();
        return original.apply(this, args);
      };
      const { unmount } = render(<AnalyticsGuard />);
      try {
        window.history[method]({}, '', '/about');
        expect(seenWhenChanged).toBeUndefined();
        window.history[method]({}, '', '/dashboard');
        expect(seenWhenChanged).toBe(true);
      } finally {
        // the guard is unmounted first so it hands back the test's spy, which is then removed
        unmount();
        window.history[method] = original;
        restore.call(window.history, {}, '', '/');
      }
    });

    it('sets the switch on back or forward to a page outside the site', () => {
      pathname = '/';
      render(<AnalyticsGuard />);
      window.history.replaceState({}, '', '/alerts');
      delete (window as unknown as Record<string, unknown>)[`ga-disable-${GA_ID}`];
      window.dispatchEvent(new PopStateEvent('popstate'));
      expect(disabled()).toBe(true);
      window.history.replaceState({}, '', '/');
    });

    it('puts history back as it was on unmount', () => {
      const push = window.history.pushState;
      const replace = window.history.replaceState;
      const { unmount } = render(<AnalyticsGuard />);
      expect(window.history.pushState).not.toBe(push);
      expect(window.history.replaceState).not.toBe(replace);
      unmount();
      expect(window.history.pushState).toBe(push);
      expect(window.history.replaceState).toBe(replace);
    });
  });
});
