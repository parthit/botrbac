# Settings

Every environment variable a copy of Bot RBAC reads. [self-hosting.md](self-hosting.md) says which ones you
need first, and in what order.

## Reference: all environment variables

Two tables: what every copy needs, then everything optional. You can leave every optional setting unset
until you want what it turns on. `.env.example` has the
common ones with comments; this table has all of them.

### Needed by every copy

| Name | Default | What it does |
| --- | --- | --- |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | required | Web OAuth client from Google Cloud |
| `OWNER_EMAIL` | required | the admin's Google address; only this account can open `/admin` |
| `APP_BASE_URL` | required | public origin, no trailing `/`. `http://` only for `localhost` |
| `SESSION_SECRET` | required | signs dashboard cookies (32+ characters) |
| `ENCRYPTION_KEY` | required | Fernet key that encrypts stored Google tokens and signs records. Keep a copy apart from your backups ([why](operations.md#if-you-stop-running-it)) |
| `ENCRYPTION_KEY_PREVIOUS` | unset | Only while you replace `ENCRYPTION_KEY`: the key it replaced (several, newest first, separated by commas). [Steps](incident-response.md#replace-encryption_key) |
| `KV_REST_API_URL` / `KV_REST_API_TOKEN` (or `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN`) | required on Vercel, one store | Upstash Redis. Empty locally means in-memory |
| `DATABASE_URL` or `POSTGRES_URL` | one store | Postgres instead of Redis. If both are set, Redis data is copied to Postgres once (only into a Postgres with no admin records yet) and Postgres is used; remove the Redis variables after the move ([operations.md](operations.md#back-up-and-restore-the-store)). With no `sslmode` in the URL, a connection to another computer uses `sslmode=require` (TLS, never plain text); a Unix socket or loopback address is left as it is. Put `sslmode=verify-full` in the URL to also check the server's certificate, or `sslmode=disable` for a trusted private network |
| `GOOGLE_PICKER_API_KEY`, `GOOGLE_CLOUD_PROJECT_NUMBER` | required to add files | Google's file picker, which is how files are added. The site starts without them, but has no **Add from Google Drive** button. Restrict the key by HTTP referrer and to the Picker API; it is visible in the page |

### Optional

| Name | Default | What it does |
| --- | --- | --- |
| `ALLOWED_EMAILS` | anyone | comma-separated addresses allowed to sign in (`OWNER_EMAIL` always is) |
| `API_TOKENS` | none | static bearer tokens for the admin (`name:role:sha256`, comma-separated). [How to make one](self-hosting.md#static-bearer-tokens-xai-api-scripts-mcp-inspector) |
| `ROOT_FOLDER_ID` | none | a Drive folder that is always allowed for the admin, on top of the ticks. It must also be picked, or Google won't open it |
| `GOOGLE_OAUTH_REFRESH_TOKEN` | none | overrides the admin's dashboard Drive connection (from `scripts/bootstrap_oauth.py`, which needs a Desktop client). Every access token it yields is limited to `drive.file` |
| `CRON_SECRET` | unset | a random string of 16+ characters (`openssl rand -hex 32`). Vercel sends it with the daily clean-up cron in `vercel.json` (`/internal/sweep`: expired Postgres rows, expired held-file pieces, unfinished app approvals). It also opens `/internal/tick`, for a caller that can come every minute with `Authorization: Bearer <value>`: event webhooks that failed and wake-ups that were held back are then sent on time ([operations.md](operations.md#calling-the-tick)). `botrbac serve` does that by itself. Unset: neither route exists; the daily one does not exist, the cron gets a 404, clean-up only happens during ordinary requests, and on Vercel the log says `CRON_SECRET is not set` at start-up. `scripts/make_secrets.py --cron --write-env .env` writes one into `.env` |
| `EVENTS_ENABLED` | 1 | `0` turns MCP Events off: assistants can no longer wait for an approval or a message ([mailbox.md](mailbox.md#events-an-assistant-that-waits-by-itself)). Having them sent to a web address also needs `ENCRYPTION_KEY` |
| `METRICS_TOKEN` | unset | a random string of 32+ characters (`openssl rand -hex 32`). Set: `GET /internal/metrics` returns the Operations totals in Prometheus text format to a caller that sends `Authorization: Bearer <value>`. Unset or shorter: the route does not exist. See [operations.md](operations.md#the-operations-numbers) |
| `METRICS_COUNTERS` | 1 | `0` stops the server keeping its few operational totals in the store (one extra write per tool call). `/admin` → Operations then shows zeros; the metric log lines are still written |
| `MAX_BYTES` | 5242880 | bytes fetched per read |
| `MAX_CHARS` | 100000 | characters returned per read |
| `DROP_HOLD_HOURS` | 24 | hours a file a paired person sent is held for its recipient to save (24 to 168); then it is deleted |
| `DROP_MAX_MB` | 20 | largest file a person may send from the dashboard (1 to 100). It is sent in 4 MB pieces, under Vercel's 4.5 MB request limit. An assistant's `send_file` keeps the `MAX_BYTES` limit |
| `BLOB_READ_WRITE_TOKEN` (or `BLOB_STORE_ID`) | unset | set by Vercel when a Blob store is connected to the project. Held files then go to Blob instead of Redis or Postgres. Use a **private** store |
| `DROP_BLOB_MONTHLY_UPLOADS` | 1500 | Blob uploads a calendar month (each 4 MB piece is one; an assistant's upload link counts one per 4 MB of the file). The free tier includes 2,000 and turns Blob off for 30 days past it |
| `BLOB_SIGNER_URL` | unset | where `api/blob-sign.mjs` answers. Unset: on Vercel, production calls `APP_BASE_URL` and other deployments their own `VERCEL_URL`; elsewhere there is no signer. `off` sends every file through the app |
| `VERCEL_AUTOMATION_BYPASS_SECRET` | unset | set by Vercel when **Protection Bypass for Automation** is on. Sent to the signer on protected deployment URLs |
| `DROP_BLOB_STORAGE_MB` | 800 | MB that held files may take in Blob (the free tier includes 1 GB). Sends are refused past either cap until it frees up |
| `EXTRACT_ISOLATION` | on | reads PDF and Office files in a separate process with hard memory and CPU limits. `0` reads them in the server process, only for hosts that cannot start a process; those reads share the same limit on reads at once (two a server, one a person) |
| `EXTRACT_MEMORY_MB` | 768 | address-space limit of that process, in MB (256 to 8192). Up to two run at once (at most one per caller), so keep two of them plus the server under the function's memory |
| `SCOPE_CACHE_TTL` | 60 | seconds folder ancestry is cached, and how long the Files pages remember a folder's name and parent |
| `ALLOWLIST_CACHE_TTL` | 2 | seconds the allowlist is cached; bounds how fast a revoke takes effect. An approval holds at once: before a refusal the list is read again |
| `MAX_PENDING_REQUESTS` | 50 | access requests one app may have waiting |
| `SMTP_HOST`, `NOTIFY_FROM` | unset | both set turns on [emails about access requests](self-hosting.md#emails-about-access-requests): the mail server's host name, and the plain address the emails come from |
| `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` | 587 / unset / unset | the mail server's port and login. Port 465 uses TLS from the start; any other port must offer STARTTLS |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT` | unset | all three set turns on [push notifications](self-hosting.md#push-notifications) |
| `DASHBOARD_RATE_LIMIT` | 240 | dashboard requests one signed-in account may make a minute, all its browsers together ([limits](security-details.md#activity-logs-and-rate-limits)) |
| `LOGIN_RATE_LIMIT`, `LOGIN_RATE_WINDOW_SECONDS` | 30 / 600 | sign-in attempts per IP |
| `MCP_RATE_LIMIT`, `MCP_RATE_WINDOW_SECONDS` | 300 / 60 | `/mcp` calls per connection (an app or an `API_TOKENS` entry) |
| `MCP_ACCOUNT_RATE_LIMIT` | 1200 | `/mcp` calls all of one person's connections may make together in the same window; never less than `MCP_RATE_LIMIT` ([limits](security-details.md#activity-logs-and-rate-limits)) |
| `REQUIRE_SIGNED_RECORDS` | on | Unsigned allowlist, app and pairing records are ignored. A deployment from before records were signed sets `0`, runs **Sign existing records** on `/admin`, then removes it. See [security.md](security.md) |
| `TERMINAL_ACTIVITY_DAYS`, `TERMINAL_ACTIVITY_MAX_ROWS` | 180 / 20000 | how long Terminal activity rows are kept, and at most how many per person. The Activity page pages through all of them, 100 at a time; exports have all of them. Rows are about 1–2 KB each (blocked rows are stored twice), so size this to your Redis plan ([terminal-reference.md](terminal-reference.md#record-integrity-and-retention)) |
| `TERMINAL_ACTIVITY_ROWS_PER_DAY` | 10000 | rows one terminal may add per UTC day; past it uploads get 429 and wait on the computer |
| `TRUSTED_PROXY_HOPS` | unset | proxies in front of the server that add to `X-Forwarded-For`. Leave unset on Vercel |
| `NOTION_OAUTH_CLIENT_ID`, `NOTION_OAUTH_CLIENT_SECRET` | unset | optional Notion connection; both set turns it on ([notion.md](notion.md)) |
| `NOTION_ALLOW_CREATE` | off | Notion is read-only unless this is `1`. On, `editor` and `admin` connections get `notion_create_page`: new pages, and new database rows ([notion.md](notion.md#creating-a-page)) |
| `ONEDRIVE_OAUTH_CLIENT_ID`, `ONEDRIVE_OAUTH_CLIENT_SECRET` | unset | optional OneDrive connection (read, plus writes for editor roles); both set turns it on ([onedrive.md](onedrive.md)) |
| `TWITTER_OAUTH_CLIENT_ID`, `TWITTER_OAUTH_CLIENT_SECRET` | unset | optional X (Twitter) connection, read-only; both set turns it on ([twitter.md](twitter.md)) |
| `TWITTER_ALLOW_POST` | off | X is read-only unless this is `1`. On, `editor` and `admin` connections get `twitter_create_post` ([twitter.md](twitter.md#posting)) |
| `TWITTER_ALLOW_ENGAGE` | off | On (`1`), `editor` and `admin` connections get `twitter_like` and `twitter_repost` ([twitter.md](twitter.md#liking-and-reposting)) |
| `GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET` | unset | optional Gmail connection, read-only, from a Google Cloud project of its own; both set turns it on ([gmail.md](gmail.md#set-it-up-operator)) |
| `GOOGLE_CALENDAR_OAUTH_CLIENT_ID`, `GOOGLE_CALENDAR_OAUTH_CLIENT_SECRET` | unset | optional Google Calendar connection, from a Google Cloud project of its own; both set turns it on ([google-calendar.md](google-calendar.md#set-it-up-operator)) |
| `OUTLOOK_OAUTH_CLIENT_ID`, `OUTLOOK_OAUTH_CLIENT_SECRET` | unset | optional Outlook and Outlook Calendar connections, from a Microsoft app registration of their own (not OneDrive's); both set turns them on ([outlook.md](outlook.md#set-it-up-operator)) |
| `KEYS_ENABLED` | off | On (`1`), each person can keep API keys in their Vault as ones assistants use and never read, and let assistants call those APIs through this server without holding the key. Needs `ENCRYPTION_KEY`. You then hold other people's API keys: read [keys.md](keys.md#what-to-know-before-you-use-it) first |
| `KEYS_DAILY_CALLS` | `200` | the daily call limit a newly saved key starts with (1 to 10000); each person can change it per key |
| `KEYS_TIMEOUT_SECONDS` | `20` | how long one call through a saved key may take (1 to 60) |
| `WAG_ISSUER_HOSTS` | `identity.anthropic.com` | hosts whose agent issuers owners may trust, comma separated; empty turns agent identity off ([agent-identity.md](agent-identity.md)) |
| `WEBHOOK_KEK`, `WEBHOOK_HOST_ALLOWLIST` | off until `WEBHOOK_KEK` is set | wake-up pings to paired assistants ([mailbox.md](mailbox.md#waking-an-assistant)) |
| `CONTACT_EMAIL` | unset | one plain address visitors can write to, shown in the footer and on the About page, the FAQ, the privacy policy and the terms, and named in `/.well-known/security.txt` |
| `SOURCE_REPO_URL` | `https://github.com/parthit/botrbac` | the repository this copy's code comes from: the site's source links, and what the Terminal installer installs `botrbac` from. A plain `https://` repository address with no user name, token, query or spaces; anything else stops the server from starting. Automatic pinning needs it written exactly as `https://github.com/<owner>/<repo>` ([What a fork must change](self-hosting.md#what-a-fork-must-change)) |
| `TERMINAL_INSTALL_REF` | unset | the git tag, branch or commit the Terminal installer installs (letters, digits and `. _ / -`). Unset: on Vercel, the commit the deployment runs, when it was built from `SOURCE_REPO_URL`; otherwise the repository's default branch. ([terminal-reference.md](terminal-reference.md#which-version-gets-installed)) |
| `TERMINAL_INSTALL_FROM_PYPI` | `false` | `true`: when `TERMINAL_INSTALL_REF` is a release tag (`v0.3.0`) of `https://github.com/parthit/botrbac`, the installer and the setup guide try that exact release on PyPI (`botrbac==0.3.0`) before git. The release must be on PyPI (0.3.0 is the first one there). No effect for a commit, a branch, a fork or no version |
| `VERCEL_GIT_COMMIT_SHA`, `VERCEL_GIT_PROVIDER`, `VERCEL_GIT_REPO_OWNER`, `VERCEL_GIT_REPO_SLUG` | set by Vercel | read to pin the Terminal installer to the running commit. Vercel sets them for a deployment made from git while **Automatically expose System Environment Variables** is on (the default). Never set them by hand |
| `VERCEL_OBSERVABILITY` | on | `off` removes Vercel Speed Insights and Web Analytics scripts. On, Web Analytics also gets custom events named by `data-track` on a few public links (Sign in, See how it works, GitHub, Guides, FAQ); Vercel shows custom events only on plans that include them. Signed-in people land on `/overview`, so `/` in Web Analytics is the public home page alone |
| `OAUTH_TEST_CALLBACK` | off | `1` accepts this server's own `/oauth/done` as an OAuth redirect, for local testing only |
| `OAUTH_LOOPBACK_CALLBACK` | off | `1` accepts `http://localhost:8787/callback` and `http://127.0.0.1:8787/callback` as OAuth redirects, for a local MCP client such as Claude Code (`claude mcp add --transport http --callback-port 8787 …`). Whatever program listens on that port on the approver's computer gets the access; the consent page says so. With it on, the Connections page and the guides show the Claude Code command |
