# Operations

A runbook for whoever runs a copy of Bot RBAC: what to watch, what each signal means, and what to do
about it. Setting a copy up is in [self-hosting.md](self-hosting.md); a leak or a misbehaving
assistant is in [incident-response.md](incident-response.md).

Nothing here needs a paid service. The server writes structured lines to its log, keeps a few totals
in its own store, and answers two health checks.

## What to watch

| Signal | Where | Healthy |
| --- | --- | --- |
| Liveness | `GET /health` (alias `/healthz`) | 200 `{"status":"ok"}` |
| Readiness | `GET /health/ready` (alias `/readyz`) | 200 `{"status":"ok"}` |
| Tool calls, refusals, errors, latency | `/admin` → **Operations**, or `/admin/metrics.json` | Errors at 0; refusals low and steady |
| Daily clean-up | `/admin` → **Operations** → Daily clean-up | "Worked", less than a day ago |
| Everything, per request | The log lines below | |

### Health checks

- **`/health`** (and `/healthz`) answers 200 whenever the process is up. It reads nothing. A 503 here
  means the server could not start: `"reason":"misconfigured"` (a setting has a value it cannot use;
  the log names the setting, never its value) or `"reason":"storage_missing"` (on Vercel with no
  database connected).
- **`/health/ready`** (and `/readyz`) also makes one cheap read from the store, and answers 503
  `{"status":"unavailable"}` when the store cannot be reached or does not answer (after 5 seconds on
  Upstash, 10 on Postgres). The answer is reused for 5 seconds, so
  probing it often does not turn into store traffic. A server that could not start answers its
  start-up 503 here too.

Neither body ever holds configuration, counts or error text.

**Uptime monitoring.** Point any uptime monitor at `https://<your-domain>/health/ready`, once a minute
or less often, and alert when it is not 200 twice in a row. That one URL covers the function, its
settings and the store. Once a minute is about 43,000 store reads a month, which fits Upstash's free
plan; a free-tier monitor with a 5-minute interval is enough for a personal copy. Nothing in this
repository signs up for a monitor.

**After a deploy**, run `scripts/site-check https://<your-domain>`. It needs no sign-in and changes nothing:
it checks that the site, its storage and the sign-in address answer, that `/mcp` refuses a missing or made-up
token, and that the dashboard asks a stranger to sign in. For botrbac.com, GitHub Actions runs it after each
production deploy and every 3 hours (`.github/workflows/site-check.yml`); GitHub emails the maintainer when it fails. GitHub turns scheduled runs off after 60 days without activity in the repository, so after a quiet spell check that it is still on under **Actions**.

### Calling the tick

Some things fall due when nobody calls the server: an alarm, a watched file, an event webhook to try again, a wake-up that was held back.
`GET /internal/tick` with `Authorization: Bearer <CRON_SECRET>` does what is due. `botrbac serve` does it every minute by
itself, and the daily clean-up does it too. On Vercel's free plan a cron runs once a day, so point any scheduler that can
send a header at it, once a minute. Two calls at once are safe. It answers 401 without the secret, and
`{"status":"ok"}` with nothing about anyone. What fails in it is logged as `"where":"due:`.

### Request ids

Every answer carries an `X-Request-Id` header, and every log line written while handling that request
carries the same value as `request_id`. An error page (5xx), a failed background action on the
dashboard and an `internal_error` tool result all show it, so a person can quote it and you can search
the log for it.

- On Vercel the id is Vercel's own (`x-vercel-id`), so it is also what the Vercel log viewer shows
  for the request.
- Elsewhere the server makes one (32 hex characters). It is never taken from the caller, so a caller
  cannot choose the id on an audit line or reuse another request's.
- A caller that sends a valid W3C `traceparent` header gets its trace id on the lines of that request
  as `trace_id`, beside the request id.

A header that is not exactly the expected shape is ignored, so nothing a caller sends ends up in a log
line or a response header as written. Python `logging` records also get a `request_id` attribute
(`-` outside a request), which a log format may print with `%(request_id)s`.

