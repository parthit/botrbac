# X (Twitter)

X is an optional connection, next to Google Drive. Assistants can **read** recent posts from the X accounts
and lists a person allows, and search recent posts by those accounts.

A deployment can opt in to writes: with `TWITTER_ALLOW_POST=1`, assistants allowed to edit can also
**post** and **reply** on the person's account ([Posting](#posting)); with `TWITTER_ALLOW_ENGAGE=1`, they can
**like** and **repost** posts by allowed accounts ([Liking and reposting](#liking-and-reposting)). Both are
off by default. Each person then chooses which of these their assistants may do
([What assistants may do](#what-assistants-may-do)). Nothing ever follows, unfollows, sends a direct message
or deletes a post.

## What assistants may do

On **Files → From X**, under **What your assistants may do on X**, the person ticks the actions their
assistants may take. Only actions this deployment offers are shown.

| Action | Tools | Starts | Needs |
|---|---|---|---|
| Read posts | `twitter_read_timeline`, `twitter_read_post` | on | |
| Search | `twitter_search` | on | |
| Post | `twitter_create_post` without `reply_to` | off | `TWITTER_ALLOW_POST=1`, `tweet.write` |
| Reply | `twitter_create_post` with `reply_to` | off | `TWITTER_ALLOW_POST=1`, `tweet.write` |
| Like | `twitter_like` | off | `TWITTER_ALLOW_ENGAGE=1`, `like.write` |
| Repost | `twitter_repost` | off | `TWITTER_ALLOW_ENGAGE=1`, `tweet.write` |

- **Checked on every call**, before X is called. An action that is off answers `twitter_action_off` with
  the action's name, and the assistant is told to ask the person rather than try another way.
- **Assistants can see the list.** `twitter_list_allowed` (and `list_allowed` under `services.x`) returns
  `actions`, e.g. `{"read": true, "search": true, "post": false, "reply": true}`. An action is `true` only
  when it is ticked, the X connection was granted what it needs, and the calling assistant's role and own
  switches allow it.
- **It adds to roles, never replaces them.** Writes still need an editing connection (**Read and edit** or
  **Full**). A ticked write does nothing for a read-only assistant.
- **Then per assistant.** Under **Connections → Assistants**, each connected app has two switches (also on
  its consent page): **X (Twitter)**, whether it reaches X at all, and **Act on X for you**, whether it may
  use the write actions ticked here. So Claude can post while Cursor only reads and Grok can't see X.
  An app without **X (Twitter)** has no `twitter_` tools; one without **Act on X for you** has no
  write tools. **Act on X for you** always starts unticked, also for apps connected before it existed.
  Pre-shared `API_TOKENS` have no switches: only their role and this list apply.
- **The allowed accounts and lists stay visible.** `twitter_list_allowed` lists them even with Read and
  Search off, so an assistant can tell the person what it could reach; it can't read any post.
- **A choice outlives the setting.** If the operator turns `TWITTER_ALLOW_POST` or `TWITTER_ALLOW_ENGAGE`
  off, the tools disappear but each person's ticks are kept; turning the setting on again brings them back.
- **Reset** to reading and searching only when X is disconnected, a different X account is connected, or an
  admin resets the account. Each change is on Activity.

If X did not grant what an action needs (the person connected before the deployment offered it, or
unticked it on X's screen), the page says so next to the action; they choose **Connect X** again.

## X Studio (dashboard & MCP features)

When X is configured, signed-in users get **X** (`/x`) in the top navigation bar, with five
capabilities delivered both in the web dashboard and as MCP tools:

1. **Draft-then-approve posting (`/x`, `twitter_create_post`, `twitter_list_drafts`).**
   Assistants calling `twitter_create_post` and people composing in the dashboard create
   drafts in a per-person approval queue. **Nothing is published to X until the person
   clicks Approve & Post in the dashboard** (where they can also edit or discard any
   pending draft). Existing write gates (`TWITTER_ALLOW_POST=1`, `tweet.write` scope,
   **Act on X for you**, and the per-person **Post** / **Reply** switches) remain the outer
   gate.
2. **Live alerts (`/x/alerts`, `twitter_list_alerts`).**
   Notifies the person of new replies, mentions, follows, and likes on their account.
   Because X's `/2/activity/stream` requires a persistent streaming connection with an
   Enterprise bearer token (unsuitable for serverless Vercel functions), Bot RBAC polls
   official X API v2 endpoints via `/internal/sweep` (and on-demand via **Check X now** or
   `twitter_list_alerts(refresh=true)`):
   - `GET /2/users/{id}/mentions` with `since_id` (`tweet.read`, `users.read`)
   - `GET /2/users/{id}/followers` (`follows.read`, `tweet.read`, `users.read`)
   - `GET /2/tweets/{id}/liking_users` on recent own posts (`like.read`, `tweet.read`, `users.read`)
3. **Account checkup score (`/x/checkup`, `twitter_account_checkup`).**
   Computes a transparent 0–100 score (with A–F grade) from `GET /2/users/me` and
   `GET /2/users/{id}/tweets` across five weighted dimensions: Profile completeness (25),
   Posting cadence (25), Engagement rate (25), Conversation/reply ratio (15), and Content
   richness & visibility (10), with concrete prioritized suggestions for every area that
   lost points.
4. **Feed auto-poster (`/x/feeds`, `twitter_list_feeds`).**
   Configure RSS/Atom feed URLs or GitHub repositories (`owner/repo` releases) with a safe
   post template (`{title}`, `{link}`, `{summary}`, `{source}`, `{tag}`, `{repo}`). On
   `/internal/sweep` (or **Check feeds now**), new items are deduped by stable item ID and
   added to the draft approval queue. Per-source **Auto-approve** is **off by default** and
   only publishes directly if the person explicitly opts in (and `TWITTER_ALLOW_POST=1` +
   `tweet.write` are active).
5. **Link & phishing safety check (`/x/links`, `twitter_check_links`).**
   Analyses any URL or links inside a post: safely expands redirects hop-by-hop with strict
   timeouts and SSRF checks, flags punycode/IDN homographs, brand lookalikes/typosquats,
   `@` userinfo tricks, raw IPs, and suspicious TLDs/keywords, and optionally queries the
   Google Safe Browsing v4 API when `GOOGLE_SAFE_BROWSING_API_KEY` is set.

### Demo / sample mode

Append `?demo=1` to any X Studio page (`/x`, `/x/alerts`, `/x/checkup`, `/x/feeds`,
`/x/links`) — or set `TWITTER_DEMO_MODE=1` — to preview the full UI with clearly labelled
sample data and no live X credentials.

### Named roles (`/mcp/role/<role>`)

Named roles remain scoped exclusively to Google Drive (and optionally mailbox) and **do not
receive any X tools** (neither existing nor the new read tools). This keeps a Drive-scoped
named role from reading a person's X alerts, drafts, feeds, or account checkup.

## How access works

X's permissions cover the whole account: `tweet.read`, `users.read`, `list.read`,
`like.read`, and `follows.read` (plus `offline.access` for token refresh) let the server
read what the person's X account can see. X can't limit that to some accounts, so **Bot
RBAC's X allowlist is the only limit on assistants**, like OneDrive's. (Tokens created
before `like.read` and `follows.read` were added keep working; reconnecting X adds follower
and like alerts.)

On **Files → From X**, the person allows:

- **Accounts**, by typing an `@handle` or an `x.com/handle` link. Bot RBAC looks the account up and stores
  its numeric id, never the handle, so an account that changes its handle stays the same entry, and a handle
  someone else takes over later is not allowed by accident.
- **Lists**, from **Your lists** (the lists the connected account owns) or by a list link
  (`x.com/i/lists/<id>`). A private list stays readable only while the connected account can see it.

What each tool may read:

| Tool | Reads |
|---|---|
| `twitter_list_allowed` | The allowed accounts and lists (from Bot RBAC's store; X is not called) |
| `twitter_read_timeline(source, max_results?)` | Recent posts of one allowed account, or of one allowed list |
| `twitter_read_post(post_id)` | One post, only when its author is an allowed **account** |
| `twitter_search(query, max_results?)` | X's recent search (about seven days), limited to allowed **accounts** |

`source` may be an id from `twitter_list_allowed` (`user:<id>` or `list:<id>`), an `@handle` or an x.com
link; a handle is looked up at X and compared by id. A post seen in an allowed list's timeline whose author
is not an allowed account can't be read alone with `twitter_read_post`.

`list_allowed` shows the same accounts and lists under `services.x`. `twitter_read_timeline` and
`twitter_search` return up to 100 posts in one call and have no further pages. Named roles
(`/mcp/role/<role>`) carry Drive tools only, so the X tools are not available through one.

Something not allowed and something that does not exist get the same `twitter_not_allowed` answer. Post
text is untrusted data, wrapped in markers like shared files.

### Search

Bot RBAC wraps the assistant's query as `(<query>) (from:<id> OR from:<id> …)` with the allowed account
ids, as many as fit in X's 512-character query limit (the answer says when some were left out). Queries over
200 characters, or with a parenthesis or quote that is not closed, are refused, so a query can't break out
of its group. Every result is checked again by its author id before it is returned, so even a query X reads
differently can't return posts by other accounts.

Search needs an X API plan that includes recent search. Without it the tool answers
`twitter_search_unavailable`; reading timelines may still work.

## Posting

Off by default. It exists only on a server with `TWITTER_ALLOW_POST=1`; without that the tool is not
registered, no role is offered it, Connect X does not ask X for `tweet.write`, and the dashboard and privacy
page say Bot RBAC never posts.

| Tool | What it does |
|---|---|
| `twitter_create_post(text, reply_to?)` | Queues a post or reply draft for the person's account into the dashboard approval queue (`/x`). Nothing goes out until the person approves it. |

- **Who.** With the setting on, only `editor` and `admin` connections (**Read and edit** and **Full**) have
  this tool. Read-only connections do not see it and are refused if they call it.
- **The person ticks it.** **Post** and **Reply** start off on Files → From X; a call for one that is off
  answers `twitter_action_off`.
- **The person approves too.** X's screen asks the person to allow posting. If they did not (or connected
  before posting was turned on), the tool answers `twitter_cannot_post` and they choose **Connect X** again.
- **What.** Up to 280 characters of plain text. X counts some characters and links differently and may
  still refuse a post as too long, or as a duplicate of a recent post (`twitter_post_refused`).
- **Replies.** `reply_to` must pass the same check as `twitter_read_post`: a post by an allowed account.
- **No retry.** One call is one request to X. If X doesn't answer, answers with a server error, or
  sends an answer Bot RBAC can't read, the post may or may not exist (`twitter_unavailable`, never
  marked retryable), and the assistant is told to check before trying again. A rate limit (429) is
  refused before anything is posted.

When X's sign-in service is down while a token needs refreshing, tools answer `twitter_unavailable`
(try again later), not `twitter_reconnect`. Timelines and search return at most `max_results` posts,
although X itself sends at least 5 (timelines) or 10 (search).
- **Activity.** Every post is a change on Activity, with the new post's id (and the post it replied to),
  never the text.

A prompt-injected assistant with an editing role could still post something unwanted on the person's
account. Leave posting off unless you need it, and give editing roles only to assistants you trust.

## Liking and reposting

Off by default. They exist only on a server with `TWITTER_ALLOW_ENGAGE=1`; Connect X then also asks X for
`tweet.write` and `like.write`.

| Tool | What it does |
|---|---|
| `twitter_like(post_id)` | Likes a post by an allowed account, as the person |
| `twitter_repost(post_id)` | Reposts a post by an allowed account to the person's followers |

- **Who.** `editor` and `admin` connections only, and only once the person ticks **Like** or **Repost**.
- **What.** `post_id` (an id or an x.com post link) must pass the same check as `twitter_read_post`: a post
  by an allowed account. Anything else answers `twitter_not_allowed`.
- **Granted.** If the stored connection lacks the scope (`like.write` for liking, `tweet.write` for
  reposting), the tool answers `twitter_cannot_engage` and the person chooses **Connect X** again.
- **Activity.** Every like and repost is a change on Activity, with the post's id.

There is no unlike or undo-repost tool; the person does that on X.

## Set it up (operator)

1. In the [X developer portal](https://developer.x.com/), create a project and app. Under **User
   authentication settings**, turn on **OAuth 2.0**, choose **Web App, Automated App or Bot** (a confidential
   client), and set the app permissions to **Read** (or **Read and write** if you will set
   `TWITTER_ALLOW_POST=1`).
2. Add the callback URI `<APP_BASE_URL>/connect/twitter/callback` and your website URL.
3. Copy the **OAuth 2.0 Client ID and Client Secret** (not the API key and secret, which are OAuth 1.0a).
4. Set `TWITTER_OAUTH_CLIENT_ID` and `TWITTER_OAUTH_CLIENT_SECRET` and redeploy. A value starting with
   `REPLACE` counts as unset.
5. Optional environment variables:
   - `GOOGLE_SAFE_BROWSING_API_KEY`: enables Google Safe Browsing v4 lookups in `/x/links` and `twitter_check_links`.
   - `TWITTER_DEMO_MODE=1`: shows sample data on `/x*` pages when X is not connected.
   - `CRON_SECRET`: enables `/internal/sweep` (scheduled in `vercel.json`) to poll live alerts and feed sources automatically.

> Note: New X apps must use **OAuth 2.0** (PKCE S256); X retires OAuth 1.0a on January 31, 2027.

X appears on **Connections → Services** once both are set.

Reading posts and lists needs a paid X API plan (or pay-per-use credits); X's free access allows little
more than posting and looking up the connected account. When X refuses or rate-limits a call, the tool
answers `twitter_rate_limited` or `twitter_not_allowed` and nothing else changes.

### Turning liking and reposting on

1. Set the app's permissions to **Read and write** in the X developer portal.
2. Set `TWITTER_ALLOW_ENGAGE=1` and redeploy. This registers `twitter_like` and `twitter_repost` for `editor`
   and `admin` connections, and Connect X then asks for `tweet.write` and `like.write`.
3. Each person chooses **Connect X** again and approves, then ticks **Like** or **Repost** on Files → From X.

### Turning posting on

1. Set the app's permissions to **Read and write** in the X developer portal.
2. Set `TWITTER_ALLOW_POST=1` and redeploy. This registers `twitter_create_post` for `editor` and `admin`
   connections, and Connect X then asks for `tweet.write`.
3. Each person who already connected chooses **Connect X** again on **Connections → Services** and approves
   posting, then ticks **Post** or **Reply** on Files → From X.

To turn it off again, unset `TWITTER_ALLOW_POST` (the tool disappears). Existing connections keep a token
that X would accept for posting, but nothing on the server can use it; reconnecting drops the permission.

## Disconnecting

Disconnecting X deletes the stored tokens, asks X to revoke both, clears the list of allowed accounts and
lists, and sets what assistants may do back to reading and searching. Connecting a different X account does
the same. If X doesn't confirm the revoke, remove Bot RBAC
on X under **Settings → Security and account access → Apps and sessions → Connected apps**.
