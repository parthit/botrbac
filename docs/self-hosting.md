# Self-hosting Bot RBAC

Run your own copy so the Google Drive token lives in your own Vercel project and your own database,
not on botrbac.com. It is one Python function on Vercel plus Upstash Redis or Postgres for storage.
Allow about 30 minutes the first time. Vercel's free Hobby plan is enough to run it, but Vercel meant it
for personal, non-commercial use: for a team at work, check Vercel's terms and expect its paid plan.

> **Have a coding agent?** Claude Code, Cursor, Codex and similar agents can do most of this for you.
> Paste the prompt in [agent-setup.md](agent-setup.md). The agent runs the commands and stops to tell you
> exactly which buttons to click in Google Cloud and Vercel.

- [What you need](#what-you-need)
- [1. Google Cloud: OAuth client and file picker](#1-google-cloud-oauth-client-and-file-picker)
- [2. Vercel: project and storage](#2-vercel-project-and-storage)
- [3. Environment variables](#3-environment-variables)
- [4. Deploy and check](#4-deploy-and-check)
- [5. Sign in and allow a test folder](#5-sign-in-and-allow-a-test-folder)
- [6. Connect an assistant](#6-connect-an-assistant)
- [7. Test it](#7-test-it)
- [Run it on your computer](#run-it-on-your-computer)
- [Run it from the package](#run-it-from-the-package)
- [What a fork must change](#what-a-fork-must-change)
- [Troubleshooting](#troubleshooting)
- [Reference: all environment variables](#reference-all-environment-variables)

## What you need

- A Google account (the one whose Drive you want to use).
- A GitHub account, to fork this repo.
- A [Vercel](https://vercel.com) account (Hobby for personal use; see above for work).
- For generating secrets and running locally: [uv](https://docs.astral.sh/uv/)
  (`curl -LsSf https://astral.sh/uv/install.sh | sh`). It installs the right Python (3.12) for you.

Get a copy of the code on your computer, to generate secrets in step 3 (your fork, made in step 2,
works the same):

```bash
git clone https://github.com/parthit/botrbac && cd botrbac
uv sync
```

Going to run it for more than yourself? Read [teams.md](teams.md) alongside this page: it says which
Google settings fit a team.

## 1. Google Cloud: OAuth client and file picker

Signed in to <https://console.cloud.google.com/> with your own account.

Steps 4 and 5 ask for your site's address. If you don't know it yet, do the first two items of
[step 2](#2-vercel-project-and-storage) (deploy, then note the domain) and come back, so you only type it
once.

1. **Project:** project picker → **New project** → name it (e.g. `botrbac`) → **Create**.
2. **APIs:** **APIs & Services → Library** → enable **Google Drive API** and **Google Picker API**.
3. **Consent screen** (**APIs & Services → OAuth consent screen**, called **Google Auth Platform** in newer
   consoles):
   - App name (e.g. `Bot RBAC`), your email as support and developer contact.
   - **Audience:** **External**. If everyone who will sign in is in one Google Workspace organization,
     choose **Internal** instead: no test-user list and no 7-day sign-out ([teams.md](teams.md#what-the-admin-has-to-do)).
   - **Test users** (External only): add your own address, and the address of anyone else who will sign in.
   - **Data access / Scopes:** add `openid`, `email` and `https://www.googleapis.com/auth/drive.file`
     ("only the specific files you use with this app"). Do **not** add `…/auth/drive`: Bot RBAC refuses
     a connection that carries it.

   > **Screenshot to come:** the consent screen's **Data access** page with `drive.file` added.
4. **OAuth client:** **APIs & Services → Credentials → Create credentials → OAuth client ID** (or
   **Clients → Create client**). Type: **Web application**. **Authorized redirect URIs:**
   - `https://<your-domain>/auth/callback`, e.g. `https://botrbac-yourname.vercel.app/auth/callback`
     (you can come back and fix this after step 2 when you know the domain)
   - `http://localhost:8000/auth/callback` (only for running on your computer)

   Copy the **Client ID** and **Client secret**.

   > **Screenshot to come:** the OAuth client's form with both redirect URIs filled in.
5. **Picker key:** **Credentials → Create credentials → API key**, then open the key:
   - **Application restrictions:** Websites → `https://<your-domain>/*` and `https://docs.google.com/*`
     (and `http://localhost:8000/*` if you run it on your computer). The picker runs in a frame on
     `docs.google.com`, and Safari can send that address to Google instead of yours. Without it, Safari
     users see "The API developer key is invalid".
   - **API restrictions:** Restrict key → **Google Picker API**.

   Save and copy the key (`GOOGLE_PICKER_API_KEY`). It is visible in the page; the restrictions are what
   protect it.

   > **Screenshot to come:** the API key's page with both restrictions set.
6. **Project number:** console home → **Project info** → **Project number** (the long number, not the
   project ID). This is `GOOGLE_CLOUD_PROJECT_NUMBER`.

Bot RBAC only ever gets the files people pick in Google's file picker (the `drive.file` permission).
Google enforces that, so the rest of each Drive stays closed to your server.

7. **Publish (recommended):** on the **Audience** page, click **Publish app**. While the app is in
   **Testing**, Google ends every Drive connection after 7 days: the Files page then says **Reconnect Google
   Drive** and assistants are refused until you do. Publishing stops that. Google still shows an
   "unverified app" warning when you sign in (click **Advanced → Go to …**), which is fine for a copy only
   you use. Once published, any Google account can reach the sign-in, so set `ALLOWED_EMAILS`
   ([step 3](#3-environment-variables)) to the addresses that may use your copy.

Opening it to the public needs brand verification (`drive.file` is not a restricted scope, so no security
assessment); see [google-verification.md](maintainers/google-verification.md).

## 2. Vercel: project and storage

1. Fork this repo on GitHub. In Vercel: **Add New → Project** → import your fork → **Deploy**. The first
   deploy will show a "storage missing" page. That's expected.
2. Note the production domain (**Settings → Domains**), e.g. `https://botrbac-yourname.vercel.app`. This is
   your `APP_BASE_URL`. Make sure `<APP_BASE_URL>/auth/callback` is in the Google client's redirect URIs.
3. **Storage:** in the project, **Storage → Create / Connect** → **Upstash for Redis** (free plan) → connect
   it to this project. Vercel adds `KV_REST_API_URL` and `KV_REST_API_TOKEN` (or the `UPSTASH_REDIS_REST_*`
   pair) for you. Neon Postgres works too: it adds `DATABASE_URL`.
4. **Optional:** a Blob store, for files people send each other and assistant upload links. Skip it
   for a first setup; you can add it later.

   <details><summary>How to add Blob storage</summary>

   **Storage → Create → Blob**, access **Private**, and connect it to this project (Vercel adds
   `BLOB_READ_WRITE_TOKEN`). Held files then go to Blob, encrypted. The project also deploys a small
   Node.js function, `api/blob-sign.mjs` (Vercel installs it from `package.json`). With a Blob store and
   `ENCRYPTION_KEY` (step 3) it lets browsers upload and download those files straight to and from Blob,
   encrypted in the browser, and gives assistants that can run `curl` an upload link (`start_upload` with
   `direct=true`, [tools.md](tools.md#upload-links-directtrue)); there is nothing to set.

   If **Settings → Deployment Protection** covers `*.vercel.app` URLs (Vercel Authentication with "All
   deployments except custom domains", or "Standard Protection"), also turn on **Protection Bypass for
   Automation** there and redeploy: Vercel then adds `VERCEL_AUTOMATION_BYPASS_SECRET`, which the app
   sends when it calls its own deployment's signer. Without it, protected deployments send files through
   the Python function. See [sharing.md](sharing.md#sending-a-file-to-a-paired-person).

   </details>

> **Screenshot to come:** the Vercel project's **Storage** tab with Upstash for Redis connected.

Prefer the CLI? `npm i -g vercel`, then `vercel link` and `vercel env add NAME production` for each
variable below. Storage still has to be connected once in the dashboard (or with
`vercel integration add upstash` on recent CLI versions).

## 3. Environment variables

Generate the two secrets on your computer:

```bash
uv run python scripts/make_secrets.py
# SESSION_SECRET=...
# ENCRYPTION_KEY=...
```

In Vercel, **Settings → Environment Variables** (Production), add:

| Name | Value |
| --- | --- |
| `GOOGLE_OAUTH_CLIENT_ID` | from step 1.4 |
| `GOOGLE_OAUTH_CLIENT_SECRET` | from step 1.4 |
| `OWNER_EMAIL` | your Google address. The admin, and the only account that can open `/admin` |
| `APP_BASE_URL` | e.g. `https://botrbac-yourname.vercel.app`, no trailing `/`. Capitals in the host and a `:443` are tidied away at start-up, so forms still match the address the browser reports |
| `SESSION_SECRET` | from `make_secrets.py` |
| `ENCRYPTION_KEY` | from `make_secrets.py`. Keep it safe: without it nothing stored can be read. To change it later, follow [these steps](incident-response.md#replace-encryption_key) |
| `GOOGLE_PICKER_API_KEY` | from step 1.5 |
| `GOOGLE_CLOUD_PROJECT_NUMBER` | from step 1.6 |

Strongly recommended for a personal copy:

| Name | Value |
| --- | --- |
| `ALLOWED_EMAILS` | comma-separated addresses allowed to sign in. Unset means any Google account that is a test user (or anyone, once the Google app is published) can sign in and connect their own Drive. `OWNER_EMAIL` is always allowed |

Everything else is optional; see the [reference](#reference-all-environment-variables).

> **Screenshot to come:** Vercel's **Settings → Environment Variables** page with these names added.

## 4. Deploy and check

Redeploy (**Deployments → ⋯ → Redeploy**, or push to `main`). Then check it in two steps:

1. **Is it running?** Open `https://<your-domain>/health` in a browser (or `curl` it). `{"status":"ok"}`
   means the server is up. It does not mean the setup is finished: it says ok while settings are still
   missing.
2. **Is the setup finished?** Open `https://<your-domain>/`. If a required setting is missing you get the
   **Setup incomplete** page. It lists every step in order, what is set and what is not, and what to do for
   each; add what is missing and redeploy. If you see the home page with
   **Sign in with Google**, go on to step 5.

<p align="center"><img src="images/setup-incomplete.png" width="640" alt="The Setup incomplete page: a numbered list of the six setup steps, the finished ones ticked, and for OWNER_EMAIL and the Google sign-in settings what to do, with a link to the step in this guide"></p>

(This capture is from a server on a computer, so it says `.env`. On Vercel the page says to add the
names under **Settings → Environment Variables** and redeploy.)

If `/health` answers HTTP 503 instead, it says which of two problems it is in `"reason"`:

- `{"status":"unavailable","reason":"misconfigured"}`: a setting is malformed. The details are in the Vercel
  function logs (the project's **Logs** tab; search for `misconfigured`), with names only, never values.
- `{"status":"unavailable","reason":"storage_missing"}`: no database is connected. Connect Upstash for Redis
  or Neon Postgres under the project's **Storage** tab, then redeploy.

`/healthz` answers the same as `/health`. `/health/ready` (alias `/readyz`) also checks that the store
answers; point an uptime monitor at that one. What to watch once it is running, the log format and
backups are in [operations.md](operations.md).

After you sign in, **Settings → Server** lists anything still missing that the site can run without,
such as the file picker's two settings.

Preview deployments are usually behind Vercel's login, so use the production URL everywhere.

## 5. Sign in and allow a test folder

1. Open `https://<your-domain>/` → **Sign in with Google**. Google asks only for your email.
2. The **Connect your services** page opens. Click **Allow Bot RBAC to access Google Drive** and allow it
   with the same account. That is a second Google screen, for Drive. (Later, this lives under
   **Connections → Services**.)
3. In Drive, make a folder `Bot RBAC test` with a doc inside ("Test plan"). Put another doc ("Private note")
   **outside** it.
4. In the dashboard, open **Files** → **Add from Google Drive**. Google's own window opens; pick
   `Bot RBAC test` and the doc inside it, then **Select**. They are now allowed.

Google opens a file to Bot RBAC only once it is picked. Picking a folder may not open the files already
inside it, so if an assistant can't read a file in an allowed folder, pick that file too.

## 6. Connect an assistant

Your MCP address is `https://<your-domain>/mcp`. Every assistant below uses OAuth: leave any client id and
secret fields empty, sign in when the browser opens, and choose what the app may do (**Read only**,
**Read and edit** or **Full**).

| Assistant | Where |
| --- | --- |
| **Claude** (web, desktop, mobile) | Settings → Connectors → Add custom connector |
| **ChatGPT** | turn on developer mode, then Settings → Apps → Create, choose OAuth |
| **Grok Bot** | say "Add this MCP server: https://&lt;your-domain&gt;/mcp" in the chat |
| **grok.com** | Connectors → New Connector → Custom |
| **Cursor** | add a remote MCP server with the URL |
| **Muse** | add a custom connector |

**Disconnect the assistant's own Google Drive connector** if it has one. Otherwise it can reach your whole
Drive without going through Bot RBAC. Also check <https://myaccount.google.com/permissions>.

Connected apps appear in **Connections → Assistants**, where you can change their role, rename or
disconnect them. Each card shows the date the connection ends: 30 days after you approved it, however
often it is used. After that the assistant has to be approved again.

Other OAuth clients: the server only accepts the sign-in return addresses (redirect URLs) of the
assistants above, plus a few more, listed in `ALLOWED_REDIRECT_URIS` in `src/scoped_drive_mcp/mcp_oauth.py`.
Adding another one is a code change: a developer adds its exact callback there and redeploys, or
[open an issue](https://github.com/parthit/botrbac/issues/new/choose) naming the assistant.

### Static bearer tokens (xAI API, scripts, MCP Inspector)

For clients that send a fixed `Authorization` header instead of OAuth:

```bash
uv run python scripts/make_token.py my-script viewer   # roles: viewer, editor, admin
```

It prints the token (give it to the client) and an `API_TOKENS` entry (`name:role:sha256`). Put the entry in
Vercel's `API_TOKENS` (comma-separate several) and redeploy. These tokens act as `OWNER_EMAIL`. Remove the
entry and redeploy to revoke one.

xAI Responses API example:

```bash
curl https://api.x.ai/v1/responses \
  -H "Authorization: Bearer $XAI_API_KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "grok-4.7",
    "input": [{"role": "user", "content": "List my allowed Drive items and summarise Test plan."}],
    "tools": [{"type": "mcp", "server_url": "https://<your-domain>/mcp",
               "server_label": "drive", "authorization": "<token>"}]
  }'
```

## 7. Test it

1. **Allowed file works:** ask the assistant to read *Test plan*. It should quote it.
2. **Other files are refused:** ask it to read *Private note* (or give its ID, the part after `/d/` in the
   doc's URL). It should reply with an approval link like `https://<your-domain>/requests/…` instead of
   the content.
3. **Approve:** open the link, choose what to share, **Approve**. Ask again: it works.
4. **Revoke:** in **Files → Allowed**, **Remove** the item. Within about 2 seconds the assistant is refused again.
5. **Activity** shows every call, grant, revoke and refusal (never file contents).

## Run it on your computer

Useful for development, or to try it before deploying. To sign in and use the dashboard you need the
Google OAuth client from step 1 with `http://localhost:8000/auth/callback` as a redirect URI.

Without one, two things still work:

- **The dashboard with made-up data:** `uv run python scripts/demo.py`, then open the sign-in address
  it prints: you are the demo person at once. Nothing is sent to Google; everything is lost when it stops.
- **The MCP endpoint:** with only the two secrets in `.env`, `/mcp` answers a static token (see
  [MCP Inspector](#talking-to-it-from-an-assistant) below). Tools list and run; Drive tools say Drive is
  not connected.

```bash
uv sync
uv run botrbac serve --init        # writes .env with SESSION_SECRET and ENCRYPTION_KEY in it
```

Edit `.env`: set `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_PICKER_API_KEY`,
`GOOGLE_CLOUD_PROJECT_NUMBER` and `OWNER_EMAIL` (`APP_BASE_URL=http://localhost:8000` is there already).
The picker key's website restriction must include `http://localhost:8000/*` and
`https://docs.google.com/*`. Leave the storage lines as they are: locally the server uses an in-memory
store, which is wiped on every restart. `.env.example` has the other common settings with comments, and
the [reference](#reference-all-environment-variables) has all of them.

```bash
uv run botrbac serve --check       # names anything still missing
uv run botrbac serve               # http://localhost:8000
open http://localhost:8000/        # sign in, connect Drive, allow a folder
```

`botrbac serve` reads `.env` from the folder it runs in (or `--env-file FILE`); a variable already set in
the environment wins over the file. A `.env` nobody named is read only when it is a plain file (not a
link), yours, and not writable by anyone else (`--init` writes it that way); otherwise the command stops
and says why. A settings file never sets proxy, TLS, Python or loader variables (`*_PROXY`, `SSL_*`,
`REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `PYTHON*`, `LD_*`, `DYLD_*`, `PATH`), `FORWARDED_ALLOW_IPS` or
`VERCEL*`: the command names any it skipped. Set those in the environment if you mean them. While changing the code, this restarts on every save instead:
`uv run --env-file .env uvicorn api.index:app --reload --port 8000`.

<a id="talking-to-it-from-an-assistant"></a>**Talking to it from an assistant.** Hosted assistants (Claude.ai, ChatGPT, Grok) can't reach `localhost`.
Two options:

- **MCP Inspector, locally** (no Google client needed). Make a token with
  `uv run python scripts/make_token.py local admin`, add the `API_TOKENS=` line it prints to `.env` and
  restart. Then run `npx @modelcontextprotocol/inspector`, choose
  **Streamable HTTP**, URL `http://localhost:8000/mcp`, header `Authorization: Bearer <token>`,
  **Connect → List Tools**, and call `list_allowed`: it answers with the token's role (`admin`) and says Google Drive is not connected yet, which is expected here.
- **A tunnel.** `cloudflared tunnel --url http://localhost:8000` (or ngrok) gives you an `https://` URL. Set
  `APP_BASE_URL` to it, add `<tunnel-url>/auth/callback` to the Google client, restart, and connect the
  assistant to `<tunnel-url>/mcp`.

Tests need no Google account or network:

```bash
uv run pytest -q -n auto
uv run ruff check . && uv run ruff format --check .
```

## Run it from the package

The same server without a checkout: the `botrbac` package with its `server` extra. `botrbac` on its own
is only the [Terminal](terminal.md) command; the extra adds the website, the MCP server and their
packages. You need the Google OAuth client and picker key from [step 1](#1-google-cloud-oauth-client-and-file-picker).

```bash
uv tool install "botrbac[server] @ git+https://github.com/parthit/botrbac@<tag or commit>"
mkdir ~/botrbac-site && cd ~/botrbac-site
botrbac serve --init               # a private .env with new secrets; fill in the Google settings
botrbac serve --check              # names anything still missing
botrbac serve                      # http://localhost:8000
```

(`pipx install "botrbac[server] @ git+…"` works the same way. Releases are published to PyPI as
`botrbac`, from 0.3.0 on. These docs keep the repository command until the maintainer has finished the
checks in [releasing.md](maintainers/releasing.md#after-the-first-release), which says why.)

| Option | What it does |
| --- | --- |
| `--init` | Writes a starter settings file with `SESSION_SECRET` and `ENCRYPTION_KEY` in it and stops. The file is readable only by you, values already in it are kept, and no secret is printed. A link, or a file that is not yours, is refused (name the real file with `--env-file`). `--cron` adds `CRON_SECRET`, `--push` a VAPID key pair ([push notifications](#push-notifications)). |
| `--check` | Says which settings are missing or unusable, by name, and what to do for each missing step, and stops. Exit code 0 when the site can run. |
| `--env-file FILE` | The settings file to read or write. Default: `.env` in the current folder, when there is one and it is a plain file that is yours and that nobody else can change; the command then prints that file's full path, because it decides who the admin is (`OWNER_EMAIL`). A variable set in the environment wins over the file. |
| `--host`, `--port` | Where to listen. Default `127.0.0.1:8000`: this computer only. |

`python -m scoped_drive_mcp` is the same command.

**Beyond your own computer.** `botrbac serve` speaks plain http and keeps data in memory unless you set
`DATABASE_URL` (Postgres) or the Upstash Redis pair. To let anyone else reach it, put an https proxy in
front (Caddy, nginx, a tunnel), set `APP_BASE_URL` to the https address, add `<that address>/auth/callback`
to the Google client, and set `TRUSTED_PROXY_HOPS=1` so rate limits see the visitor's address and not the
proxy's ([reference](#reference-all-environment-variables)). The browser-to-storage uploads and
assistant upload links of [step 2](#2-vercel-project-and-storage) need Vercel Blob and its signing
function, which this command does not run. A deployment on Vercel remains the way this project is run
and tested most.

## What a fork must change

A copy deployed from an unchanged fork works as it is. These are the places that still name the original
project, and what to do about each:

| What | Where | What to do |
| --- | --- | --- |
| The repository the site links to ("GitHub" in the header and footer) and that the Terminal installer installs `botrbac` from | `SOURCE_REPO_URL` | Set it to your fork, e.g. `https://github.com/you/botrbac`, if your code differs from upstream. It must be a plain `https://` address that the people installing `botrbac` can clone without signing in (a public repository). Left unset, the links and the installer use `https://github.com/parthit/botrbac`. Write it exactly as `https://github.com/<owner>/<repo>` (a trailing `.git` is fine): with `www.github.com`, or a longer address such as `…/tree/main`, the links may still work but the installer is no longer pinned to the running commit, with no error |
| The version of `botrbac` the installer installs | `TERMINAL_INSTALL_REF`, or automatic on Vercel | See [terminal.md](terminal.md#which-version-gets-installed). A Vercel deployment built from the repository in `SOURCE_REPO_URL` pins the installer to the commit it runs. A fork that leaves `SOURCE_REPO_URL` unset is not pinned unless you set `TERMINAL_INSTALL_REF` to an upstream tag or commit |
| The site a computer logs in to | `APP_BASE_URL` | Nothing extra. `/terminal/install.sh`, `/terminal/setup.md` and the **Terminal** page carry your `APP_BASE_URL`, so `botrbac login --server <your site>` is what people run. The CLI's built-in default is `https://botrbac.com`: someone who types a bare `botrbac login` reaches that site, not yours, so point people at your Terminal page or have them set `BOTRBAC_SERVER` |
| Who to write to | `CONTACT_EMAIL` | Set it to show a contact address on the home page, the footer and the About page, and in the site's structured data |
| The public guides, FAQ and About page | `src/scoped_drive_mcp/site_pages.py` and `templates/site/` | They describe Bot RBAC itself and are written for botrbac.com. Edit them if your copy differs, or remove a page from `SITE_PAGES` ([public pages and search engines](#public-pages-and-search-engines)) |
| Privacy policy and terms | `src/scoped_drive_mcp/templates/privacy.html`, `terms.html` | Read them and edit them to describe how you run your copy |
| Assistants allowed to connect | `ALLOWED_REDIRECT_URIS` in `src/scoped_drive_mcp/mcp_oauth.py` | Only if you add an assistant that is not listed ([step 6](#6-connect-an-assistant)) |
| Links in the docs and README | the `docs/` folder | They point at the original repository. Change them only if your docs differ |

## Public pages and search engines

Anyone can read these without signing in: the home page, `/privacy`, `/terms`, the guides under `/docs`,
`/faq` and `/about`. One list, `SITE_PAGES` in `src/scoped_drive_mcp/site_pages.py`, says which guides
exist; the routes, `/sitemap.xml`, `/robots.txt` and each page's canonical address and structured data are
built from it.

- **`/robots.txt`** allows the public pages and the files they need to render (CSS, JS, fonts, icons) and
  disallows every signed-in page; anything not listed stays closed. `/mcp`, `/.well-known/`,
  `/oauth/register` and `/oauth/token` stay open, because assistants fetch them. AI search crawlers (GPTBot, OAI-SearchBot, PerplexityBot, ClaudeBot,
  Google-Extended and others) get the same rules. A test fails if a new route is neither public nor
  disallowed.
- **`/sitemap.xml`** lists the public pages with the date each was last updated. It needs `APP_BASE_URL`
  and answers 404 without it.
- **`/llms.txt`** is a short summary of the product for AI assistants, with links to the guides and FAQ.
  (The `llms.txt` at the root of the repository is a different file, for agents working on the code.)
- **Share previews** (Open Graph and Twitter tags, a 1200×630 image at `/icons/og-image.png`) and
  canonical addresses appear on public pages only, and need `APP_BASE_URL`. `/login`, error pages and
  every signed-in page carry `noindex`.
- **Structured data** (JSON-LD: Organization, WebSite, SoftwareApplication, FAQPage, BreadcrumbList,
  TechArticle, HowTo) is sent as data blocks, which browsers do not run, so the Content-Security-Policy is
  unchanged.

## Emails about access requests

Optional. When an assistant asks for something that is not on a person's list, the request waits in their
**Inbox** (and on the Requests page it links to). The assistant is told to show them the link, but an assistant that runs on a schedule or
was woken by another has nobody to show it to. With a mail server set, the person also gets an email with
the link.

Set `SMTP_HOST` and `NOTIFY_FROM`, and for most providers `SMTP_USERNAME` and `SMTP_PASSWORD`. Any provider
with SMTP works (Resend, Postmark, Amazon SES, Mailgun, a Google Workspace relay). Use port 587 or 465: the
connection is always encrypted, and a server that offers neither STARTTLS nor TLS is not used. `NOTIFY_FROM`
must be an address your provider lets you send from, written plainly (`botrbac@example.com`).

- Each person gets the emails at the address they sign in with, and can turn them off under
  **Settings → Notifications**. That section is only shown when the two settings are set.
- One email per new request, at most 6 an hour per person. A request for an item that already has one
  waiting sends nothing.
- The email names the app and links to the request. It never holds the assistant's description or reason,
  or a file name ([security.md](security.md)).
- The email is sent during the assistant's call, so a slow mail server slows that one call (each step
  gives up after 4 seconds). If sending fails, the call answers as usual and the server logs
  `access request email not sent`.

## Push notifications

Optional. Each person can turn on browser notifications under **Settings → Notifications on this device**;
until one of their browsers has, the Inbox shows a short link there.
They get one when an assistant asks for access, or a person they are paired with asks them for something or
sends them a file, and tapping it opens the item in their Inbox. Chrome, Edge, Firefox and
Safari on a computer work; on iPhone and iPad (iOS 16.4 or later) the person first adds the site to their
Home Screen and opens it from there.

Make a key pair once and set three variables:

```bash
uv run python scripts/make_secrets.py --push --write-env .env   # or without --write-env to print them
```

| Variable | Value |
| --- | --- |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | the pair from the script. They identify this server to the browsers' push services. Keep the private key secret. Changing the pair turns notifications off in every browser until each person turns them on again |
| `VAPID_SUBJECT` | `mailto:` and an address where a push service can reach you (`mailto:ops@example.com`), or an `https://` page |

`APP_BASE_URL` must be set too. A pair that does not match is ignored, and the log says `push notifications
are off`.

- A notification says only what kind of thing waits ("An assistant is asking for access"). The message
  carries the Inbox item's id and nothing else, encrypted to the browser, so neither a lock screen nor the
  push service sees an app name, a file name or anyone's words ([security.md](security.md)).
- Messages go only to Google's, Mozilla's, Apple's and Microsoft's push services, over HTTPS, without
  following redirects. At most 12 an hour per person, of all kinds together (an assistant that files many
  requests can use them up; the rest still wait in the Inbox), and 10 browsers per person. Paired
  people's items (their requests and sent files) may use only 8 of the 12 (and 24 of the 36 tries below),
  so a paired person cannot use up the pushes for "An assistant is asking for access".
- The push is sent during the call that caused it, to all of the person's browsers at once, and that call
  waits at most 3 seconds for it. A push service slower than that is not waited for. If a push fails, the
  call answers as usual and the item waits in the Inbox. Only pushes a browser took count toward the 12 (a burst at the same moment can go a few over), and
  at most 36 are tried an hour, so a push service that is down does not slow every new item. A
  browser the push service says is gone is forgotten.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Google says `redirect_uri_mismatch` | The redirect URI in the Google client must be exactly `<APP_BASE_URL>/auth/callback`. No trailing slash, same scheme and host |
| "Access blocked: app has not completed verification" | Add the address as a **Test user** on the consent screen |
| "This account can't sign in here" | The address isn't in `ALLOWED_EMAILS` (and isn't `OWNER_EMAIL`). The page doesn't name the setting, because any refused visitor sees it. Add the address and redeploy, or sign in with an account that is listed |
| "That sign-in didn’t go through" | Sign-in took more than a few minutes, finished in a different browser from the one it started in, or Google sent the person back without completing it. Start again from the home page |
| "Sign-in failed: Google rejected the sign-in code" | Usually `GOOGLE_OAUTH_CLIENT_SECRET` doesn't match the OAuth client (a typo, or the secret was rotated in Google Cloud). Paste it again and redeploy. The client ID ends in `.apps.googleusercontent.com` and the secret usually starts with `GOCSPX-`; `botrbac serve --check` refuses a secret that is a client ID, and warns about an ID that does not end that way |
| Plain text "This server can't start because one of its settings has a value it can't use" | Same as `/health` returning 503 below: the function logs name the setting |
| On your computer: `botrbac serve cannot start: port 8000 is already in use` | Another program (often an earlier `botrbac serve`) is listening there. Stop it, or start with `--port 8001` and set `APP_BASE_URL` and the Google redirect URI to the same port |
| On your computer: `ENCRYPTION_KEY is not a usable key` | The value was cut short or typed by hand. Delete the `ENCRYPTION_KEY` line from `.env` and run `botrbac serve --init`, which writes a new one and keeps the rest |
| Site says "Setup incomplete" and that it has no database | Connect Upstash Redis or Neon Postgres to the Vercel project, then redeploy |
| `/health` returns 503 with `"reason":"misconfigured"` | A variable is malformed (e.g. `ENCRYPTION_KEY` is not a Fernet key, `APP_BASE_URL` is `http://` on a non-local host). Check the function logs. A Redis variable is named both ways, e.g. `KV_REST_API_URL / UPSTASH_REDIS_REST_URL`: fix whichever you set |
| `/health` returns 503 with `"reason":"storage_missing"` | No database on Vercel. Connect Upstash for Redis or Neon Postgres under **Storage**, then redeploy |
| `/health` is fine but `/health/ready` returns 503 | The app is up and cannot reach its store. Check the Upstash or Postgres integration and its variables |
| Files says **Reconnect Google Drive**, the Google Drive card in **Connections → Services** says **Reconnect needed**, or Drive stops working after a week | Google ended the connection. Reconnect in **Connections → Services** (the card shows **Reconnect needed** once the ended connection has been used, by a page or an assistant). If it happens every 7 days, the Google app is in Testing: publish it (step 1.7). If it started right after `GOOGLE_OAUTH_CLIENT_SECRET` or the OAuth client changed, fix that setting first, then reconnect |
| Assistant sees your whole Drive | Its built-in Google Drive connector is still connected. Disconnect it |
| No **Add from Google Drive** button | `GOOGLE_PICKER_API_KEY` or `GOOGLE_CLOUD_PROJECT_NUMBER` is missing |
| Picker opens, then errors | The API key's website restriction doesn't include this site, or the Picker API isn't enabled or allowed on the key |
| "The API developer key is invalid", only in Safari | The API key's website restriction is missing `https://docs.google.com/*` |
| "Can't access your Google Account" inside the picker | The browser blocks Google's cookies in the picker's frame (every iPhone and iPad browser, Safari by default, or third-party cookies turned off). Nothing to configure: on iPhone and iPad the pick buttons open Google's picker as a full page instead, and other browsers offer **Open Google's picker as a full page** under the button. It returns through the same `/auth/callback` redirect URI. If Google refuses the full page or skips the picker, the dashboard says so and the pick buttons go back to the in-page picker for that browser session. |
| A file in an allowed folder is "not found" | Google hasn't opened it to the app. Pick that file too |
| "Google gave more access than Bot RBAC asks for" | An older full-Drive grant came back. Remove Bot RBAC at myaccount.google.com/permissions and connect again; remove `…/auth/drive` from the consent screen's scopes |
| Assistant's OAuth fails with a redirect error | Its callback URL isn't in `ALLOWED_REDIRECT_URIS` (see step 6) |
| Everyone got signed out | `SESSION_SECRET` changed. Expected |
| Activity shows a refused sign-in with reason `account_unreadable` | The record tying that address to a Google account is in the store but failed its signature (it was written or changed by something other than this app, or `ENCRYPTION_KEY` changed). The person sees the same "different Google account" page. Look at who can write to the store, then reset the address on `/admin`, **Google accounts** |
| "This address is now a different Google account" at sign-in | The address was first used here by another Google account (see the upgrade note below). If it really moved to a new account, the admin resets it on `/admin`, **Google accounts** |
| "Reconnect Google Drive" after changing `ENCRYPTION_KEY` | Stored tokens can't be decrypted with the new key. Set `ENCRYPTION_KEY_PREVIOUS` to the old one and redeploy ([steps](incident-response.md#replace-encryption_key)); if you no longer have it, reconnect Drive |

## Upgrade note: addresses are tied to Google accounts

This applies when you upgrade a copy from 0.1.0 to 0.2.0 or later. From 0.2.0 on, each address is tied
to the Google account that signs in with it
([security.md](security.md)). There is nothing to run: each person is tied at their next sign-in, and
that includes you. Until someone has signed in once after the upgrade, their address is not tied yet.

- **It is first come.** If an address already passed to a different Google account before you
  upgraded, whichever account signs in first is the one it is tied to. Sign in yourself straight
  after upgrading, and ask the people who use this site to do the same. `/admin`, **Google accounts**,
  lists the addresses not tied yet. If the wrong account got there first, reset the address there and
  have the right person sign in.

- If an address later belongs to a different Google account, that account is refused. When that is
  expected (a person got a new Google account with the same address), open `/admin`, **Google
  accounts**, pick the address and reset it. That signs the address out everywhere, disconnects its
  assistants, terminals and services, and deletes what is stored for it, so whoever signs in with it next
  starts with nothing. Tick **Keep what is stored** only when you are sure it is the same person: whoever
  signs in next then gets all of it, the Vault included.
- If it is your own `OWNER_EMAIL` that moved, you cannot reach `/admin`. Delete the key
  `sdm:acct:sub:<your address>` from the store (Redis: `DEL`; Postgres: delete that key from `sdm_kv`), then sign in.
- Do not roll back to an older version and forward again expecting the ties to be gone: they stay in
  the store, and an older version simply ignores them.

## Reference: all environment variables

Two tables: what every copy needs, then everything optional. You can leave every optional setting unset
until you want what it turns on; the defaults are what the hosted site runs. `.env.example` has the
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
| `API_TOKENS` | none | static bearer tokens for the admin (`name:role:sha256`, comma-separated). See step 6 |
| `AUTH_MODE` | `oauth_bot` | how the server gets Drive credentials. `oauth_bot` (each person's own Google sign-in, limited to `drive.file`) is the only value, and any other is a configuration error. Leave it unset |
| `ROOT_FOLDER_ID` | none | a Drive folder that is always allowed for the admin, on top of the ticks. It must also be picked, or Google won't open it |
| `GOOGLE_OAUTH_REFRESH_TOKEN` | none | overrides the admin's dashboard Drive connection (from `scripts/bootstrap_oauth.py`, which needs a Desktop client). Every access token it yields is limited to `drive.file` |
| `CRON_SECRET` | unset | a random string of 16+ characters (`openssl rand -hex 32`). Vercel sends it with the daily clean-up cron in `vercel.json` (`/internal/sweep`: expired Postgres rows, expired held-file pieces, unfinished app approvals). Unset: the route does not exist, the cron gets a 404, clean-up only happens during ordinary requests, and on Vercel the log says `CRON_SECRET is not set` at start-up. `scripts/make_secrets.py --cron --write-env .env` writes one into `.env` |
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
| `ALLOWLIST_CACHE_TTL` | 2 | seconds the allowlist is cached; bounds how fast a revoke takes effect |
| `MAX_PENDING_REQUESTS` | 50 | access requests one app may have waiting |
| `SMTP_HOST`, `NOTIFY_FROM` | unset | both set turns on [emails about access requests](#emails-about-access-requests): the mail server's host name, and the plain address the emails come from |
| `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` | 587 / unset / unset | the mail server's port and login. Port 465 uses TLS from the start; any other port must offer STARTTLS |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT` | unset | all three set turns on [push notifications](#push-notifications) |
| `DASHBOARD_RATE_LIMIT` | 240 | dashboard requests one signed-in account may make a minute, all its browsers together ([limits](security.md#activity-logs-and-rate-limits)) |
| `LOGIN_RATE_LIMIT`, `LOGIN_RATE_WINDOW_SECONDS` | 30 / 600 | sign-in attempts per IP |
| `MCP_RATE_LIMIT`, `MCP_RATE_WINDOW_SECONDS` | 300 / 60 | `/mcp` calls per token |
| `REQUIRE_SIGNED_RECORDS` | on | Unsigned allowlist, app and pairing records are ignored. A deployment from before records were signed sets `0`, runs **Sign existing records** on `/admin`, then removes it. See [security.md](security.md) |
| `TERMINAL_ACTIVITY_DAYS`, `TERMINAL_ACTIVITY_MAX_ROWS` | 180 / 20000 | how long Terminal activity rows are kept, and at most how many per person. The Activity page pages through all of them, 100 at a time; exports have all of them. Rows are about 1–2 KB each (blocked rows are stored twice), so size this to your Redis plan ([terminal.md](terminal.md#record-integrity-and-retention)) |
| `TERMINAL_ACTIVITY_ROWS_PER_DAY` | 10000 | rows one terminal may add per UTC day; past it uploads get 429 and wait on the computer |
| `TRUSTED_PROXY_HOPS` | unset | proxies in front of the server that add to `X-Forwarded-For`. Leave unset on Vercel |
| `NOTION_OAUTH_CLIENT_ID`, `NOTION_OAUTH_CLIENT_SECRET` | unset | optional Notion connection; both set turns it on ([notion.md](notion.md)) |
| `NOTION_ALLOW_CREATE` | off | Notion is read-only unless this is `1`. On, `editor` and `admin` connections get `notion_create_page`: new pages, and new database rows ([notion.md](notion.md#creating-a-page)) |
| `ONEDRIVE_OAUTH_CLIENT_ID`, `ONEDRIVE_OAUTH_CLIENT_SECRET` | unset | optional OneDrive connection (read, plus writes for editor roles); both set turns it on ([onedrive.md](onedrive.md)) |
| `TWITTER_OAUTH_CLIENT_ID`, `TWITTER_OAUTH_CLIENT_SECRET` | unset | optional X (Twitter) connection, read-only; both set turns it on ([twitter.md](twitter.md)) |
| `TWITTER_ALLOW_POST` | off | X is read-only unless this is `1`. On, `editor` and `admin` connections get `twitter_create_post` ([twitter.md](twitter.md#posting)) |
| `TWITTER_ALLOW_ENGAGE` | off | On (`1`), `editor` and `admin` connections get `twitter_like` and `twitter_repost` ([twitter.md](twitter.md#liking-and-reposting)) |
| `GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET` | unset | optional Gmail connection, read-only, from a Google Cloud project of its own; both set turns it on ([gmail.md](gmail.md#set-it-up-operator)) |
| `KEYS_ENABLED` | off | On (`1`), each person can keep API keys in their Vault as ones assistants use and never read, and let assistants call those APIs through this server without holding the key. Needs `ENCRYPTION_KEY`. You then hold other people's API keys: read [keys.md](keys.md#what-to-know-before-you-use-it) first |
| `KEYS_DAILY_CALLS` | `200` | the daily call limit a newly saved key starts with (1 to 10000); each person can change it per key |
| `KEYS_TIMEOUT_SECONDS` | `20` | how long one call through a saved key may take (1 to 60) |
| `WAG_ISSUER_HOSTS` | `identity.anthropic.com` | hosts whose agent issuers owners may trust, comma separated; empty turns agent identity off ([agent-identity.md](agent-identity.md)) |
| `WEBHOOK_KEK`, `WEBHOOK_HOST_ALLOWLIST` | off until `WEBHOOK_KEK` is set | wake-up pings to paired assistants ([sharing.md](sharing.md)) |
| `SOURCE_REPO_URL` | `https://github.com/parthit/botrbac` | the repository this copy's code comes from: the site's source links, and what the Terminal installer installs `botrbac` from. A plain `https://` repository address with no user name, token, query or spaces; anything else stops the server from starting. Automatic pinning needs it written exactly as `https://github.com/<owner>/<repo>` ([What a fork must change](#what-a-fork-must-change)) |
| `TERMINAL_INSTALL_REF` | unset | the git tag, branch or commit the Terminal installer installs (letters, digits and `. _ / -`). Unset: on Vercel, the commit the deployment runs, when it was built from `SOURCE_REPO_URL`; otherwise the repository's default branch. ([terminal.md](terminal.md#which-version-gets-installed)) |
| `TERMINAL_INSTALL_FROM_PYPI` | `false` | `true`: when `TERMINAL_INSTALL_REF` is a release tag (`v0.2.0`) of `https://github.com/parthit/botrbac`, the installer and the setup guide try that exact release on PyPI (`botrbac==0.2.0`) before git. Turn it on only once that release is on PyPI: whoever holds the name there decides what such an install runs ([releasing.md](maintainers/releasing.md#after-the-first-release)). No effect for a commit, a branch, a fork or no version |
| `VERCEL_GIT_COMMIT_SHA`, `VERCEL_GIT_PROVIDER`, `VERCEL_GIT_REPO_OWNER`, `VERCEL_GIT_REPO_SLUG` | set by Vercel | read to pin the Terminal installer to the running commit. Vercel sets them for a deployment made from git while **Automatically expose System Environment Variables** is on (the default). Never set them by hand |
| `VERCEL_OBSERVABILITY` | on | `off` removes Vercel Speed Insights and Web Analytics scripts. On, Web Analytics also gets custom events named by `data-track` on a few links (Sign in, See how it works, GitHub) and on the "Exactly what Bot RBAC can see" disclosure; Vercel shows custom events only on plans that include them. Signed-in people land on `/overview`, so `/` in Web Analytics is the public home page alone |
| `OAUTH_TEST_CALLBACK` | off | `1` accepts this server's own `/oauth/done` as an OAuth redirect, for local testing only |
| `OAUTH_LOOPBACK_CALLBACK` | off | `1` accepts `http://localhost:8787/callback` and `http://127.0.0.1:8787/callback` as OAuth redirects, for a local MCP client such as Claude Code (`claude mcp add --transport http --callback-port 8787 …`). Whatever program listens on that port on the approver's computer gets the access; the consent page says so. With it on, the Connections page and the guides show the Claude Code command |
