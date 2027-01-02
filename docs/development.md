# Development notes

Local setup, tests and pull requests are in [CONTRIBUTING.md](../CONTRIBUTING.md).
How the pieces fit, the data model and the trade-offs are in [architecture.md](architecture.md).

## Where the code is

Every module under `src/` and `api/` opens with a docstring saying what it is for; ruff (D100) fails a
module without one, so `head` on a file is the map. `server.build_app()` is the one place everything is
wired together, and nothing else imports it (`tests/test_repo_guards.py`). The overview diagram is in
[architecture.md](architecture.md#where-the-code-is).

## Implementation notes

### MCP and the server

- Uses the official MCP Python SDK (`mcp>=2.4,<2.5`). `ScopedMCP` in `server.py` is its `MCPServer` with our
  listing, role check and refusals. A minor version may move something we use, so the pin is to one: read its
  release notes, move the pin, and let `tests/test_wire.py` say what changed on the wire.
- Two protocols, one behaviour. A client up to 2025-11-25 opens with `initialize`; one from 2026-07-28 sends no
  opening, names its version in every request and may ask `server/discover`. The SDK picks by the
  `MCP-Protocol-Version` header. `ScopedMCP._opening_for_caller` puts the caller's own instructions in either
  answer. `tests/test_wire.py` holds the older clients to what they were always sent, and
  `tests/test_protocol_eras.py` holds the two protocols to the same answers. The gateway on a person's computer
  speaks both too, to the agent and to each server behind it (`tests/test_gateway_protocols.py`).
- To add an MCP method, write an SDK `Extension` and pass it to `create_mcp(extensions=[...])`. Its tools go
  through `ScopedMCP.add_tool`, so one without the role check is refused at startup. Its methods have no such
  net: each handler must read `current_principal` and decide.
- The dashboard is a separate Starlette app mounted next to `/mcp` and `/health`; `/mcp` is wrapped in the
  bearer middleware on its own, so the dashboard cookie and the MCP bearer are not interchangeable. `/mcp`
  accepts either a pre-shared `API_TOKENS` bearer or an OAuth access token from `/oauth/token`. Discovery
  documents under `/.well-known/` are public.
- The server runs in stateless JSON mode. Instead of relying on the ASGI lifespan to start the SDK's
  session manager (serverless runtimes may skip lifespan, or send the first request before startup finishes),
  `/mcp` starts a short-lived stateless session manager **inside each request**. This works the same under
  uvicorn, Vercel and test clients without lifespan.

### How dashboard pages behave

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
- Connections shows one section at a time. Its section links are plain `#services`, `#assistants` and
  `#roles` anchors, so every link and redirect to an anchor on the page (`#app-…`, `#role-card-…`) still
  works; `ui.js` sets `data-show` on the `[data-hash-tabs]` wrapper to the section holding the anchor and
  `app.css` hides the rest. It also moves each section's own id to `data-hash-id`, because otherwise the
  browser keeps scrolling to the tab while the page loads and hides the title and tabs. Without
  JavaScript the ids stay and every section shows, one under the other.
- An assistant card on Connections saves itself: `ui.js` hides its **Save changes**, posts the form as
  JSON on each change and shows the answer as a toast; a refused change puts the card back. Without
  JavaScript the button stays. `/oauth/grants/features` logs only a real change.
- The handoff on the home page is an example that works: `ui.js` makes its **Send** and **Change** act on the page
  alone, with no request to the server. Activity then comes in line by line, or all at once for someone who asked
  their device for less motion. Without JavaScript the two buttons are hidden.

### What the dashboard looks like and says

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
- Several waiting requests can be ticked and denied together (`deny_bar` in `_batch.html`, `POST /requests/deny`),
  never approved together: each approval is read on its own. `ui.js` fetches Inbox and Requests again when `sw.js`
  says something came in or the page is looked at again, and swaps the `data-fresh` parts. It asks with `?peek=1`,
  so nothing is marked read.
- The header menu lists every page as a plain link: Overview, Inbox, Files, Connections, Activity, Sharing,
  Mailbox, Vault, Terminal (the last four only where the server offers them), then **Help** (the public
  guides), **Settings** and **Sign out** as round icon buttons at the right. **Organizations** comes after
  Terminal only for someone who is in one or invited to one; anyone can make one under Settings. Admins reach Manage people from
  Settings. The names of the round buttons are tooltips and visually hidden labels on wide screens and
  written out in the phone menu. Icons come from `icon()` in `_icons.html`: line drawings in
  `currentColor`, always `aria-hidden`, always beside text that names them. Overview's cards and the
  empty states (`empty_icon()`) use the same set. Add a new icon there, not as a one-off SVG.
- Activity's day headings (Today, Yesterday, a date) and the Files **All / Assistants can open / Can’t open** filter are
  added by `ui.js` (`activityDays`, `fileFilter`), in the reader's time zone and on the rows of the page
  shown. Without JavaScript Activity stays one list with full dates and Files shows every row. The filter
  is set up again after a live search swaps the results in.
- Every page is white and dark blue, from the tokens at the top of `app.css`, for light and dark. Use the tokens, not a
  colour of your own. Buttons and boxes have nearly square corners (4px, 6px for cards). A state is always a word beside
  the colour, and yellow (`--asked`) is only ever a dot, since yellow words are not readable on white. The app icons and
  the link preview image (`templates/icons/`) use the same dark blue, `--deep`.
- Connections → Services names the services this server could offer but doesn't (their keys are not set)
  in one **Not on this server** card, from `DashboardContext.unoffered_connections()`.
- The menu is on every signed-in page, `/connect` included.
- Few words, nothing hidden: an option is on the page, not inside a fold. A `<details>` is only for a form a
  button opens (`disclosure-form` with a `btn` summary: Rename, Edit list) or a long record. No Beta or
  Experimental tags on pages (README.md says which parts are new), and no arrows; a guard test checks both.
- Adding an assistant is drawn by `connect_assistant()` in `_connect_assistant.html` (`connect_assistant_form()` inside
  Overview's step 3): one link to copy, the same for every app. Where each app takes it is in the guide (`/docs/connect#clients`), not on the page.
- Names in the UI: what a person connects is an **assistant** (not an app or an agent) on every dashboard
  page and the consent page; Terminal alone says **coding agents**, for tools such as Claude Code running
  on a computer. An assistant's Read only / Read and edit / Full is its **access level**; a set of files
  with its own MCP address is a **file list** (Connections → File lists; `agent_roles`
  in the code); a computer's list of tools is a **tool role** (Terminal → Tool roles). Pages under
  tabs keep one title (Inbox, Terminal) and the tab names the part; locations in text are written with commas (Settings, Connectors).
- The same action has the same word everywhere: a request, a question or a pairing is **approved** or **denied**
  (not declined), and what assistants may open is the **Allowed list**.
- Every page has one `h1`, one short line under it that says what the page is for, and at most one `primary`
  button that is the next step. An empty state says what goes there and links to how to start. A new term is explained
  in one line where it first matters. The setup order (service, file, assistant) is told by `_waiting.html` on Files
  and the steps on Overview.
- Accessibility (WCAG 2.2 AA) comes from the shared parts, so use them:
  - A label you can see: a `<label>` around the field, or `class="field-label"` above a search box or a link to copy.
    Borders of fields use `--field`, which is 3:1 against the page in light and dark.
  - An error about one field: give the field an `id` and pass it as `field=` to `flash()` or `action_done()` (the
    exceptions `VaultError`, `ShapeError`, `HoursError` and `AgentRoleError` carry it). `fieldError` in `ui.js` puts the message under the
    field, ties the two together, opens the form if it is folded and moves focus there. `data-needs="use=api"` on a field that shows only with a choice makes that choice first.
  - `showFlash` and `cardNote` announce through the live regions in `base.html`. An error stays until it is closed.
  - Tap targets are 44px: buttons, fields and `label.check` already are. Give a link that stands alone, not in a sentence,
    `class="lone-link"`.
  - Nothing moves with reduced motion on: one rule in `app.css` for every page, and `calm()` in `ui.js` for scrolling.
  - `tests/test_a11y_markup.py` checks the markup of every main page and `tests/browser/dashboard` runs axe. Both miss
    a lot: also go through a new page by keyboard, at 320px and at 200% zoom.
- A guide with four or more `<h2 id>` sections gets an "On this page" list (`site/_layout.html`, built by
  the `headings` filter in `rendering.py`). A guide that already has its own `.guide-toc` (the FAQ) keeps
  only that one.
