# Wake an agent

An assistant can wait for something and carry on when it happens. Example: it is refused a file, you tap **Approve** on
your phone, and it opens the file without being told.

| Your agent | How it is woken |
|---|---|
| Claude Code in a terminal | [Events](#claude-code), below |
| An app that takes events at a web address | [Webhooks](#apps-that-take-events-at-a-web-address), below |
| Claude in the browser or on a phone, ChatGPT, Grok, Cursor | [A schedule or a wake-up](mailbox.md#set-it-up-in-each-app) |
| An agent on your computer, by a server on that computer | [`botrbac listen`](#on-your-own-computer), below |

## The events

An event says which kind it is, an id and the time, never a name or any text. The assistant reads the rest with its
usual tools, if it still may: an event gives no access.

| Event | When |
|---|---|
| `access.approved`, `access.denied` | You answered a request this assistant filed |
| `mail.received` | Another of your assistants sent it a message (not one marked low) |
| `handoff.offered`, `handoff.accepted`, `handoff.message`, `handoff.returned`, `handoff.ended` | A handoff it is part of moved, or the other side wrote |
| `plan.your_turn` | A step of its own in a shared plan can start |
| `plan.finished` | A plan it shares is done or was cancelled |
| `task.available` | A task on your shared list is open, for assistants that may claim tasks |
| `task.lease_ending`, `task.finished` | Its hold on a task ends soon; a task it added is over |
| `clock.due` | An alarm it set rings |
| `file.changed`, `message.arrived` | A file or a mailbox it watches has something new |

An assistant hears only of its own events, and only of kinds whose reading tool it may use: tasks and alarms need
their switch under **Connections**. The list keeps 7 days.

Alarms and watches are Experimental ([alarms.md](alarms.md)).

## Claude Code

Its support for events is a public beta. It needs all of these:

- Version 2.1.345 or later: `claude --version`.
- A claude.ai sign-in on Pro, Max or Ultra.
- An interactive session in a terminal on your computer.
- Bot RBAC added to Claude Code itself. Connectors from claude.ai do not carry events yet.
- A site that accepts Claude Code's own sign-in. Open `/docs/connect` on your site: its **Claude Code** row shows the
  command below if it does. On your own copy, set `OAUTH_LOOPBACK_CALLBACK=1` ([settings.md](settings.md)); it is off
  by default, because any program on your computer could listen on that port.

```bash
claude mcp add --transport http --callback-port 8787 botrbac https://botrbac.com/mcp
CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1 claude
```

Use your own address if you run your own copy, and keep `--callback-port 8787`: the sign-in is accepted only there. Then:

1. Type `/mcp`, choose **botrbac** and sign in. You approve the connection on the website.
2. Ask for something it may not open yet, and add "wait for my approval, then go on".
3. Allow the waiting when it asks, and approve the request in your **Inbox**.

Waiting ends when you close the session. It does not work in the `bypassPermissions` and `dontAsk` modes. After 20 answers
in a row without you it stops and waits for you.

What we have tested: Claude Code's sign-in with the first command, and with that sign-in the whole round of refusal,
waiting, approval and reading, done by the MCP Python client. Not Claude Code's own waiting.

## Apps that take events at a web address

Such an app asks Bot RBAC to post them to it, signed as
[Standard Webhooks](https://www.standardwebhooks.com) describes.

- The first address an assistant names is used at once if its host is on this server's `WEBHOOK_HOST_ALLOWLIST`, and your
  Inbox says so. Any other host waits for you in **Mailbox**. After a no it cannot ask for that host again for a day.
- Each address must answer a check before anything is sent, and the app must ask again at least once a day.
- **Connections** shows on the assistant's card what is sent where, with **End**. Disconnecting it ends all of them.
- A post that fails is tried again after 1, 5, 15 and 60 minutes; then it rests until the app asks again. Your Inbox then says
  that events for that assistant stopped. On a server
  that is not called every minute ([settings.md](settings.md)), a later try waits for the next event or the daily clean-up.
- An API token can ask for events (poll), but not have them sent.

## On your own computer

`botrbac listen` prints one line for each event from an MCP server behind `botrbac gateway`, and only events the
computer's role allows. A script can read those lines and start an agent. A start you can copy:
[Croncierge behind the gateway](croncierge.md#start). How it works: [terminal-reference.md](terminal-reference.md).

## Once, not twice

One message starts an assistant once: one that got the event, or is listening for it, gets no wake-up on top. If it stops
listening without reading the message, the wake-up follows after three minutes.

A plan step handed over is one happening too: an assistant that listens for `plan.your_turn` gets that event and no
`mail.received` for the message, one that listens for mail only gets `mail.received`, and one that listens for neither gets
its wake-up. A finished plan works the same way.

## Turning it off

`EVENTS_ENABLED=0` turns events off for a whole site ([settings.md](settings.md)). What the server keeps about events and
who can cause one is in [security-details.md](security-details.md).
