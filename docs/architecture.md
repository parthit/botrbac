# Architecture

How Bot RBAC is put together, why, and where its limits are. Security rules are in
[security.md](security.md); implementation notes are in [development.md](development.md).

## The problem

An assistant connected to Google Drive can usually reach the whole Drive. Bot RBAC is a proxy that
speaks MCP on one side and the Drive API on the other, and refuses every call that is not for a file
the person allowed. Two things follow from that:

- **It must fail closed.** If it cannot tell whether a file is allowed, the answer is no.
- **The part that decides access must stay small enough to read.** The repository is not small:
  it also holds the dashboard, the other connections, sharing, the Terminal CLI and a sandbox. What
  a reviewer has to trust is narrower. Every tool call passes the role check (`policy.py`), the
  allowlist check (`scope.py`, called from `service.py`) and the signed records they read
  (`store/`), and every caller is identified by `auth.py` and the OAuth server (`mcp_oauth.py`).
  The rest sits behind those. One function, one store, no background workers.

## System

```mermaid
flowchart LR
    A[Assistant<br/>Claude, ChatGPT, Grok, Cursor] -->|HTTPS, bearer token| CDN
    B[Browser<br/>dashboard] -->|HTTPS, session cookie| CDN
    T[botrbac CLI<br/>on a laptop] -->|HTTPS, terminal token| CDN
    CR[Vercel cron<br/>daily] -->|CRON_SECRET| CDN

    subgraph Vercel
      CDN[CDN<br/>caches versioned CSS/JS and fonts]
      CDN --> PY[api/index.py<br/>one Python function, ASGI]
      PY -->|HMAC-signed request| SIGN[api/blob-sign.mjs<br/>signs Blob URLs]
    end

    PY --> KV[(Upstash Redis<br/>or Postgres)]
    PY --> BLOB[(Vercel Blob<br/>held files, optional)]
    PY -->|as the person, drive.file scope| G[Google Drive API]
    PY -.optional.-> N[Notion API]
    PY -.optional.-> M["Microsoft Graph (OneDrive, Outlook)"]
    PY -.optional.-> X[X API]
    PY -.optional.-> GM[Gmail API]
    B -.pieces of a held file, sealed.-> BLOB
```

Everything is one ASGI app (`server.build_app`). `vercel.json` rewrites every path except the Blob
signer to it. The app is stateless: any instance can serve any request, and all state is in the store.

### Why one function

| Choice | Reason | Cost |
|---|---|---|
| One Python function for MCP, OAuth and the dashboard | One deploy, one set of secrets, one place the allowlist is checked. Fits Vercel's free plan | Cold starts import everything; no independent scaling of the dashboard |
| Connection pools for Notion, Graph, X and Gmail are built on first use | A cold start that calls none of them does not build a TLS context for each (about 0.1 s) | The first call to each service pays for its own |
| A second, tiny Node function | Vercel's Blob client-token signing exists only in the Node SDK. It holds no logic: it checks an HMAC from the Python app and signs a URL | Two runtimes to keep patched (dependabot covers both) |
| Stateless MCP (JSON responses, a session manager per request) | Serverless runtimes may skip ASGI lifespan, and nothing needs a stream. Any instance can answer | No server-initiated messages; assistants poll (`check_messages`) or are woken by a webhook |
| A key-value store, not a relational schema | The data is small, per person, and read by key. Redis and Postgres both implement the same small interface (strings, hashes, lists, counters), so a self-hoster picks either | No joins or ad-hoc queries; listing "all users" is an index hash, not a scan |
| No queue or worker | Every job is short. Clean-up runs inside requests and from one daily cron | A job that outlives a request cannot exist; uploads are capped to fit. The optional email about a new access request is sent inside the tool call that filed it |

## A tool call, step by step

`POST /mcp` with `{"method":"tools/call","params":{"name":"read_file",...}}`:

