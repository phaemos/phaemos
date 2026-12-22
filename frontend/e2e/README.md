# Browser tests

Playwright tests that drive a production build of the dashboard in Chromium. They cover the contact form with
Cloudflare Turnstile, analytics behind consent, the provider sign-in hand-back and accessibility (axe at WCAG 2.2 AA plus
focus, target size, error and reduced motion checks).

Component tests (React components in jsdom) live in `tests/components` and run with `npm run test:components`. The
logic tests in `lib/` still run with `npm test`.

## What they need

- An API on `http://localhost:8100` started in development mode against an empty test database, with
  `ALLOWED_ORIGINS=http://localhost:3100` and Cloudflare's always-pass test secret
  `TURNSTILE_SECRET_KEY=1x0000000000000000000000000000000AA`.
- One account in that database without two-step sign-in. It must be an admin: global setup adds a few rows through the
  API on the first run (one machine with one reading, an open alert raised by a rule and a ticket), so the signed-in
  pages are scanned with real rows. Later runs reuse them. Create it with `python -m app.scripts.create_admin` and pass
  its address and password as `E2E_EMAIL` and `E2E_PASSWORD`. They are read from the environment only.
- A production build made against that API with a placeholder analytics id and the always-pass test site key:

```sh
NEXT_PUBLIC_API_URL=http://localhost:8100 ALLOW_INSECURE_API_URL=1 \
NEXT_PUBLIC_GA_ID=G-TEST000000 NEXT_PUBLIC_TURNSTILE_SITE_KEY=1x00000000000000000000AA \
npm run build
```

The two Turnstile values are the public test keys from Cloudflare's
[testing page](https://developers.cloudflare.com/turnstile/troubleshooting/testing/). They always pass and are never
real keys.

## Running

```sh
npx playwright install chromium
E2E_EMAIL=... E2E_PASSWORD=... npm run test:e2e
```

Playwright starts the standalone production server on port 3100 itself (`e2e/serve.mjs`). If something else already
listens on that port the run stops, so it never tests another app by mistake. Set `E2E_REUSE_SERVER=1` to reuse a server
of this build that you started yourself.

## Things to know

- Every request to a Google analytics or tag host is answered inside the browser, so no test sends anything to Google.
  The tests check which requests the page asks for.
- Three tests wait for the real Turnstile widget: the contact test in `contact.spec.ts` and two in `a11y.spec.ts` (the
  contact form focus order test and the contact form error test). The contact test also has the API send the token to
  Cloudflare. So the browser and the API both need network access to `challenges.cloudflare.com`. Without it these tests
  fail on their 30 second wait for Send to be enabled.
- The API allows three contact messages an hour and five sign-ins a minute from one address. The suite stays inside
  both for one run. Repeating it at once against the same API needs a fresh rate limit store.
- A run leaves the test account's access token in `playwright/.auth/session.json` (readable by its owner only), the seeded
  machine's id and name in `playwright/.auth/seed.json` and, for
  a failed test, a trace in `test-results/` that records the sign-in request with the test password. Both folders and
  `playwright-report/` are run artefacts: never commit them and delete them once read.
- The provider sign-in is faked at the network layer: the browser's visit to the API's `/auth/google` or `/auth/github`
  address is answered with the redirect the API sends after a provider sign-in. The refresh call that follows is real.
