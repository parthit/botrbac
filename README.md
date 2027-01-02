# Bot RBAC

[![CI](https://github.com/parthit/botrbac/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/parthit/botrbac/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12, 3.13 and 3.14](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue.svg)

**Hand a task to another agent, yours or someone else's, with only these files, these limits and this end time.**
Access control for AI agents: you pick what they may use, and everything else is refused.

An AI assistant connected to your Google Drive can usually read all of it. A coding agent in your terminal
can usually run anything. Bot RBAC sits in between and checks every call against a list you made on a web
page. When an agent asks for something that is not on the list, you get a link to approve or deny it.

It does this in two places. Use one or both:

| | For | You pick | It gets |
| --- | --- | --- | --- |
| **Files** | Claude, ChatGPT, Grok, Cursor and other assistants | Google Drive files and folders (also Notion pages and OneDrive items) | Those, read only unless you say otherwise |
| **Terminal** | Claude Code, Codex, Cursor and Gemini CLI on your computer | The tools and programs an agent may run | Those; the rest is blocked and logged |

**Start with Files and one Drive folder.** The other parts are [extras](#also-included). An extra adds
nothing to what an assistant can see or do until you set it up.

<p align="center"><img src="docs/images/files.png" width="760" alt="The Files page: folders and files from Google Drive, some marked Allowed, each with an Allow or Remove button, and an Add from Google Drive button at the top"></p>

## How it works

```mermaid
flowchart TB
    A([AI assistant asks for a file]) --> R{Does its access level<br/>allow this action?}
    R -->|no| X1[Refused]
    R -->|yes| W{Google: did you pick<br/>this file? drive.file}
    W -->|no| X2[Refused, with an<br/>approval link for you]
    W -->|yes| C{Bot RBAC: is it, or a folder<br/>above it, on your list?}
    C -->|no| X2
    C -->|yes| G[Bot RBAC fetches it from<br/>Google Drive, as you] --> OK([The assistant gets the file])
    P([You]) -->|pick and allow files<br/>on the Bot RBAC website| L[(Your allowed list)]
    L -.-> C
```

Every request is checked three times before any file content is fetched: the assistant's access level,
then Google, which lets Bot RBAC open only the files you picked in
Google's file picker, then your list ([details](docs/security-details.md#two-walls)).

**Five words used everywhere**

| Word | Meaning |
| --- | --- |
| **Assistant** | An AI app you connected, such as Claude or ChatGPT. On your computer it is a **coding agent** |
| **Allowed list** | The files and folders your assistants may use. A folder includes what is inside it |
| **Access level** | What one assistant may do with them: **Read only**, **Read and edit**, or **Full** (also move to trash) |
| **File list** | A part of your Allowed list, for an assistant that should not see all of it |
| **Tool role** | The tools and programs coding agents on a computer may use (Terminal) |

Everything else is in the [glossary](docs/glossary.md).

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
| See three agents share one task under different roles | [Multi-agent demo](examples/multi-agent-demo/README.md) |
| Connect Claude, ChatGPT, Grok or Cursor | [Step 4 of Get started](#get-started-hosted) (the same on your own copy, with its address) |
| Give an assistant one more file, or take one away | [Files and approvals](docs/faq.md#everyday-use) |
| Cut off an assistant right now | [Disconnect it](docs/faq.md#how-do-i-cut-off-an-assistant) |
| Run it for my team, and add or remove people | [docs/teams.md](docs/teams.md) |
| Limit one assistant to only some of my files | [File lists](docs/roles.md) |
| See exactly what the server can read | [What we can read](https://botrbac.com/docs/what-we-can-read) |
| Hand a task to another agent, mine or someone else's | [Hand off a task](docs/handoffs.md) |
| Have an agent wait and go on by itself | [Wake an agent](docs/events.md) |
| Know what data it holds and where it goes | [Data and permissions at a glance](docs/security.md#data-and-permissions-at-a-glance) |
| Limit Claude Code, Codex, Cursor or Gemini CLI on my computer | [Terminal: set up](docs/terminal.md#set-up) |
| Point an AI agent at the right page | [llms.txt](llms.txt) |
| Fix a problem | [FAQ and troubleshooting](docs/faq.md) |
| Upgrade my own copy | [Upgrade and roll back](docs/operations.md#upgrade-and-roll-back) |

## What to know before you trust it

- **It is new.** Version 0.1.0 is from November 30, 2026, and one person maintains it and runs the hosted
  site. No external security audit has been done. The reports in
  [docs/audits/](docs/audits/README.md) are self-reviews, not independent audits.
- **Google keeps the rest of your Drive closed.** Bot RBAC asks Google only for the files you pick in
  Google's own file picker (`drive.file`). Google enforces that, so a bug in this server, a leaked token, or
  the person running it can't reach the rest of your Drive. The allowlist is a second check on top: an
  assistant only gets the picked items you allowed, at the access level you gave it.
- **Allowed items are reachable by the server.** They are read with an encrypted refresh token held by
  whoever runs the server. What is stored encrypted, the server can open: it has the key. Only [sealed handoffs](docs/handoffs.md#sealed-or-encrypted) are closed to it. On botrbac.com that is the
  maintainer. [Run your own copy](#run-your-own-copy)
  if you'd rather hold that token yourself.
- **Only Drive has that first wall.** Notion limits the server to the pages you share on Notion's own
  screen. OneDrive (personal accounts), X, Gmail, Google Calendar and Outlook give the server the whole account (X without direct messages), so
  there Bot RBAC's list is the only check. See [docs/notion.md](docs/notion.md), [docs/onedrive.md](docs/onedrive.md),
  [docs/twitter.md](docs/twitter.md), [docs/gmail.md](docs/gmail.md),
  [docs/google-calendar.md](docs/google-calendar.md) and [docs/outlook.md](docs/outlook.md).
- **Documents are untrusted input.** A file can contain text written to steer an assistant. Give an assistant
  **Read only** unless it needs to write.

What it stores, what each service lets it reach, where data goes and how to cut it off, in one table:
[data and permissions at a glance](docs/security.md#data-and-permissions-at-a-glance). The full list is in
[docs/security.md](docs/security.md). Found a vulnerability? See [SECURITY.md](SECURITY.md).

## How mature each part is

| Status | Parts |
| --- | --- |
| **Core**: what the project is, and the most tested | The Google Drive list, access levels, approval links, the activity log, self-hosting |
| **Beta**: works and is tested, but newer; details may change | [Terminal](docs/terminal.md), and the extras marked Beta [below](#also-included) |
| **Experimental**: new or off by default; may change or be removed | The extras marked Experimental |

All of it is pre-1.0: any part, the core included, can change between releases, and [CHANGELOG.md](CHANGELOG.md)
says when it does. Start with Drive. The test suite runs against fakes of every service, Drive included, not
the live APIs.

## What you get

- **A list you control.** Allow a file or a folder (a folder includes what is inside it). Remove it and
  the next call is refused within about 2 seconds.
- **Approval links.** When an assistant asks for something not on the list, it gets a link to show you.
  You approve or deny it in the dashboard. With a mail server set, the link is also emailed to you.
- **An access level for each assistant.** Read only, Read and edit, or Full. It only sees the tools its level allows.
  There are no tools to move, share or permanently delete files.
- **An activity log.** Calls, grants, revokes and refusals, without file contents. It keeps the last 500 events, and
  the same read again within an hour counts once.
- **Works with any MCP client** that does OAuth: Claude, ChatGPT, Grok, Cursor and Muse connect to one URL.

An assistant is refused a file that is not on the list, and reads it after you approve:

<p align="center"><img src="docs/images/demo.gif" width="760" alt="Animation: read_file is refused with access_required and an approval link; the person clicks Approve; the file is on the Allowed list; the same call returns the file"></p>

| An access request | The activity log | Choosing an app's access level |
| --- | --- | --- |
| [<img src="docs/images/request.png" alt="Inbox: Claude asks for a file, with Approve and Deny buttons">](docs/images/request.png) | [<img src="docs/images/activity.png" alt="Activity: reads, refusals and approvals, newest first">](docs/images/activity.png) | [<img src="docs/images/app-role.png" alt="Consent page: Read only, Read and edit, or Full">](docs/images/app-role.png) |

## Get started (hosted)

1. Open [botrbac.com](https://botrbac.com) and **sign in with Google** (this asks only for your email).
2. **Connect Google Drive** (a second, separate Google permission screen).
3. On **Files**, click **Add from Google Drive** and pick files or folders in Google's window. Only what
   you pick is ever opened to Bot RBAC.
4. Add `https://botrbac.com/mcp` to your assistant as a custom connector, sign in when the browser opens,
   and choose what the assistant may do (**Read only** is the safe start):

   | Assistant | Where to add it |
   | --- | --- |
   | Claude | Settings → Connectors → Add custom connector |
   | ChatGPT | Turn on developer mode in ChatGPT's settings, then Settings → Apps → Create, and choose OAuth |
   | Grok Bot | Say "Add this MCP server: https://botrbac.com/mcp" in the chat |
   | Cursor, Muse | Add a remote MCP server with that address |
   | Claude Code, others | [Steps for each](https://botrbac.com/docs/connect#clients) |
5. **Disconnect the assistant's own Google Drive connector**, if it has one. Otherwise it can go around
   Bot RBAC and read your whole Drive.
6. Ask the assistant to list your allowed files. Then ask for one you did not allow: it should come back
   with an approval link instead of the content.

<p align="center"><img src="docs/images/assistants.png" width="640" alt="Connections, Assistants tab: the server address with a Copy address button, and a card for Claude showing when it was added and when the connection ends, its access level set to Read only, switches for what else it may use, and Disconnect and Rename buttons"></p>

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

**By hand.** About 30 minutes: deploy your fork to Vercel, create a Google OAuth client and a file-picker key,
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

Extras, all built on the same check.

| Extra | What it adds | Status |
| --- | --- | --- |
| [Notion](docs/notion.md), [OneDrive](docs/onedrive.md) | The same list, for pages and items there | Beta |
| [File lists](docs/roles.md) | One assistant sees only part of your Allowed list | Beta |
| [Sharing](docs/sharing.md) | Pair with a person; share items, send files or ask a question | Beta |
| [Gmail](docs/gmail.md), [Outlook](docs/outlook.md), [X](docs/twitter.md) | Read the labels, mail folders, calendars, accounts and lists you allow | Experimental |
| [Google Calendar](docs/google-calendar.md) | Read the calendars you allow, and add events if you let it | Experimental |
| [Vault](docs/vault.md), [Keys](docs/keys.md) | Stored values an assistant reads by asking; API keys it uses and never sees | Experimental |
| [Mailbox and plans](docs/mailbox.md#mailbox) | Your own assistants message each other | Experimental |
| [Handoffs](docs/handoffs.md) | Give one task to another assistant or person, with its files, limits and end, and see what changed. Or share a task list with one person | Experimental |
| [Events](docs/events.md) | An app that speaks MCP Events waits for your approval, a message or a task, and goes on by itself | Experimental |
| [Shared tasks](docs/tasks.md) | A task list your assistants share: one holds a task, and another takes over if it stops | Experimental |
| [Alarms and watches](docs/alarms.md) | An assistant is told at a time, or when a file or mailbox changes | Experimental |
| [Limits](docs/limits.md) | An assistant or a person uses only so much, then stops or asks you | Experimental |
| [Croncierge](docs/croncierge.md) | An MCP server for tasks and events on your computer, held to roles | Experimental |
| [Tab Guard](docs/tab-guard.md) | Keeps an assistant's browser extension off sites you name | Experimental |
| [Sandbox VM](docs/sandbox-vm.md), [agent identity](docs/agent-identity.md) | An isolated Linux sandbox; agents with their own signed grants | Experimental |

## The `botrbac` package

One Python package, two sizes. It runs on Python 3.12, 3.13 and 3.14, on Linux and macOS (on Windows,
inside WSL).

| Install | What you get |
| --- | --- |
| `botrbac` | The `botrbac` command for [Terminal](docs/terminal.md): the gateway, hooks, `doctor` and the sandbox. Three direct dependencies (`mcp`, `httpx`, `cryptography`); none of the server's packages. |
| `botrbac[server]` | That, plus the website and MCP server and everything they need: `botrbac serve`. |
| `botrbac[vm]` | That, plus the sandbox's rules-checked filesystem (a prototype; needs libfuse). |

The Terminal page of a site gives the install command for its exact version
([which version gets installed](docs/terminal-reference.md#which-version-gets-installed)).

## Documentation

Everything is in [docs/](docs/README.md), which lists every page by what you are doing:

| If you are… | Start with |
| --- | --- |
| Using it | [FAQ and troubleshooting](docs/faq.md), [tools and access levels](docs/tools.md), [file lists](docs/roles.md), [sharing with people](docs/sharing.md) |
| Deciding whether to trust it | [What to know](#what-to-know-before-you-trust-it), [security](docs/security.md), [SECURITY.md](SECURITY.md) |
| Running a copy | [Self-hosting](docs/self-hosting.md), [for a team](docs/teams.md), [operations](docs/operations.md), [incident response](docs/incident-response.md) |
| Changing the code | [CONTRIBUTING.md](CONTRIBUTING.md), [architecture](docs/architecture.md), [development notes](docs/development.md) |

## Getting help

- **Something doesn't work:** [docs/faq.md](docs/faq.md) covers common problems, and
  [self-hosting troubleshooting](docs/self-hosting.md#troubleshooting) covers setup errors.
- **Still stuck, or found a bug:** [open an issue](https://github.com/parthit/botrbac/issues/new/choose).
  Leave out tokens, `.env` contents and the names of private files.
- **Browse the tools before you connect:** Bot RBAC is listed on
  [Glama](https://glama.ai/mcp/servers/parthit/botrbac).
- **A security problem:** report it privately, never in an issue ([SECURITY.md](SECURITY.md)).
- There is no support desk or SLA: one person maintains the project
  ([the hosted instance](docs/operations.md#the-hosted-instance-botrbaccom)).

## Project status

Version 0.6.0. Releases are tags on `main` ([how a release is made](docs/maintainers/releasing.md)). The hosted site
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

It installs third-party packages under their own licenses. Most are permissive (MIT, BSD, Apache-2.0).
Two are not: [psycopg](https://www.psycopg.org/) (the Postgres driver, `psycopg` and `psycopg-binary`) is
LGPL-3.0-only, and [certifi](https://github.com/certifi/python-certifi) is MPL-2.0. Both are used as
unmodified dependencies installed from PyPI; no code from them is copied into this repository. If you
redistribute a bundle that includes them, their license terms apply to those parts.
