// run with `npm test`, which uses the Node test runner with type stripping.
// the launch variable check (lib/launchEnv.ts) for every kind of build, then scripts/check-env.mjs itself as the build runs it.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { PHASE_PRODUCTION_BUILD } from 'next/constants.js';
import { checkApiUrl } from '../next.config.mjs';
import { checkLaunchEnv, describeLaunchEnv, type Env } from './launchEnv.ts';

const FULL: Env = {
  VERCEL: '1',
  VERCEL_ENV: 'production',
  NEXT_PUBLIC_API_URL: 'https://api.example.test',
  NEXT_PUBLIC_TURNSTILE_SITE_KEY: '1x00000000000000000000AA',
  NEXT_PUBLIC_GA_ID: 'G-TEST000000',
  NEXT_PUBLIC_SITE_URL: 'https://phaemos.test',
  NEXT_PUBLIC_APP_URL: 'https://dashboard.phaemos.test',
};
const ADDRESSES = 'NEXT_PUBLIC_SITE_URL and NEXT_PUBLIC_APP_URL';
const without = (env: Env, ...names: string[]) => Object.fromEntries(Object.entries(env).filter(([k]) => !names.includes(k)));
const names = (env: Env) => checkLaunchEnv(env).problems.map((p) => `${p.name}:${p.fatal ? 'fatal' : 'warn'}`);

test('a production build with every variable set goes ahead and says so', () => {
  const r = checkLaunchEnv(FULL);
  assert.deepEqual([r.target, r.problems, r.stop], ['production', [], false]);
  assert.deepEqual(describeLaunchEnv(r), ['env: Vercel production build, every launch variable is set.']);
});

test('production: a missing API address stops the build, whatever ALLOW_INSECURE_API_URL says', () => {
  assert.deepEqual(names(without(FULL, 'NEXT_PUBLIC_API_URL')), ['NEXT_PUBLIC_API_URL:fatal']);
  assert.deepEqual(names({ ...FULL, NEXT_PUBLIC_API_URL: '' }), ['NEXT_PUBLIC_API_URL:fatal']);
  assert.equal(checkLaunchEnv(without(FULL, 'NEXT_PUBLIC_API_URL')).stop, true);
  // a deployment pointed at http://localhost:8000 never works, so the flag does not help here
  assert.deepEqual(names({ ...without(FULL, 'NEXT_PUBLIC_API_URL'), ALLOW_INSECURE_API_URL: '1' }), ['NEXT_PUBLIC_API_URL:fatal']);
});

test('an API address with spaces in it stops the build, because the app uses it as written', () => {
  for (const value of ['   ', ' https://api.example.test', 'https://api.example.test ', 'https://api.example.test\n']) {
    assert.deepEqual(names({ ...FULL, NEXT_PUBLIC_API_URL: value }), ['NEXT_PUBLIC_API_URL:fatal'], JSON.stringify(value));
    assert.deepEqual(names({ ...FULL, NEXT_PUBLIC_API_URL: value, ALLOW_INSECURE_API_URL: '1' }), ['NEXT_PUBLIC_API_URL:fatal'], `${JSON.stringify(value)} with the flag`);
  }
  assert.match(checkLaunchEnv({ ...FULL, NEXT_PUBLIC_API_URL: ' https://api.example.test' }).problems[0].line, /has spaces or line breaks in it/);
});

test('production: an API address that is not https stops the build unless ALLOW_INSECURE_API_URL=1', () => {
  assert.deepEqual(names({ ...FULL, NEXT_PUBLIC_API_URL: 'http://api.example.test' }), ['NEXT_PUBLIC_API_URL:fatal']);
  const allowed = checkLaunchEnv({ ...FULL, NEXT_PUBLIC_API_URL: 'http://placeholder', ALLOW_INSECURE_API_URL: '1' });
  assert.equal(allowed.stop, false);
  assert.deepEqual(allowed.problems.map((p) => p.fatal), [false]);
  assert.equal(checkLaunchEnv({ ...FULL, NEXT_PUBLIC_API_URL: 'HTTPS://API.EXAMPLE.TEST' }).problems.length, 0);
  // only the exact value 1 counts, as in next.config.mjs
  for (const allow of ['true', 'yes', '0', '', ' 1']) {
    assert.deepEqual(names({ ...FULL, NEXT_PUBLIC_API_URL: 'http://api.example.test', ALLOW_INSECURE_API_URL: allow }), ['NEXT_PUBLIC_API_URL:fatal'], JSON.stringify(allow));
  }
});

