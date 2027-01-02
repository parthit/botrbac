# X (Twitter)

**Status: experimental.** Added after 0.1.0. X's permission covers the whole account except direct messages, so Bot RBAC's list is the only check. It may change or be removed. See the [maturity table](../README.md#how-mature-each-part-is).

X is an optional connection, next to Google Drive. Assistants can **read** recent posts from the X accounts
and lists a person allows, and search recent posts by those accounts.

A deployment can opt in to writes: with `TWITTER_ALLOW_POST=1`, assistants allowed to edit can also
**post** and **reply** on the person's account ([Posting](#posting)); with `TWITTER_ALLOW_ENGAGE=1`, they can
**like** and **repost** posts by allowed accounts ([Liking and reposting](#liking-and-reposting)). Both are
off by default. Each person then chooses which of these their assistants may do
([What assistants may do](#what-assistants-may-do)). Nothing ever follows, unfollows, sends a direct message
or deletes a post.

## What assistants may do

On **Files → X**, under **What your assistants may do on X**, the person ticks the actions their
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
  when it is ticked, the X connection was granted what it needs, and the calling assistant's access level and own
  switches allow it.
- **It adds to the access level, never replaces it.** Writes still need an editing connection (**Read and edit** or
  **Full**). A ticked write does nothing for a read-only assistant.
- **Then per assistant.** Under **Connections → Assistants**, each connected app has two switches (also on
  its consent page, once X is connected): **X (Twitter)**, whether it reaches X at all, and **Act on X for you**, whether it may
  use the write actions ticked here. So Claude can post while Cursor only reads and Grok can't see X.
  An app without **X (Twitter)** has no `twitter_` tools; one without **Act on X for you** has no
  write tools. Both start unticked when you approve a new assistant. Assistants approved before the switches existed keep
  **X (Twitter)** and start without **Act on X for you**.
  Pre-shared `API_TOKENS` have no switches: only their access level and this list apply.
- **The allowed accounts and lists stay visible.** `twitter_list_allowed` lists them even with Read and
  Search off, so an assistant can tell the person what it could reach; it can't read any post.
- **A choice outlives the setting.** If the operator turns `TWITTER_ALLOW_POST` or `TWITTER_ALLOW_ENGAGE`
  off, the tools disappear but each person's ticks are kept; turning the setting on again brings them back.
- **Reset** to reading and searching only when X is disconnected, a different X account is connected, or an
  admin resets the account. Each change is on Activity.

If X did not grant what an action needs (the person connected before the deployment offered it, or
unticked it on X's screen), the page says so next to the action and shows **Reconnect X**.

### Reconnecting X

**Reconnect X** is on **Files → X** and on the X card under **Connections → Services**. It shows when the
connection lacks a permission this deployment offers, and on **Files → X** also when X has ended the
connection. It asks X for everything the deployment offers, and there is no need to disconnect first.

- **The same X account** keeps the allowed accounts and lists and the ticked actions. Newly approved actions
  stay off until the person ticks them.
- **A different X account** clears the allowed list and sets the actions back to reading and searching. The
  page says so next to the button.
- **Cancelling, or an error on the way**, leaves the stored connection as it was.
- **Disconnect** is different: it deletes the tokens, asks X to revoke them, clears the allowed list and
  resets the actions.

## How access works

X's permissions cover the whole account: `tweet.read`, `users.read`, `list.read` and `follows.read` let the server read
anything the person's X account can see. X can't limit that to some accounts, so **Bot RBAC's X allowlist
is the only limit on assistants**, like OneDrive's.

On **Files → X**, the person allows:

- **Accounts**, by typing an `@handle` or an `x.com/handle` link. Bot RBAC looks the account up and stores
  its numeric id, never the handle, so an account that changes its handle stays the same entry, and a handle
  someone else takes over later is not allowed by accident.
- **Lists**, from **Your lists** (the lists the connected account owns) or by a list link
  (`x.com/i/lists/<id>`). A private list stays readable only while the connected account can see it.
  A list's timeline shows whoever is on it when it is read, and only the list's owner decides that. A list
  someone else owns, allowed by its link, can gain members later without the person knowing, and those
  accounts' posts then show in `twitter_read_timeline` for it (they still can't be read alone, searched,
  replied to, liked or reposted unless the account is allowed too). Allow a list you don't own only if you
  trust its owner.
- **Everyone you follow**, with **Sync who you follow**. It adds each account you follow as its own entry
  (by id, as above) and removes the ones an earlier sync added that you no longer follow. It runs only when
  you press it, so press it again after you follow or unfollow someone.
  - Accounts you allowed yourself, by handle or with **Allow your followers**, are never removed by a sync,
    even if you also follow them. To keep an account a sync added, allow it by its handle.
  - Accounts added by **Allow everyone you follow**, before this button replaced it, aren't marked as coming
    from your follows, so a sync keeps them. To have syncs manage them, choose **Remove all accounts**, then
    **Sync who you follow**, then add back any you don't follow.
  - One sync reads at most 1,000 accounts. If you follow more, or X's answer is incomplete, it adds what it
    read and removes nothing; the page says so.
- **Your followers**, at once, with **Allow your followers**. It only adds, up to 1,000 accounts. Anyone can
  follow an account, so the button asks first.
- Both need X's `follows.read` scope: a connection made before it was asked for shows a note and
  **Reconnect X**.
- **Search** above the allowed list finds an account or list by handle or name. It shows once more than eight are
  allowed, and reads only the stored list, so searching never calls X.
- **Remove all accounts** takes every allowed account off the list at once; allowed lists stay.

What each tool may read:

| Tool | Reads |
|---|---|
| `twitter_list_allowed` | The allowed accounts and lists (from Bot RBAC's store; X is not called) |
| `twitter_read_timeline(source, max_results?)` | Recent posts of one allowed account, or of one allowed list |
| `twitter_read_post(post_id, offset?)` | One post, only when its author is an allowed **account** |
| `twitter_search(query, max_results?)` | X's recent search (about seven days), limited to allowed **accounts** |

`source` may be an id from `twitter_list_allowed` (`user:<id>` or `list:<id>`), an `@handle` or an x.com
link; a handle is looked up at X and compared by id. A post seen in an allowed list's timeline whose author
is not an allowed account can't be read alone with `twitter_read_post`.

`list_allowed` shows the same accounts and lists under `services.x`. `twitter_read_timeline` and
`twitter_search` return up to 100 posts in one call and have no further pages. File lists
(`/mcp/role/<role>`) carry Drive tools only, so the X tools are not available through one.

Something not allowed and something that does not exist get the same `twitter_not_allowed` answer. Post
text is untrusted data, wrapped in markers like shared files.

### Links and X Articles

X shortens every link in a post to `t.co`, which most assistants can't open. Bot RBAC asks X where each
link leads and puts that address in the text in its place. Under the post, a `[link]` line gives the address
again with the page's title and description when X has them, so an assistant often doesn't need to open the
page. A link X says nothing about stays as its `t.co` address.

When a post carries an **X Article**, its title and text follow the post on an `[article]` line, and the
post's entry has `"article": true`. X decides how much of an article its API returns: the whole text
(`article.plain_text`) when it sends it, else the preview. If X sends an article with no text where Bot RBAC
looks, the server logs the names of the fields X sent (never their contents).

### Long posts and articles

One answer holds at most `MAX_CHARS` characters of text (100,000 unless the operator changed it; the
markers around the text are not counted, as for files). A longer post is read in parts:

- `twitter_read_post(post_id, offset?)` answers `"truncated": true` and a `next_offset`. Call it again with
  `offset` set to that for the next part, until an answer has no `next_offset`. A part that has more after
  it ends at the end of a line when there is one in the second half of the part; otherwise it is cut at
  the limit. Every call checks the allowlist and reads the post from X again. The
  furthest `offset` is ten times `MAX_CHARS`; past that the answer has a note and no `next_offset`.
- `twitter_read_timeline` and `twitter_search` keep whole posts: one that would not fit is left out with the
  ones after it, and the answer says `"truncated": true`. Only a first post that is too long by itself is
  cut. Its entry in `posts` then has `"truncated": true` and `next_offset`, and `note` says to continue it
  with `twitter_read_post`.

All of this is in the same untrusted block as the post text. Bot RBAC never opens a link itself; it only
passes on what X returns for a post that already passed the allowlist check.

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
| `twitter_create_post(text, reply_to?)` | A public post on the person's account, or a reply to a post by an allowed account |

- **Who.** With the setting on, only `editor` and `admin` connections (**Read and edit** and **Full**) have
  this tool. Read only connections do not see it and are refused if they call it.
- **The person ticks it.** **Post** and **Reply** start off on Files → X; a call for one that is off
  answers `twitter_action_off`.
- **The person approves too.** X's screen asks the person to allow posting. If they did not (or connected
  before posting was turned on), the tool answers `twitter_cannot_post` and they choose **Reconnect X**.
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
  reposting), the tool answers `twitter_cannot_engage` and the person chooses **Reconnect X**.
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

X appears on **Connections → Services** once both are set; until then it is listed there under **Not on this server**.

Reading posts and lists needs a paid X API plan (or pay-per-use credits); X's free access allows little
more than posting and looking up the connected account. When X refuses or rate-limits a call, the tool
answers `twitter_rate_limited` or `twitter_not_allowed` and nothing else changes.

### Turning liking and reposting on

1. Set the app's permissions to **Read and write** in the X developer portal.
2. Set `TWITTER_ALLOW_ENGAGE=1` and redeploy. This registers `twitter_like` and `twitter_repost` for `editor`
   and `admin` connections, and Connect X then asks for `tweet.write` and `like.write`.
3. Each person who already connected chooses **Reconnect X** and approves, then ticks **Like** or **Repost** on Files → X.

### Turning posting on

1. Set the app's permissions to **Read and write** in the X developer portal.
2. Set `TWITTER_ALLOW_POST=1` and redeploy. This registers `twitter_create_post` for `editor` and `admin`
   connections, and Connect X then asks for `tweet.write`.
3. Each person who already connected chooses **Reconnect X** on **Connections → Services** and approves
   posting, then ticks **Post** or **Reply** on Files → X.

To turn it off again, unset `TWITTER_ALLOW_POST` (the tool disappears). Existing connections keep a token
that X would accept for posting, but nothing on the server can use it; reconnecting drops the permission.

## Disconnecting

Disconnecting X deletes the stored tokens, asks X to revoke both, clears the list of allowed accounts and
lists, and sets what assistants may do back to reading and searching. Connecting a different X account does
the same. If X doesn't confirm the revoke, remove Bot RBAC
on X under **Settings → Security and account access → Apps and sessions → Connected apps**.
