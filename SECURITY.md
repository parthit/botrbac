# Security policy

Bot RBAC holds tokens for the services a person connects (Google Drive, and optionally Notion,
OneDrive, Gmail and X), so security reports are taken seriously. What it stores and what each service
lets it reach: [data and permissions at a glance](docs/security.md#data-and-permissions-at-a-glance).

## Supported versions

Fixes land on `main`, which is also what the hosted instance runs, and go out in the next release
([CHANGELOG.md](CHANGELOG.md)). A release is a tag on `main`, published to PyPI as
[`botrbac`](https://pypi.org/project/botrbac/) by the release workflow through Trusted Publishing, with
a build-provenance attestation ([docs/releasing.md](docs/releasing.md)). Only the newest release and
`main` get fixes: if you run your own copy, update to the latest `main` or release, and update the
`botrbac` command by running your site's install command again (or upgrading the package).

## Reporting a vulnerability

Please **do not open a public issue**. Report it privately through GitHub:
**Security → Report a vulnerability** on this repository
(<https://github.com/parthit/botrbac/security/advisories/new>).

Include what an attacker could reach (for example, a file outside the allowlist, another person's data, or a
token), steps to reproduce, and the version or commit. You should get a reply within a few days.

## Scope

In scope: this code and the hosted instance at botrbac.com. Examples: reading or changing a Drive, Notion,
OneDrive, Gmail or X item that is not allowlisted, acting as another user, leaking tokens or `ENCRYPTION_KEY`-protected data, bypassing
a connected app's role, or the mailbox reaching another person's assistant.

Out of scope: an assistant following instructions written inside a document you allowed (prompt injection
within the allowlist is a known limit, see [docs/security.md](docs/security.md)), rate-limit tuning, and
reports from automated scanners without a working impact.

How the allowlist check works: [docs/security.md](docs/security.md).

## Assurance

No external security audit or penetration test has been done yet. The dated reports in
[docs/audits/](docs/audits/README.md) are self-reviews the maintainer ran with AI coding agents, not
independent audits. Independent review is welcome: read the code, test your own copy or the hosted
instance within the scope above, and report what you find as described here.
