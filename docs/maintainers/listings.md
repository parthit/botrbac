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

## 2. The GitHub repository: done

The description, website and topics are set (checked 22 December 2026). GitHub's own search and search
engines read them first, so change them when the product changes.

## 3. MCP directories

People looking for an MCP server search these, and AI assistants read them. Each listing is also a
link back to the site.

Checked on 23 December 2026. What is said about Smithery and PulseMCP comes from search results, not
from their own pages.

| Directory | How | Status |
| --- | --- | --- |
| Official MCP Registry | `server.json` in the repo; each release publishes it (below) | Listed, 0.3.0 |
| Glama (`glama.ai/mcp/servers/parthit/botrbac`) | `glama.json` in the repo proves you maintain it | Listed; its page says "Not tested" |
| LobeHub (`lobehub.com/mcp/parthit-botrbac`) | Nothing to submit | Listed; its page says "Unvalidated" |
| Smithery (`smithery.ai`) | None: it closed its hosting on 31 October 2026 and stays up as a public directory ([notice](https://www.smithery.ai/future)) | Skip |
| PulseMCP (`pulsemcp.com`) | None: direct submissions are reported paused, with listings to come from the official registry | Nothing to do |
| mcp.so | Paid only: $69 or $99 on its submit page | Not listed. Skip |
| awesome-mcp-servers (`github.com/punkpeye/awesome-mcp-servers`) | Pull request adding one line (below) | [Open since 16 December](https://github.com/punkpeye/awesome-mcp-servers/pull/23285) |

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
`https://botrbac.com/mcp`). Its `version` must equal the package version; a test checks that, and
[releasing.md](releasing.md) step 2 bumps it.

Each release publishes it, with no login or stored key: the registry allows the `io.github.parthit/` name
because the workflow runs in this repository. If a version is missing, run it by hand: Actions →
**MCP Registry** → **Run workflow**, on `main`. To see what is listed:

```bash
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

Read the list's CONTRIBUTING file first; its format and categories change. It now refuses a pull
request unless this repository's README or website links to the Glama listing. The README does, under
*Getting help*: say so in the pull request. At the time of writing, a line in the *Security*
category looks like this (🐍 Python, ☁️ cloud service, 🏠 can run locally):

```markdown
- [parthit/botrbac](https://github.com/parthit/botrbac) 🐍 ☁️ 🏠 - Role-based access control for AI assistants: they reach only the Google Drive, Notion and OneDrive items you allow, checked on every call, with approval links for the rest.
```

## 4. Package indexes: done

`botrbac` is on [PyPI](https://pypi.org/project/botrbac/) (0.3.0). Its page is the README, so it updates
with each release.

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
- `server.json` (MCP Registry) and `glama.json` (Glama ownership).
- A Server Card at `/mcp/server-card` and an AI Catalog at `/.well-known/ai-catalog.json`, for
  directory crawlers (section 3).

## 7. Who already ranks, and where to be mentioned

On 10 December 2026 a search for limiting ChatGPT or Claude to one Drive folder returned Google's own
Drive MCP docs, PortEden (a commercial scoped Drive MCP server, listed on mcp.so), and comparison
articles such as Activepieces' "Google Drive MCP server options compared 2026", fast.io's "What data
can Claude access through connectors?" and Composio's Google Drive MCP guide. Ask the authors of the
comparison articles to consider Bot RBAC for their next update: one short, polite email each, with
the guide link and what is different (open source, `drive.file`, a role per assistant).

## 8. Check once a month whether assistants name us

Ask each question in a new chat with web search on and memory off, in ChatGPT, Claude and Perplexity.
Do not put "Bot RBAC" in the question, except in number 10. Keep the wording the same every month.

1. How do I let ChatGPT see only one Google Drive folder?
2. How do I limit which Google Drive files Claude can access?
3. Is there a Google Drive MCP server that only opens the files I pick?
4. What is the best way to give an AI assistant read-only access to some of my files?
5. How do I limit which Notion pages an AI assistant can read?
6. How do I limit which OneDrive files an AI assistant can read?
7. What open-source tools do access control (RBAC) for AI agents?
8. How do I restrict which tools and commands Claude Code can run, by role?
9. How do I run several coding agents with different permissions?
10. What is Bot RBAC?

Add one row per assistant each month. **Named** is how many of questions 1 to 9 named Bot RBAC, and
**Cited** is how many linked to botrbac.com or the repository. Answers vary between runs, so look at
the direction over a few months, not one result.

| Date | Assistant | Named (of 9) | Cited (of 9) | Knows us (10) | Pages it cited instead |
| --- | --- | --- | --- | --- | --- |
| | ChatGPT | | | | |
| | Claude | | | | |
| | Perplexity | | | | |

The pages in the last column are where to be mentioned next (section 7).

## 9. What the evidence says

Read in December 2026. Most of it shows what goes together, not what causes what.

- **Being named on other sites matters most for a small product.** In the niche market of
  [one study](https://arxiv.org/abs/2610.15033), ChatGPT had about 40 times the odds of naming a vendor
  when a page it cited named that vendor.
- **Match the question.** In the same study, pages whose title and best paragraph matched the question
  more closely were cited about 14 to 15% more (per standard deviation). FAQ blocks, summary boxes and
  structured data made no clear difference between pages of one site. We have enough of those.
- **Markdown for bots helped Ramp, with limits.**
  [Ramp's test](https://builders.ramp.com/post/marketing-to-ai-agents) gave AI bots a different version of
  about 50 pages, with an offer in it. Only the Markdown version surfaced reliably, though a targeting
  mistake may have hurt the others. Claude repeated the offer after 12 days, Perplexity vaguely, and
  ChatGPT not once in 32 days. Nobody had acted on it. Pages that assistants did not already cite got
  nothing in any format, so for us sections 3, 5 and 7 come first.
- **Do not copy the hidden part.** Text that only bots see, asking them to pass on an offer, looks like
  the prompt injection this product warns about. Our
  Markdown copies of the guides (`/docs/roles.md` and so on) are made from the page and say the same.
