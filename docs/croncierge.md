# Croncierge behind the gateway

[Croncierge](https://pypi.org/project/croncierge/) is an MCP server on your own computer where agents share
tasks and messages, and are woken by events. It has no roles, so every client connected to it can see and change
everything. Behind `botrbac gateway` each agent gets the tools and events its role allows, and acts under its own
name.

Works with Croncierge 0.2.0. You need [Terminal set up](terminal.md#set-up) and
[uv](https://docs.astral.sh/uv/).

## Start

Keep the server running in a terminal of its own. All agents share it:

```
uvx --python 3.12 croncierge==0.2.0
```

Put it behind the gateway:

```
botrbac servers add --template croncierge
```

Before you put a role on the computer: an agent with nothing but one of the two Croncierge templates has no file or shell tools
where the [hook](terminal-reference.md#an-agents-own-tools-hooks) is installed. If it needs them, add the template's patterns to its usual
role instead.

On the website, open **Terminal → Tool roles → New tool role**, pick a template, tick this computer under **Use on** and
save. Then:

```
botrbac sync
botrbac listen --event tasks --arguments '{"boards": ["reviews"]}'
```

Leave that running. In another terminal, add a task to the board `reviews`:

```
uv run --no-project --with 'mcp>=2.4,<2.5' python - <<'EOF'
import asyncio
from mcp import Client

async def main():
    async with Client("http://127.0.0.1:8765/mcp") as croncierge:
        await croncierge.call_tool(
            "create_task", {"board": "reviews", "title": "Read the release notes", "from": "me"}
        )

asyncio.run(main())
EOF
```

`listen` prints one line with `task.available` in it. The script goes straight to Croncierge, not through the gateway,
because neither template may create tasks.

Restart your agent to get the tools, named `croncierge__…`. If the agent already had Croncierge of its own, take that
entry out, or it goes around the role.

## The two templates

| | Tools | Events |
| --- | --- | --- |
| **Croncierge viewer** | The 14 that only read | None |
| **Croncierge worker** | Those, and `claim_task`, `update_task`, `finish_task` | `tasks` and `messages`, its own |

Neither can post, create tasks, delete a board or add a clock. To allow more, add a pattern, such as
`croncierge/post`, `croncierge/create_task` or `event/croncierge/pings`. Avoid `croncierge/*`: it includes the
tools that delete. Both name the server `croncierge`; under another name, change the patterns too.

## Names

In Croncierge an agent types its own name. The template makes the gateway fill it in, as
`claude-code/work-laptop-3f9a1c`: the agent, the computer's name on the website and a short id.

| Argument | Where | What the gateway does |
| --- | --- | --- |
| `from` | `post`, `reply`, `edit_message`, `label_message`, `mark_read`, `delete_message`, `create_task`, `claim_task`, `update_task`, `finish_task` | Always the agent's own name |
| `agent` | Events `messages` and `tasks` | Always the agent's own name |
| `agent` | `read_board`, `read_channel`, `show_board`, `show_tasks` | Its own name when the agent uses it, else left out |
| `unread_by` | `read_board`, `read_channel` | Its own name when the agent uses it, else left out |
| `all: true` | Events `messages` and `tasks` | Refused: it includes what is for others |

`to` and `assignee` name someone else, so they are left as typed.

To send something to an agent, use the name in its messages or tasks. Two agents of the same kind on one computer
share a name; give each its own with `botrbac gateway --agent NAME` in the agent's settings.
`botrbac listen` has the name `listen/…`; `--agent claude-code` gets what is for Claude Code.

## What the gateway cannot hold

- **Reading.** An agent that may use the read tools can read every board and channel, whoever it was for.
- **Events by thread.** `messages` with `threads` brings everything in a thread, also what names someone else.
- **No sender.** Pings, clocks and monitors carry no name. Whoever may use `send_ping`, `create_clock`, or a tool that
  updates or deletes a channel, board or clock can do so to anyone's. Allow those tools only where that is fine.
  A `pings` subscription can name any mailbox.
- **What a message says.** An agent can still write "I am the lead" in the text.
- **Around the gateway.** A program on this computer can reach the server at `127.0.0.1:8765` directly, so an agent
  with an open shell can too. Limit [the programs its shell may run](terminal-reference.md#shell-commands-cmdprogram).
  A token helps against other programs: start Croncierge with `CRONCIERGE_TOKEN` set, and put
  `"headers": {"Authorization": "Bearer …"}` next to `"url"` in Bot RBAC's `config.json`. An agent that can read
  that file has the token.
- **A server's entry added by hand** or moved with `botrbac wrap` has no `sender_fields`, so agents type any name.
  Remove it and add it again with `--template croncierge`.
