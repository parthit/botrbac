# Getting found: search, directories and launch posts

For the maintainer. Bot RBAC does not show up when someone searches for access control for AI
assistants, or even for "Bot RBAC", because search engines and AI assistants find a tool through
links and mentions elsewhere, and there are almost none yet. The site itself is ready (titles,
descriptions, structured data, `sitemap.xml`, `robots.txt` open to AI crawlers, `llms.txt`). This
page lists the steps that need your accounts, with text ready to paste. Do them in this order.

Name it the same way everywhere: **Bot RBAC**, with "MCP server" or "access control for AI
assistants" next to it, and a link to `https://botrbac.com` and the GitHub repository. "Bot RBAC" on
its own collides with years of "RBAC on bots" pages from RPA vendors.

## 1. Search engines (do this first; about 20 minutes)

- **Google Search Console** (`search.google.com/search-console`): add a *Domain* property for
  `botrbac.com` and verify it with the TXT record Google gives you (Vercel → Domains → DNS records).
  Then **Sitemaps** → submit `https://botrbac.com/sitemap.xml`, and use **URL inspection** →
  *Request indexing* on `/`, `/docs/access-control-for-ai-assistants` and
  `/docs/limit-google-drive-access`.
- **Bing Webmaster Tools** (`bing.com/webmasters`): choose *Import from Google Search Console*. Bing's
  index also feeds several AI assistants' web search, so this one matters more than its share of
  searches suggests.
- After two to four weeks, check **Performance → Queries** in Search Console. The queries people
  really use are the next guide pages to write.

## 2. The GitHub repository (2 minutes)

GitHub's description and topics are what search engines and GitHub's own search read first. On the
repository page, the gear next to **About**:

- **Description:** `Access control (RBAC) for AI assistants: an MCP server that gives Claude, ChatGPT and coding agents only the Drive, Notion and OneDrive files you allow.`
- **Website:** `https://botrbac.com` (already set)
- **Topics** (add to the existing ones): `ai-assistant`, `ai-security`, `llm-security`,
  `model-context-protocol`, `chatgpt`, `permissions`, `coding-agents`

## 3. MCP directories

People looking for an MCP server search these, and AI assistants read them. Each listing is also a
link back to the site.

| Directory | How | Status |
| --- | --- | --- |
| Official MCP Registry | `server.json` in the repo; publish with `mcp-publisher` (below) | Not published |
| Glama (`glama.ai/mcp/servers`) | *Add server* with the GitHub URL; `glama.json` in the repo proves you maintain it | Not submitted |
| Smithery (`smithery.ai/new`) | Add a remote server: `https://botrbac.com/mcp` | Not submitted |
| PulseMCP (`pulsemcp.com/submit`) | Submit the GitHub URL; it also reads the official registry | Not submitted |
| mcp.so | *Submit* with the GitHub URL | Not submitted |
| awesome-mcp-servers (`github.com/punkpeye/awesome-mcp-servers`) | Pull request adding one line (below) | Not submitted |

Update the Status column as you go.

### What a directory's crawler reads without signing in