test('on Vercel the check stops every build that next.config.mjs stops over the API address', () => {
  for (const VERCEL_ENV of ['production', 'preview']) {
    for (const NEXT_PUBLIC_API_URL of [undefined, '', '   ', 'http://api.example.test', 'https://api.example.test', ' https://api.example.test']) {
      for (const ALLOW_INSECURE_API_URL of [undefined, '1', 'true']) {
        let configStops = false;
        try {
          checkApiUrl(NEXT_PUBLIC_API_URL, PHASE_PRODUCTION_BUILD, ALLOW_INSECURE_API_URL);
        } catch {
          configStops = true;
        }
        const label = JSON.stringify({ VERCEL_ENV, NEXT_PUBLIC_API_URL, ALLOW_INSECURE_API_URL });
        if (configStops) assert.equal(checkLaunchEnv({ ...FULL, VERCEL_ENV, NEXT_PUBLIC_API_URL, ALLOW_INSECURE_API_URL }).stop, true, label);
      }
    }
  }
});

test('production: a Turnstile site key that is missing or has spaces in it stops the build, because the contact form could never send', () => {
  for (const value of [undefined, '', '   ', ' 1x00000000000000000000AA']) {
    const env = { ...FULL, NEXT_PUBLIC_TURNSTILE_SITE_KEY: value };
    assert.deepEqual(names(env), ['NEXT_PUBLIC_TURNSTILE_SITE_KEY:fatal'], JSON.stringify(value));
    assert.equal(checkLaunchEnv(env).stop, true);
  }
});

test('production: missing analytics is a note and never stops the build', () => {
  const r = checkLaunchEnv(without(FULL, 'NEXT_PUBLIC_GA_ID'));
  assert.deepEqual(names(without(FULL, 'NEXT_PUBLIC_GA_ID')), ['NEXT_PUBLIC_GA_ID:warn']);
  assert.equal(r.stop, false);
  assert.match(r.problems[0].line, /Analytics stays off/);
  assert.equal(describeLaunchEnv(r).at(-1), 'env: nothing here stops the build.');
});

test('an analytics id with spaces in it is a note that says the site still counts it as set', () => {
  for (const value of ['  ', ' G-TEST000000']) {
    const r = checkLaunchEnv({ ...FULL, NEXT_PUBLIC_GA_ID: value });
    assert.deepEqual(names({ ...FULL, NEXT_PUBLIC_GA_ID: value }), ['NEXT_PUBLIC_GA_ID:warn'], JSON.stringify(value));
    assert.match(r.problems[0].line, /still counts it as set/);
    assert.doesNotMatch(r.problems[0].line, /stays off/);
  }
});

test('production on one address is a note, because two addresses keep the token away from scripts on site pages', () => {
  for (const env of [without(FULL, 'NEXT_PUBLIC_SITE_URL', 'NEXT_PUBLIC_APP_URL'), without(FULL, 'NEXT_PUBLIC_APP_URL'), { ...FULL, NEXT_PUBLIC_APP_URL: 'https://phaemos.test' }]) {
    assert.deepEqual(names(env), [`${ADDRESSES}:warn`], JSON.stringify(env));
    assert.equal(checkLaunchEnv(env).stop, false);
  }
});

test('production with nothing set lists each setting on its own line and stops', () => {
  const env = { VERCEL: '1', VERCEL_ENV: 'production' };
  assert.deepEqual(names(env), ['NEXT_PUBLIC_API_URL:fatal', 'NEXT_PUBLIC_TURNSTILE_SITE_KEY:fatal', 'NEXT_PUBLIC_GA_ID:warn', `${ADDRESSES}:warn`]);
  const lines = describeLaunchEnv(checkLaunchEnv(env));
  assert.equal(lines.length, 6, 'a heading, four settings and what happens next');
  assert.match(lines[0], /4 launch settings/);
  assert.match(lines[1], /^ {2}stop {2}NEXT_PUBLIC_API_URL is not set\./);
  assert.match(lines[2], /^ {2}stop {2}NEXT_PUBLIC_TURNSTILE_SITE_KEY is not set\./);
  assert.match(lines[3], /^ {2}note {2}NEXT_PUBLIC_GA_ID is not set\./);
  assert.match(lines[4], /^ {2}note {2}NEXT_PUBLIC_SITE_URL and NEXT_PUBLIC_APP_URL do not name two different addresses/);
  assert.match(lines[5], /^env: the build stops\. Fix the lines marked stop in the Vercel project \(Settings, Environment Variables, Production\)/);
});

test('an http address is marked stop with the address it has', () => {
  const lines = describeLaunchEnv(checkLaunchEnv({ ...FULL, NEXT_PUBLIC_API_URL: 'http://api.example.test' }));
  assert.match(lines[1], /^ {2}stop {2}NEXT_PUBLIC_API_URL is http:\/\/api\.example\.test, which is not https\./);
  assert.ok(lines.every((l) => !/missing/.test(l)), 'it is not called missing');
});

