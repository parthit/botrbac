# Article draft: RBAC for AI assistants

For the maintainer. Paste everything below the line into dev.to (`dev.to/new`), signed in as
yourself. A dev.to article already ranks for this search, so a post there can be found long before
the guide on botrbac.com is. Suggested tags: `ai`, `security`, `mcp`, `opensource`. Set the canonical
URL field to `https://botrbac.com/docs/access-control-for-ai-assistants` only if you would rather the
guide rank than the article; leave it empty to let the article rank on its own. Record where it was
posted in [listings.md](../listings.md).

---

# RBAC for AI assistants: two different things share the name

Search for "RBAC for AI assistants" and most of what comes back is about people: which employees may
open the assistant, who may turn on a connector, who may manage the workspace. ChatGPT Enterprise,
Grafana Assistant and Red Hat Developer Hub all document RBAC of that kind.

That is one question. There is a second one, and the same four letters get used for it:

**Once a person is using an assistant, what may the assistant itself reach?**

## Why the second question matters

When I connected Claude and ChatGPT to Google Drive, each could search and open the whole Drive. I
had wanted to give them one project folder. Telling the assistant "only use this folder" does not
fix that, because an instruction in a chat is a request, not a limit. A model can misread it, lose
it in a long conversation, or be steered by text hidden in a document it reads (prompt injection).

So the check has to sit outside the model.

## What RBAC for the assistant looks like

| | Workspace RBAC in an AI platform | RBAC for the assistant |
| --- | --- | --- |
| Who gets a role | People in the workspace | Each connected assistant or agent |
| What it limits | Features and connectors a person may turn on | Files, pages and tools the assistant may call |
| Where it is checked | Inside the AI platform | In a gateway, before the call reaches the service |
| Who sets it | A workspace admin | The person whose files they are |

Assistants reach data through connectors, and today those are mostly MCP servers. That gives a
natural place for the check: a gateway that is itself an MCP server. Each assistant connects to it
and gets a role. Every tool call then has to pass two checks before anything is read:

1. **The role.** May this connection call this tool at all? A read-only assistant has no write tools.
2. **The allowlist.** Is this file, folder or page on the list the owner chose?

Anything else is refused, and the refusal is logged. Deny by default is the point: a mistake or a
trick ends in "no", not in a file being read.

## What it does not do

It is worth being plain about the limit. No gateway can stop a model from misusing text it was
allowed to read. If an allowed document carries hidden instructions, the assistant may still follow
them. What access control changes is how far that can go: a read-only role cannot change your files,
and a file that was never allowed cannot be fetched.

## What to look for

- A check that runs outside the model, on every call.
- Deny by default.
- A role per assistant, not one for everybody.
- Revoking that takes effect at once, and a log of refusals.
- The narrowest permission the upstream service offers, so the gateway itself holds little.

## What I built

I wrote [Bot RBAC](https://github.com/parthit/botrbac), an open-source MCP server that does this for
Google Drive, Notion and OneDrive, with Claude, ChatGPT, Grok and Cursor. For Drive it asks Google
only for the `drive.file` scope, so Google itself keeps the rest of the Drive closed to the server.
A terminal mode puts coding agents such as Claude Code and Codex behind a role as well.

It is new, has one maintainer and has had no external audit. It is MIT licensed, and you can use the
hosted copy or run your own. The longer guide is at
[botrbac.com/docs/access-control-for-ai-assistants](https://botrbac.com/docs/access-control-for-ai-assistants),
and the threat model and limits are in the repository's `docs/security.md`.

If you have limited an assistant's access another way, I would like to hear how.
