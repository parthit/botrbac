# Documentation

New here? The [README](../README.md) says what it is, and these get you going:

| I want to… | Start with |
| --- | --- |
| Use the hosted site | [Get started](../README.md#get-started-hosted) |
| Run my own copy | [self-hosting.md](self-hosting.md), or let a coding agent do it: [agent-setup.md](agent-setup.md) |
| Limit coding agents on my computer | [terminal.md](terminal.md#set-up) |
| See reviewer, fixer and deployer agents under different roles | [multi-agent demo](../examples/multi-agent-demo/README.md) |
| Fix a problem | [faq.md](faq.md), or [self-hosting troubleshooting](self-hosting.md#troubleshooting) for your own copy |

## If you are an AI agent

Open the page for your task; each can be followed on its own.

| Your task | Page |
| --- | --- |
| Set up a copy, on Vercel or on a computer | [agent-setup.md](agent-setup.md#instructions-for-the-agent) |
| Set up Terminal on a computer | [terminal-agent-setup.md](terminal-agent-setup.md) |
| Use the MCP tools, or make sense of an error | [tools.md](tools.md), its [error codes](tools.md#error-codes) |
| Look up a setting | [settings.md](settings.md) |
| Change the code | [AGENTS.md](../AGENTS.md) |

## Using it

| Page | What it covers |
| --- | --- |
| [glossary.md](glossary.md) | What each word means, and the older words for the same thing |
| [faq.md](faq.md) | Everyday questions and problems, in plain words |
| [roles.md](roles.md) | File lists: giving an agent only part of your list |
| [hours.md](hours.md) | Hours: letting an assistant use something only at set times |
| [limits.md](limits.md) | Limits: letting an assistant or a person use only so much |
| [sharing.md](sharing.md) | Pairing with people, sharing and sending files |
| [organizations.md](organizations.md) | A reporting tree where managers see activity, never files |
| [mailbox.md](mailbox.md) | Your own assistants writing to each other: messages, tasks, plans |
| [events.md](events.md) | Wake an agent (Experimental): an app that speaks MCP Events waits for an approval, a message or a task and goes on by itself |
| [tasks.md](tasks.md) | A task list your assistants share (Experimental), where work goes on when one of them stops |
| [handoffs.md](handoffs.md) | Hand off a task: to another assistant or person, with the files it needs and nothing else. Between people it is Experimental |
| [alarms.md](alarms.md) | Alarms and watches (Experimental): telling an assistant at a time, or when a file or mailbox changes |
| [tools.md](tools.md) | Every MCP tool and the level that may use it |
| [notion.md](notion.md), [onedrive.md](onedrive.md), [gmail.md](gmail.md), [google-calendar.md](google-calendar.md), [outlook.md](outlook.md), [twitter.md](twitter.md) | The optional connections |
| [keys.md](keys.md) | Keys: letting an assistant call an API with a key it never holds |
| [vault.md](vault.md) | The Vault: API keys and small files an assistant sees by name and reads only by asking, each read logged |
| [terminal.md](terminal.md) | The `botrbac` command: roles for coding agents on your computer |
| [terminal-agent-setup.md](terminal-agent-setup.md) | The steps a coding agent follows to set Terminal up for you |
| [terminal-reference.md](terminal-reference.md) | How commands and edits are checked, offline use, and the limits |
| [croncierge.md](croncierge.md) | Croncierge behind the gateway: tasks, messages and events held to roles |
| [tab-guard.md](tab-guard.md) | Tab Guard, the Chrome extension for assistants in the browser |
| [agent-identity.md](agent-identity.md) | Agents that connect with their own signed grants |
| [sandbox-vm.md](sandbox-vm.md) | The sandbox VM prototype |

## Running your own copy

| Page | What it covers |
| --- | --- |
| [self-hosting.md](self-hosting.md) | Setting it up on Vercel or on your computer, step by step, and fixing setup errors |
| [teams.md](teams.md) | One copy for several people: who may sign in, adding and removing people |
| [settings.md](settings.md) | Every environment variable |
| [security.md](security.md) | What it protects and does not, what is stored, and how to cut access off |
| [security-details.md](security-details.md) | Every security rule, for someone reviewing the code |
| [operations.md](operations.md) | Health checks, logs, alerts, backups, upgrades |
| [incident-response.md](incident-response.md) | What to do when a token or key may have leaked |
| [agent-setup.md](agent-setup.md) | A prompt to paste into a coding agent, and the steps it follows to set a copy up for you |

## Changing the code

| Page | What it covers |
| --- | --- |
| [../CONTRIBUTING.md](../CONTRIBUTING.md) | Setup, checks, your first change, adding an MCP tool |
| [architecture.md](architecture.md) | How a request travels through the code, and where each part lives |
| [development.md](development.md) | Development notes |
| [good-first-issues.md](good-first-issues.md) | Starter tasks |
| [audits/](audits/README.md) | The maintainer's self-reviews and what they covered |
| [sandbox-microvm.md](sandbox-microvm.md), [agent-text-audit.md](maintainers/agent-text-audit.md) | Design notes |

## For the maintainer

[releasing.md](maintainers/releasing.md) (cutting a release), [guardrails.md](maintainers/guardrails.md) (what CI
checks, and why), [google-verification.md](maintainers/google-verification.md)
(Google's app verification), [launch.md](maintainers/launch.md), [listings.md](maintainers/listings.md) and `posts/` (getting
the project found). You do not need these to use, run or change Bot RBAC.
