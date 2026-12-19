# Vault

**Status: experimental.** New, and the first version of it. It may change or be removed. See the
[maturity table](../README.md#how-mature-each-part-is).

The Vault holds things an assistant needs now and then and should not see until it does: an API key, a
password, a small file. You give each item a **name** and a **description**. An assistant can see those,
never the value, until it asks for that one item and says why. Every such request is logged.

It is offered wherever `ENCRYPTION_KEY` is set (every copy with a dashboard), under **Files → Vault**.

## How it works

```mermaid
sequenceDiagram
    participant Y as You (Files → Vault)
    participant V as Vault
    participant A as Assistant
    Y->>V: name, description, value
    Note over V: value encrypted, never shown again
    A->>V: vault_list
    V-->>A: names and descriptions, no values
    A->>V: vault_read(item_id, reason)
    V->>V: is it on, in time, with reads left?<br/>write the log row
    V-->>A: the value
    Y->>V: reads the log: who, which item and version, why
```

- **Adding an item.** Type the value or choose a file (up to 64 KB), with a name such as
  `STRIPE_TEST_KEY` (letters, digits, dots, dashes, underscores; unique) and a description of what it
  is and when to use it. Assistants read the name and the description, so keep the secret out of both.
- **The value is write-only.** Once saved, no page shows it again, not even to you. You can save a
  **new value** (the item's version goes up by one) or **delete** the item. Keep your own copy wherever
  you keep secrets.
- **Limits you can set per value.** *Keep it for* 1 hour, 1 day, 7 days or 30 days, and *Reads allowed*
  (1 to 1000). When either runs out the value is erased from storage; the item's row stays, marked
  **Ended** or **Used up**, until you delete it or save a new value.
- **Pause** hides an item from assistants and refuses reads until you **Resume** it.
- At most 100 items per person. One item is handed out at most 30 times an hour, to all assistants
  together, so an assistant stuck in a loop cannot fill the log.

## Which assistants

None, until you choose. Each connected app has its own **Vault** switch, on the page where you approve
the app and under **Connections** afterwards, and it starts **off** for every app, including apps you
connected before the Vault existed. With the switch off the two tools are neither listed nor callable.

Two kinds of caller never get the Vault: a pre-shared `API_TOKENS` entry (it has no switch to turn on)
and a call through a named role (`/mcp/role/<role>`). Any level can read once switched on: reading a
value is a read, so **Read only** is enough.

The switch is for the whole Vault. An app with it on can read every item that is not paused; there is
no per-item list of apps yet ([what is not built](#what-is-not-built-yet)).

## The tools

| Tool | What it returns |
|---|---|
| `vault_list()` | Each available item's `id`, `name`, `description`, `kind` (`text` or `file`), `size`, `version`, `updated_at`, and `expires_at` / `reads_left` when set. Never a value. Paused, ended and used-up items are left out |
| `vault_read(item_id, reason)` | One item's value: `value` for text, or `filename`, `mime_type` and `content_base64` for a file, with `version` and `reads_left`. `reason` is required: a few words on why, which you see in the log |

An id that does not exist, and an item that is paused, ended or used up, all get the same answer,
`vault_item_unavailable`, so the tool does not tell an assistant which it was. Too many reads in an hour
is `vault_rate_limited`.

## What is logged

- **The Vault's own log**, at the bottom of Files → Vault: the newest 100 of the last 1000 requests for a
  real item. Each row has the time, the assistant, the item's name and the **version** it asked for,
  whether it got the value, and the reason it gave. Refusals of one item for one reason are written once
  an hour, so they cannot push the reads out.
- **Activity**: every allowed `vault_read` is kept as its own row (it is never folded into "repeated
  calls" the way file reads are), next to your own adds, new values, pauses and deletes. Refused calls,
  including ones for made-up ids, are there too.
- **The server log** gets the tool, the decision and the item's id. Not the name, the reason or the value.

No log holds a value. The reason is the assistant's own words: Bot RBAC records it, and does not check it.

Each item also shows how many times it was read, and when and by which assistant last.

## How a value is stored

| Record | What it holds |
|---|---|
| `items:index` | Per item: name, description, kind, size, version, limits, read count. **Signed**, like the allowed list, so someone who can write to the store cannot un-pause an item or raise its read limit |
| `items:value:<id>` | The value, encrypted (Fernet: AES-128-CBC with HMAC-SHA256) with a key derived from `ENCRYPTION_KEY` for the Vault alone, so no other feature's key opens it. Also signed |
| `items:log` | The log rows above |

The encrypted record names its item, its owner and its version, and a read checks all three. So a value
copied onto another item or into another person's Vault is refused, and so is an older value put back
after you replaced it. Losing or changing `ENCRYPTION_KEY` makes every stored value unreadable.

## What to know before you rely on it

- **A value an assistant reads has left the Vault.** It is in that assistant's context: its maker may
  process it, and a careless or misled assistant can repeat it. The tool tells assistants not to, which
  is a request, not a control. Store keys you can replace, give them as little power as the job needs,
  use *Reads allowed* and *Keep it for*, and replace a key when the log shows a read you did not expect.
- **Whoever runs the server can read the values**, as with everything else Bot RBAC stores: the server
  holds `ENCRYPTION_KEY`. On your own copy that is you.
- **Text an assistant read elsewhere can ask it for a secret** (prompt injection). The Vault limits what
  that gets: the app needs the switch, the read is logged with a reason, and limits cap how often.
  It cannot stop an assistant that was talked into it.
- **The log is not tamper-evident.** It lives in the same store as everything else.

## What comes from Infisical

The design was checked against [Infisical](https://github.com/Infisical/infisical)'s source (its core
is MIT-licensed; its `ee/` directories are not). No code was copied; these ideas were taken:

| Infisical | Here |
|---|---|
| Two permissions, *describe secret* and *read value*; a listing can come back with every value masked and `secretValueHidden: true` | Two tools. `vault_list` never decrypts anything and says `values_hidden: true` |
| A comment and a version on every secret | The description, and a version that goes up with each new value |
| Secret Sharing: an expiry and a number of views, after which the ciphertext is blanked and the row kept | *Keep it for* and *Reads allowed*; the value is erased, the row stays |
| Audit events for reads carry the secret's id, key and version and who asked, never the value | The same fields in the Vault's log, plus the assistant's stated reason |
| A key hierarchy under one `ENCRYPTION_KEY`, with a data key per project | One key derived from `ENCRYPTION_KEY` for the Vault |

Where this differs on purpose: Infisical's read event is written whether or not the value was returned,
so its log cannot say which; here only a request for a value is logged, with its outcome. Infisical's
ciphertext carries no associated data; here the encrypted record is bound to its item, owner and
version. "Last read by whom" and approval before a read exist in Infisical only under `ee/`; the first
is rebuilt here from scratch, the second is not built.

## What is not built yet

- **Approval for each read** ("ask me first"): the assistant's request waits in your Inbox, as a request
  for a file does.
- **Choosing apps per item**, instead of one switch for the whole Vault.
- **Using a secret without the assistant seeing it.** The sandbox VM already does this for a key in an
  environment variable ([Secrets the agent never holds](sandbox-vm.md#secrets-the-agent-never-holds));
  feeding it from the Vault would let an agent call an API with a key it never reads.
- **Older versions.** A new value overwrites the old one; nothing can be rolled back.
- **Files over 64 KB**, and a log that can be exported or cannot be altered.
