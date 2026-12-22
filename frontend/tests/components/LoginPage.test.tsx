import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LoginPage from '@/app/(auth)/login/page';

const replace = vi.fn();
let search = new URLSearchParams();
// next gives a page one router object for its whole life. A new object on each render would rerun every effect that
// depends on the router, so the fake keeps one too.
const router = { push: vi.fn(), replace, prefetch: vi.fn(), back: vi.fn(), refresh: vi.fn() };
vi.mock('next/navigation', () => ({
  useRouter: () => router,
  useSearchParams: () => search,
  usePathname: () => '/login',
}));

// the page reads the API address when it is imported. No value is set for the tests, so it uses its built-in default.
const AUTH = 'http://localhost:8000/api/v1/auth';

type Route = (init: RequestInit | undefined) => Response | Promise<Response>;

// a fetch that answers by address, like the API would. An address with no answer rejects, as an unreachable API does.
function api(routes: Record<string, Route>) {
  const calls: { url: string; init?: RequestInit }[] = [];
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    const route = routes[url];
    if (!route) throw new TypeError(`no route for ${url}`);
    return route(init);
  });
  vi.stubGlobal('fetch', fn);
  return calls;
}

const json = (status: number, body: unknown) => () =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

// a token shaped like the API's, with an expiry an hour ahead. Not signed: the page never checks the signature.
function fakeToken(sub = 'test-user'): string {
  const payload = btoa(JSON.stringify({ sub, exp: Math.floor(Date.now() / 1000) + 3600 }))
    .replace(/=+$/, '');
  return `fake.${payload}.unsigned`;
}

function at(query: string) {
  search = new URLSearchParams(query);
}

beforeEach(() => {
  replace.mockReset();
  at('');
});

describe('sign-in providers', () => {
  it('shows a button only for each provider the API returns, in a fixed order', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: ['github', 'google', 'myspace'] }) });
    render(<LoginPage />);
    const google = await screen.findByRole('link', { name: 'Continue with Google' });
    const github = screen.getByRole('link', { name: 'Continue with GitHub' });
    expect(google.getAttribute('href')).toBe(`${AUTH}/google`);
    expect(github.getAttribute('href')).toBe(`${AUTH}/github`);
    expect(google.compareDocumentPosition(github) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByRole('link', { name: /Microsoft/ })).toBeNull();
    expect(screen.queryByRole('link', { name: /myspace/i })).toBeNull();
  });

  it.each([
    ['the call fails', () => { throw new TypeError('offline'); }],
    // the error bodies carry a list so only the status check can keep the buttons away
    ['the API answers 404', json(404, { providers: ['google', 'github'] })],
    ['the API answers 429', json(429, { providers: ['google', 'github'] })],
    ['the API answers 500', json(500, { providers: ['google', 'github'] })],
    ['the API answers 503', json(503, { providers: ['google', 'github'] })],
    ['the body is not a list', json(200, { providers: 'google' })],
    ['the list is empty', json(200, { providers: [] })],
  ] as [string, Route][])('shows no provider button when %s', async (_name, route) => {
    const calls = api({ [`${AUTH}/providers`]: route });
    render(<LoginPage />);
    await waitFor(() => expect(calls.some((c) => c.url === `${AUTH}/providers`)).toBe(true));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole('link', { name: /Continue with/ })).toBeNull();
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeTruthy();
  });

  it('asks for providers without sending cookies', async () => {
    const calls = api({ [`${AUTH}/providers`]: json(200, { providers: [] }) });
    render(<LoginPage />);
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    expect(calls[0].init?.credentials).toBe('omit');
  });
});

