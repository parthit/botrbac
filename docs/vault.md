# Vault

**Status: experimental.** New, and the first version of it. It may change or be removed. See the
[maturity table](../README.md#how-mature-each-part-is).

The Vault holds things an assistant needs now and then and should not see until it does: an API key, a
password, a small file. You give each item a **name** and a **description**. An assistant can see those,
never the value, until it asks for that one item and says why. Every such request is logged.

It is offered wherever `ENCRYPTION_KEY` is set (every copy with a dashboard), under **Vault**.

## How it works

```mermaid
sequenceDiagram
    participant Y as You (Vault)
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
  **Ended** or **Used up**, until you delete it or save a new value. A value with an end date is
  stored with that expiry, so the store drops it at that time even if nobody opens the Vault again.
- **Hours** let one assistant read an item only at set times: [hours.md](hours.md).
- **Pause** hides an item from assistants and refuses reads until you **Resume** it.
- Items are added one at a time, so a name stays unique even when you and an assistant save it at the same
  moment: the second is told the name is taken.
- At most 100 items per person. One item is handed out at most 30 times an hour, to all assistants
  together, and one assistant gets at most 60 values an hour, of all items together. So an assistant
  that is stuck in a loop, or was tricked, cannot empty the Vault in one go or fill the log.
- **Taking access away holds for a read already under way.** Who can read, the app's switch and hours, and a
  computer's role are looked up again just before a value leaves.

## Which assistants

None, until you choose. Each connected app has its own **Vault** switch, on the page where you approve
the app and under **Connections** afterwards, and it starts **off** for every app, including apps you
connected before the Vault existed. With the switch off the two tools are neither listed nor callable.

Two kinds of caller never get the Vault through `/mcp`: a pre-shared `API_TOKENS` entry (it has no switch to turn on)
and a call through a file list (`/mcp/role/<role>`). Any level can read once switched on: reading a
value is a read, so **Read only** is enough.

An app with the **Vault** switch on can read every item you added yourself, unless you narrowed that
item. Each item has **Who can read**: *every assistant with Vault on* (how your own items start, unless you
choose when you add one), or only the apps you tick. Ticking no app means no assistant can read it.
*Every assistant* includes ones you connect later, so tick names for anything that matters.

## Assistants saving items

An assistant can put something into the Vault too, with `vault_save`: a key it just created for you, say.
This has its own switch per app, **Save to Vault**, also off to begin with, and the app must be allowed
to **Read and edit**.

- **The app that saved an item can read it straight away.** It needs no other switch for that: with
  only Save to Vault on, it sees and reads the items it saved (and any you ticked it for), nothing else.
- **Where many agents share one connection** (a [trusted issuer](agent-identity.md)), only the agent that saved
  the item can read it. Tick the connection under **Who can read** to give it to all of them.
- **Every other assistant waits.** The item starts readable by the saving app alone, even for apps with
  the Vault switch on. You turn it on for others under **Who can read** on the item.
- **Saving only adds.** An assistant cannot replace, describe, pause or delete an item, its own
  included, and a name already in use is refused. That refusal tells the app the name exists,
  even for an item it cannot see; the hourly limit below caps how many names it can try. It cannot
  set an expiry or a read limit; you can, by saving a new value.
- The item shows **Saved by** and the app's name, and the save is in the Vault's log and on Activity.
  Assistants are told too: `vault_list` and `vault_read` give `saved_by` and `saved_by_assistant` for
  such an item, and say to treat it as that assistant's words, not yours. So if you turn it on for
  other apps, they can tell it from an item you added.
- One app can save at most 10 items an hour, and at most 50 of your 100 items can be ones assistants
  saved, so they cannot fill the Vault.

Who can read is kept per connection. If you disconnect an app and connect it again it is a new
connection: tick it again on the items it should read, including the ones it saved before.

## From a computer (Bot RBAC Terminal)

An agent running on one of your computers, behind [`botrbac gateway`](terminal.md), can list and read
Vault items too. Two things have to be true, and both start off:

1. **The computer's role allows the tools.** They are `botrbac/vault_list` and `botrbac/vault_read`.
   Add them to the role on the website (or `botrbac/vault_*`). **Look only**, the role a new computer
   gets, does not carry them; **No limits** does. The website checks this too, so an agent that goes around
   the gateway gets nothing, and giving a computer **No tools** stops its Vault reads at once.
2. **You chose the computer for the item.** Under **Who can read** on the item, pick *Only these
   assistants and computers* and tick the computer. A computer has no switch for the whole Vault:
   *Every assistant with Vault on* never includes one.

The agent then sees `botrbac__vault_list` and `botrbac__vault_read` among the gateway's tools. They
answer as the tools below do, and a read is in the Vault's log as "*agent* on *computer*" with its
reason, on your Activity, and in the computer's own Terminal activity (the tool and the decision, not
the value).

- The request is signed with the computer's own key, so a copied access token alone reads nothing. A
  computer that logged in before computers had keys has to run `botrbac login` again.
- The agent's name in the log is what the agent calls itself. The computer's name is the one you gave it.
- A computer cannot save to the Vault.
- What is said under [What to know before you rely on it](#what-to-know-before-you-rely-on-it) holds
  here as well: once read, the value is in the agent's context. On your own computer the agent can
  also write it to a file or pass it to a command, as far as its role lets it.

## API keys that are used, never read

Where the server has Keys turned on (`KEYS_ENABLED=1`), **Add an item** has one more choice, **Assistants
can**: *Read it* (everything above) or *Use it for API calls, never read it*. The second is for an API
key: you give the API's base URL and how the key is sent, and an assistant with **Keys** on calls that
API through Bot RBAC, which adds the key and sends it only to that base URL. [keys.md](keys.md) has the
rest: the limits, the approvals, what is remembered.

Such an item is still one of your Vault's items, with a name, a description, versions, **Pause**,
**Keep it for**, **Delete** and **Who can use**. What differs:

- No assistant can read it. `vault_list` leaves it out, `vault_read` refuses it with the same
  `vault_item_unavailable` as an id that does not exist, and the try is in the log.
- The **Vault** switch gives an app nothing for it; the **Keys** switch does.
- It is typed as text, has no number of reads, and assistants cannot add one with `vault_save`.
- The choice is made when you add the item. It cannot be changed later, in either direction: a key
  that was never readable cannot be made readable.

## The tools

| Tool | What it returns |
|---|---|
| `vault_list()` | Each available item's `id`, `name`, `description`, `kind` (`text` or `file`), `size`, `version`, `updated_at`, and `expires_at` / `reads_left` when set. Never a value. Paused, ended and used-up items are left out. An item an assistant saved also has `saved_by` (that app's name) and `saved_by_assistant: true` |
| `vault_read(item_id, reason)` | One item's value: `value` for text, or `filename`, `mime_type` and `content_base64` for a file, with `version` and `reads_left`. `reason` is required: a few words on why, which you see in the log |
| `vault_save(name, description, value \| content_base64, filename?, mime_type?)` | Adds one item and returns its `id` and metadata, not the value. Needs **Save to Vault** and Read and edit |

`vault_list` shows an app only the items it may read. An id that does not exist, an item that app may
not read, and an item that is paused, ended or used up, all get the same answer,
`vault_item_unavailable`, so the tool does not tell an assistant which it was. Too many reads in an hour
is `vault_rate_limited`. `vault_unlogged` means the read could not be written to the log, so the value was
not handed out.

## What is logged

- **The Vault's own log**, at the bottom of Vault: the newest 100 values handed out, with refusals and saves
  among them. The last 1000 of each are kept, apart from each other, so refusals, saves and an assistant
  reading back what it saved itself never push out a read of one of your items. No row, no value.
  Each row has the time, the assistant, the item's name and the **version** it asked for, whether it got the
  value, and the reason it gave. Refusals of one item to one assistant for one reason are written once an hour.
- **Activity**: every allowed `vault_read` is kept as its own row (it is never folded into "repeated
  calls" the way file reads are), next to your own adds, new values, pauses and deletes. Refused calls,
  including ones for made-up ids, are there too.
- **The server log** gets the tool, the decision and the item's id. Not the name, the reason or the value.

No log holds a value. The reason is the assistant's own words: Bot RBAC records it, and does not check it.

Each item also shows how many times it was read, and when and by which assistant last.

## How a value is stored

| Record | What it holds |
|---|---|
| `items:index` | Per item: name, description, kind, size, version, limits, read count. **Signed**, like the allowed list, so someone who can write to the store cannot write an item's facts of their own: un-pause it, say, or give it a read limit it never had |
| `items:value:<id>` | The value, encrypted (Fernet: AES-128-CBC with HMAC-SHA256) with a key derived from `ENCRYPTION_KEY` for the Vault alone, so no other feature's key opens it. Also signed |
| `items:log`, `items:log:other` | The log rows above: values handed out, and everything else |

The encrypted record names its item, its owner and its version, and a read checks all three. For an API
key that is used and never read it also names the host, base path and header the key goes to, and
"none" for every other item, so an item changed from one kind to the other in the store does not open. So a value
copied onto another item or into another person's Vault is refused, and so is an older value put back
under the item's current facts after you replaced it. Losing or changing `ENCRYPTION_KEY` makes every
stored value unreadable.

What signing does not stop: someone who can write to the store, and kept a copy of an item's signed
facts and its encrypted value from an earlier moment, can put **both** back. The item is then as it was
at that moment: not paused, with the reads it had left, or with a value that has since been used up,
replaced or deleted. They still cannot read the value themselves; an assistant you allowed could read
it again. A signature says who wrote a record, not that it is the newest one. Treat write access to the
store like the server itself, and replace a key rather than rely on pausing it or on its read limit
if the store may have been reached.

## What to know before you rely on it

- **A value an assistant reads has left the Vault.** It is in that assistant's context: its maker may
  process it, and a careless or misled assistant can repeat it. The tool tells assistants not to, which
  is a request, not a control. Store keys you can replace, give them as little power as the job needs,
  use *Reads allowed* and *Keep it for*, and replace a key when the log shows a read you did not expect.
  An API key does best as one that is [used and never read](#api-keys-that-are-used-never-read).
- **Whoever runs the server can read the values**, as with everything else Bot RBAC stores: the server
  holds `ENCRYPTION_KEY`. On your own copy that is you.
- **Text an assistant read elsewhere can ask it for a secret** (prompt injection). The Vault limits what
  that gets: the app needs the switch, the read is logged with a reason, and limits cap how often.
  It cannot stop an assistant that was talked into it.
- **The log is not tamper-evident.** It lives in the same store as everything else.
- **An earlier state of an item can be put back by someone who can write to the store**
  ([How a value is stored](#how-a-value-is-stored)).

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
- **Using a password or a file without the assistant seeing it.** Only an API key can be used unread
  ([above](#api-keys-that-are-used-never-read)). The sandbox VM does the same for a key in an
  environment variable ([Secrets the agent never holds](sandbox-vm.md#secrets-the-agent-never-holds)).
- **Older versions.** A new value overwrites the old one; nothing can be rolled back.
- **Files over 64 KB**, and a log that can be exported or cannot be altered.
