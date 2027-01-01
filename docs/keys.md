# Keys

**Experimental. Off unless the person running the server turns it on.** It may change or be removed.

Keep an API key in your [Vault](vault.md) as one that assistants **use and never read**, with the base
URL it is for. An assistant you turn **Keys** on for can then call that API
through Bot RBAC. It never holds the key: Bot RBAC adds it to each request, sends the request only to
that base URL, and takes the key out of whatever comes back.

The assistant decides what to call. It reads the API's docs itself, and Bot RBAC remembers each endpoint
that worked, so the next session, or another of your assistants, does not have to work it out again.
No model runs inside Bot RBAC.

A key is one item in the Vault, saved with a choice: assistants can **read it** (the Vault's ordinary
items: a password to type, a key for a tool that runs on the assistant's side) or **use it for API calls,
never read it** (this page). The choice is made when you add the item and cannot be changed afterwards.

```mermaid
flowchart TB
    A([Assistant calls keys_call<br/>with a method and a path]) --> R{Keys on for this assistant?<br/>A write call: may it edit?}
    R -->|no| X1[Refused]
    R -->|yes| B{Did you block<br/>this endpoint?}
    B -->|yes| X1
    B -->|no| S{Already found<br/>or approved?}
    S -->|yes| C
    S -->|no| L{Key unlocked, and the method<br/>inside its limit?}
    L -->|no| X2[Saved as waiting; the assistant<br/>gets an approval link for you]
    L -->|yes| C{Under today's limit?}
    C -->|no| X1
    C -->|yes| G[Bot RBAC adds the key and sends it<br/>to the key's base URL only]
    G --> OK([Status and text, key removed;<br/>a call that worked is remembered])
```

## What to know before you use it

- **Nothing limits the server here but its own code.** With Google Drive, Google lets Bot RBAC open only
  the files you picked. A saved API key has no such first wall: whoever runs the server could use the key
  for anything the key allows. On a server someone else runs, that is them. [Run your own
  copy](self-hosting.md) if the key matters.
- **Make a key for this use.** Where the API lets you, create a restricted key (read-only, one project,
  a spending limit) and save that one. Bot RBAC's limits sit on top of the key's own; they do not replace
  them.
- **Until a key is locked, an assistant can call any path below its base URL** that fits the key's
  method limit. A new key takes read calls (`GET`, `HEAD`) only.
- **An API's answer is untrusted text.** It can hold instructions aimed at the assistant. Bot RBAC marks
  it as data and the limits below bound what a steered assistant can do, but it is the assistant that
  decides the next call.

## Set it up

**On the server** (once, by whoever runs it): set `KEYS_ENABLED=1` and redeploy. It needs
`ENCRYPTION_KEY`, which every dashboard deployment already has. `KEYS_DAILY_CALLS` (default 200) is the
daily limit a new key starts with, and `KEYS_TIMEOUT_SECONDS` (default 20) how long one call may take.

**For yourself:**

1. Open **Vault** and fill in **Add an item**: a name (`STRIPE_TEST_KEY`), a description, and
   the key as the value. Under **Assistants can**, choose **Use it for API calls, never read it**, and
   give the API's **base URL** (`https://api.example.com/v1`) and how the API wants the key sent
   (`Authorization: Bearer` for most; otherwise the header's name, such as `x-api-key`).
2. Under **Connections**, tick **Keys** for each assistant that may use such keys. It is off for every
   assistant until you do, also for ones connected before. The **Vault** switch is a different one: it
   lets an assistant read the Vault's readable items, and gives it nothing here.
   The key's own page and its row in the Vault say which assistants can use it, and link to the
   switch of each one that can't yet.
3. Tell the assistant what you want done. It finds the key with `keys_list`.

The key is shown to nobody after you save it: not on a page, not to an assistant. No tool hands it out
either: `vault_list` leaves it out and `vault_read` refuses it, and each such try is in the Vault's log.

What the Vault does for every item, it does for a key:

- **New value** replaces the key (after you rotated it at the API, say). Its limits, endpoints and notes
  stay. The new one must look like a key as well: one line, no spaces.
- **Who can use** narrows it to the assistants you tick. It starts as every assistant with Keys on.
- **Hours** let one assistant use it only at set times ([hours.md](hours.md)).
- **Pause** stops every call with it until you resume it. **Keep it for** erases the value after a time.
- **Delete** removes the key with its limits, endpoints and notes.

A key is typed as text (never a file) and has no number of reads. At most 20 of your Vault's items can
be keys for calls.

## What a key takes

Each key has its own page, **Limits and endpoints** on its row in the Vault, with these settings.

| Setting | Starts as | What it does |
| --- | --- | --- |
| **Read calls** / **Every method** | Read calls | Read calls: `GET` and `HEAD` pass; a call that changes data (`POST`, `PUT`, `PATCH`, `DELETE`) waits for your approval, once per endpoint. Every method: those pass too, without asking |
| **Calls a day, at most** | 200 (`KEYS_DAILY_CALLS`) | Counted per key and per day (UTC), including calls the API refused. Over it, calls are refused until the next day or until you raise it |
| **Lock to what was found** | unlocked for 7 days | Locked: only the endpoints listed under **Found** pass, and anything new waits for your approval. A key locks by itself 7 days after you add or unlock it. An endpoint an assistant only wrote down (`keys_save_endpoint`) and never called waits for your approval once the key has locked by itself; if you press Lock, what the page lists then stays |

Two more checks are not settings:

- An assistant set to **Read only** under Connections never makes a call that changes data, whatever the
  key takes.
- **Block** on an endpoint refuses it from then on, whichever way an assistant writes the path
  (`/customers/{id}`, `/customers/cus_1` and `/Customers/{x}` are the same endpoint to a block). A block
  on `GET` covers `HEAD` too.

Changing a key from **Every method** back to **Read calls** puts the write endpoints found meanwhile
under **Waiting for you**: each then needs your approval like any other.

## Approvals

A call outside what the key takes is not sent. The endpoint is saved under **Waiting for you** on the
key's page and the assistant gets `access_required` with a link to that page. You see the method, the
path template, the names of what the assistant meant to send, and which assistant asked. **Approve**
lets every assistant that may use the key call that endpoint with it, with any values; **Deny** blocks
it.

Telling the assistant in chat "go ahead, the key lets you" does not change this: Bot RBAC sees only the
tool call, and a call made because you said so looks the same as one made because a web page said so.
If you want no approvals for a key, set it to **Every method** and leave it unlocked.

## What is remembered

For each endpoint: the method, the path template, the names of the query parameters, body fields and
extra headers that were sent, when it was first and last used, and how often. **Never a value**: not a
path value, not a query value, not a body.

Assistants can also save short notes about an API ("`limit` is at most 100"), and a line describing an
endpoint. You can read them on the key's page and remove the notes. Other assistants get both marked as
untrusted data.

Every call is on **Activity**, with the assistant, the method, the path template and whether it passed.
A call that went out is never folded together with others or dropped from Activity to make room.

## Tools

All five need **Keys** on for the assistant: one with Keys off does not list them and is not told about
them when it connects. After you tick **Keys**, the assistant sees them once it reloads its tools (a
new chat, or reconnecting the connector). Details and arguments are in [tools.md](tools.md).

| Tool | What it does |
| --- | --- |
| `keys_list` | The keys this assistant may use: id, name, description, base URL, what each takes. Never a value |
| `keys_list_endpoints` | What is known about one key's API: found, waiting and blocked endpoints, and notes |
| `keys_call` | One request with the key: method, path template, values, query, JSON body, extra headers |
| `keys_save_endpoint` | Write an endpoint down without calling it |
| `keys_save_note` | Save one short fact about the API |

A path is always a template plus values: `path="/customers/{id}"` with `path_params={"id": "cus_1"}`.
That is how the template is stored exactly, with no guessing which parts of a path are ids.

## What a call can and cannot be

- **HTTPS on port 443, to the key's host, at a public address.** The host's addresses are looked up for
  every call; if any of them is private, loopback or link-local, nothing is sent. The connection goes to
  the address that was checked, and the certificate must be valid for the host's name.
- **Only below the base URL.** A path is plain names and `{values}`. Each value is one path segment: no
  `/`, `\`, `%`, `?`, `#`, `;`, spaces, `.` or `..`. The first segment is a plain name.
- **No redirect is followed.** A `3xx` answer is returned as it is.
- **The body is JSON**, at most 64 KB. A `GET` or `HEAD` carries none.
- **Extra headers** (a version header, for example) are allowed, at most 8. Not allowed: anything that
  carries a key (`Authorization`, `Cookie`, `X-Api-Key`, …), `Host`, the headers that frame a request,
  and the ones some servers take the method or path from (`X-HTTP-Method-Override`, `X-Original-URL`, …),
  or that ask for part of an answer or another encoding (`Range`, `Accept-Encoding`, …), where a repeated key could hide.
- **The answer:** the status, the `Content-Type`, `Retry-After`, `Link` and `Location` headers, and the
  body if it is text or JSON, up to the server's text limit (`MAX_CHARS`). A longer answer is cut and
  says so; a binary answer is left out. There is no way to read the rest of a cut answer: ask the API
  for less.
- **One time limit for the whole call** (`KEYS_TIMEOUT_SECONDS`), from connecting to the last byte of
  the answer. A host that sends slowly does not get more.
- **The key is taken out of the answer** before the assistant sees it: as it is, escaped for JSON, HTML
  or a URL, in hex, and in base64 with something before or after it (`Bearer …`, `user:…`), in any
  letter case. An API that answers with *another* key, such as one that makes keys, is not caught: allow such
  an endpoint only if you mean to.

## How the key is stored

In the Vault, like every item there ([How a value is stored](vault.md#how-a-value-is-stored)):
encrypted with a key derived from `ENCRYPTION_KEY` for the Vault alone. The encrypted record names the
person, the item, its version, and for a key also its host, its base path and the header it is sent in.
Every call checks all of them, so a record that is copied to another person or another item, or whose
host, path or header is edited in the store, does not open; neither does a key whose record was changed
to look like an item that is read. Keys itself stores no key: it keeps each key's limits, its endpoints
and its notes, and the first two are [signed](security-details.md#signed-records) like the Vault's own record.

## Known limits

- **A host that sends the key back in a form Bot RBAC does not recognise** (reversed, hashed, split, compressed)
  hands that form to the assistant. Save keys for the API hosts that need them, never for an echo or
  debug service.
- **A found endpoint is a method and a template.** After you lock a key, an assistant can still call a
  found endpoint with any values and any parameters. Limits on parameter names and values are not built
  yet.
- **Connections made with a file list's address (`/mcp/role/…`) never get Keys.**
- **Who can use a key is kept per connection.** Disconnect an app and connect it again and it is a new
  connection: tick it again on the keys it should use.
- **Pre-shared `API_TOKENS` never get Keys.** They are not connected apps, so they have no Keys switch
  to turn on. Connect the assistant by signing in instead.
- **No streaming, no file uploads, no request signing** (AWS SigV4 and the like), and no keys sent in the
  query string or the body.
- **The daily count can be reset by someone who can write to the store.** It is a guard against a
  runaway assistant, not against whoever runs the server.

## Errors

| `error` | Meaning | What the assistant should do |
| --- | --- | --- |
| `access_required` | the endpoint is outside what the key takes; it now waits for the person | show `approval_url`, wait, make the same call again |
| `keys_read_only` | the connection is read only and the call changes data | tell the human |
| `keys_endpoint_blocked` | the person blocked this endpoint | do not try another way; tell the human |
| `keys_daily_limit` | the key reached its calls for the day | stop; tell the human |
| `keys_too_many_waiting` | 20 endpoints of this key already wait for the person | tell the human to decide them |
| `outside_hours` | the person allows this key only at set times ([hours.md](hours.md)) | call again at `opens_at` |
| `keys_not_found` | no key with that `key_id` is available to this assistant: it does not exist, is paused or ended, or the person did not tick this assistant for it. The answer is the same for all of them | call `keys_list` |
| `keys_host_failed` | the host could not be looked up or reached, or is not public (`reason` says which) | after a timeout, check before repeating a write |
| `keys_unreadable` | the key's stored value can no longer be opened | tell the human to save a new value for it in the Vault |
| `keys_endpoints_full`, `keys_notes_full` | the key holds 200 endpoints or 50 notes | tell the human to remove some |
| `invalid_input` | the method, path, a value or a header is not one Bot RBAC sends | fix it and call again |