test('a preview stops on the API address as next.config.mjs does and only notes the rest', () => {
  const env = { VERCEL: '1', VERCEL_ENV: 'preview' };
  const r = checkLaunchEnv(env);
  assert.equal(r.target, 'preview');
  assert.deepEqual(names(env), ['NEXT_PUBLIC_API_URL:fatal', 'NEXT_PUBLIC_TURNSTILE_SITE_KEY:warn', 'NEXT_PUBLIC_GA_ID:warn']);
  assert.equal(r.stop, true);
  const lines = describeLaunchEnv(r);
  assert.match(lines[0], /^env: Vercel preview build/);
  assert.match(lines.at(-1) ?? '', /Environment Variables, Preview\)/);
  // an http address stops a preview too, unless ALLOW_INSECURE_API_URL=1
  const http = { ...env, NEXT_PUBLIC_API_URL: 'http://api.example.test' };
  assert.equal(checkLaunchEnv(http).stop, true);
  assert.equal(checkLaunchEnv({ ...http, ALLOW_INSECURE_API_URL: '1' }).stop, false);
  // with an https address nothing on a preview stops: the Turnstile key is a note and the two addresses are not checked
  const ok = checkLaunchEnv({ ...env, NEXT_PUBLIC_API_URL: 'https://api.example.test' });
  assert.equal(ok.stop, false);
  assert.deepEqual(ok.problems.map((p) => p.name), ['NEXT_PUBLIC_TURNSTILE_SITE_KEY', 'NEXT_PUBLIC_GA_ID']);
  // a Turnstile key that is blank or has spaces around it is a note on a preview, never a stop
  for (const value of ['', '   ', ' 1x00000000000000000000AA', '1x00000000000000000000AA\n']) {
    const r = checkLaunchEnv({ ...env, NEXT_PUBLIC_API_URL: 'https://api.example.test', NEXT_PUBLIC_TURNSTILE_SITE_KEY: value });
    assert.deepEqual([r.problems.find((p) => p.name === 'NEXT_PUBLIC_TURNSTILE_SITE_KEY')?.fatal, r.stop], [false, false], JSON.stringify(value));
  }
  assert.equal(checkLaunchEnv({ VERCEL_ENV: 'development' }).target, 'preview', 'vercel dev is not production');
  assert.equal(checkLaunchEnv({ VERCEL: '1' }).target, 'preview', 'Vercel with no environment named');
});

test('local, CI and Docker builds are not checked', () => {
  const cases: Env[] = [
    {},
    // what CI builds with
    { NEXT_PUBLIC_API_URL: 'http://placeholder', ALLOW_INSECURE_API_URL: '1', CI: 'true' },
    // a Docker or self-hosted production build
    { NODE_ENV: 'production' },
  ];
  for (const env of cases) {
    const r = checkLaunchEnv(env);
    assert.deepEqual([r.target, r.problems, r.stop], ['other', [], false], JSON.stringify(env));
    assert.deepEqual(describeLaunchEnv(r), ['env: not a Vercel build, so the launch variables are not checked.']);
  }
});

// ---- the script as the prebuild step runs it ----

const script = fileURLToPath(new URL('../scripts/check-env.mjs', import.meta.url));
// a clean environment with only what each case sets, so the machine running the tests cannot change the answer
function run(env: Env) {
  const r = spawnSync(process.execPath, ['--no-warnings', script], { env: { PATH: process.env.PATH, ...env } as unknown as NodeJS.ProcessEnv, encoding: 'utf8' });
  return { code: r.status, out: r.stdout, err: r.stderr };
}

test('the script stops a production build with a missing required variable and names it', () => {
  const r = run(without(FULL, 'NEXT_PUBLIC_TURNSTILE_SITE_KEY'));
  assert.equal(r.code, 1);
  assert.match(r.err, /stop {2}NEXT_PUBLIC_TURNSTILE_SITE_KEY is not set/);
});

test('the script stops a preview whose API address next.config.mjs would refuse', () => {
  const r = run({ VERCEL: '1', VERCEL_ENV: 'preview', NEXT_PUBLIC_API_URL: 'http://api.example.test' });
  assert.equal(r.code, 1);
  assert.match(r.err, /stop {2}NEXT_PUBLIC_API_URL is http:\/\/api\.example\.test, which is not https/);
});

test('the script lets every other build through', () => {
  const preview = { VERCEL: '1', VERCEL_ENV: 'preview', NEXT_PUBLIC_API_URL: 'https://api.example.test' };
  for (const env of [FULL, without(FULL, 'NEXT_PUBLIC_GA_ID'), preview, { NEXT_PUBLIC_API_URL: 'http://placeholder', ALLOW_INSECURE_API_URL: '1' }, {}]) {
    const r = run(env);
    assert.equal(r.code, 0, `${JSON.stringify(env)}: ${r.err}`);
    assert.match(r.out, /^env: /);
  }
});