```mermaid
sequenceDiagram
    participant A as Assistant
    participant MW as Middleware<br/>(auth.py, ratelimit.py,<br/>agent_roles.py)
    participant P as policy.require<br/>(policy.py)
    participant S as DriveService<br/>(service.py)
    participant G as ScopeGuard<br/>(scope.py)
    participant D as Google Drive
    A->>MW: POST /mcp, Bearer token
    MW->>MW: resolve token to principal, count the call,<br/>narrow to a file list on /mcp/role/…
    MW->>P: tools/call read_file
    P->>P: role allows read_file? (writes the audit row either way)
    P->>S: read_file(file_id)
    S->>G: is file_id in scope?
    G->>D: file metadata, then parents
    G-->>S: allowed, or access_required + approval link
    S->>D: content (only if allowed), as the person
    S-->>A: text, capped and marked untrusted
```

1. **`SecurityHeadersMiddleware`** adds CSP, nosniff, no-store and HSTS to whatever comes back.
2. **`AuthFailureLimitApp`** turns an address away once it has sent too many refused bearers.
3. **`BearerAuthMiddleware`** resolves the token: a static `API_TOKENS` entry (constant-time hash
   compare) or an OAuth access token (looked up by SHA-256; the store never holds the token). It sets
   three context variables: the principal (role, app), the actor (whose Drive), and the guest (set
   when a paired person's assistant is reading someone else's shared items).
4. **`RateLimitApp`** counts the call per connection in a fixed window (300 a minute by default).
5. **`AgentRoleMiddleware`** (agent_roles.py): on `/mcp/role/<slug>` it loads that file list from the
   caller's own account and narrows the call to it, and it refuses a connection used at an address it
   was not approved for. On plain `/mcp` it passes the call on.
6. **`StatelessMCPEndpoint`** runs the MCP server for this one request. It answers clients on the 2026-07-28
   protocol and on every older one the same way.
7. **`policy.require("read_file")`** checks the role and the assistant's [hours](hours.md), counts the call on its [limit](limits.md), writes the audit row whatever happens, and maps
   errors. Registration refuses any tool that is not wrapped this way for its own name
   (`ScopedMCP.add_tool`), so there is no tool this step does not cover.
8. **`DriveService`** asks **`ScopeGuard`** whether the file is in scope. The guard fetches the file's
   metadata fresh, walks its parents breadth-first (capped in depth and lookups, cycle-safe) and
   allows it only if it or an ancestor is on the allowlist. Out of scope becomes an
   `access_required` error with an approval link.
9. Only then is the content fetched from Drive, as the person, and capped (`MAX_BYTES`, `MAX_CHARS`).
   PDF and Office files are parsed in a child process with memory, CPU and time limits.

Blocking work (the Google client, the store) runs in worker threads; context variables are copied in.

## Where the code is

The server, `src/botrbac_server/`. Files at the top level are the core; each optional feature
is a package of its own, and its `__init__.py` says what it is, its tier and its docs page.

A few runtime names still come from the project's first name, "scoped-drive": the bearer realm and the `sdm:`
prefix on store keys. They are kept on purpose: renaming the prefix would change every stored key, for no gain
to anyone using it. The server's import package was `scoped_drive_mcp` up to 0.5.0.

