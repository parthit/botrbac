# Keys

**Experimental. Off unless the person running the server turns it on.** It may change or be removed.

Save an API key and the base URL it is for. An assistant you turn **Keys** on for can then call that API
through Bot RBAC. It never holds the key: Bot RBAC adds it to each request, sends the request only to
that base URL, and takes the key out of whatever comes back.

The assistant decides what to call. It reads the API's docs itself, and Bot RBAC remembers each endpoint
that worked, so the next session, or another of your assistants, does not have to work it out again.
No model runs inside Bot RBAC.

If the assistant needs the value itself (a password to type, a key for a tool that runs on its side),
that is the [Vault](vault.md): it hands out a stored value when the assistant asks, and logs each read.
Keys and the Vault keep their items separately.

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

1. Open **Keys** in the menu and fill in **Add a key**: a name, the API's **base URL**
   (`https://api.example.com/v1`), the key, and how the API wants it sent (`Authorization: Bearer` for
   most; otherwise the header's name, such as `x-api-key`).
2. Under **Connections**, tick **Keys** for each assistant that may use your keys. It is off for every
   assistant until you do, also for ones connected before.
3. Tell the assistant what you want done. It finds the key with `keys_list`.

The key is shown to nobody after you save it: not on the page, not to an assistant. To change it, remove
the key and add it again.

## What a key takes

Each key has its own page with these settings.

| Setting | Starts as | What it does |
| --- | --- | --- |
| **Read calls** / **Every method** | Read calls | Read calls: `GET` and `HEAD` pass; a call that changes data (`POST`, `PUT`, `PATCH`, `DELETE`) waits for your approval, once per endpoint. Every method: those pass too, without asking |
| **Calls a day, at most** | 200 (`KEYS_DAILY_CALLS`) | Counted per key and per day (UTC), including calls the API refused. Over it, calls are refused until the next day or until you raise it |
| **Lock to what was found** | unlocked for 7 days | Locked: only the endpoints listed under **Found** pass, and anything new waits for your approval. A key locks by itself 7 days after you add or unlock it |

Two more checks are not settings:

- An assistant set to **Read only** under Connections never makes a call that changes data, whatever the
  key takes.
- **Block** on an endpoint refuses it from then on, whichever way an assistant writes the path
  (`/customers/{id}`, `/customers/cus_1` and `/Customers/{x}` are the same endpoint to a block).

Changing a key from **Every method** back to **Read calls** puts the write endpoints found meanwhile
under **Waiting for you**: each then needs your approval like any other.

## Approvals

A call outside what the key takes is not sent. The endpoint is saved under **Waiting for you** on the
key's page and the assistant gets `access_required` with a link to that page. You see the method, the
path template, the names of what the assistant meant to send, and which assistant asked. **Approve**
lets every assistant with Keys on call that endpoint with this key, with any values; **Deny** blocks it.

Telling the assistant in chat "go ahead, the key lets you" does not change this: Bot RBAC sees only the
tool call, and a call made because you said so looks the same as one made because a web page said so.
If you want no approvals for a key, set it to **Every method** and leave it unlocked.

## What is remembered

For each endpoint: the method, the path template, the names of the query parameters, body fields and
extra headers that were sent, when it was first and last used, and how often. **Never a value**: not a
path value, not a query value, not a body.

Assistants can also save short notes about an API ("`limit` is at most 100"). You can read and remove
them on the key's page. Other assistants get them marked as untrusted data.

Every call is on **Activity**, with the assistant, the method, the path template and whether it passed.
A call that went out is never folded together with others or dropped from Activity to make room.

## Tools

All five need **Keys** on for the assistant. Details and arguments are in [tools.md](tools.md).

| Tool | What it does |
| --- | --- |
| `keys_list` | The keys you saved: id, name, base URL, what each takes. Never a value |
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
  and the ones some servers take the method or path from (`X-HTTP-Method-Override`, `X-Original-URL`, …).
- **The answer:** the status, the `Content-Type`, `Retry-After`, `Link` and `Location` headers, and the
  body if it is text or JSON, up to the server's text limit (`MAX_CHARS`). A longer answer is cut and
  says so; a binary answer is left out. There is no way to read the rest of a cut answer: ask the API
  for less.
- **The key is taken out of the answer**, also in its base64 form, before the assistant sees it.

## How the key is stored

Encrypted (Fernet: AES-128-CBC with HMAC-SHA256) with a key derived from `ENCRYPTION_KEY` for this one
use, the way Bot RBAC's other features derive theirs. The encrypted record names the person, the key's
id, its host, its base path and the header it is sent in, and every use checks all five, so a saved
record that is copied to another person or another key, or whose host or header is edited in the store,
does not open. The records that say where a key goes and which endpoints pass are [signed](security.md#signed-records).
Removing a key deletes it, its endpoints and its notes.

## Known limits

- **A host that sends the key back in a form Bot RBAC does not recognise** (reversed, hashed, split)
  hands that form to the assistant. Save keys for the API hosts that need them, never for an echo or
  debug service.
- **A found endpoint is a method and a template.** After you lock a key, an assistant can still call a
  found endpoint with any values and any parameters. Limits on parameter names and values are not built
  yet.
- **Which assistant may use which key is all or nothing:** an assistant with Keys on can use every key
  you saved. Connections made with a file list's address (`/mcp/role/…`) never get Keys.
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
| `keys_not_found` | no saved key has that `key_id` | call `keys_list` |
| `keys_host_failed` | the host could not be looked up or reached, or is not public (`reason` says which) | after a timeout, check before repeating a write |
| `keys_unreadable` | the saved key can no longer be opened | tell the human to remove it and add it again |
| `keys_endpoints_full`, `keys_notes_full` | the key holds 200 endpoints or 50 notes | tell the human to remove some |
| `invalid_input` | the method, path, a value or a header is not one Bot RBAC sends | fix it and call again |
