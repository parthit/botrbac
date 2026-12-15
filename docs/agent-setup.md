# Set it up with a coding agent

Copy one of the prompts below into Claude Code, Cursor, Codex, or any coding agent that can run commands on
your computer. The agent does the terminal work. It will stop and tell you exactly what to click in Google
Cloud and Vercel, because those steps need you signed in to your own accounts.

You need a GitHub fork of this repo (for deploying), a Google account, and a Vercel account.

## Deploy your own copy on Vercel

```text
Set up my own self-hosted copy of Bot RBAC (https://github.com/parthit/botrbac) on Vercel.

Follow docs/agent-setup.md in that repo, section "Instructions for the agent", step by step.
My fork is: <https://github.com/YOUR-USERNAME/botrbac, or "please fork it for me">
My Google address (OWNER_EMAIL): <you@example.com>
Other people allowed to sign in (ALLOWED_EMAILS, optional): <none>
```

## Just run it on my computer

```text
Run Bot RBAC (https://github.com/parthit/botrbac) locally on my computer.

Follow docs/agent-setup.md in that repo, section "Instructions for the agent", but only steps
A, B, C and F (local run). Skip Vercel.
My Google address (OWNER_EMAIL): <you@example.com>
```

---

## Instructions for the agent

You are setting up Bot RBAC for the person you are working with. It is a Python (3.12) MCP server plus a web
dashboard, deployed as one Vercel function, using `uv`. The full human guide is
[docs/self-hosting.md](self-hosting.md); read it if anything below is unclear.

Rules:

- **Never print, log, commit or paste secrets** (client secret, `SESSION_SECRET`, `ENCRYPTION_KEY`, tokens)
  into chat or files that are tracked by git. `.env` is git-ignored; keep secrets there or pipe them
  directly into `vercel env add`.
- When a step needs the human to click something in a web console, stop, tell them exactly what to click
  and what to paste back, and wait. Ask for the Google client secret to be pasted into `.env` by the human
  or typed into a hidden prompt, not into chat, if your environment allows.
- Do not change application code to make setup work. If something fails, check the Troubleshooting table
  in docs/self-hosting.md and report.
- Every section ends with a **Check**. Run it before moving on. If you are resuming a half-finished
  setup, run the checks from the top and continue at the first one that fails; the steps are safe to repeat.

What needs the human (everything else you run yourself):

| When | The human does | You verify with |
| --- | --- | --- |
| C | Google Cloud console: consent screen, OAuth client, API key (one visit if you do D.1 to D.3 first) | the four `GOOGLE_*` names have values in `.env` |
| D.1 | `vercel login` in the browser, if not signed in | `vercel whoami` exits 0 |
| D.4 | Adds Upstash Redis in the Vercel dashboard, only if the CLI cannot | `vercel env ls` lists the Redis names |
| G | Signs in on the site, connects Drive, picks files, adds the connector | they confirm; you cannot check this |

To see which names in `.env` have a value without printing any value:

```sh
awk -F= '/^[A-Z_]+=/{print $1 ": " (length($2) ? "set" : "EMPTY")}' .env
```

### A. Get the code and check it works

1. Check `uv` is installed (`uv --version`). If not, install it:
   `curl -LsSf https://astral.sh/uv/install.sh | sh` (macOS/Linux) and reopen the shell or use the full path.
2. Clone the person's fork (or `https://github.com/parthit/botrbac` for a local-only run) and `cd` into it.
3. `uv sync`
4. `uv run pytest -q` should pass with no network and no Google account. If it fails, stop and report.
   It takes a few minutes: give the command a timeout of at least 10 minutes.

**Check:** `uv run pytest -q` exits 0.

### B. Secrets and .env

1. `cp .env.example .env`
2. Run `uv run python scripts/make_secrets.py --cron --write-env .env`. It writes `SESSION_SECRET`,
   `ENCRYPTION_KEY` and `CRON_SECRET` into `.env` and prints only their names, so the values never
   reach your output. `CRON_SECRET` is for the daily clean-up cron in `vercel.json`: without it
   `/internal/sweep` does not exist and that cron gets a 404 every day.
   A name that already has a value is kept (`kept (already set)`), so running it again is safe. Do not
   run the script without `--write-env`: that prints both secrets.
