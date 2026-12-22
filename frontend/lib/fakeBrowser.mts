// a small stand-in browser for the node test runner, which has no DOM: storage that can be blocked like a private window, a cookie
// jar that keeps a path for each cookie and honours max-age=0, a location that records where the page was sent and a fetch that answers
// from a script. Tests install it before they call the code under test and restore the globals after. It is not a test file itself, so
// `npm test` does not run it.

export interface FakeStorage {
  data: Map<string, string>;
  blocked: boolean;
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
  clear(): void;
}

export function fakeStorage(): FakeStorage {
  const s: FakeStorage = {
    data: new Map(),
    blocked: false,
    getItem(key) {
      if (s.blocked) throw new Error('storage blocked');
      return s.data.has(key) ? (s.data.get(key) as string) : null;
    },
    setItem(key, value) {
      if (s.blocked) throw new Error('storage blocked');
      s.data.set(key, String(value));
    },
    removeItem(key) {
      if (s.blocked) throw new Error('storage blocked');
      s.data.delete(key);
    },
    clear() {
      s.data.clear();
    },
  };
  return s;
}

export interface StoredCookie {
  name: string;
  value: string;
  path: string;
}

// a cookie written with no path belongs to the folder of the page that wrote it (RFC 6265 section 5.1.4): /devices for /devices/abc
function defaultPath(pathname: string): string {
  const last = pathname.lastIndexOf('/');
  return !pathname.startsWith('/') || last <= 0 ? '/' : pathname.slice(0, last);
}

// a page sees a cookie when the cookie's path is the page's path or a folder above it (RFC 6265 section 5.1.4)
function covers(cookiePath: string, pagePath: string): boolean {
  if (pagePath === cookiePath) return true;
  return pagePath.startsWith(cookiePath) && (cookiePath.endsWith('/') || pagePath[cookiePath.length] === '/');
}

// a browser keeps one value per cookie name and path. A page sees only the cookies whose path covers its own. A write with max-age=0
// removes the cookie with that name and path and no other, so a removal written from another folder misses it. Every write is kept as
// written so a test can check its attributes.
export function fakeCookies(pagePath: () => string = () => '/') {
  const stored = new Map<string, StoredCookie>();
  const writes: string[] = [];
  // the longer path first, the order a browser lists them in
  const visible = () => [...stored.values()].filter((c) => covers(c.path, pagePath())).sort((a, b) => b.path.length - a.path.length);
  const doc = {
    get cookie() {
      return visible().map((c) => `${c.name}=${c.value}`).join('; ');
    },
    set cookie(raw: string) {
      writes.push(raw);
      const [pair, ...attrs] = raw.split(';').map((p) => p.trim());
      const eq = pair.indexOf('=');
      const name = pair.slice(0, eq);
      const value = pair.slice(eq + 1);
      const given = attrs.find((a) => /^path=/i.test(a))?.slice('path='.length);
      const path = given?.startsWith('/') ? given : defaultPath(pagePath());
      const maxAge = attrs.find((a) => /^max-age=/i.test(a));
      if (maxAge && Number(maxAge.split('=')[1]) <= 0) stored.delete(`${name};${path}`);
      else stored.set(`${name};${path}`, { name, value, path });
    },
  };
  return {
    // name to value for what the current page can see, as document.cookie lists it
    get jar(): Map<string, string> {
      const seen = new Map<string, string>();
      for (const c of visible()) if (!seen.has(c.name)) seen.set(c.name, c.value);
      return seen;
    },
    // every cookie held, whatever its path
    get all(): StoredCookie[] {
      return [...stored.values()];
    },
    writes,
    doc,
  };
}

export interface FakeResponse {
  status: number;
  body?: unknown;
}

export interface FetchCall {
  url: string;
  init: RequestInit | undefined;
}

export function installBrowser(options: { href?: string } = {}) {
  const url = new URL(options.href ?? 'https://app.example.test/dashboard');
  const localStorage = fakeStorage();
  const sessionStorage = fakeStorage();
  const cookies = fakeCookies(() => url.pathname);
  const sent: { how: 'assign' | 'replace'; url: string }[] = [];
  const location = {
    get protocol() {
      return url.protocol;
    },
    get origin() {
      return url.origin;
    },
    get pathname() {
      return url.pathname;
    },
    get search() {
      return url.search;
    },
    get href() {
      return url.href;
    },
    assign(to: string) {
      sent.push({ how: 'assign', url: to });
    },
    replace(to: string) {
      sent.push({ how: 'replace', url: to });
    },
  };
  // each answer is taken in turn. A function answer sees the call. An Error answer rejects, as fetch does offline.
  const answers: (FakeResponse | Error | ((call: FetchCall) => FakeResponse | Error | Promise<FakeResponse | Error>))[] = [];
  const calls: FetchCall[] = [];
  const fetch = async (input: string | URL, init?: RequestInit) => {
    const call = { url: String(input), init };
    calls.push(call);
    let next = answers.shift();
    if (typeof next === 'function') next = await next(call);
    if (!next) throw new Error(`no answer scripted for ${call.url}`);
    if (next instanceof Error) throw next;
    const { status, body } = next;
    return {
      status,
      ok: status >= 200 && status < 300,
      json: async () => body,
    } as unknown as Response;
  };
  const saved = new Map<string, PropertyDescriptor | undefined>();
  const set = (name: string, value: unknown) => {
    if (!saved.has(name)) saved.set(name, Object.getOwnPropertyDescriptor(globalThis, name));
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  };
  const win = { location, localStorage, sessionStorage };
  set('window', win);
  set('localStorage', localStorage);
  set('sessionStorage', sessionStorage);
  set('document', cookies.doc);
  set('fetch', fetch);
  return {
    url,
    window: win,
    localStorage,
    sessionStorage,
    cookies,
    sent,
    answers,
    calls,
    // replaces navigator for the code under test, for example to take away navigator.locks
    setNavigator(value: unknown) {
      set('navigator', value);
    },
    // moves the page without sending it anywhere
    goTo(href: string) {
      const next = new URL(href, url);
      url.href = next.href;
    },
    restore() {
      for (const [name, desc] of saved) {
        if (desc) Object.defineProperty(globalThis, name, desc);
        else delete (globalThis as Record<string, unknown>)[name];
      }
      saved.clear();
    },
  };
}

export type Browser = ReturnType<typeof installBrowser>;

// a JWT-shaped token with the given claims. The signature is not real: the dashboard never checks one.
export function fakeToken(claims: Record<string, unknown>): string {
  const b64 = (o: unknown) => Buffer.from(JSON.stringify(o)).toString('base64url');
  return `${b64({ alg: 'HS256', typ: 'JWT' })}.${b64(claims)}.not-a-signature`;
}