Directories (Glama, HostedMCP, mcpbeat and others) call `/mcp` with no key to see whether the server
is up. That call is refused, and shows on **Activity** as "An app asked to connect without a key".
Two public documents give those crawlers something to read instead, in the format of the MCP Server
Card extension ([SEP-2127](https://modelcontextprotocol.io/seps/2127-mcp-server-cards)):

- `GET /mcp/server-card`: the Server Card. Name, title, description, version, website, repository,
  icon, and the address and protocol versions to connect with.
- `GET /.well-known/ai-catalog.json`: the AI Catalog. One entry that points at the card, for a crawler
  that knows only the domain.

Neither lists tools: the extension leaves them out, because what a caller may use is only known after
sign-in. A directory that wants the tool list still has to sign in with a test account. The card
repeats `server.json`; `tests/test_server_card.py` fails when the two differ, so change the words in
both (`src/scoped_drive_mcp/server_card.py`). A copy with no `APP_BASE_URL` serves neither.

### Official MCP Registry

`server.json` at the root describes the hosted server (`io.github.parthit/botrbac`, remote
`https://botrbac.com/mcp`). The `io.github.parthit/` name is proved by signing in to GitHub as
`parthit`. Its `version` must equal the package version; a test checks that, and
[releasing.md](releasing.md) step 2 bumps it. Publish once now and again after each release:

```bash
# Install mcp-publisher from https://github.com/modelcontextprotocol/registry/releases
mcp-publisher login github
mcp-publisher publish
curl -s "https://registry.modelcontextprotocol.io/v0.1/servers?search=botrbac"
```

### Text for the directories

Short description (100 characters or fewer):

> Access control for AI assistants: only the Google Drive, Notion and OneDrive items you allow.

Longer description:

> Bot RBAC is an open-source MCP server that applies role-based access control between AI assistants
> and your files. Connect Claude, ChatGPT, Grok or Cursor to one address, tick the Google Drive,
> Notion or OneDrive items each one may use, and give it a role (Read only, Read and edit, Full).
> Every call is checked before it reaches the service; anything else is refused with an approval
> link for you. Google Drive access uses the `drive.file` scope, so Google itself keeps the rest of
> your Drive closed. Bot RBAC Terminal does the same for coding agents (Claude Code, Codex, Cursor,
> Gemini CLI): allowed tools and shell programs per computer. MIT licensed; hosted at botrbac.com or
> self-hosted on Vercel's free plan.

Tags: `access-control`, `rbac`, `security`, `google-drive`, `notion`, `onedrive`, `mcp`, `claude`,
`chatgpt`, `coding-agents`.

### awesome-mcp-servers line

Read the list's CONTRIBUTING file first; its format and categories change. At the time of writing a
line in the *Security* category looks like this (🐍 Python, ☁️ cloud service, 🏠 can run locally):

```markdown
- [parthit/botrbac](https://github.com/parthit/botrbac) 🐍 ☁️ 🏠 - Role-based access control for AI assistants: they reach only the Google Drive, Notion and OneDrive items you allow, checked on every call, with approval links for the rest.
```

## 4. Package indexes

Claim `botrbac` on PyPI ([launch.md](launch.md#blockers-do-these-first), blocker 1). A PyPI page is
one more well-ranked page with the name and description, and some directories read it.

## 5. Launch posts

Post only after the blockers in [launch.md](launch.md) are done, and use its "Questions to expect"
for the replies. Say plainly what it is not: new, one maintainer, no external audit. Being honest
about that is what makes people on these sites trust a security tool. Space the posts out over a week
or two, and answer every comment on the first day.

**Show HN** (`news.ycombinator.com/submit`, link to the GitHub repository, not the homepage):

> Show HN: Bot RBAC – give AI assistants only the Drive files you pick
>
> When I connected Claude and ChatGPT to Google Drive, they could reach the whole Drive. Bot RBAC is
> an MCP server that sits in between: you tick the files and folders an assistant may use, give it a
> role, and every call is checked before anything goes to Google. Everything else is refused, with an
> approval link for you.
>
> It asks Google only for drive.file, so Google itself keeps the rest of the Drive closed to the
> server; the allowlist is a second check per assistant. Notion and OneDrive work too, and a
> terminal mode puts Claude Code or Codex behind a role (allowed tools and shell programs).
>
> It is a few weeks old, one maintainer, no external audit, MIT licensed. You can use the hosted copy
> or run it on Vercel's free plan. The threat model and limits are in docs/security.md. I'd value
> feedback on the design, especially from anyone who has tried to sandbox assistant access another way.

**Reddit** (r/mcp, r/ClaudeAI, r/ChatGPTPro; read each subreddit's self-promotion rules first, and
post as the person who built it):

> I built an MCP server so Claude/ChatGPT only see the Drive folders I choose
>
> Built-in Drive connectors are all-or-nothing. Bot RBAC is an open-source MCP server where you tick
> the folders an assistant may use and give it a role (read only by default). Anything else is
> refused with an approval link. Works with Claude, ChatGPT (developer mode), Grok and Cursor; Notion
> and OneDrive optional. Free, MIT, self-hostable. Guide: https://botrbac.com/docs/limit-google-drive-access
> Feedback welcome, including on what would make you trust (or not trust) a tool like this.

**dev.to article:** a draft titled "RBAC for AI assistants: two different things share the name" is
ready to paste in [posts/rbac-for-ai-assistants.md](posts/rbac-for-ai-assistants.md). A dev.to post
already ranks for "RBAC for AI assistants", so this is the quickest way onto that results page.

**Also worth it, when there is time:** a second article on how the two checks work
(the `drive.file` wall plus the allowlist), with a link to the repository; Product Hunt once the
hosted site has had a few weeks of steady use; replies to existing threads where people ask how to
limit an assistant's Drive access, written as an answer first and a link second.

## 6. What is already done in the repository

- Guide pages for the searches people type, all in the sitemap and `llms.txt`:
  `/docs/access-control-for-ai-assistants`, `/docs/limit-google-drive-access`, `/docs/compare`,
  `/docs/notion-ai-assistant-access`, `/docs/onedrive-ai-assistant-access`,
  `/docs/claude-code-permissions` and `/docs/prompt-injection-mcp`. `/docs/compare` is the link to
  give the authors of comparison articles (section 7). Recheck its table every few months: it is
  dated, and competitors change.
- Structured data names `botrbac` and "Bot RBAC MCP server" as other ways of writing the name.
- The homepage title and description say "AI assistants", not only "AI agents".
- `/docs/access-control-for-ai-assistants` is titled "RBAC for AI assistants" (title, heading, first
  sentence and menu label), and the homepage links to it with those words. On 14 December 2026 that
  search returned Grafana's, OpenAI's and Red Hat's RBAC docs and one dev.to article, none from us.

## 7. Who already ranks, and where to be mentioned

On 10 December 2026 a search for limiting ChatGPT or Claude to one Drive folder returned Google's own
Drive MCP docs, PortEden (a commercial scoped Drive MCP server, listed on mcp.so), and comparison
articles such as Activepieces' "Google Drive MCP server options compared 2026", fast.io's "What data
can Claude access through connectors?" and Composio's Google Drive MCP guide. Ask the authors of the
comparison articles to consider Bot RBAC for their next update: one short, polite email each, with
the guide link and what is different (open source, `drive.file`, a role per assistant).
- `server.json` (MCP Registry) and `glama.json` (Glama ownership).
- A Server Card at `/mcp/server-card` and an AI Catalog at `/.well-known/ai-catalog.json`, for
  directory crawlers (section 3).
