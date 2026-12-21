# Incident response

A one-page runbook for when an assistant misbehaves, a token or key may have leaked, or
someone reports a problem ([SECURITY.md](../SECURITY.md) says how to report one). Day-to-day
running (health checks, the log schema, alerts, backups, upgrades) is in
[operations.md](operations.md).

## 1. Stop access (minutes)

| What happened | Do this | What it ends |
| --- | --- | --- |
| One assistant is acting oddly | **Connections → Assistants → Disconnect** on that app | Its tokens, its wake-up, its pairings with your other assistants |
| You are not sure which one | **Connections → Assistants → Disconnect all assistants** | Every connected app of your account at once, including approvals not yet used. A terminal stops at its next check with the site (about a minute); one that is offline keeps its last role until its offline limit, 7 days by default |
| A file should not be reachable | **Files → Remove** | That item and everything under it, for every assistant, within `ALLOWLIST_CACHE_TTL` (2 s) |
| A paired person should not read your Sharing list | **Sharing → Pairings → Turn off** | Their reads of your Sharing list; their files to you (or use **Stop files from them**) |
| You left a browser signed in, or a dashboard session may be stolen | **Settings → Sign out everywhere** | Every dashboard session of your account. Assistants stay connected |
| Someone else's account on your server is misused (operator) | Take the address out of `ALLOWED_EMAILS` and redeploy. To delete what is stored for it as well, **Reset** it on `/admin` ([teams.md](teams.md#remove-a-person)) | Their sessions, assistants, terminals and connections |
| Your Google account may be compromised | **Connections → Services → Disconnect** Google Drive, then remove "Bot RBAC" at myaccount.google.com/permissions | The stored Drive sign-in (revoked at Google) |
| A shared `API_TOKENS` bearer leaked (operator) | Remove its hash from `API_TOKENS` in Vercel and redeploy | That bearer; nothing else changes |

None of these delete files: trash is the only destructive tool, and Drive keeps trashed
files for 30 days.

### How fast, and in what order

