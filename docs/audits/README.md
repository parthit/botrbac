# Self-reviews ("audits")

The dated files in this folder are **self-reviews run by the maintainer with AI coding agents. They are
not independent audits.** Nobody outside the project was paid or asked to do them, and no external
security audit or penetration test of Bot RBAC has been done yet.

They are kept because they show what was looked at, what was found and what was fixed. Do not read
them as assurance from a third party.

| File | Commit reviewed | What it covers |
| --- | --- | --- |
| [AUDIT-2026-12-03.md](AUDIT-2026-12-03.md) | `4aeea35` | Security and usability: server, dashboard, Blob signer, Terminal CLI, sandbox, docs |
| [AUDIT-2026-12-07.md](AUDIT-2026-12-07.md) | `2555884` | UI/UX, security and bugs: server, dashboard and public site, Terminal CLI, docs |
| [AUDIT-2026-12-11.md](AUDIT-2026-12-11.md) | `55864b8` | End-to-end security: server, every connection (Gmail new), sharing and mailbox, Terminal CLI, sandbox VM, CI and dependencies |
| [AUDIT-2026-12-12.md](AUDIT-2026-12-12.md) | `d5dff45` | UI/UX only: dashboard and public site, scored per dimension |
| [AUDIT-2026-12-14.md](AUDIT-2026-12-14.md) | `b0493bb` | Speed, load and functionality: round trips, many requests at once, cold start, the tool list |
| [AUDIT-2026-12-17.md](AUDIT-2026-12-17.md) | `8bad483` | Red team after the first PyPI release: every feature, files on messages, agent identity (WAG), `botrbac serve`, Terminal and Tab Guard, the published package |

## How they were done

- The maintainer started each review. Several coding agents then reviewed one area each in parallel,
  checking the code against what [../security.md](../security.md) promises.
- Findings were reproduced with scripts against the repository's own test doubles: the fake Drive
  (`tests/fake_drive.py`) and the in-memory store. A finding marked **Read** was traced in the code and
  not run. One marked **Unverified** depends on a service that was not available.
- The same people and tools that wrote the code reviewed it. That is the main limit of a self-review:
  it shares the author's blind spots.

## What they cover

Each report says what it exercised and what it did not. None ran against the live Google, Notion, Microsoft, X
or Gmail services, the Redis or Postgres stores, or (beyond a few public pages) the hosted deployment. CI runs
the store tests against real Redis and Postgres servers.

Each file lists what it left open. The fixes are in [CHANGELOG.md](../../CHANGELOG.md).

## Reporting a vulnerability

Report it privately: see [SECURITY.md](../../SECURITY.md). An outside review, of any size, is welcome;
the same page says what is in scope.
