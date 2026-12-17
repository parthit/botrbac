# Bot RBAC

[![CI](https://github.com/parthit/botrbac/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/parthit/botrbac/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12, 3.13 and 3.14](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue.svg)

**Give an AI assistant the Google Drive files you pick, and nothing else.**

When you connect Claude, ChatGPT or Grok to Google Drive, the assistant can usually reach the whole Drive.
Bot RBAC sits in between as an MCP server. You tick the files and folders an assistant may use, and every
call is checked against that list before anything is sent to Google. Everything else is refused, with an
approval link for you instead.

| Run your own copy | Use the hosted copy |
| --- | --- |
| One Vercel function, MIT licensed. You hold the tokens. [By hand](#run-your-own-copy), or [let your coding agent set it up](docs/agent-setup.md) | [botrbac.com](https://botrbac.com). Run by one maintainer; [read this first](#what-to-know-before-you-trust-it) |

<p align="center"><img src="docs/images/files.png" width="760" alt="The Files page: folders and files from Google Drive, some marked Allowed, each with an Allow or Remove button"></p>

```
Assistant ──▶ Bot RBAC /mcp ──▶ role check ──▶ allowlist check ──▶ Google Drive (as you)
                                     │                │
                               wrong role?      not on your list?
                                 refused        refused, with an approval link for you
```

## What to know before you trust it

- **It is new.** The repository is a few weeks old, at version 0.3.0, and one person maintains it and
  runs the hosted site. No external security audit has been done. The reports in
  [docs/audits/](docs/audits/README.md) are self-reviews, not independent audits.
- **Google keeps the rest of your Drive closed.** Bot RBAC asks Google only for the files you pick in
  Google's own file picker (`drive.file`). Google enforces that, so a bug in this server, a leaked token, or
  the person running it can't reach the rest of your Drive. The allowlist is a second check on top: an
  assistant only gets the picked items you allowed, with the role you gave it.
- **Allowed items are reachable by the server.** They are read with an encrypted refresh token held by
  whoever runs the server. On botrbac.com that is the maintainer. [Run your own copy](#run-your-own-copy)
  if you'd rather hold that token yourself.
- **Only Drive has that first wall.** Notion limits the server to the pages you share on Notion's own
  screen. OneDrive (personal accounts), X and Gmail give the server the whole account, so there Bot RBAC's
  list is the only check. See [docs/notion.md](docs/notion.md), [docs/onedrive.md](docs/onedrive.md),
  [docs/twitter.md](docs/twitter.md) and [docs/gmail.md](docs/gmail.md).
- **Documents are untrusted input.** A file can contain text written to steer an assistant. Give an app
  **Read only** unless it needs to write.

The full list is in [docs/security.md](docs/security.md). Found a vulnerability? See [SECURITY.md](SECURITY.md).

## How mature each part is

| Status | Parts |
| --- | --- |
| **Core**: what the project is, and the most tested; a change in behaviour goes in the changelog | The Google Drive allowlist, a role for each connected app, approval links, the activity log, self-hosting |
| **Beta**: works and is tested, but newer; details may change | [Notion](docs/notion.md), [OneDrive](docs/onedrive.md), [named roles](docs/roles.md), [Terminal CLI](docs/terminal.md), [pairing, sharing and sending files](docs/sharing.md), the Inbox and push notifications |
| **Experimental**: new or off by default; may change or be removed | [X (Twitter)](docs/twitter.md), [Gmail](docs/gmail.md), the [mailbox and plans between your own assistants](docs/sharing.md#mailbox), [agent identity](docs/agent-identity.md), the [sandbox VM](docs/sandbox-vm.md), [Tab Guard](docs/tab-guard.md) |

All of it is pre-1.0: any part, the core included, can change between releases, and [CHANGELOG.md](CHANGELOG.md)
says when it does. Start with Drive. The test suite runs against fakes of every service, Drive included, not
the live APIs.

## What you get

- **A list you control.** Allow a file or a folder (a folder includes what is inside it). Untick it and
  the next call is refused within about 2 seconds.
- **Approval links.** When an assistant asks for something not on the list, it gets a link to show you.
  You approve or deny it in the dashboard. With a mail server set, the link is also emailed to you.
- **A role for each app.** Read only, read and edit, or full. An app only sees the tools its role allows.
  There are no tools to move, share or permanently delete files.
- **An activity log.** Every call, grant, revoke and refusal, without file contents.
- **Works with any MCP client** that does OAuth: Claude, ChatGPT, Grok, Cursor and Muse connect to one URL.

An assistant is refused a file that is not on the list, and reads it after you approve:

<p align="center"><img src="docs/images/demo.gif" width="760" alt="Animation: read_file is refused with access_required and an approval link; the person clicks Approve; the file is on the Allowed list; the same call returns the file"></p>

| An access request | The activity log | Choosing an app's role |
| --- | --- | --- |
| [<img src="docs/images/request.png" alt="Inbox: Claude asks for a file, with Approve and Deny buttons">](docs/images/request.png) | [<img src="docs/images/activity.png" alt="Activity: reads, refusals and approvals, newest first">](docs/images/activity.png) | [<img src="docs/images/app-role.png" alt="Consent page: Read only, Read and edit, or Full">](docs/images/app-role.png) |

## Get started (hosted)

1. Open [botrbac.com](https://botrbac.com) and **sign in with Google** (this asks only for your email).
2. **Connect Google Drive** (a second, separate Google permission screen).
3. On **Files**, click **Add from Google Drive** and pick files or folders in Google's window. Only what
   you pick is ever opened to Bot RBAC.
4. Add `https://botrbac.com/mcp` to your assistant as a custom connector, sign in when the browser opens,
   and choose what the app may do.
   **Claude:** Settings → Connectors → Add custom connector. **ChatGPT:** turn on developer mode, then
   Settings → Apps → Create, and choose OAuth. **Grok Bot:** say "Add this MCP server:
   https://botrbac.com/mcp" in the chat. **Cursor / Muse:** add a remote MCP server with that URL.
5. Ask the assistant to list your allowed files. Then ask for one you did not allow: it should come back
   with an approval link instead of the content.

If the assistant has its own built-in Google Drive connector, disconnect it, or it can go around Bot RBAC.

## Run your own copy

The hosted version holds an encrypted token for each service you connect. To hold them yourself, run
your own copy: one Python function on Vercel's free plan, plus Upstash Redis or Postgres.

**With a coding agent (easiest).** Paste this into Claude Code, Cursor, Codex or similar:

```text
Set up my own self-hosted copy of Bot RBAC (https://github.com/parthit/botrbac) on Vercel.
Follow docs/agent-setup.md in that repo, section "Instructions for the agent", step by step.
My fork is: <https://github.com/YOUR-USERNAME/botrbac, or "please fork it for me">
My Google address (OWNER_EMAIL): <you@example.com>
```

The agent installs, tests, generates secrets and deploys. It stops to tell you what to click in Google
Cloud and Vercel. More prompts (including a local-only one) are in [docs/agent-setup.md](docs/agent-setup.md).

**By hand.** About 30 minutes: create a Google OAuth client and a file-picker key, deploy to Vercel,
connect Upstash, set eight environment variables. Step by step: [docs/self-hosting.md](docs/self-hosting.md).

**On your computer.** You need [uv](https://docs.astral.sh/uv/) and a Google OAuth client with
`http://localhost:8000/auth/callback` as a redirect URI:

```bash
git clone https://github.com/parthit/botrbac && cd botrbac
uv sync
uv run botrbac serve --init     # writes .env with new secrets; fill in the Google client and OWNER_EMAIL
uv run botrbac serve --check    # names anything still missing
uv run botrbac serve
```

Open <http://localhost:8000>. Locally the data is kept in memory. See
[Run it on your computer](docs/self-hosting.md#run-it-on-your-computer) for connecting MCP Inspector or a
tunnel. The test suite needs no Google account: `uv run pytest`.

**Without a checkout.** The same server is in the `botrbac` package behind its `server` extra, and
`botrbac serve` runs it: [Run it from the package](docs/self-hosting.md#run-it-from-the-package).

## Also included

- **Notion** (beta): assistants read the pages and databases you allow. [docs/notion.md](docs/notion.md)
- **OneDrive** (beta): assistants read, and if their role may edit, change, the files and folders you
  allow. [docs/onedrive.md](docs/onedrive.md)
- **Named roles** (beta): give an agent only part of your list, at `/mcp/role/<role>`. [docs/roles.md](docs/roles.md)
- **Terminal** (beta): the `botrbac` CLI puts Claude Code, Codex, Cursor or Gemini CLI on your own computer
  behind roles you define on the website. [docs/terminal.md](docs/terminal.md)
- **Sharing with people** (beta): pair with someone, share items from a separate list, send files, and
  see what waits for you in one Inbox. [docs/sharing.md](docs/sharing.md)
- **X (Twitter)** (experimental): assistants read posts from the accounts and lists you allow. [docs/twitter.md](docs/twitter.md)
- **Gmail** (experimental): assistants read the mail under the Gmail labels you allow; nothing sends or deletes mail. [docs/gmail.md](docs/gmail.md)
- **Mailbox and plans** (experimental): your own assistants message each other. [docs/sharing.md](docs/sharing.md#mailbox)
- **Agent identity** (experimental): agents like Claude Managed Agents connect with their own signed,
  short-lived grants instead of a shared token. [docs/agent-identity.md](docs/agent-identity.md)
- **Tab Guard** (experimental): keep an assistant's browser extension off sites you name, or let it look but
  not send, in your own Chrome. Nothing is limited until you add a site. [docs/tab-guard.md](docs/tab-guard.md)
- **Sandbox VM** (experimental, a prototype): an agent in a Linux sandbox that sees files only through
  rules. [docs/sandbox-vm.md](docs/sandbox-vm.md)

## The `botrbac` package

One Python package, two sizes. It runs on Python 3.12, 3.13 and 3.14, on Linux and macOS (on Windows,
inside WSL).

| Install | What you get |
| --- | --- |
| `botrbac` | The `botrbac` command for [Terminal](docs/terminal.md): the gateway, hooks, `doctor` and the sandbox. Three direct dependencies (`mcp`, `httpx`, `cryptography`); none of the server's packages. |
| `botrbac[server]` | That, plus the website and MCP server and everything they need: `botrbac serve`. |
| `botrbac[vm]` | That, plus the sandbox's rules-checked filesystem (a prototype; needs libfuse). |

The Terminal page of a site gives the install command for its exact version
([which version gets installed](docs/terminal.md#which-version-gets-installed)).

## Documentation

Everything is in [docs/](docs/). Start with [self-hosting](docs/self-hosting.md),
[tools and roles](docs/tools.md) and [security](docs/security.md). For how it is built, its limits and
known debt, read [architecture](docs/architecture.md). When something goes wrong:
[incident response](docs/incident-response.md). Running a copy day to day:
[operations](docs/operations.md).

## Listed on Glama

Bot RBAC is in the [Glama MCP server directory](https://glama.ai/mcp/servers/parthit/botrbac), where you
can browse its tools before you install it.

## Project status

Version 0.3.0. Releases are tags on `main` ([how a release is made](docs/releasing.md)). The hosted site
runs the `main` branch of this repository, which can be ahead of the newest tag. Behaviour, tools and environment variables can still change
between commits, so if you run your own copy, note the commit you deployed and read
[CHANGELOG.md](CHANGELOG.md) before you update.

Most commits are written with AI coding agents under the maintainer's direction. CI runs the test suite,
lint, a type check and a dependency audit on every pull request and every push to `main`.
[CONTRIBUTING.md](CONTRIBUTING.md#how-the-code-is-written) says more.

## Contributing

Issues and pull requests are welcome: [CONTRIBUTING.md](CONTRIBUTING.md) has the two-command setup and a
map of the code. Report vulnerabilities privately ([SECURITY.md](SECURITY.md)). Conduct:
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## License

Bot RBAC is licensed under the [MIT License](LICENSE).

It installs third-party packages under their own licences. Most are permissive (MIT, BSD, Apache-2.0).
Two are not: [psycopg](https://www.psycopg.org/) (the Postgres driver, `psycopg` and `psycopg-binary`) is
LGPL-3.0-only, and [certifi](https://github.com/certifi/python-certifi) is MPL-2.0. Both are used as
unmodified dependencies installed from PyPI; no code from them is copied into this repository. If you
redistribute a bundle that includes them, their licence terms apply to those parts.