Targets for whoever runs a copy, to plan by. They are not a promise to users, and botrbac.com has
[no SLA](operations.md#the-hosted-instance-botrbaccom).

| Kind | Example | Stop it within | Tell people within |
| --- | --- | --- | --- |
| Data may be in the wrong hands | the store, `ENCRYPTION_KEY` or another person's files were reachable | 1 hour from noticing | 24 hours, and sooner if they have to act |
| Access is wider than someone chose | a bug lets an assistant past its list | 1 day | with the fix |
| The site is down, nothing exposed | the store does not answer | the same day | a notice while it lasts |

If you do not know which row it is, take the first until you do.

## 2. Find out what happened

- **Activity** (`/activity`) lists the newest 500 events. Use **Every assistant / <app>**
  to see one connection's calls, and **Blocked** for refusals.
- Events to look for:
  - *"a sign-in token was used twice"* (`oauth_ended`, reason `refresh_reuse` or
    `code_reuse`): a copy of an app's token was used. The server already disconnected it.
  - *"A terminal's sign-in token was used twice"* (`terminal_refresh_reuse`): disconnect
    that terminal on the Terminal page unless you know it retried.
  - *"made so many calls this hour"* (`activity_limited`): one app or paired person passed
    120 read/refused rows in an hour (or 300 in a day). Its later reads are only in the server
    log; its writes and sends are always on Activity.
  - *"tried to read … Blocked"*: an assistant asked for something outside its list.
- **Server log** (Vercel → Logs, operator only): one JSON line per tool call and dashboard
  action. `actor` is a 12-character tag of the account (`audit.actor_tag(email)`), `app` a
  tag of the connection (`audit.app_tag(grant_id)`). It never holds file contents, names,
  search text, message bodies, tokens or email addresses (each address is replaced by its tag). To find one person's
  lines, compute their tag in a Python shell and search for it. Every line of one request shares a
  `request_id`, which is also the reference an error page shows: search for it to see the whole
  request ([operations.md](operations.md#request-ids)).

## 3. Rotate secrets (operator)

| Secret | Rotate when | Side effects |
| --- | --- | --- |
| `SESSION_SECRET` | A session cookie or the secret leaked | Everyone signs in again; assistants register again (their connections keep working) |
| `ENCRYPTION_KEY` | It may have been seen by anyone else, or the person who held it left | Almost none, with [the steps below](#replace-encryption_key). Changed without them, everything stored becomes unreadable: everyone reconnects and allows again, and each address is tied to a Google account again at its next sign-in, first come |
| `WEBHOOK_KEK` | Sender keys may have leaked | Saved wake-ups stop working until their keys are saved again |
| `GOOGLE_OAUTH_CLIENT_SECRET` | It leaked | Rotate in Google Cloud Console, then update Vercel |
| `REDIS_URL` / `KV_*`, `BLOB_READ_WRITE_TOKEN` | Store credentials leaked | Rotate in the Vercel storage integration. Signed records stop a writer without `ENCRYPTION_KEY` from adding access |
| `CRON_SECRET` | Any time | None |
| `METRICS_TOKEN` | Any time | A scraper needs the new value |

### Replace `ENCRYPTION_KEY`

1. Make a new key: `uv run python scripts/make_secrets.py` prints one (use only its `ENCRYPTION_KEY` line).
   Save it where you keep the old one.
2. In the server's settings, set `ENCRYPTION_KEY_PREVIOUS` to the **old** key and `ENCRYPTION_KEY` to the
   **new** one, in the same edit, and redeploy. Everything keeps working: old records open with the old key,
   and anything saved is written with the new one.
3. On `/admin`, under **Encryption key change**, press **Re-encrypt now** until it says everything uses the
   current key. The daily clean-up does the same by itself if `CRON_SECRET` is set.
4. Wait `DROP_HOLD_HOURS` (24 hours unless you changed it) if people send each other files: files held in
   Blob are not rewritten, they expire.
5. Remove `ENCRYPTION_KEY_PREVIOUS` and redeploy. Now the old key opens nothing here. Keep it only as long as
   you keep backups made with it.

What the steps do not carry over: **the Terminal audit webhook's secret** (make a new one under
**Terminal → Agent activity → Recording, exports and webhook** and give it to the receiver), and **commands recorded earlier in Terminal activity**, which can no longer be
opened. Computers get the new policy key at their next sign-in refresh, within an hour, and block tools
until then.

**If the store leaked together with the old key**, the thief can already read what was stored. Do the steps
at once and do not wait at step 4, then also end what was in it: revoke the server's access by changing
`GOOGLE_OAUTH_CLIENT_SECRET` and the other services' client secrets, ask everyone to reconnect their services,
and tell people to replace whatever they kept in the Vault.

## 4. Tell people

If anyone else signs in to this copy and it concerns them, tell them. Early and incomplete is better than
late.

1. **Post a notice** on `/admin` → **Notice to everyone**: what happened, what they should do, when you will
   say more. It shows on every signed-in person's Overview and on the public page `/status`, which needs no
   sign-in. It is public, so name nobody and leave out what would help an attacker until the hole is closed.
2. **Write to the people affected** at their addresses (the list is on `/admin`) when data may have been
   seen, or when they must act: not everyone opens the dashboard. Say what was reachable, from when to
   when, what you did, and what they should do: disconnect an assistant, remove Bot RBAC at Google, replace
   what was in their Vault.
3. **Check whether you must report it.** Where you are and whose data it is decides that; the GDPR, for
   example, gives 72 hours for some breaches of personal data. Ask someone who knows the law that applies.
4. **When it is over,** change the notice to say so, and take it down a few days later.

If the store itself is down, the notice cannot be saved or shown. `/status` still says that storage is not
answering; use email for the rest.

## 5. Afterwards

- Write down the timeline from Activity and the server log while it is still there
  (Activity keeps 500 rows; Vercel keeps logs per your plan).
- Reconnect only the assistants you trust, with **Read only** unless they need to write.
- If the cause was a bug in Bot RBAC, report it privately as in [SECURITY.md](../SECURITY.md).