describe('return from a provider (?step=oauth)', () => {
  it('trades the refresh cookie for a token and opens the overview', async () => {
    const token = fakeToken();
    const calls = api({
      [`${AUTH}/providers`]: json(200, { providers: ['google'] }),
      [`${AUTH}/refresh`]: json(200, { access_token: token }),
    });
    at('step=oauth');
    render(<LoginPage />);
    expect(screen.getByRole('status')).toBeTruthy();
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/dashboard'));
    const refreshes = calls.filter((c) => c.url === `${AUTH}/refresh`);
    expect(refreshes).toHaveLength(1);
    expect(replace).toHaveBeenCalledTimes(1);
    const refresh = refreshes[0];
    expect(refresh?.init?.method).toBe('POST');
    expect(refresh?.init?.credentials).toBe('include');
    expect(window.localStorage.getItem('token')).toBe(token);
    expect(document.cookie).toContain('signed_in=1');
  });

  it('takes the new session even when a fresh token from an earlier session is stored', async () => {
    // someone signed in proves it again with their provider: the API ties that proof to the new refresh cookie only
    const earlier = fakeToken('earlier-user');
    window.localStorage.setItem('token', earlier);
    const fresh = fakeToken();
    // both tokens are made in the same second, so only a different payload tells the two sessions apart
    expect(fresh).not.toBe(earlier);
    const calls = api({
      [`${AUTH}/providers`]: json(200, { providers: [] }),
      [`${AUTH}/refresh`]: json(200, { access_token: fresh }),
    });
    at('step=oauth');
    render(<LoginPage />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/dashboard'));
    expect(calls.filter((c) => c.url === `${AUTH}/refresh`)).toHaveLength(1);
    expect(window.localStorage.getItem('token')).toBe(fresh);
  });

  it('goes to the safe page given in next', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/refresh`]: json(200, { access_token: fakeToken() }) });
    at('step=oauth&next=%2Fdevices%2F42');
    render(<LoginPage />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/devices/42'));
  });

  it('prefers the page that asked for a fresh provider sign-in and forgets it after', async () => {
    window.sessionStorage.setItem('return_to', '/profile');
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/refresh`]: json(200, { access_token: fakeToken() }) });
    at('step=oauth');
    render(<LoginPage />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/profile'));
    expect(window.sessionStorage.getItem('return_to')).toBeNull();
  });

  it('ignores a stored return address that is not a dashboard page', async () => {
    window.sessionStorage.setItem('return_to', '//evil.example/steal');
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/refresh`]: json(200, { access_token: fakeToken() }) });
    at('step=oauth');
    render(<LoginPage />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/dashboard'));
  });

  it('announces a failed hand-back and shows the form again', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/refresh`]: json(401, { detail: 'no session' }) });
    at('step=oauth');
    render(<LoginPage />);
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Sign-in did not finish. Try again.'));
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
    expect(window.localStorage.getItem('token')).toBeNull();
  });

  it('a failed hand-back drops the stored return address, so a later sign-in does not land there', async () => {
    window.sessionStorage.setItem('return_to', '/profile#delete');
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/refresh`]: json(401, { detail: 'no session' }) });
    at('step=oauth');
    render(<LoginPage />);
    await screen.findByRole('button', { name: 'Sign in' });
    expect(window.sessionStorage.getItem('return_to')).toBeNull();
  });
});

describe('two-step return (?step=mfa)', () => {
  it('opens on the code step and sends only the code, as the challenge is in a cookie', async () => {
    const token = fakeToken();
    const calls = api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/2fa/verify`]: json(200, { access_token: token }) });
    at('step=mfa&next=%2Falerts');
    const user = userEvent.setup();
    render(<LoginPage />);
    const code = screen.getByLabelText(/^Authentication code/);
    const verify = screen.getByRole('button', { name: 'Verify' }) as HTMLButtonElement;
    expect(verify.disabled).toBe(true);
    await user.type(code, '12a3456');
    expect((code as HTMLInputElement).value).toBe('123456');
    expect(verify.disabled).toBe(false);
    await user.click(verify);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/alerts'));
    const sent = calls.find((c) => c.url === `${AUTH}/2fa/verify`);
    expect(JSON.parse(String(sent?.init?.body))).toEqual({ code: '123456', mfa_token: null });
    expect(sent?.init?.credentials).toBe('include');
    expect(window.localStorage.getItem('token')).toBe(token);
  });

  it('stays on the code step even when a signed-in marker is set', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }) });
    document.cookie = 'signed_in=1; path=/';
    at('step=mfa&next=%2Falerts');
    render(<LoginPage />);
    expect(screen.getByLabelText(/^Authentication code/)).toBeTruthy();
    await new Promise((r) => setTimeout(r, 20));
    expect(replace).not.toHaveBeenCalled();
  });

  it('Use a different account leaves the code step for the password form', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }) });
    at('step=mfa');
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.click(screen.getByRole('button', { name: 'Use a different account' }));
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeTruthy();
    expect(screen.queryByLabelText(/^Authentication code/)).toBeNull();
    expect(replace).toHaveBeenCalledWith('/login');
  });

  it('a wrong code stays on the code step with a message', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/2fa/verify`]: json(400, { code: 'two_step_code_wrong' }) });
    at('step=mfa');
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.type(screen.getByLabelText(/^Authentication code/), '000000');
    await user.click(screen.getByRole('button', { name: 'Verify' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('That code did not work'));
    expect(screen.getByLabelText(/^Authentication code/)).toBeTruthy();
  });

  it('an expired challenge goes back to the password step', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/2fa/verify`]: json(401, { code: 'sign_in_again' }) });
    at('step=mfa');
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.type(screen.getByLabelText(/^Authentication code/), '000000');
    await user.click(screen.getByRole('button', { name: 'Verify' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Sign-in expired. Please sign in again.'));
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeTruthy();
  });
});

