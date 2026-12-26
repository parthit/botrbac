# Set it up with a coding agent

Copy one of the prompts below into Claude Code, Cursor, Codex, or any coding agent that can run commands on
your computer. The agent does the terminal work. It will stop and tell you exactly what to click in Google
Cloud and Vercel, because those steps need you signed in to your own accounts.

You need a Google account and, to deploy, a GitHub account and a Vercel account. Allow about 30 minutes.

To limit the coding agents on your own computer instead, use
[terminal-agent-setup.md](terminal-agent-setup.md).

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
A, B, D and F (local run). Skip Vercel.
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
| A | Forks the repository on GitHub, only if `gh` cannot | `git remote get-url origin` is their fork |
| C.1 | `vercel login` in the browser, if not signed in | `vercel whoami` exits 0 |
| C.6 | Adds Upstash Redis in the Vercel dashboard, only if the CLI cannot | `vercel env ls` lists the Redis names |
| D | Google Cloud console, in one visit: consent screen, OAuth client, API key | the four `GOOGLE_*` names have values in `.env` |
| G | Signs in on the site, connects Drive, picks files, adds the connector | they confirm; you cannot check this |

To see which names in `.env` have a value without printing any value:

```sh
awk -F= '/^[A-Z_]+=/{print $1 ": " (length($2) ? "set" : "EMPTY")}' .env
```

### A. Get the code and check it works

1. Check `uv` is installed (`uv --version`). If not, install it:
   `curl -LsSf https://astral.sh/uv/install.sh | sh` (macOS/Linux) and reopen the shell or use the full path.
2. Clone the person's fork (or `https://github.com/parthit/botrbac` for a local-only run) and `cd` into it.
   Asked to make the fork? `gh repo fork parthit/botrbac --clone` does both. Without `gh`, ask the person to
   click **Fork** on GitHub and give you the address.
3. `uv sync`
4. `uv run pytest -q -n auto` should pass with no network and no Google account. If it fails, stop and
   report. It takes a few minutes: give the command a timeout of at least 10 minutes.

**Check:** `uv run pytest -q -n auto` exits 0.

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
as `set`, and `git status --short .env` prints nothing (the file is ignored).

### C. Vercel project and storage

Skip this section for a local-only run. It comes before Google because the Google settings need the
site's address.

1. Check for the Vercel CLI (`vercel --version`); if missing, `npm i -g vercel`. Run `vercel login` if
   needed (the human completes it in the browser).
2. In the repo: `vercel link` (create a new project; framework "Other"; keep defaults). `vercel.json`
   already routes everything to `api/index.py`.
3. `vercel deploy --prod`. The first deploy shows a "storage missing" page; that is expected.
4. Note the production domain: the short address, such as `botrbac-yourname.vercel.app`, not the long one
   with random letters that belongs to this one deployment (`vercel alias ls` lists both). `<domain>` below
   means this one.
5. `vercel git connect`, so that a later push to the fork deploys by itself; the upgrade steps count on it.
   If it is refused, tell the human: Vercel dashboard → this project → **Settings → Git** → connect the fork.
6. Storage: try `vercel integration add upstash`. If the CLI does not support it, tell the human: Vercel
   dashboard → this project → **Storage** → **Upstash for Redis** (free) → connect to the project
   (all environments). Wait until they confirm.

**Check:** `vercel env ls` lists `KV_REST_API_URL` and `KV_REST_API_TOKEN` (or `UPSTASH_REDIS_REST_URL` and
`UPSTASH_REDIS_REST_TOKEN`), and you have the production domain written down.

### D. Google Cloud (the human does this; you guide)

