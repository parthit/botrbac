# Development notes

Local setup, tests and pull requests are in [CONTRIBUTING.md](../CONTRIBUTING.md).
How the pieces fit, the data model and the trade-offs are in [architecture.md](architecture.md).

## Where the code is

Every module under `src/` and `api/` opens with a docstring saying what it is for; ruff (D100) fails a
module without one, so `head` on a file is the map. `server.build_app()` is the one place everything is
wired together, and nothing else imports it (`tests/test_repo_guards.py`). The overview diagram is in
[architecture.md](architecture.md#where-the-code-is).

## Implementation notes

- Uses the official MCP Python SDK's `FastMCP` (`mcp>=1.30,<2`). In `mcp` 2.x `FastMCP` was renamed to `MCPServer`,
  so the 1.x line is pinned.
- The dashboard is a separate Starlette app mounted next to `/mcp` and `/health`; `/mcp` is wrapped in the
  bearer middleware on its own, so the dashboard cookie and the MCP bearer are not interchangeable. `/mcp`
  accepts either a pre-shared `API_TOKENS` bearer or an OAuth access token from `/oauth/token`. Discovery
  documents under `/.well-known/` are public.
- Dashboard search boxes show results as you type. A `GET` search form marked `data-live-search` is
  handled by `ui.js`: after a pause (`data-live-delay`, default 300 ms; `data-live-min` is the shortest text
  searched while typing) it fetches the URL the form would load and swaps in only the elements marked
  `data-live-region` (each needs an `id` the new page also has). The box keeps focus, so a phone keeps its
  keyboard; Enter and a changed filter search at once, Escape clears. Anything inside a region that
  `ui.js` sets up on load must also work when drawn in later (the batch bar, Pick again and times do).
  Without JavaScript, or when the answer is not that page, the form loads the page as before.
- Page loads feel instant where they can. `ui.js` swaps `<main>` for a skeleton when a link, tab or
  GET form has not loaded its page after 120 ms; `shapeOf()` in `ui.js` says what each page looks like
  (a new page needs a line there, and a path in `PAGE`), and the blocks reuse the real `.files`,
  `.card` and `.grid` boxes so nothing moves when the page lands. Downloads and exports are not in
  `PAGE`. Signed-in pages send a `Speculation-Rules` header naming `/speculation-rules.json`, which
  lets Chromium prefetch the header menu and page tabs on hover; a prefetch (`Sec-Purpose: prefetch`)
  leaves flash messages in the session, and every dashboard POST answers `Clear-Site-Data:
  "prefetchCache"` so a page fetched before a change is not shown after it. Only plain GET pages
  with no side effects belong in that menu or in `nav.tabs`.
- Dashboard buttons follow one rule. `primary` (solid) is a decision: Approve (in the Inbox and in the
  Requests table, where it still asks to confirm), Add from Google Drive, Allow on the consent page. `soft` (tinted) is the positive choice
  repeated down a list (Allow and Share on Files), so a page of rows is not
  a page of solid buttons and nothing in a list looks like the default. `danger` is a neutral outline
  (red only on hover) for Remove, Deny and Disconnect; each asks before it acts. Requests has no menu item of its own: it is the **Requests** filter
  of Inbox, and the menu marks Inbox there.
- An access request is drawn by the macros in `_request.html` wherever it shows (Inbox's item panel,
  the Requests table, `/requests/<id>`): `request_pill`/`status_pill`, `reason_quote` for an assistant's
  own words, and `quick_decide` for Approve / Deny / More choices. Change them there, not per page; the
  Inbox's facts (`inbox.py`) keep the request page's order.
- The header menu reads Overview, Inbox, Files, Connections, Terminal, Sharing, Activity, then **Help**
  (the public guides) and **Settings** as round icon buttons at the right, then the account menu (Manage
  people for admins, Sign out). Their names are tooltips and visually hidden labels on wide screens and
  written out in the phone menu. Icons come from `icon()` in `_icons.html`: line drawings in
  `currentColor`, always `aria-hidden`, always beside text that names them. Overview's cards and the
  empty states (`empty_icon()`) use the same set. Add a new icon there, not as a one-off SVG.
- Activity's day headings (Today, Yesterday, a date) and the Files **All / Assistants can open / Can’t open** filter are
  added by `ui.js` (`activityDays`, `fileFilter`), in the reader's time zone and on the rows of the page
  shown. Without JavaScript Activity stays one list with full dates and Files shows every row. The filter
  is set up again after a live search swaps the results in.
- Connections › Services names the services this server could offer but doesn't (their keys are not set)
  in one **Not on this server** card, from `DashboardContext.unoffered_connections()`.
- An assistant card on Connections saves itself: `ui.js` hides its **Save changes**, posts the form as
  JSON on each change and shows the answer as a toast; a refused change puts the card back. Without
  JavaScript the button stays. `/oauth/grants/features` logs only a real change.
- Connections shows one section at a time. Its section links are plain `#services`, `#assistants` and
  `#roles` anchors, so every link and redirect to an anchor on the page (`#app-…`, `#role-card-…`) still
  works; `ui.js` sets `data-show` on the `[data-hash-tabs]` wrapper to the section holding the anchor and
  `app.css` hides the rest. It also moves each section's own id to `data-hash-id`, because otherwise the
  browser keeps scrolling to the tab while the page loads and hides the title and tabs. Without
  JavaScript the ids stay and every section shows, one under the other.
- Names in the UI: what a person connects is an **assistant** (not an app or an agent) on every dashboard
  page and the consent page; Terminal alone says **coding agents**, for tools such as Claude Code running
  on a computer. An assistant's Read only / Read and edit / Full is its **access level**; a set of files
  with its own MCP address is a **file list** (Connections › File lists; `agent_roles` and “named role”
  in code and docs); a computer's list of tools is a **tool role** (Terminal › Tool roles). Pages under
  tabs keep one title (Inbox, Terminal) and the tab names the part; locations in text are written with ›.
- A guide with four or more `<h2 id>` sections gets an "On this page" list (`site/_layout.html`, built by
  the `headings` filter in `rendering.py`). A guide that already has its own `.guide-toc` (the FAQ) keeps
  only that one.
- The server runs in stateless JSON mode. Instead of relying on the ASGI lifespan to start FastMCP's
  session manager (serverless runtimes may skip lifespan, or send the first request before startup finishes),
  `/mcp` starts a short-lived stateless session manager **inside each request**. This works the same under
  uvicorn, Vercel and test clients without lifespan.

## Claude Code in this repository

Most changes are written by coding agents in long, unattended cloud sessions, so the rules they must
keep are in files Claude Code enforces, not only in [AGENTS.md](../AGENTS.md):

- **Deny rules** in `.claude/settings.json`. Claude can't read `.env` or the credential files that
  `.gitignore` lists, run git commands that throw away uncommitted work, force-push, push to `main` or
  push a tag (a `v*` tag starts a release), merge a pull request, publish (`uv publish`, `twine`,
  `npm publish`, `gh release create`), run `vercel`, or deploy and change environment variables through
  the Vercel connector. It also can't edit the files that decide what passes: `.claude/hooks/`, the
  settings files, `scripts/check`, `REVIEW.md` and `.github/CODEOWNERS`. A Bash rule matches the text of
  the command only, so these catch mistakes, not someone set on getting round them; branch rules on
  `main` and CI are what actually stop a merge. Claude Code reads the file only when it is started from
  the repository root.
- **A Stop hook** (`.claude/hooks/on-stop.sh`). In a cloud session (`CLAUDE_CODE_REMOTE=true`) Claude
  can't end its turn until `scripts/check` passes: a failure is sent back to it (exit 2) with the last
  80 lines of output. After three failed tries in a row it may stop, with a notice. A turn that changed
  nothing since the last run that passed stops at once. On your own computer the hook does nothing,
  because hooks run outside any sandbox.
- **A verify skill** (`.claude/skills/verify/SKILL.md`): how to try a change by running it, with
  [`scripts/demo_server.py`](../scripts/demo_server.py) serving the real dashboard and `/mcp` with
  made-up data and no Google account.
- **Review rules** in [REVIEW.md](../REVIEW.md). The review workflow reads them from `main`, so a pull
  request can't change its own review.

To change any of these files, edit them yourself; the deny rules stop an agent from doing it.