```
api/index.py ──▶ server.py            build_app(): the one place everything is wired together

Core
  auth.py, ratelimit.py, mcp_oauth.py      who is calling (oauth_records.py, oauth_keys.py:
                                           what the OAuth server stores, and where)
  policy.py                                roles: which tools a caller may use
  tools/        one module per group of MCP tools; each tool wrapped by policy.require
    └─ service.py ─▶ scope.py ─▶ drive_client.py     allowlist check, then Google Drive
  extract.py    text from PDF and Office files (extract_*.py, in a child: extract_worker.py)
  dashboard.py  session, CSRF and error wrappers, route table
    ├─ rendering.py, security_headers.py, static_assets.py, public_site.py
    └─ pages/   one module per group of pages
  ops.py        readiness and scheduled clean-up
  observability.py, metrics.py   request ids, metric log lines, store counters
  audit.py      the audit log: one JSON line per decision, optionally mirrored to the store
  config.py     Settings, read from environment variables only
  serve.py, envfile.py           botrbac serve: run it on this computer, and its .env file
  errors.py     one place for unexpected errors
  access.py, notify.py           access requests (and their email) when the allowlist refuses
  grants.py, agent_roles.py      allowing and removing files; named roles (file lists)
  oauth.py, connections.py       Google sign-in; the services a person can connect
  uploads.py, paging.py          chunked uploads; page tokens for list and search tools
  untrusted.py  wraps text from files, pages and messages as data, in markers with a random id; cleans names
  inbox.py, humanize.py, dashboard_context.py, site_pages.py, peer_request_pages.py
                what the dashboard pages are built from
  httppool.py, request_memo.py, bodylimit.py   connection pools, per-request memo, body cap
  wag.py, wake.py, webpush.py, attachment_route.py
                signed agent grants, waking assistants, browser push, attachment links
  store/        backends ─ wrappers (prefix, signing, per-person) ─ records
                page_reads.py: one read per key while a dashboard page is built

Optional features, each offered only when it is configured
  notion/       Beta           Notion pages and databases            docs/notion.md
  onedrive/     Beta           OneDrive files and folders            docs/onedrive.md
  terminal/     Beta           the server side of the botrbac CLI    docs/terminal.md
  external.py, drops.py, drop_storage.py, peer_requests.py, shared_sources.py
                Beta           sharing and sending files to people   docs/sharing.md
  events/       Experimental   MCP Events: the log, polls, webhooks    docs/events.md
                               and the tick for what falls due
  bridge/       Beta / Experimental
                               pairing (Beta); the mailbox and plans between your own
                               assistants (Experimental)             docs/sharing.md
  twitter/      Experimental   X (Twitter)                           docs/twitter.md
  gmail/        Experimental   Gmail, read-only                      docs/gmail.md
  google_calendar/ Experimental Google Calendar, reading and adding  docs/google-calendar.md
  outlook/      Experimental   Outlook email and calendar            docs/outlook.md
  apikeys/      Experimental   Keys: calling APIs with saved keys    docs/keys.md
  item_vault.py Experimental   the Vault: stored items, read by asking docs/vault.md
```