### Log lines (schema version 1)

The server writes one JSON object per line to stdout. This schema is **stable**: a field is not
renamed or given a new meaning without `v` going up. Fields may be added, so ignore ones you do not
know.

`event: "http_request"`, one per HTTP request:

| Field | Meaning |
| --- | --- |
| `ts` | UTC time, ISO 8601, milliseconds |
| `v` | schema version, `1` |
| `request_id`, `trace_id` | see above (`trace_id` only when the caller sent a valid `traceparent`) |
| `method` | `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS` or `OTHER` |
| `route` | the route's template from the route table, such as `/requests/{rid}` or `/mcp`; `unmatched` when no route matched. Never the path that was asked for |
| `status` | HTTP status (500 when the request raised before answering) |
| `outcome` | `ok` (under 400), `client_error` (4xx), `unauthenticated` (401), `rate_limited` (429), `error` (5xx), `exception` (raised before answering) |
| `duration_ms` | whole milliseconds, start to end of the answer |
| `store_ops` | store round-trips the request made |
| `upstream`, `upstream_ms`, `upstream_calls` | only when the request called out: `drive`, `notion`, `onedrive`, `twitter`, `gmail`, `google_calendar`, `outlook`, `other` or `mixed`; the time of those calls added up (parallel calls add up to more than the wall-clock time); how many |
| `error_class` | only when the request raised: the exception's class name |

`event: "tool_metric"`, one per MCP tool call (a tool call also writes its `http_request` line, with
the same `request_id`):

| Field | Meaning |
| --- | --- |
| `ts`, `v`, `request_id`, `trace_id` | as above |
| `call` | 1 for the request's first tool call, 2 for the next |
| `tool` | a registered tool's name, or `unknown` for a name no tool has |
| `role` | the connection's role (`viewer`, `editor`, `admin`), or `none` |
| `outcome` | `ok`, `refused_role` (the role may not call this tool), `refused_allowlist` (outside what the person allowed), `refused_other`, `invalid_input`, `not_connected` (the person has not connected the service, or must reconnect), `rate_limited`, `upstream_error` (Google, Notion, Microsoft or X failed), `tool_error` (the tool's own refusal with no code, or arguments that do not fit it), `error` (a bug or an outage here) |
| `duration_ms`, `store_ops` | for this call alone |
| `upstream` | which service the tool works against: `drive`, `notion`, `onedrive`, `twitter`, `gmail`, `google_calendar`, `outlook`, or `none` |
| `upstream_ms`, `upstream_calls` | when the call went out. Drive calls made through the batch and download paths are not timed |
| `error_class` | only with `outcome: "error"`: the exception's class name |

`event: "error"`, one per unexpected exception:

| Field | Meaning |
| --- | --- |
| `ts`, `v`, `request_id`, `trace_id` | as above |
| `where` | a constant from the code: `request` (nothing caught it; the person got a 500), `dashboard`, `sweep:<job>` |
| `error_class` | the exception's class name. Never its message |

The audit lines (`event: "tool_call"`, `"auth"`, `"owner"`; see
[incident-response.md](incident-response.md)) also carry `request_id`.

**What a metric line never holds:** a path, a query string, a header, a tool argument or result, a
file id or name, search text, an email address or its tag, a token, or an exception's message. A
metric line cannot be tied to a person on its own; the audit line with the same `request_id` carries
the account's tag (`actor`) and the ids involved. `tests/test_metrics_lines.py` fails if a file name
or an address reaches one.

### Reading the log on Vercel

Open the project's **Logs** tab and search for text. Each of these is a plain substring of a line:

| To find | Search for |
| --- | --- |
| Everything about one request someone reported | the id they quoted, e.g. `fra1::iad1::k8x2p-…` |
| Tool calls that failed here | `"event":"tool_metric"` and `"outcome":"error"` |
| Requests that raised | `"outcome":"exception"` |
| 5xx answers | `"event":"http_request"` and `"outcome":"error"` |
| Failures at Google, Notion, Microsoft or X | `"outcome":"upstream_error"` |
| Refused bearers (wrong or expired tokens) | `"event":"auth"` and `"reason":"invalid_token"` |
| Who asked without a key (crawlers, directories, an app before it signs in) | `"event":"auth"` and `"reason":"missing_token"`; `agent` is what the caller called itself, `country` where Vercel says it came from |
| Rate limiting | `"outcome":"rate_limited"` |
| A failed clean-up job | `"where":"sweep:` |
| A start-up problem | `misconfigured` |

The same lines from the command line: `vercel logs <deployment-url> --json | grep '"event":"tool_metric"' | jq -c 'select(.outcome != "ok")'`
(the exact flags depend on your CLI version; `vercel logs --help` lists them).

Vercel keeps runtime logs for a limited time that depends on the plan (about an hour on Hobby). To
keep them, add a **log drain**: Vercel → Team Settings → **Drains** → add a drain for this project,
source "runtime logs" (drains are a paid-plan feature). Send it to any log store that accepts JSON
lines. Every query above then works over as long as that store keeps data, and the numeric fields
(`duration_ms`, `store_ops`, `upstream_ms`) can be graphed. Off Vercel, the lines are the server
process's stdout: `uvicorn api.index:app --no-access-log > events.jsonl` or your container platform's log
collector. `botrbac serve` turns uvicorn's own access log off; when you run uvicorn yourself, pass
`--no-access-log`, because that log writes each request's full path and query string (sign-in codes,
attachment download links) and the caller's address. The server's `http_request` line already records
each request, with the route's template instead of the path.

