// which public variables a Vercel build needs before it goes live and what is wrong with each. scripts/check-env.mjs runs it before every
// build. Each variable is baked into the browser bundle at build time, so one that is wrong cannot be fixed later without a new build:
// this says so before the build starts. Each value is read the way the app reads it, untrimmed, so a value with spaces in it is reported.
//
// what stops a build and why:
// - NEXT_PUBLIC_API_URL, on every Vercel build: without it every visitor's browser is pointed at http://localhost:8000 and the dashboard
//   reads nothing. next.config.mjs (checkApiUrl) stops any build without an https address unless ALLOW_INSECURE_API_URL=1, so on Vercel
//   this stops the same builds and names the problem beside the others. A missing address stops a Vercel build even with that flag.
// - NEXT_PUBLIC_TURNSTILE_SITE_KEY, on a production build: without it the contact form shows no check and sends no token. The API refuses
//   every message in production without a valid token (backend/app/routes/contact.py), so the form could never send. A preview notes it.
// what is only a note:
// - NEXT_PUBLIC_GA_ID: analytics is optional. Without it there is no tag, no consent banner and no cookie settings button.
// - NEXT_PUBLIC_SITE_URL and NEXT_PUBLIC_APP_URL on a production build: unless they name two different addresses the site and the
//   dashboard share one, which docs/deployment.md (Section 11) calls the weaker layout. Previews leave both unset on purpose.
//
// a build that is not on Vercel (local, CI, Docker) is not checked here.
import { parseSplitConfig } from './publicPaths.ts';

export type Env = Record<string, string | undefined>;

export interface EnvProblem {
  name: string;
  fatal: boolean;
  line: string;
}

export interface EnvReport {
  // 'production' and 'preview' are Vercel builds. 'other' is everything else.
  target: 'production' | 'preview' | 'other';
  problems: EnvProblem[];
  stop: boolean;
}

// unset or empty, only spaces, spaces around a value or a clean value
type Shape = 'unset' | 'blank' | 'padded' | 'clean';

function shapeOf(value: string | undefined): Shape {
  if (!value) return 'unset';
  const trimmed = value.trim();
  if (!trimmed) return 'blank';
  return trimmed === value ? 'clean' : 'padded';
}

export function checkLaunchEnv(env: Env): EnvReport {
  const target = env.VERCEL_ENV === 'production' ? 'production' : env.VERCEL === '1' || env.VERCEL_ENV ? 'preview' : 'other';
  if (target === 'other') return { target, problems: [], stop: false };
  const production = target === 'production';
  const problems: EnvProblem[] = [];
  const add = (name: string, fatal: boolean, line: string) => problems.push({ name, fatal, line });

  const api = env.NEXT_PUBLIC_API_URL ?? '';
  const apiShape = shapeOf(api);
  if (apiShape === 'unset') {
    add('NEXT_PUBLIC_API_URL', true, 'NEXT_PUBLIC_API_URL is not set. Set it to the https address of the API, for example https://api.example.com.');
  } else if (apiShape !== 'clean') {
    add('NEXT_PUBLIC_API_URL', true, 'NEXT_PUBLIC_API_URL has spaces or line breaks in it, which would end up in the address of every API request. Set it to the https address of the API with nothing around it.');
  } else if (!/^https:\/\//i.test(api)) {
    const allowed = env.ALLOW_INSECURE_API_URL === '1';
    add(
      'NEXT_PUBLIC_API_URL',
      !allowed,
      `NEXT_PUBLIC_API_URL is ${api}, which is not https.${allowed ? ' ALLOW_INSECURE_API_URL=1 lets the build go on, which a live site should never need.' : ' Set it to the https address of the API.'}`,
    );
  }

  const turnstile = shapeOf(env.NEXT_PUBLIC_TURNSTILE_SITE_KEY);
  if (turnstile === 'unset') {
    add('NEXT_PUBLIC_TURNSTILE_SITE_KEY', production, 'NEXT_PUBLIC_TURNSTILE_SITE_KEY is not set. The contact form cannot send without it: the API refuses a message with no Turnstile token.');
  } else if (turnstile !== 'clean') {
    add('NEXT_PUBLIC_TURNSTILE_SITE_KEY', production, 'NEXT_PUBLIC_TURNSTILE_SITE_KEY has spaces or line breaks in it. The check on the contact form would not load with that key, so the form could never send. Set the key with nothing around it.');
  }

  const ga = shapeOf(env.NEXT_PUBLIC_GA_ID);
  if (ga === 'unset') {
    add('NEXT_PUBLIC_GA_ID', false, 'NEXT_PUBLIC_GA_ID is not set. Analytics stays off. This is optional.');
  } else if (ga !== 'clean') {
    add('NEXT_PUBLIC_GA_ID', false, 'NEXT_PUBLIC_GA_ID has spaces in it. The site still counts it as set, so it shows the cookie banner and loads the Google tag with an id that does not work. Remove the spaces or leave it empty.');
  }

  if (production && !parseSplitConfig(env.NEXT_PUBLIC_SITE_URL, env.NEXT_PUBLIC_APP_URL).split) {
    add(
      'NEXT_PUBLIC_SITE_URL and NEXT_PUBLIC_APP_URL',
      false,
      'NEXT_PUBLIC_SITE_URL and NEXT_PUBLIC_APP_URL do not name two different addresses, so the site and the dashboard share one. docs/deployment.md (Section 11) calls that the weaker layout.',
    );
  }

  return { target, problems, stop: problems.some((p) => p.fatal) };
}

// the lines the build prints, one for each problem, then one that says what happens next
export function describeLaunchEnv(report: EnvReport): string[] {
  if (report.target === 'other') return ['env: not a Vercel build, so the launch variables are not checked.'];
  const where = report.target === 'production' ? 'Vercel production build' : 'Vercel preview build';
  const count = report.problems.length;
  if (count === 0) return [`env: ${where}, every launch variable is set.`];
  const lines = [`env: ${where}, ${count} launch setting${count === 1 ? '' : 's'} to look at:`];
  for (const p of report.problems) lines.push(`  ${p.fatal ? 'stop' : 'note'}  ${p.line}`);
  const scope = report.target === 'production' ? 'Production' : 'Preview';
  lines.push(
    report.stop
      ? `env: the build stops. Fix the lines marked stop in the Vercel project (Settings, Environment Variables, ${scope}) and deploy again.`
      : 'env: nothing here stops the build.',
  );
  return lines;
}