A connection package holds `service.py` (the allowlist and what each tool returns) and
`client.py` (the provider's API). Its tools stay in `tools/` and its pages in `pages/`, with the
other tools and pages.

The CLI, `src/botrbac_cli/` (Beta, [terminal.md](terminal.md)):

```
main.py        the botrbac command
  check.py, protect.py, shellcmd.py, policy.py, patterns.py   the hook: is this tool call allowed
  gateway.py, hooks.py, agents.py, coverage.py, genuine.py     wiring agents and MCP servers
  queue.py, chain.py, sync.py, signing.py, sealing.py          the signed audit log
  repeats.py                                                   a call that keeps failing: counted, stopped when asked
  versions.py                                                  is this botrbac an older release than the site's
  tabguard.py, chrome.py                                       Tab Guard's link to the role; Chrome policy
  tab_guard_extension/  Experimental   the Tab Guard Chrome extension (sw.js, rules.js, popup, blocked page)
                                                               docs/tab-guard.md
  sandbox/     Experimental   the sandbox VM (botrbac vm)       docs/sandbox-vm.md
```

Dependencies point down and to the right: tools and pages call services, services call the store
and the Drive client, and nothing below `server.py` imports it. The CLI never imports the server,
and nothing in the CLI imports `sandbox/` except `main.py`.

## Data model

All keys sit under `sdm:`. One person's records sit under `sdm:u:<email>:`; the admin's sit at the
root for historical reasons. `ActorStore` adds the prefix from the actor context variable, so code
that handles one person's data cannot name another's.

| Records | Key (below the prefix) | Notes |
|---|---|---|
| Allowlist, Sharing list, Notion, OneDrive and X lists | `allowlist`, `ext_allowlist`, … (hashes) | **Signed.** Field is the file id |
| Stored sign-ins | `vault:*` | Fernet-encrypted with `ENCRYPTION_KEY`; the record names its account |
| Connected apps | `oauth:grants`, `oauth:at:<hash>`, `oauth:rt:<hash>`, `oauth:code:<hash>`, `oauth:of:<email>` (which connections to show a person; what revokes, erases or counts reads `oauth:grants` itself), `oauth:endedall:<email>` (the last Disconnect all, for 30 days) | **Signed.** Tokens stored as SHA-256 only, each with a TTL |
| Access requests | `req:<id>`, pending index | TTL; deduplicated per app and file |
| Questions between people | `bridge:ask:*` and `bridge:asks:<email>` lists | **Signed**, words **encrypted**; at most 16 days ([Ask](sharing.md#ask)) |
| Pairings and mail | `bridge:link:*`, `bridge:msg:*`, inbox lists | **Signed** links; mail expires after 14 days |
| Events | `events:log` (list, newest first, 1,000 kept, 7 days), `events:seen`, `events:subs`, `events:once:<id>`; `events:people` at the root | Ids and times only. **Signed** subscriptions; webhook secrets encrypted for their address |
| Activity | `activity` (list, newest first, 500 kept) | Names and ids, never contents |
| Vault | `items:index` (hash), `items:value:<id>`, `items:log`, `items:log:other` | **Signed** facts; values encrypted with a key derived for the Vault alone. Not the `vault:*` sign-ins above ([vault.md](vault.md#how-a-value-is-stored)) |
| Organizations | `org:rec:<org>`, `org:of:<email>`, `org:term:<terminal>`, `oauth:org:<connection>` | **Signed.** One record holds a whole tree ([organizations.md](organizations.md)) |
| Organizations: activity | `org:log:*`, `org:kept:*`, `org:denied:*`, `org:computer:*`, `org:views:*`, `org:exports:*`, `org:seen:<org>`, `org:dropped:<org>`, `org:notes:<email>` | At most 90 days. Item ids as a code, names **encrypted** and only while shown |
| Terminal | `term:*` | **Signed.** Roles, terminals, tokens, revoked sessions |
| Rate limits, idempotency marks, upload pieces | `rl:*`, `once:*`, `upload:*` | TTL only |

**Signed** means the value carries an HMAC over its key, field and value, keyed from
`ENCRYPTION_KEY`. Someone who can write to the store but does not hold that key cannot add an
allowlist entry, mint a token record, or move a record to another person. A record that fails the
check reads as missing, and missing never means allowed.

The store interface (`store.KeyValueStore`, in `store/backends.py`) has three backends:
`MemoryStore` (tests, local), `RedisStore` (Upstash REST) and `PostgresStore`. `tests/test_store_backends.py` runs one contract
against all three, with real servers in CI.

## Consistency and caching

There are three caches, all per instance, all small on purpose. Two bear on access; the third only
on what the Files pages show:

| Cache | TTL | What a stale entry can do |
|---|---|---|
| The allowlist | 2 s | A revoked file stays readable for up to 2 s on another instance |
| Drive ancestry (which folder a file is in) | 60 s | Files in a subfolder that was **moved out** of an allowed folder stay readable for up to 60 s. A file moved on its own is refused on the next call |
| Folder names and parents on the Files pages (`FolderMemo`, one per signed-in person and connection) | 60 s (`SCOPE_CACHE_TTL`) | A folder **renamed or moved in Drive** shows its old name or place on Files for up to 60 s. Nothing is allowed or refused from it |

The file's own metadata is never cached, and there is no cache for tokens, roles or pairings:
disconnecting an app or turning a pairing off takes effect on the next call. The Files pages'
memo keeps only folders Drive returned, never "not visible", so an item shows up the moment it is
picked.

One dashboard page reads each store key once (`store/page_reads.py`). A page asks for the same record
in several places (the allowlist for the list and for a count, the connected apps for the page and for
their names, a person's pairings for a badge and for the summary); while a GET page of a signed-in
person is built, the second and later reads are answered from what the store said the first time.
What is kept is the store's raw answer, so signatures, expiry and tenancy are still checked on every
read, a change the page makes itself drops the key it changed, and nothing lasts past the page. It
is on for those pages only: `/mcp`, the OAuth endpoints and form posts read the store every time, so no
assistant's access check goes through it. A page therefore shows the store as it was at one moment
within the time it took to build. The pages with the most reads (Overview, Connections, Activity,
Inbox) also start them together, beside the menu badges (`warm` in `pages/common.py`), instead of one
after another. `tests/test_page_reads.py` pins this.

No store call is made on the event loop: each is a network round trip, and one made there holds up
every other request the instance is serving. An Activity row is written from a worker thread and
awaited before the answer goes out, so it is recorded even when the client has gone away or the
instance is frozen after answering. The `memstore` test fixture fails any test in which a store call
ran on the loop, and `tests/test_event_loop.py` sends every form through it.

The public pages that read the same for everyone (the guides under `/docs`, `/faq`, `/about`,
`/privacy`, `/terms`, `robots.txt`, `llms.txt`) are sent with `s-maxage=300, stale-while-revalidate`
when the request carries no session cookie, so the CDN in front of the app answers them without
starting the function. Those answers are built without reading the session: reading it makes the
session middleware add `Vary: Cookie`, and the CDN keeps nothing that varies by cookie. The CDN's cache does not look at cookies, so while it holds a guide a signed-in person
gets that copy too (the public header, not their dashboard menu). `/`, `/login` and every dashboard
page stay `no-store`.

The dashboard asks Drive for several items in one request where it can (Drive's batch endpoint:
the folders above the rows on Files, the entries on the Allowed tab, the items of one pick), and
every response carries a `Server-Timing` header with the time the app took. A page that takes over
a second is logged as `slow page` with its path.

Lookups on one page that need nothing from each other go out together: a OneDrive folder is listed
while it is looked up, a tab's allowlist is read while Notion, Graph or X answers, the Allowed tab's
count is read beside the menu badges, and Files reads pairings while Drive lists. Each page reads the
person's stored connection once and hands it to the service call. Calls to Notion, Microsoft Graph
and X share one pool of open connections per service across requests (`httppool.py`): the pool holds
connections, never tokens, which each call's own client sends. It reads `HTTPS_PROXY`, `HTTP_PROXY`,
`ALL_PROXY` and `NO_PROXY` itself (httpx skips them for a client given a transport), so a deployment
behind an egress proxy still sends these calls through it. Access checks are not shared this
way: the pairing, scope and role checks still run where they always did.
`tests/test_service_page_speed.py` pins these.

Counters (`incr`), claims (`set_if_absent`), single-use codes (`getdel`) and compare-and-swap are
atomic on every backend (Lua on Redis, single statements or a transaction on Postgres). Where two store writes must
both happen, the code orders them so that a crash in between leaves less access, not more: a revoke
removes the allowlist entry before it touches Drive, and a marker closes the race between a revoke
and a token being issued.

Every store call is a network round trip, and every `/mcp` request makes several before the tool
runs, so the two busiest paths are batched. `read_many` returns several strings and hash fields in
one round trip (signatures are checked exactly as for single reads): checking a bearer token reads
the grant and its role, name and switches that way. `log_row` writes an Activity row together with
its once-an-hour check and its row budgets in one step. `log_rows` stores a Terminal upload the same
way: event ids, rows and chain state together, so a batch cut short can be sent again and loses
nothing. Each is one Lua script on Redis and one statement on Postgres. `tests/test_round_trips.py` pins how many round trips a request makes.

## When something fails

| Failure | Result |
|---|---|
| Store unreachable, or it does not answer (Upstash 5 s, Postgres 10 s) | Tool calls and pages fail (the allowlist cannot be read). `/health/ready` answers 503; `/health` stays 200. The rate limiter alone fails open: it guards load, not access |
| Google unreachable or the token revoked | The tool returns an error; the dashboard says Drive failed (502). Nothing is served from cache. Each request waits up to 30 s and is tried three times, except one that makes a new file: that is sent again only when Google answered that it did not do it |
| Record tampered with in the store | Reads as missing; the call is refused |
| A document that tries to exhaust the parser | The child process hits its memory, CPU or time limit and is killed; the tool returns no text |
| Misconfiguration at start | A 503 app that logs the setting names. On Vercel with no store configured it refuses to serve instead of using per-instance memory |
| Clean-up job fails | Reported, the other jobs still run, the cron run is marked failed and `/admin` → Operations shows it. Nothing depends on clean-up for correctness |
| An exception nothing caught | A plain 500 that names the request id; one `error` log line with the id and the exception's class. The Operations counters and log lines never fail a request: a counter that cannot be written is logged and dropped |

## Limits

Sized for a personal or small-team deployment on free tiers. Where it stops scaling, in order:

1. **Drive lookups per call.** A cold scope check costs one metadata read plus up to one per
   ancestor. Listing the top level with many allowed items reads each one. Google's per-user quota
   is the first ceiling a heavy user meets.
2. **Store round-trips per call.** About ten for a tool call (token, grant, rate limit, allowlist,
   activity), plus one counter written after the answer is sent ([operations.md](operations.md#the-operations-numbers);
   `METRICS_COUNTERS=0` removes it). Upstash REST is one HTTPS request each; Postgres reuses a
   connection for them. Each request's log line says how many it made (`store_ops`).
3. **Activity is one list per person**, capped at 500. It is a recent-history view, not an audit
   archive. For retention, drain the JSON audit lines from the function's logs.
4. **Fixed-window rate limits** allow up to twice the limit across a window boundary.
5. **Mailbox index lists** (`bridge:linkmsgs:*`) drop the ids of expired messages from their old end
   as new messages are sent (up to 20 with each send), so a list holds about 14 days of ids. A pairing
   that goes quiet keeps its last ids until its next message or until it is purged.

## Known debt

Written down so it is a decision, not a surprise.

- **`Mailbox` is one class in six files.** `bridge/` splits it into pairing, mail, working together
  (`collab.py`: requests, presence, the shared board), plans (`plans.py`), checkouts (`holds.py`) and webhooks
  as mixins, with what each needs from the others declared. That made it reviewable without
  changing how anything calls it, but mixins are a step, not the end: the webhook part needs only
  the store and the wake settings (bar one report), and should become its own object that
  `Mailbox` holds.
- **The largest modules left** are single classes: `mcp_oauth.py` (the OAuth server),
  `onedrive/service.py`, `service.py` and the like. Each does one job, and none splits by moving code:
  cutting a class up means mixins or new objects, which is a design change (see `Mailbox` above).
  The modules that had seams were split along them. `mcp_oauth.py` keeps the `McpOAuth` class; its
  records and errors are in `oauth_records.py` and its store keys in `oauth_keys.py`. `dashboard.py` keeps the session, CSRF and
  error wrappers and the route table (`build_dashboard` is one long function on purpose, so every
  route's checks are read in one place), with the rest in `dashboard_context.py`, `rendering.py`,
  `security_headers.py`, `static_assets.py` and `public_site.py`. `extract.py` chooses the parser;
  the parsers are in `extract_pdf.py`, `extract_ooxml.py` and `extract_legacy.py` over the shared
  budget in `extract_budget.py`, and each work allowance is defined only in the module that reads
  it. The store has a module per backend.
- **`replace` is not in the store interface.** `swap`, `getdel` and `replace_list` are part of
  `KeyValueStore`, and every backend and wrapper has them. `replace` (a compare-and-set that checks and
  signs) exists only on `SignedStore` and is still reached with `getattr`; without `ENCRYPTION_KEY`
  (static-token deployments only) callers use the plain `swap`, so pairing updates are a
  compare-and-set there too.
- **A refresh whose answer is lost ends the connection.** One compare-and-swap on the grant spends the
  old refresh token (`_rotate` in `mcp_oauth.py`), so a store that fails before it costs nothing and the
  app can send the token again. Once it is done, the old token counts as used whatever happened to the
  answer: a copy cannot be told from a retry. It fails closed; the person reconnects the app.
- **"Read only" apps can use the mailbox** (`send_message`, `reply`, `set_webhook`, `write_board`). Those change
  state. Moving them to the edit role is a product decision. What they can set off is limited instead: a
  message from an assistant that may do less than its reader is handled as a question for the person
  (`bridge/common.py`, both levels read from the grants), and `set_webhook` to a new address waits for
  approval once there has been one.
- **Terminal's enforcement is on the person's own computer.** A person who edits the cached policy
  and its signature key can widen their own role ([security.md](security.md) says so). It limits
  agents, not the human who owns the machine.