### The Operations numbers

Logs on a free plan are gone within the hour, so the server also keeps a few totals in its own
store. They are numbers under fixed names, per UTC hour, kept for 8 days: tool calls by outcome class
and latency bucket (100 ms, 300 ms, 1 s, 3 s, 10 s, over), 5xx and 429 answers, and the time, result,
duration and job names of the last clean-up run. No account, tool name, file or path is counted.

- **`/admin` → Operations** shows the last 24 hours. Only `OWNER_EMAIL` can open `/admin`.
- **`/admin/metrics.json`** returns the same as JSON, behind the same check: signed out you are sent
  to sign in, signed in as anyone else it is a 404. `?hours=` takes 1 to 168. Percentiles are given as
  a bucket: `{"le_ms": 300}` means "at or under 300 ms", `{"gt_ms": 10000}` "over 10 s".
- **`/internal/metrics`** is for a scraper, in Prometheus text format. It exists only when
  `METRICS_TOKEN` is set to 32 or more characters (`openssl rand -hex 32`); send it as
  `Authorization: Bearer <token>`. The values are gauges: totals over the window (`?hours=`, default
  24), not ever-growing counters. The text is reused for 15 seconds per instance.

What it costs: a request that ran a tool call makes one extra store write (an atomic increment, after
the answer has been sent). A request that ended 429 or 5xx without a tool call makes one too, but at
most 30 a minute per instance, so a flood of bad requests cannot run up the store bill through the
counters; past that they are only in the log. Every other request writes and reads nothing. Set
`METRICS_COUNTERS=0` to turn the store counters off; the log lines stay.

Because of that budget, the 5xx and 429 totals are a floor during a flood, and a request with several
tool calls counts its first one. The log has every one.

## Signals worth an alert, and what to do