describe('safe return address', () => {
  async function signInWith(next: string | null) {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/login`]: json(200, { access_token: fakeToken() }) });
    at(next === null ? '' : `next=${encodeURIComponent(next)}`);
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.click(screen.getByLabelText(/^Email/));
    await user.paste('ada@example.com');
    await user.click(screen.getByLabelText(/^Password/));
    await user.paste('correct horse battery staple');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    await waitFor(() => expect(replace).toHaveBeenCalled());
    return replace.mock.calls[0][0];
  }

  it('a password sign-in stores the session before leaving', async () => {
    await signInWith(null);
    expect(window.localStorage.getItem('token')).toMatch(/^fake\./);
    expect(document.cookie).toContain('signed_in=1');
  });

  it.each([
    [null, '/dashboard'],
    ['/devices/42?tab=readings', '/devices/42?tab=readings'],
    ['//evil.example', '/dashboard'],
    ['https://evil.example/dashboard', '/dashboard'],
    ['/\\evil.example', '/dashboard'],
    ['/login', '/dashboard'],
    ['/about', '/dashboard'],
    ['/devices/../../etc', '/dashboard'],
  ])('next=%s lands on %s', async (next, expected) => {
    expect(await signInWith(next)).toBe(expected);
  });

  it('a password sign-in that needs a code moves to the code step', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/login`]: json(200, { mfa_required: true, mfa_token: 'fake-challenge' }) });
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.click(screen.getByLabelText(/^Email/));
    await user.paste('ada@example.com');
    await user.click(screen.getByLabelText(/^Password/));
    await user.paste('pw');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByLabelText(/^Authentication code/)).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
  });

  it('the code step after a password sends the challenge the password step returned', async () => {
    const calls = api({
      [`${AUTH}/providers`]: json(200, { providers: [] }),
      [`${AUTH}/login`]: json(200, { mfa_required: true, mfa_token: 'fake-challenge' }),
      [`${AUTH}/2fa/verify`]: json(200, { access_token: fakeToken() }),
    });
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.click(screen.getByLabelText(/^Email/));
    await user.paste('ada@example.com');
    await user.click(screen.getByLabelText(/^Password/));
    await user.paste('pw');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    await user.type(await screen.findByLabelText(/^Authentication code/), '123456');
    await user.click(screen.getByRole('button', { name: 'Verify' }));
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/dashboard'));
    const sent = calls.find((c) => c.url === `${AUTH}/2fa/verify`);
    expect(JSON.parse(String(sent?.init?.body))).toEqual({ code: '123456', mfa_token: 'fake-challenge' });
  });

  it('a refused password is announced without saying which part was wrong', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }), [`${AUTH}/login`]: json(401, { detail: 'nope' }) });
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.click(screen.getByLabelText(/^Email/));
    await user.paste('ada@example.com');
    await user.click(screen.getByLabelText(/^Password/));
    await user.paste('pw');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Invalid email or password.'));
  });

  it('someone already signed in is sent on at once', async () => {
    api({ [`${AUTH}/providers`]: json(200, { providers: [] }) });
    document.cookie = 'signed_in=1; path=/';
    at('next=%2Fmodels');
    render(<LoginPage />);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/models'));
  });
});
