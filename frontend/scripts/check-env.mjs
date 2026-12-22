// lists each launch setting a Vercel build gets wrong on a line of its own and stops the build while one of them would break the live
// site. Runs before every build (see "prebuild" in package.json). The rules are in lib/launchEnv.ts. The API address stops any Vercel
// build and the Turnstile site key stops a production one. Analytics and the two addresses are only notes. A build anywhere else is not
// checked.
import { checkLaunchEnv, describeLaunchEnv } from '../lib/launchEnv.ts';

const report = checkLaunchEnv(process.env);
const lines = describeLaunchEnv(report);
if (report.stop) {
  for (const line of lines) console.error(line);
  process.exit(1);
}
for (const line of lines) console.log(line);