3. Set `OWNER_EMAIL` (and `ALLOWED_EMAILS` if given) in `.env`.

**Check:** the `awk` line above shows `SESSION_SECRET`, `ENCRYPTION_KEY`, `CRON_SECRET` and `OWNER_EMAIL`
as `set`, and
`git status --short .env` prints nothing (the file is ignored).

### C. Google Cloud (the human does this; you guide)

**For a Vercel deploy, do D.1 to D.3 first.** Steps 4 and 6 below need the production domain, and with it
in hand the person visits the Google console once instead of twice. For a local-only run, use only the
`localhost` entries. [self-hosting.md](self-hosting.md#1-google-cloud-oauth-client-and-file-picker) step 1
is the same list written for the person, in the same order (its steps 4 and 5 are
steps 4 and 6 here, because step 5 here is the `.env` edit).

Tell the person to do the following at <https://console.cloud.google.com/> and wait until they confirm.
If the `gcloud` CLI is installed and signed in, you may do 1 and 2 yourself
(`gcloud projects create`, then
`gcloud services enable drive.googleapis.com picker.googleapis.com --project <id>`); the consent
screen and Web OAuth client must be done in the console.

1. Create a project (e.g. `botrbac`).
2. Enable **Google Drive API** and **Google Picker API** (APIs & Services → Library).
3. OAuth consent screen / Google Auth Platform: External; app name; their email; add themselves (and every
   `ALLOWED_EMAILS` address) as **Test users**; add scopes `openid`, `email`,
   `https://www.googleapis.com/auth/drive.file`. Not `…/auth/drive`: the server refuses it.
4. Credentials → Create OAuth client ID → **Web application**. Authorized redirect URIs:
   - `http://localhost:8000/auth/callback`
   - `https://<vercel-domain>/auth/callback` (the domain from D.3; if you did C before D, add it
     afterwards)
5. Put the Client ID and Client secret into `.env` as `GOOGLE_OAUTH_CLIENT_ID` and
   `GOOGLE_OAUTH_CLIENT_SECRET`.
6. Credentials → Create credentials → **API key**. Restrict it: Websites →
   `https://<vercel-domain>/*`, `https://docs.google.com/*` (Safari fails without it) and
   `http://localhost:8000/*`; API restrictions → **Google Picker API**.
   Put it in `.env` as `GOOGLE_PICKER_API_KEY`.
7. Console home → Project info → **Project number** (digits). Put it in `.env` as
   `GOOGLE_CLOUD_PROJECT_NUMBER`.

**Check:** the `awk` line shows `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`,
`GOOGLE_PICKER_API_KEY` and `GOOGLE_CLOUD_PROJECT_NUMBER` as `set`. Without printing them you can also
check their shape: the client id ends in `.apps.googleusercontent.com` and the project number is digits
only (`grep -c '^GOOGLE_CLOUD_PROJECT_NUMBER=[0-9][0-9]*$' .env` prints `1`).

Mention (self-hosting.md step 1.7): while the Google app is in Testing, Google ends the Drive connection
every 7 days and the Files page says **Reconnect Google Drive**. Recommend clicking **Publish app** on the
Audience page to stop that (the "unverified app" warning stays). Once published, any Google account can
reach the sign-in, so `ALLOWED_EMAILS` should list who may use this copy.

### D. Vercel project and storage

1. Check for the Vercel CLI (`vercel --version`); if missing, `npm i -g vercel`. Run `vercel login` if
   needed (the human completes it in the browser).
2. In the repo: `vercel link` (create a new project; framework "Other"; keep defaults). `vercel.json`
   already routes everything to `api/index.py`.
3. `vercel deploy --prod`. Note the production domain. The first deploy shows a "storage missing" page;
   that is expected.
4. Storage: try `vercel integration add upstash`. If the CLI does not support it, tell the human: Vercel
   dashboard → this project → **Storage** → **Upstash for Redis** (free) → connect to the project
   (all environments). Wait until they confirm. Run `vercel env ls` and check that `KV_REST_API_URL` and
   `KV_REST_API_TOKEN` (or `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN`) exist.
5. If section C was done before the domain was known, remind the human to add
   `https://<domain>/auth/callback` to the Google OAuth client (step C.4) and the domain to the API
   key's websites (step C.6).

**Check:** `vercel env ls` lists the two Redis names, and you have the production domain written down.

### E. Environment variables and deploy

1. For each of `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_PICKER_API_KEY`,
   `GOOGLE_CLOUD_PROJECT_NUMBER`, `OWNER_EMAIL`, `SESSION_SECRET`, `ENCRYPTION_KEY`, `CRON_SECRET`,
   and `ALLOWED_EMAILS` if set, pipe the value from `.env` into
   `vercel env add <NAME> production` (e.g. `printf '%s' "$VALUE" | vercel env add NAME production`)
   so it is not shown on screen. Use the **same** `SESSION_SECRET` / `ENCRYPTION_KEY` as `.env` or new
   ones, either is fine, but never rotate `ENCRYPTION_KEY` later without warning the human.
   Re-running: `vercel env ls production` shows the names already there. Skip those: adding a
   name that already exists is refused or asks a question, and it only needs replacing if its value
   changed (`vercel env rm <NAME> production`, then add it again).
2. Add `APP_BASE_URL` = `https://<domain>` (no trailing slash).
3. `vercel deploy --prod`.
4. `curl -s https://<domain>/health` must return `{"status":"ok"}`. A 503 carries a `"reason"`:
   - `"misconfigured"`: a variable has a value the app can't use. Search `vercel logs <domain>` for
     `misconfigured`; the line names the setting (never its value). Fix it and redeploy.
   - `"storage_missing"`: no database is connected. Redo step D.4, then redeploy.

**Check:** `/health` only says the app started. Also run these two; both must print `200` and `401`:

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://<domain>/.well-known/oauth-protected-resource/mcp
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' -d '{}' https://<domain>/mcp
```

`200` means the sign-in information assistants look up is being served; `401` means the MCP endpoint is up and refuses a call without a token, as it should. Google sign-in itself
can only be checked by the human in step G.

### F. Local run (only if asked, or to try before deploying)

1. In `.env`, `APP_BASE_URL=http://localhost:8000` and leave the Redis variables empty.
2. `uv run --env-file .env uvicorn api.index:app --reload --port 8000` (run in the background).
3. **Check:** `curl -s http://localhost:8000/health` → `{"status":"ok"}` (retry for a few seconds while
   the server starts).
4. Tell the human to open <http://localhost:8000/>, sign in, click **Connect Google Drive**, then **Files →
   Add from Google Drive** and pick a test folder and a file in it. Data is in memory and is lost on restart.
5. To call the MCP tools locally: ask the human to run `uv run python scripts/make_token.py local admin`
   themselves (it prints a token, which is a secret, so do not run it in your own shell), add the
   printed `local:admin:<hash>` entry to `.env` as `API_TOKENS=local:admin:<hash>` (the hash is not
   secret), restart the server, and have them use the token in MCP Inspector
   (`npx @modelcontextprotocol/inspector`, Streamable HTTP, `http://localhost:8000/mcp`,
   header `Authorization: Bearer <token>`). Hosted assistants can't reach localhost; for that, see the
   tunnel option in docs/self-hosting.md.

### G. Hand over

Tell the human, in this order:

1. Open `https://<domain>/` → **Sign in with Google** → **Connect Google Drive**.
2. **Files** → **Add from Google Drive**, and pick a test folder and a file in it in Google's window.
3. Add `https://<domain>/mcp` as a custom connector in their assistant (Claude: Settings → Connectors →
   Add custom connector; ChatGPT: developer mode → Settings → Apps → Create, OAuth; Grok Bot: say "Add this
   MCP server: https://<domain>/mcp"). Leave client id/secret empty.
4. Disconnect the assistant's built-in Google Drive connector if it has one.
5. Test: ask for a file in the allowed folder (works), then one outside it (should return an approval link).

Finish with a short summary: the domain, which variables were set (names only), and anything left for the
human to do.
