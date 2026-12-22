# Security Policy

## Supported Versions

We release PHAEMOS as versioned tags (`vX.Y.Z`, listed in [CHANGELOG.md](CHANGELOG.md) and on the [releases page](https://github.com/phaemos/phaemos/releases)). Tags from `v2.7.0` on are signed and the release workflow refuses an unsigned one ([docs/releases.md](docs/releases.md)). The API server deploys only a signed release tag ([docs/deployment.md](docs/deployment.md), Section 6). The dashboard and the website are hosted on Vercel and deploy from every push to `main`, so for them the latest commit on `main` is what runs. The documentation site will deploy the same way once it is published.

We fix security problems in the latest release and on `main`. A fix lands on `main`, which the hosted sites deploy. It reaches the API, the Python client, `phaemosctl` and the edge gateway in the next release. We do not patch older releases, so upgrade to the latest one to get a fix.

| Version | Supported |
| ------- | --------- |
| Latest release (the API, the Python client, `phaemosctl` and the edge gateway) | Yes |
| Latest commit on `main` (the dashboard and the website, which deploy from it) | Yes |
| Older releases | No |
| Other commits | No, though a report against one is welcome |

## Reporting a Vulnerability

> [!IMPORTANT]
> Do not open a public issue or post in Discord. Report privately so the problem stays undisclosed until a fix is ready.

- Use [GitHub private vulnerability reporting](https://github.com/phaemos/phaemos/security/advisories/new).
- Or email [security@phaemos.com](mailto:security@phaemos.com) with a description and the steps to reproduce and the likely impact. A suggested fix helps.

The Discord server is not a reporting route. Not even a direct message or a `/ticket` is read as a security report. We remove posts that describe a vulnerability.

We reply within 72 hours. Once a fix is ready we publish a disclosure with the patched release.

## Implemented Security Controls

See [docs/security.md](docs/security.md) for the record of implemented security measures, including JWT auth, refresh tokens, OAuth, 2FA/TOTP, rate limiting, brute-force lockout, security headers, account data export and deletion, WebSocket auth, CORS configuration and an audit log of selected changes. The public security page lists the controls in place and the known limits.

## Scope

In scope:

- The backend API: authentication and authorisation and device keys and API tokens and replay protection and rate limits
- The dashboard, including cross-site scripting and unsafe handling of data from nodes
- The firmware on the ESP32 and STM32 and Arduino Nano and Pico 2W nodes, including how keys and Wi-Fi details are stored
- The edge gateway, its disk spool and its forwarding
- The Python SDK and `phaemosctl`
- The Docker Compose stack and deploy scripts in `infra/`, including secrets exposed by default configuration
- The Discord tooling in `discord/`: the GitHub relay and the slash command worker

Out of scope:

- Attacks that need physical access to a node or the machine it monitors
- Denial of service against a deployment exposed without a reverse proxy or rate limiting
- Vulnerabilities in third-party dependencies with no demonstrated impact on PHAEMOS (report those upstream)

## Responsible Disclosure

Please give reasonable time for a fix to be released before any public disclosure. We appreciate responsible reporting.