The person can also follow [step 1 of self-hosting.md](self-hosting.md#1-google-cloud-oauth-client-and-file-picker),
which is the same list with more explanation. For a local-only run, use only the `localhost` entries.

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
   - `https://<domain>/auth/callback` (the domain from C.4)
5. Put the Client ID and Client secret into `.env` as `GOOGLE_OAUTH_CLIENT_ID` and
   `GOOGLE_OAUTH_CLIENT_SECRET`.
6. Credentials → Create credentials → **API key**. Restrict it: Websites →
   `https://<domain>/*`, `https://docs.google.com/*` (Safari fails without it) and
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

### E. Environment variables and deploy

1. Copy the values from `.env` to Vercel without showing them:

   ```sh
   for n in GOOGLE_OAUTH_CLIENT_ID GOOGLE_OAUTH_CLIENT_SECRET GOOGLE_PICKER_API_KEY \
            GOOGLE_CLOUD_PROJECT_NUMBER OWNER_EMAIL SESSION_SECRET ENCRYPTION_KEY CRON_SECRET ALLOWED_EMAILS; do
     v=$(sed -n "s/^$n=//p" .env)
     if [ -n "$v" ]; then printf '%s' "$v" | vercel env add "$n" production; else echo "$n: empty, skipped"; fi
   done
   ```

   Only `ALLOWED_EMAILS` may say `empty, skipped`. Re-running: `vercel env ls production` shows the names
   already there; leave those out of the list. To replace one whose value changed, `vercel env rm <NAME>
   production`, then add it again. Never replace `ENCRYPTION_KEY` on a copy that has been used: what is
   stored becomes unreadable ([how to change it](incident-response.md#replace-encryption_key)).
2. Add `APP_BASE_URL`, with no trailing slash (the one in `.env` is for `localhost`, so it is not copied):
   `printf '%s' 'https://<domain>' | vercel env add APP_BASE_URL production`
3. `vercel deploy --prod`.
4. `curl -s https://<domain>/health` must return `{"status":"ok"}`. A 503 carries a `"reason"`:
   - `"misconfigured"`: a variable has a value the app can't use. Search `vercel logs <domain>` for
     `misconfigured`; the line names the setting (never its value). Fix it and redeploy.
   - `"storage_missing"`: no database is connected. Redo step C.6, then redeploy.

**Check:** `/health` only says the app started; it says `ok` while settings are still missing. Run
`scripts/site-check https://<domain>`: it needs no sign-in, prints a line for each thing it checks and exits 0
when they all pass. If a line says `FAIL`, open `https://<domain>/`: the **Setup incomplete** page names what
is missing. Google sign-in itself can only be checked by the human in step G.

### F. Local run (only if asked, or to try before deploying)

1. In `.env`, `APP_BASE_URL=http://localhost:8000` and leave the Redis variables empty.
2. `uv run botrbac serve --check` names anything still missing, without printing values. Fix what it marks
   `✗` first.
3. `uv run botrbac serve` (run it in the background; it stays running).

   **Check:** `serve --check` exits 0, and `curl -s http://localhost:8000/health` prints `{"status":"ok"}`
   (retry for a few seconds while the server starts). `/health` alone is not enough: it says `ok` while
   settings are still missing.
4. Tell the human to open <http://localhost:8000/>, sign in, click **Connect Google Drive**, then **Files →
   Add from Google Drive** and pick a test folder and a file in it. Data is in memory and is lost on restart.
5. To call the MCP tools locally: ask the human to run `uv run python scripts/make_token.py local admin`
   themselves (it prints a token, which is a secret, so do not run it in your own shell), add the
   printed `local:admin:<hash>` entry to `.env` as `API_TOKENS=local:admin:<hash>` (the hash is not
   secret), restart the server, and have them use the token in MCP Inspector
   (`npx @modelcontextprotocol/inspector`, Streamable HTTP, `http://localhost:8000/mcp`,
   header `Authorization: Bearer <token>`). Hosted assistants can't reach localhost; for that, see
   [the tunnel option](self-hosting.md#talking-to-it-from-an-assistant).

### G. Hand over

Tell the human, in this order:

1. Open `https://<domain>/` → **Sign in with Google** → **Connect Google Drive**.
2. **Files** → **Add from Google Drive**, and pick a test folder and a file in it in Google's window.
3. Add `https://<domain>/mcp` as a custom connector in their assistant (Claude: Settings → Connectors →
   Add custom connector; ChatGPT: developer mode → Settings → Apps → Create, OAuth; Grok Bot: say "Add this
   MCP server: https://<domain>/mcp"). Leave client id/secret empty.
4. Disconnect the assistant's built-in Google Drive connector if it has one.
5. Test: ask for a file in the allowed folder (works), then one outside it (should return an approval link).

For a local run, say `http://localhost:8000` for the site and skip 3 to 5: assistants in the cloud cannot
reach it (step F.5).

Finish with a short summary: the domain, which variables were set (names only), and anything left for the
human to do.
