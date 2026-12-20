# Bot RBAC

[![CI](https://github.com/parthit/botrbac/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/parthit/botrbac/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12, 3.13 and 3.14](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue.svg)

**Give an AI assistant the Google Drive files you pick, and nothing else.**

When you connect an AI assistant such as Claude, ChatGPT or Grok to Google Drive, it can usually read
your whole Drive. Bot RBAC sits between the assistant and your Drive. On a web page you tick the files
and folders the assistant may use. It gets those, and is refused everything else. When it asks for
something that is not on your list, you get a link to approve or deny it.

**Who it is for:** anyone who wants to use AI assistants with their work files without handing over a
whole Drive, alone or as a team. Each person signs in with their own Google account and keeps their own
list. It also covers Notion, OneDrive, Gmail and X, and coding agents on your own computer
([what else is included](#also-included)).

<p align="center"><img src="docs/images/files.png" width="760" alt="The Files page: folders and files from Google Drive, some marked Allowed, each with an Allow or Remove button, and an Add from Google Drive button at the top"></p>

## How it works

```mermaid
flowchart TB
    A([AI assistant asks for a file]) --> R{Does its role allow<br/>this action?}
    R -->|no| X1[Refused]
    R -->|yes| W{Google: did you pick<br/>this file? drive.file}
    W -->|no| X2[Refused, with an<br/>approval link for you]
    W -->|yes| C{Bot RBAC: is it, or a folder<br/>above it, on your list?}
    C -->|no| X2
    C -->|yes| G[Bot RBAC fetches it from<br/>Google Drive, as you] --> OK([The assistant gets the file])
    P([You]) -->|pick and allow files<br/>on the Bot RBAC website| L[(Your allowed list)]
    L -.-> C
```

Every request is checked three times before any file content is fetched: the assistant's role (read
only, read and edit, or full), then Google, which lets Bot RBAC open only the files you picked in
Google's file picker, then your list ([details](docs/security.md#two-walls)).

**Words used here**

| Word | Meaning |
| --- | --- |
| **Assistant** or **app** | An AI tool you connect, such as Claude, ChatGPT, Grok or Cursor |
| **MCP** | Model Context Protocol, the standard way assistants plug into outside tools. Bot RBAC is an MCP server: you give the assistant one web address (`…/mcp`) |
| **Allowed list** (allowlist) | The files and folders you ticked. An allowed folder includes what is inside it |
| **Role** | What a connected assistant may do: **Read only**, **Read and edit**, or **Full** (also trash). RBAC means "role-based access control". A **file list** (named role) limits one assistant to part of your allowed list; a **tool role** is the list of tools a computer's agents may use (Terminal) |
| **Approval link** | What an assistant gets instead of a file that is not on your list. Open it to approve or deny |
| **Self-hosting** | Running your own copy of Bot RBAC, so the tokens are held by you and not by botrbac.com |
| **Admin** | The person who runs a copy (`OWNER_EMAIL`), who alone can open `/admin`. Not the same as the **Full** role an assistant can have |
| **Vercel** | The hosting service the setup guide uses to run your own copy. Its free Hobby plan is for non-commercial use |
| **OAuth** | The standard "sign in and allow" screens. Google, Notion and the assistants use it, so no password is ever given to Bot RBAC |
| **Token** | A long random string that proves who is calling. An assistant gets one when you connect it; Bot RBAC stores only a hash of it |

## Get it running

| Use the hosted copy | Run your own copy |
| --- | --- |
| [botrbac.com](https://botrbac.com): sign in with Google and go. Run by one maintainer, so [read this first](#what-to-know-before-you-trust-it). [Steps](#get-started-hosted) | One Vercel function, MIT licensed. You hold the tokens. [Let your coding agent set it up](docs/agent-setup.md), or [by hand](docs/self-hosting.md) in about 30 minutes. For a team: [docs/teams.md](docs/teams.md) |

Developers: [CONTRIBUTING.md](CONTRIBUTING.md#set-up-locally) gets you from clone to passing tests in two
commands, and `uv run python scripts/demo.py` runs the real dashboard with made-up data and no Google
account.

## How do I…

| I want to… | Go to |
| --- | --- |
| Try it in five minutes | [Get started (hosted)](#get-started-hosted) |
| Connect Claude, ChatGPT, Grok or Cursor | [Step 4 of Get started](#get-started-hosted) (the same on your own copy, with its address) |
| Give an assistant one more file, or take one away | [Files and approvals](docs/faq.md#everyday-use) |
| Cut off an assistant right now | [Disconnect it](docs/faq.md#how-do-i-cut-off-an-assistant) |
| Run it for my team, and add or remove people | [docs/teams.md](docs/teams.md) |
| Limit one agent to only some of my files | [File lists (named roles)](docs/roles.md) |
| Know what data it holds and where it goes | [Data and permissions at a glance](docs/security.md#data-and-permissions-at-a-glance) |
| Fix a problem | [FAQ and troubleshooting](docs/faq.md) |
| Upgrade my own copy | [Upgrade and roll back](docs/operations.md#upgrade-and-roll-back) |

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

What it stores, what each service lets it reach, where data goes and how to cut it off, in one table:
[data and permissions at a glance](docs/security.md#data-and-permissions-at-a-glance). The full list is in
[docs/security.md](docs/security.md). Found a vulnerability? See [SECURITY.md](SECURITY.md).

## How mature each part is

| Status | Parts |
| --- | --- |
| **Core**: what the project is, and the most tested; a change in behaviour goes in the changelog | The Google Drive allowlist, a role for each connected app, approval links, the activity log, self-hosting |
| **Beta**: works and is tested, but newer; details may change | [Notion](docs/notion.md), [OneDrive](docs/onedrive.md), [file lists (named roles)](docs/roles.md), [Terminal CLI](docs/terminal.md), [pairing, sharing and sending files](docs/sharing.md), the Inbox and push notifications |
| **Experimental**: new or off by default; may change or be removed | [X (Twitter)](docs/twitter.md), [Gmail](docs/gmail.md), the [Vault](docs/vault.md), [Keys](docs/keys.md), the [mailbox and plans between your own assistants](docs/sharing.md#mailbox), [agent identity](docs/agent-identity.md), the [sandbox VM](docs/sandbox-vm.md), [Tab Guard](docs/tab-guard.md) |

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
   and choose what the app may do (**Read only** is the safe start):

   | Assistant | Where to add it |
   | --- | --- |
   | Claude | Settings → Connectors → Add custom connector |
   | ChatGPT | Turn on developer mode in ChatGPT's settings, then Settings → Apps → Create, and choose OAuth |
   | Grok Bot | Say "Add this MCP server: https://botrbac.com/mcp" in the chat |
   | Cursor, Muse | Add a remote MCP server with that address |
5. **Disconnect the assistant's own Google Drive connector**, if it has one. Otherwise it can go around
   Bot RBAC and read your whole Drive.
6. Ask the assistant to list your allowed files. Then ask for one you did not allow: it should come back
   with an approval link instead of the content.

<p align="center"><img src="docs/images/assistants.png" width="640" alt="Connections, Assistants tab: the server address with a Copy address button, and a card for Claude showing when it was added and when the connection ends, its access level set to Read only, optional extras, and Disconnect and Rename buttons"></p>

Connected assistants are listed under **Connections → Assistants**, where you change their access level
or disconnect them.

## Run your own copy

The hosted version holds an encrypted token for each service you connect. To hold them yourself, run
your own copy: one Python function on Vercel, plus Upstash Redis or Postgres. Vercel's free Hobby plan is
for personal, non-commercial use; for a team at work, expect Vercel's paid plan ([teams.md](docs/teams.md)).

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

**On your computer.** You need [uv](https://docs.astral.sh/uv/) (install it with
`curl -LsSf https://astral.sh/uv/install.sh | sh`) and the Google OAuth client and file-picker key from
[step 1 of the setup guide](docs/self-hosting.md#1-google-cloud-oauth-client-and-file-picker), with
`http://localhost:8000/auth/callback` as a redirect URI:

```bash
git clone https://github.com/parthit/botrbac && cd botrbac
uv sync
uv run botrbac serve --init     # writes .env with new secrets; fill in the Google settings and OWNER_EMAIL
uv run botrbac serve --check    # names anything still missing
uv run botrbac serve
```

In `.env`, the Google settings are the client id and secret, the picker key and the project number;
without the last two the site runs but has no **Add from Google Drive** button. Open
<http://localhost:8000>. Locally the data is kept in memory. See
[Run it on your computer](docs/self-hosting.md#run-it-on-your-computer) for connecting MCP Inspector or a
tunnel. The test suite needs no Google account: `uv run pytest -q -n auto`.

**Without a checkout.** The same server is in the `botrbac` package behind its `server` extra, and
`botrbac serve` runs it: [Run it from the package](docs/self-hosting.md#run-it-from-the-package).

## Also included

Beta: works and is tested, but newer; details may change.

- **Notion** (beta): assistants read the pages and databases you allow. [docs/notion.md](docs/notion.md)
- **OneDrive** (beta): assistants read, and if their role may edit, change, the files and folders you
  allow. [docs/onedrive.md](docs/onedrive.md)
- **File lists** (named roles, beta): give an agent only part of your list, at `/mcp/role/<role>`. [docs/roles.md](docs/roles.md)
- **Terminal** (beta): the `botrbac` CLI puts Claude Code, Codex, Cursor or Gemini CLI on your own computer
  behind roles you define on the website. [docs/terminal.md](docs/terminal.md)
- **Sharing with people** (beta): pair with someone, share items from a separate list, send files, and
  see what waits for you in one Inbox. [docs/sharing.md](docs/sharing.md)

Experimental: new or off by default; may change or be removed. You can leave these out when you judge
Bot RBAC for work.

- **X (Twitter)** (experimental): assistants read posts from the accounts and lists you allow. [docs/twitter.md](docs/twitter.md)
- **Gmail** (experimental): assistants read the mail under the Gmail labels you allow; nothing sends or deletes mail. [docs/gmail.md](docs/gmail.md)
- **Keys** (experimental, off unless the server turns it on): keep an API key in the Vault as one
  assistants use and never read; they call its API through Bot RBAC, inside limits you set. [docs/keys.md](docs/keys.md)
- **Vault** (experimental): keep an API key, a password or a small file for your assistants. They see its
  name and description, and read the value only by asking, with a reason; every read is logged. [docs/vault.md](docs/vault.md)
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

Everything is in [docs/](docs/README.md), which lists every page by what you are doing:

| If you are… | Start with |
| --- | --- |
| Using it | [FAQ and troubleshooting](docs/faq.md), [tools and roles](docs/tools.md), [file lists](docs/roles.md), [sharing with people](docs/sharing.md) |
| Deciding whether to trust it | [What to know](#what-to-know-before-you-trust-it), [security](docs/security.md), [SECURITY.md](SECURITY.md) |
| Running a copy | [Self-hosting](docs/self-hosting.md), [for a team](docs/teams.md), [operations](docs/operations.md), [incident response](docs/incident-response.md) |
| Changing the code | [CONTRIBUTING.md](CONTRIBUTING.md), [architecture](docs/architecture.md), [development notes](docs/development.md) |

## Getting help

- **Something doesn't work:** [docs/faq.md](docs/faq.md) covers common problems, and
  [self-hosting troubleshooting](docs/self-hosting.md#troubleshooting) covers setup errors.
- **Still stuck, or found a bug:** [open an issue](https://github.com/parthit/botrbac/issues/new/choose).
  Leave out tokens, `.env` contents and the names of private files.
- **A security problem:** report it privately, never in an issue ([SECURITY.md](SECURITY.md)).
- There is no support desk or SLA: one person maintains the project
  ([the hosted instance](docs/operations.md#the-hosted-instance-botrbaccom)).

## Listed on Glama

Bot RBAC is in the [Glama MCP server directory](https://glama.ai/mcp/servers/parthit/botrbac), where you
can browse its tools before you install it.

## Project status

Version 0.3.0. Releases are tags on `main` ([how a release is made](docs/releasing.md)). The hosted site
runs the `main` branch of this repository, which can be ahead of the newest tag. Behaviour, tools and environment variables can still change
between commits, so if you run your own copy, note the commit you deployed and read
[CHANGELOG.md](CHANGELOG.md) before you update. How to update, and roll back:
[operations.md](docs/operations.md#upgrade-and-roll-back). Each release's date and changes are in the
changelog; the commit history shows how recently work landed.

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