| Signal | What it means | What to do |
| --- | --- | --- |
| `/health/ready` is 503, `/health` is 200 | The store cannot be reached, or did not answer in time. Tool calls and pages fail; nothing is served from memory | Check the store's status page and the integration's variables in Vercel. Upstash free plan: check whether the monthly command or bandwidth limit was hit. Nothing is lost; it recovers when the store answers |
| `/health` is 503 `misconfigured` | A setting has a value the server cannot use. Usually right after a change | Search the log for `misconfigured`: it names the setting. Fix it and redeploy, or roll back (below) |
| `/health` is 503 `storage_missing` | The database was disconnected from the Vercel project | Reconnect it under **Storage** and redeploy |
| Tool calls **Failed on this server** above 0 (`outcome: "error"`) | A bug, or the store failing mid-call | Search for `"outcome":"error"`, take the `request_id`, and find the traceback with the same id. `error_class` says what kind. Report a bug as in [CONTRIBUTING.md](../CONTRIBUTING.md), without the log's ids |
| `"outcome":"exception"` or 5xx on pages | A page raised. The person saw "Something went wrong" with a reference | Same: search for the reference they quote |
| **Failed at Google, Notion, Microsoft or X** rising (`upstream_error`) | That service is failing or throttling | Check its status page. Nothing to fix here; calls are marked retryable. If only one person is affected, they reconnect that service on Connections |
| `not_connected` for everyone at once | The OAuth client was changed, disabled or its secret rotated at the provider | Check the client in Google Cloud (or Notion, Microsoft, X) and the matching variables |
| **Rate limited** rising | One assistant is looping, or someone is sending bad tokens | `"event":"auth"` lines with `"reason":"invalid_token"` mean bad tokens (already limited per address; `agent` and `country` say who claims to be sending them). `missing_token` lines are apps, crawlers and directories asking where to sign in, and are never limited. Otherwise find the app on Activity ("made so many calls this hour") and disconnect it if it is not yours to explain |
| Refusals jump (`refused_role`, `refused_allowlist`) | An assistant is asking for things it may not have. Some is normal: it is how access requests start | If it is sudden and from one app, treat it as [an assistant misbehaving](incident-response.md#1-stop-access-minutes) |
| Daily clean-up **Failed**, or last run more than a day ago | A clean-up job raised, or the cron is not reaching `/internal/sweep` | Failed: search for `"where":"sweep:`. Not running: `CRON_SECRET` is unset or shorter than 16 characters (the log says so at start-up), or the cron is paused in Vercel → Settings → Cron Jobs. Clean-up also happens during ordinary requests, so nothing breaks at once |
| Time per call drifting up | Usually Drive: a cold scope check walks the folder chain | Compare `upstream_ms` with `duration_ms`. If the time is upstream, see [Limits](architecture.md#limits) |

## Capacity and limits

Where the design stops scaling, in order, is in
[architecture.md → Limits](architecture.md#limits). In practice the first ceilings on free tiers are
Google's per-user Drive quota, the store's monthly command allowance (a tool call is about ten
round-trips, eleven with the Operations counter), and Vercel's function limits (a 4.5 MB request body
and the 120-second `maxDuration` in `vercel.json`). `store_ops` on each line shows what a request cost
the store.

## Back up and restore the store

Everything the server keeps is in one store, under the key prefix `sdm:` (Redis) or in three tables,
`sdm_kv`, `sdm_hash` and `sdm_list` (Postgres). File contents are not in it, except files paired
people sent each other, which are held for a day or so and expire.

- **Postgres:** `pg_dump --table='sdm_*' "$DATABASE_URL" > botrbac.sql`, and `psql "$DATABASE_URL" <
  botrbac.sql` into an empty database to restore. Neon also keeps its own point-in-time history.
- **Upstash Redis:** use the backup or export in the Upstash console (what is offered depends on the
  plan), or copy the `sdm:*` keys with any Redis client.
- **Moving from Redis to Postgres** is built in: with both configured, the Redis data is copied to
  Postgres once and Postgres is used from then on ([settings.md](settings.md#reference-all-environment-variables)).
  The copy runs only into a Postgres that holds none of the admin's records yet, and once it is done it
  marks Redis as moved, so it never runs again, even if someone deletes the flag in Postgres. **Remove the
  Redis variables (`KV_REST_API_*` / `UPSTASH_REDIS_REST_*`) once the move is done**, and disconnect the
  Upstash integration on Vercel so it does not set them again: until then every cold start logs a warning
  and reads Redis once. Because of that mark, pointing the same Redis at a new, empty Postgres later
  copies nothing: to move into a second database on purpose, delete the key
  `sdm:meta:moved_to_postgres` (and `sdm:meta:redis_admin_import_started`, if present) from Redis first.

Three things to know before you rely on a backup:

1. **A backup is only readable with the `ENCRYPTION_KEY` it was written under.** Stored sign-ins are
   encrypted with it and access records are signed with it. Keep the key somewhere other than the
   backup: together they are everything needed to act as your users.
2. **A backup holds people's encrypted tokens.** Store it as carefully as the live store.
3. **Restoring an old backup brings back old state**: an app someone disconnected since then is
   connected again until its tokens end, and a pairing they ended is back. After a restore, tell
   people to check Connections and Sharing. [security.md](security.md) ("What signing does not stop")
   has the detail.

Losing the store without a backup loses allowlists, connections and pairings, not files: everyone
signs in, connects and allows again.

## Rotating secrets

The table of every secret, when to rotate it and what that costs is in
[incident-response.md → Rotate secrets](incident-response.md#3-rotate-secrets-operator). The two
that need care:

- **`ENCRYPTION_KEY`**: never change it on its own. With the old key in `ENCRYPTION_KEY_PREVIOUS`
  everything keeps working while the stored records are written again
  ([the steps](incident-response.md#replace-encryption_key)).
- **`GOOGLE_OAUTH_CLIENT_SECRET`**: create a second secret on the same client in Google Cloud
  Console, put it in Vercel, redeploy, check sign-in works, then delete the old secret. Stored Drive
  sign-ins keep working because the client id did not change.

`METRICS_TOKEN` and `CRON_SECRET` can be changed at any time: set the new value and redeploy (and
give a scraper the new one).

## Upgrade and roll back

**Which version to run.** `main` gets every change as it lands (botrbac.com runs it). For a team, run a
release instead: releases are tags (`v0.5.0`, …) listed on the repository's **Releases** page, each with
its notes from [CHANGELOG.md](../CHANGELOG.md). To hear about new ones, choose **Watch → Custom →
Releases** on GitHub. To move your fork to a release rather than to the latest `main`:

```bash
git fetch https://github.com/parthit/botrbac --tags
git merge v0.5.0        # the release you chose
git push                # Vercel deploys it
```

Below 1.0 a release can change things you rely on; such changes are called out under **Changed** or
**Removed** in its notes, and anything you must do yourself is under
**Upgrading** at the top of its section.

- **Before upgrading:** note the commit you run (Vercel → **Deployments**: the production deployment
  shows its commit; on your computer, `git log -1 --oneline` in the checkout, or `botrbac --version`
  for an installed package), read [CHANGELOG.md](../CHANGELOG.md) from that commit forward, and look for "Upgrade note" sections in [self-hosting.md](self-hosting.md).
- **Upgrade:** bring your fork up to date with this repository. On GitHub, open your fork and click
  **Sync fork → Update branch**; from a terminal, `git pull https://github.com/parthit/botrbac main`
  and push. Vercel deploys on push when the project is connected to your fork (**Settings → Git**);
  if it is not, run `vercel deploy --prod` in the checkout. Then open `/health/ready` (it should say `{"status":"ok"}`), sign
  in, and ask an assistant to list its allowed files.
- **Roll back:** in Vercel → **Deployments**, open the last good deployment → **⋯ → Promote to
  Production** (or Instant Rollback). Environment variables are not rolled back with it.
- **What a rollback cannot undo:** data written by the newer version stays in the store. Do not roll
  back to a version from before records were signed ([security.md](security.md)), and do not expect a
  rollback to undo the tie between an address and its Google account
  ([self-hosting.md](self-hosting.md#upgrade-note-addresses-are-tied-to-google-accounts)).
- **To a version without handoffs** (0.5.0 or older): it does not know [limits](limits.md), so they no longer stop
  anyone, and what an assistant's limit was may be forgotten when you come back. Take away access that rested on a limit
  first. Stop open handoffs and shared task lists too: nobody can reach their files there, and they go on where they were
  if you come back in time. A Terminal role with `event/` lines still works for tools, but can't be saved until those
  lines are gone.
- Off Vercel: `git pull && uv sync --no-dev`, then restart the server process.

## Tell people about a problem

- **`/admin` → Notice to everyone** puts a short message on every signed-in person's Overview and on
  `/status`. Use it for an outage at a service, planned work or an incident
  ([what to write](incident-response.md#4-tell-people)).
- **`/status`** is public and needs no sign-in: whether the site and its storage answer, the notice, and the
  version. It is live, not a history, and it goes down with the site. If people depend on your copy, point an
  outside monitor at `/health/ready` as well ([above](#health-checks)).

## If you stop running it

One person usually holds every key to a copy. If other people use it, settle this before you are away, ill or
done with it.

**Someone else can take over.** Name one person and check with them, once a year:

- [ ] They know they are the one, and where this page is.
- [ ] They can open the **hosting project** (Vercel team member, or a login to the server) and the **database**.
- [ ] They can open the **Google Cloud project** (added as an owner under IAM), and the Notion, Microsoft and X
      developer apps if you use them.
- [ ] They can reach the **domain** and the mailbox in `CONTACT_EMAIL`.
- [ ] They can get **`ENCRYPTION_KEY`** without you. Keep a copy outside the hosting project: a shared password
      manager vault, or a sealed envelope. Without it the database and every backup are unreadable. With it and
      the database one can act as your users, so give it to nobody who does not need it, and do not keep it
      beside the backups.
- [ ] They have opened a [backup](#back-up-and-restore-the-store) once, in an empty copy, with that key.

**Handing over.** The new person sets `OWNER_EMAIL` to their address and redeploys. The admin's own records
(lists, assistants, connected services, Vault) go with the setting, so before that you use **Settings →
Delete my account**. Then [replace `ENCRYPTION_KEY`](incident-response.md#replace-encryption_key) and the other
secrets you knew, and take yourself out of the projects above.

**Closing it.** Post a notice with the date, at least two weeks ahead if you can. Point people to **Settings →
Download (JSON)** and **Delete my account**. On the day: delete the OAuth clients (every stored sign-in stops
working), then the database, its backups and the deployment. Leave the domain registered for a while, so
nobody else can pick up the address people connected their assistants to.

## The hosted instance (botrbac.com)

- **One person runs it.** There is no on-call rota, support desk or SLA. It runs the `main` branch, on the
  free tiers of its hosting and database providers, whose limits are its limits.
- **What it holds about you** is in the privacy policy at `/privacy`, and in
  [data and permissions at a glance](security.md#data-and-permissions-at-a-glance).
- **If the site shuts down** or stops answering, you do not need it to cut it off. Remove its access at each service, which
  makes every token it holds for you useless (the services rename these menus now and then; look
  for "connected apps" or "third-party access"):
  - **Google** (Drive, Gmail and Google Calendar): [myaccount.google.com/permissions](https://myaccount.google.com/permissions) →
    Bot RBAC → **Delete all connections**.
  - **Notion:** Settings → **Connections** → Bot RBAC → **Disconnect**.
  - **Microsoft** (OneDrive and Outlook)**:** personal accounts at
    [account.live.com/consent/Manage](https://account.live.com/consent/Manage); work or school
    accounts at [myapps.microsoft.com](https://myapps.microsoft.com) → the app → **Remove**.
  - **X:** Settings → Security and account access → **Apps and sessions** → Connected apps →
    Bot RBAC → **Revoke app permissions**.

  Your files stay where they were: the site never held them.
- **While it is up**, the dashboard does the same more thoroughly: **Connections → Services →
  Disconnect** revokes and deletes each token, and **Disconnect all assistants** ends every app.
- **If you depend on it, run your own copy.** It is the same code, your own keys and your own store:
  [self-hosting.md](self-hosting.md).
