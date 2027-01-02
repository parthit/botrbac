# Notion

**Status: beta.** Works and is tested against a fake Notion; newer than the Drive core, and details may change. See the [maturity table](../README.md#how-mature-each-part-is).

Notion is an optional second connection, next to Google Drive. Assistants can **read** the Notion pages and
databases a person allows. They cannot edit Notion.

A deployment can opt in to one write: with `NOTION_ALLOW_CREATE=1`, assistants allowed to edit can also
**create a new page** under an allowed page, or **add a row** to an allowed database
([Creating a page](#creating-a-page)). It is off by default, and nothing can ever change, move or delete
a page that already exists.

## How access works

There are two gates, both checked on every call:

1. **Notion's consent screen.** Connecting Notion opens Notion's own screen, where the person picks a
   workspace and the pages to share with Bot RBAC. Anything not picked is invisible to the server.
   Each person connects one workspace at a time; connecting again replaces it.
2. **Bot RBAC's Notion allowlist.** On **Files → Notion**, the person chooses **Allow** on the pages
   and databases their assistants may read. Everything inside an allowed page (sub-pages, databases,
   rows) is included, like a file in an allowed Drive folder. Allowed pages are listed, with Drive and OneDrive
   items, on **Files → Allowed**.

To share more pages with Bot RBAC, use **Pick pages in Notion** on the same tab, or on the
Notion card under **Connections → Services**. That reopens Notion's
screen.

Disconnecting Notion clears the list of allowed Notion pages, and so does connecting a different
workspace. A token refresh that finishes after Disconnect (or an admin reset) is not saved, and the
new tokens it got are revoked at Notion, so the connection cannot come back. An @-mention of a page or
database that the list does not cover reads as `[page mention]`, without its title. A copy of a synced block shows content from another page; it is read only when that page is
allowed too.

A row's relation and rollup values are never shown: they come from other pages. A formula is worked out
by Notion and can reach through a relation into a page the list does not cover, so its value is shown
only when the database's formula reads nothing but the row's own properties. Any other formula (one that
names a relation, a rollup or such a formula, or one Bot RBAC cannot follow) reads as
`[formula hidden: it may use pages that are not allowed]`.

Content nested deeper than Bot RBAC reads is marked `[nested content not shown]`. When Notion's sign-in
service is down while a token needs refreshing, tools answer `notion_unavailable` (try again later), not
`notion_reconnect`.

## Tools

| Tool | What it does |
|---|---|
| `notion_list_pages` | The allowed pages and databases |
| `notion_read_page` | Text of an allowed page (or rows of a database). Takes an id or a Notion URL |
| `notion_search` | Notion's search (titles only), filtered to what is allowed. A broad search may miss a page: each answer says so, in the same words whatever else matches |

Those three are read-only and available to every app role. All Notion tools are registered only when
Notion is configured on the server.

### Creating a page

Off by default. It exists only on a server with `NOTION_ALLOW_CREATE=1`; without that the tool is not
registered, no role is offered it, and the dashboard and privacy page say Notion is never edited.

| Tool | What it does |
|---|---|
| `notion_create_page(parent_page_id, title, content?, properties?)` | A new page under an allowed page (or a page inside one), or a new row in an allowed database |

With the setting on, only `editor` and `admin` connections (**Read and edit** and **Full**, the ones that can write to Drive)
have this tool. Read only connections do not see it and are refused if they call it.

- **Where.** `parent_page_id` (an id or a Notion URL) must pass the same check as a read: an allowed
  page or database, or one under an allowed page. Anything else gets the same `not_allowed` answer as
  `notion_read_page`. When the parent is a database the new page is a row in it
  ([Adding a row to a database](#adding-a-row-to-a-database)).
- **What.** `content` is plain text. The server turns it into simple blocks: paragraphs (a blank line
  ends one), `#`/`##`/`###` headings, `-` and `1.` list items, `- [ ]` to-dos, `>` quotes, ``` code and
  `---` dividers. Inline Markdown such as `**bold**` or links stays as typed. Callers cannot send Notion
  block JSON.
- **Limits.** Title up to 200 characters, content up to 20,000 characters and 100 blocks. Over a limit is
  an `invalid_input` error; nothing is cut off silently.
- **After.** The new page sits under an allowed page or database, so assistants can read it at once. The allowlist
  itself does not change.
- **Never.** No tool edits, appends to, moves, trashes or deletes a Notion page.

#### Adding a row to a database

Give a database as `parent_page_id` and the new page becomes a row in it. `title` goes in the database's
title property and `content` is the row's page body, as above. `properties` is optional: a flat map from
a property's exact name to a simple value.

```json
{
  "parent_page_id": "https://www.notion.so/Tasks-1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
  "title": "Fix login",
  "content": "- [ ] reproduce on staging",
  "properties": {"Status": "In progress", "Tags": ["bug"], "Estimate": 2, "Due": "2026-12-24"}
}
```

| Property type | Value |
|---|---|
| `rich_text` | Text, up to 2,000 characters. Stored as plain text |
| `number` | A number |
| `checkbox` | `true` or `false` |
| `select`, `status` | The exact name of an option the property already has |
| `multi_select` | A list of such names, up to 20 |
| `date` | `2026-09-15`, or a date and time with an offset: `2026-09-15T14:30:00Z` |
| `url` | A web address starting with `https://` or `http://` |
| `email`, `phone_number` | Text on one line, up to 200 characters |

- **Refused, never dropped.** A name the database does not have, a type not in the table (people,
  relation, files, formula, rollup, created time and the rest) or a value that does not fit is an
  `invalid_input` error that names the property and creates nothing. The answer lists the database's
  properties, their types and their options in `database_properties`, marked as untrusted Notion content.
- **No new options.** Notion would add an unknown select or multi-select option to the database. That
  changes something that exists, so only existing option names are accepted.
- **Limits.** Up to 20 properties in one call, on top of the title, content and block limits above.
  Properties left out stay empty; a date range, a time zone name or a template cannot be set.
- `properties` with a page as the parent is an `invalid_input` error.
- The server reads the database's properties with Notion API version `2022-06-28`. On it Notion refuses
  to describe a database that has more than one data source, so a row cannot be added to one.

Creating pages needs the **Insert content** capability on the Notion connection (see below). Without it
Notion refuses, nothing is created, and the tool returns `notion_cannot_create` with what to change. Bot
RBAC never asks Notion for more by itself, and reading keeps working either way.

## Set it up (operator)

1. In Notion, open **Developer tools → Developer connections → New connection**. Choose **OAuth**.
2. Add the redirect URI `<APP_BASE_URL>/connect/notion/callback`.
3. Give it the **Read content** capability, and user information without email addresses. Add **Insert
   content** only if you also set `NOTION_ALLOW_CREATE=1` so assistants can create pages. Leave **Update
   content** off: Bot RBAC never uses it.
4. Set `NOTION_OAUTH_CLIENT_ID` and `NOTION_OAUTH_CLIENT_SECRET` and redeploy. A value starting with
   `REPLACE` counts as unset.

Notion appears on **Connections → Services** once both are set.

If it doesn't work:

| Symptom | Fix |
| --- | --- |
| Notion is listed under **Not on this server** on **Connections → Services** | One of the two variables is missing, empty or still starts with `REPLACE`, or `APP_BASE_URL` is unset. Set them and redeploy |
| Notion shows an error about the redirect URI instead of its consent screen | The connection's redirect URI must be exactly `<APP_BASE_URL>/connect/notion/callback`: same scheme and host, no trailing slash |
| "Notion connection expired" | Connecting took too long or finished in another browser. Start again from **Connections → Services** |
| A page is missing from **Files → Notion** | It wasn't shared on Notion's screen. Use **Pick pages in Notion** on that tab |
| An assistant gets `not_allowed` for a page you can see there | Sharing it with Bot RBAC isn't enough: choose **Allow** on it (or on a page above it) |

### Turning page creation on

Both switches are needed. Either one alone leaves Notion read-only.

1. Set `NOTION_ALLOW_CREATE=1` and redeploy. This registers `notion_create_page` for `editor` and `admin`
   connections and changes what the dashboard and privacy page say about Notion.
2. In Notion, open the connection (**Developer tools → Developer connections → your connection →
   Configuration → Capabilities**), tick **Insert content** and save.
3. Each person who already connected chooses **Pick pages in Notion** on **Connections → Services**, so
   Notion's screen shows the new permission and they can accept it.
4. Give the assistant **Read and edit** or **Full** on its connection, and allow the parent page or
   database on **Files → Notion**.

The person's own Notion account must also be able to edit the parent page or database. To turn creation off again,
unset `NOTION_ALLOW_CREATE` (the tool disappears) and untick **Insert content**.
