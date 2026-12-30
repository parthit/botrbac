# Security policy

Bot RBAC holds tokens for the services a person connects (Google Drive, and optionally Notion,
OneDrive, Gmail, Google Calendar, Outlook and X), so security reports are taken seriously. What it stores and what each service
lets it reach: [data and permissions at a glance](docs/security.md#data-and-permissions-at-a-glance).

## Supported versions

Fixes land on `main`, which is also what the hosted instance runs, and go out in the next release
([CHANGELOG.md](CHANGELOG.md)). A release is a tag on `main`, published to PyPI as
[`botrbac`](https://pypi.org/project/botrbac/) by the release workflow through Trusted Publishing, with
a build-provenance attestation ([docs/maintainers/releasing.md](docs/maintainers/releasing.md)). Only the newest release and
`main` get fixes: if you run your own copy, update to the latest `main` or release, and update the
`botrbac` command by running your site's install command again (or upgrading the package).

## Reporting a vulnerability

Please **do not put the details in a public issue**.

1. Report it through GitHub: **Security → Report a vulnerability** on this repository
   (<https://github.com/parthit/botrbac/security/advisories/new>).
2. If that form is not available, [open an issue](https://github.com/parthit/botrbac/issues/new) titled
   "Security contact request" with **no details**. You will be given a private place to send them.

Include what an attacker could reach (for example, a file outside the allowlist, another person's data, or a
token), steps to reproduce, and the version or commit.

What to expect. One person maintains this, so these are goals, not a contract:

| | Goal |
| --- | --- |
| A reply | 3 days |
| Whether it is confirmed, and how serious | 7 days |
| A fix on `main` and on botrbac.com | 7 days for anything that crosses accounts or leaks a token; 30 days for the rest |
| Public advisory | With the fix, crediting you if you want it |

Please give 90 days before publishing, or until the fix is out if that is sooner. If a fix is taking longer,
you will be told why.

**Testing in good faith is welcome.** Use your own accounts and files, stop at the first proof, do not read
or keep other people's data, and do not slow the hosted site down. The maintainer will not take legal action
over research that follows this page.

If a problem exposed people's data on botrbac.com, they are told:
[incident response](docs/incident-response.md).

## Scope

In scope: this code and the hosted instance at botrbac.com. Examples: reading or changing a Drive, Notion,
OneDrive, Gmail, Google Calendar, Outlook or X item that is not allowlisted, acting as another user, leaking tokens or `ENCRYPTION_KEY`-protected data, bypassing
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
